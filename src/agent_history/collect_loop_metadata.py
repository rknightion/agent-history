"""Collect charter/closeout identity metadata, never document bodies or receipt state.

A run folder `codex/run-<YYYYMMDD>-<n>/` (the run-folder dialect) yields its `AUTHORITY.md` and
`CLOSEOUT.md` the same way, as kinds `authority` and `run_closeout`. Every document also yields the
one token of a `protocol: <token>` line that is the first non-empty line after its first line.

A qualified closeout also yields two integers, the distinct task IDs or `#N` issue numbers under
its `## Landed` and `## Parked` headings. A charter yields the ordered task IDs that open the rows under its
`## First wave` heading. The body is read in memory while it is hashed and then discarded; only
the integers and the IDs leave this module.

A run folder's `census.json` receipt (version 1, verified digest, `coverage.reconciled` true and
matching run name), or the legacy `census.csv` when no `census.json` is present, yields one integer
on the `run_closeout` row: the reconciled number of merged pull requests. None of the receipt or
CSV body is kept.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import collect_loop_common
from .loop_identity_run import AUTHORITY, CLOSEOUT, declared_protocol, qualified, run_name
from .loop_identity_v3 import CLOSEOUT_HEADER, ORIGIN

COLS = [
    ("machine", "text"),
    ("path", "text"),
    ("kind", "text"),
    ("sha256", "text"),
    ("line1", "text"),
    ("file_mtime", "timestamptz"),
    ("repo_origin", "text"),
    ("landed_count", "integer"),
    ("parked_count", "integer"),
    ("task_ids", "text[]"),
    ("protocol", "text"),
    ("merged_count", "integer"),
]
KEY = ["machine", "kind", "path"]
SOURCE_NAME = re.compile(r"(charter|closeout)-[\w.-]*-loop[0-9]+\.md")
MAX_LINE1_BYTES = 4096
CHUNK_BYTES = 1024 * 1024
# Closeouts and charters are a few kilobytes; a larger file is not counted (both counts or the
# task IDs NULL), so no unbounded body is ever held in memory.
MAX_COUNT_BYTES = 1024 * 1024
TASK_ID = re.compile(
    r"(?<![A-Za-z0-9_.-])[A-Z][A-Z0-9]*-[0-9]+(?:\.[0-9]+)*(?![A-Za-z0-9_-]|\.[0-9])"
)
HEADING2 = re.compile(r" {0,3}##(?!#)(?:[ \t]+(.*?))?[ \t]*")
FENCE = re.compile(r" {0,3}(```|~~~)")
# A tracker issue number: `#` and one to seven digits. A longer run of digits is skipped, not cut.
ISSUE_ID = re.compile(r"(?<![A-Za-z0-9_.&#-])#[0-9]{1,7}(?![A-Za-z0-9_-]|\.[0-9])")
# A counted entry is a list item or table row that opens with its task ID or issue number,
# optionally in bold or code; IDs elsewhere in an entry or in prose are references, not entries.
ENTRY = re.compile(
    r"\s*(?:[-*+]|[0-9]+[.)]|\|)\s*(?:\*\*|__|`)?(" + TASK_ID.pattern + "|" + ISSUE_ID.pattern + ")"
)
# A first-wave ID must also have this exact bounded shape; a longer token is skipped, not cut.
STRICT_TASK_ID = re.compile(r"[A-Z][A-Z0-9]{0,15}-[0-9]{1,6}(?:\.[0-9]{1,4}){0,3}")
MAX_CHARTER_TASK_IDS = 200
CENSUS = "census.csv"
CENSUS_RECEIPT = "census.json"
CENSUS_RECEIPT_VERSION = 1
RECEIPT_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
MAX_PG_INT32 = 2_147_483_647
CENSUS_HEADER = [
    "repo",
    "kind",
    "number",
    "lane",
    "ledger",
    "github",
    "reason",
    "returned_at",
    "opened_at",
    "merged_at",
    "closed_at",
]


def _sections(body: str, kinds: tuple[str, ...]) -> dict[str, list[str] | None]:
    """Task IDs opening an entry under each level-2 heading whose text starts with a kind.

    A section runs from its heading to the next level-2 heading; level-3 headings, bullets and
    tables stay inside it. Headings inside fenced code blocks are not headings and entries inside
    them are code. IDs keep first-seen order; a missing section is None.
    """
    found: dict[str, list[str] | None] = dict.fromkeys(kinds)
    entries: list[str] | None = None
    fence: str | None = None
    for line in body.splitlines():
        marker = FENCE.match(line)
        if marker and (fence is None or marker[1] == fence):
            fence = None if fence else marker[1]
        elif fence is None and (heading := HEADING2.fullmatch(line)):
            title = (heading[1] or "").lower()
            current = next((kind for kind in kinds if title.startswith(kind)), None)
            entries = None if current is None else found[current]
            if current is not None and entries is None:
                entries = found[current] = []
            continue
        if entries is not None and fence is None and (entry := ENTRY.match(line)):
            entries.append(entry[1])
    return found


def closeout_counts(body: str) -> tuple[int | None, int | None]:
    """Distinct task IDs or `#N` issue numbers opening an entry under the `## Landed` and `## Parked`
    level-2 headings.

    An entry is a list item or table row whose first token is the task ID or issue number. A section runs from its heading to the next level-2 heading. Headings match on text starting
    with Landed or Parked in any case, so trailing words are allowed. A missing section is None;
    a present section without IDs is 0. Repeated sections of one kind are counted together.
    Headings inside fenced code blocks are not headings.
    """
    found = _sections(body, ("landed", "parked"))
    landed, parked = found["landed"], found["parked"]
    return (
        None if landed is None else len(set(landed)),
        None if parked is None else len(set(parked)),
    )


def charter_task_ids(body: str) -> list[str]:
    """Ordered distinct task IDs opening a row under the charter's `## First wave` heading(s).

    A row is a list item or table row whose first token is the ID, optionally in bold or code;
    a first table cell such as `ID (short note)` yields the ID only. IDs later in a row, in prose
    or under any other heading are references and are not collected. Only IDs of the strict
    bounded shape count (a `#N` issue number is not one), and at most MAX_CHARTER_TASK_IDS are kept. No section yields [].
    """
    ids: list[str] = []
    for task in _sections(body, ("first wave",))["first wave"] or []:
        if STRICT_TASK_ID.fullmatch(task) and task not in ids:
            ids.append(task)
            if len(ids) == MAX_CHARTER_TASK_IDS:
                break
    return ids


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"unsupported JSON constant: {token}")


def census_receipt_merges(body: str, *, run: str | None = None) -> int | None:
    """Reconciled merged pull requests from a version 1 census.json receipt, or None if unverified."""
    try:
        data = json.loads(
            body,
            object_pairs_hook=_unique_object_pairs,
            parse_constant=_reject_json_constant,
        )
    except ValueError, RecursionError:
        return None
    if not isinstance(data, dict):
        return None
    version = data.get("version")
    if type(version) is not int or version != CENSUS_RECEIPT_VERSION:
        return None
    digest = data.get("digest")
    if not isinstance(digest, str) or not RECEIPT_DIGEST.fullmatch(digest):
        return None
    payload = {k: v for k, v in data.items() if k not in ("digest", "generated_at")}
    try:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except TypeError, ValueError, RecursionError:
        return None
    if digest != "sha256:" + hashlib.sha256(canonical).hexdigest():
        return None
    run_info = data.get("run")
    if not isinstance(run_info, dict):
        return None
    receipt_run = run_info.get("name")
    if not isinstance(receipt_run, str) or run_name(receipt_run) != receipt_run:
        return None
    if run is not None and receipt_run != run:
        return None
    coverage = data.get("coverage")
    if not isinstance(coverage, dict) or coverage.get("reconciled") is not True:
        return None
    counts = data.get("counts")
    if not isinstance(counts, dict):
        return None
    merges = counts.get("merges")
    if type(merges) is not int or not (0 <= merges <= MAX_PG_INT32):
        return None
    speed = data.get("speed")
    if speed is not None:
        if not isinstance(speed, dict):
            return None
        whole = speed.get("whole")
        if whole is not None:
            if not isinstance(whole, dict):
                return None
            if "merges" in whole:
                whole_merges = whole["merges"]
                if type(whole_merges) is not int or whole_merges != merges:
                    return None
    return merges


def census_merges(body: str) -> int | None:
    """Distinct merged pull requests of a census, or None when any part of it is malformed."""
    merged = set()
    try:
        rows = csv.reader(io.StringIO(body, newline=""), strict=True)
        if next(rows, None) != CENSUS_HEADER:
            return None
        for row in rows:
            if len(row) != len(CENSUS_HEADER):
                return None
            repo, kind, number, github = row[0], row[1], row[2], row[5]
            if (
                not ORIGIN.fullmatch(repo)
                or kind not in ("pr", "issue")
                or not re.fullmatch(r"[1-9][0-9]{0,9}", number)
            ):
                return None
            if kind == "pr" and github == "merged":
                merged.add((repo.lower(), number))
    except csv.Error:
        return None
    return len(merged)


class Changed(OSError):
    """The anchored source no longer describes the observed snapshot."""


def _version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _parents(repo: Path, repo_fd: int, codex_fd: int, root: tuple, parent: tuple) -> None:
    """Check both anchored descriptors and their current public path bindings."""
    if (
        _version(os.fstat(repo_fd)) != root
        or _version(os.stat(repo, follow_symlinks=False)) != root
        or _version(os.fstat(codex_fd)) != parent
        or _version(os.stat("codex", dir_fd=repo_fd, follow_symlinks=False)) != parent
    ):
        raise Changed("source directory changed")


def _folder(codex_fd: int, folder: tuple[str, int, tuple] | None) -> None:
    """Check a run folder's anchored descriptor and its current binding below `codex/`."""
    if folder is None:
        return
    name, fd, version = folder
    if (
        _version(os.fstat(fd)) != version
        or _version(os.stat(name, dir_fd=codex_fd, follow_symlinks=False)) != version
    ):
        raise Changed("run folder changed")


def _read(
    repo: Path,
    repo_fd: int,
    codex_fd: int,
    root: tuple,
    parent: tuple,
    name: str,
    folder: tuple[str, int, tuple] | None,
) -> tuple[os.stat_result, bytes, bytearray | None, str]:
    """(stat, bounded first line, the rest unless oversized, sha256) of one unchanged regular file."""
    # A run-folder document is opened below its anchored folder; every other source directly below codex/.
    dir_fd = codex_fd if folder is None else folder[1]
    relative = Path(name) if folder is None else Path(folder[0]) / name
    _parents(repo, repo_fd, codex_fd, root, parent)
    _folder(codex_fd, folder)
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise OSError("not a regular metadata source")
        if _version(os.stat(name, dir_fd=dir_fd, follow_symlinks=False)) != _version(before):
            raise Changed(name)
        handle = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        # Even an arbitrarily long first line cannot become retained content. Hash all bytes,
        # including the bounded prefix, through the same open descriptor.
        first = handle.readline(MAX_LINE1_BYTES)
        digest = hashlib.sha256(first)
        # A body is counted from the same descriptor and snapshot it is hashed from.
        body = bytearray() if before.st_size <= MAX_COUNT_BYTES else None
        remaining = max(0, before.st_size - len(first))
        while remaining:
            chunk = handle.read(min(CHUNK_BYTES, remaining))
            if not chunk:
                raise Changed(name)
            digest.update(chunk)
            if body is not None:
                body += chunk
            remaining -= len(chunk)
        after = os.fstat(handle.fileno())
        bound = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        public = os.stat(repo / "codex" / relative, follow_symlinks=False)
        _parents(repo, repo_fd, codex_fd, root, parent)
        _folder(codex_fd, folder)
        if any(_version(info) != _version(before) for info in (after, bound, public)):
            raise Changed(name)
    return before, first, body, digest.hexdigest()


def _snapshot(
    repo: Path,
    repo_fd: int,
    codex_fd: int,
    root: tuple,
    parent: tuple,
    name: str,
    kind: str,
    machine: str,
    origin: str | None,
    folder: tuple[str, int, tuple] | None = None,
) -> dict[str, Any]:
    before, first, body, digest = _read(repo, repo_fd, codex_fd, root, parent, name, folder)
    relative = Path(name) if folder is None else Path(folder[0]) / name
    line1 = None
    if kind == "closeout":
        try:
            candidate = first.decode("utf-8").removesuffix("\n").removesuffix("\r")
        except UnicodeDecodeError:
            candidate = ""
        # A full-size prefix without a newline is incomplete, even if it resembles a header.
        if (len(first) < MAX_LINE1_BYTES or first.endswith(b"\n")) and CLOSEOUT_HEADER.fullmatch(
            candidate
        ):
            line1 = candidate
    elif kind in ("authority", "run_closeout"):
        assert folder is not None  # Only the anchored run-folder collector supplies these kinds.
        try:
            candidate = first.decode("utf-8").removesuffix("\n").removesuffix("\r")
        except UnicodeDecodeError:
            candidate = ""
        # The header must name this run folder; the bounded prefix rule is the closeout's.
        if (len(first) < MAX_LINE1_BYTES or first.endswith(b"\n")) and qualified(
            kind, folder[0], candidate
        ):
            line1 = candidate
    landed = parked = task_ids = protocol = None
    if body is not None:
        try:
            text = (bytes(first) + bytes(body)).decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None:
            protocol = declared_protocol(text)
        if text is not None and kind in ("closeout", "run_closeout") and line1 is not None:
            landed, parked = closeout_counts(text)
        elif text is not None and kind == "charter":
            task_ids = charter_task_ids(text)
        del text
    del body
    return {
        "machine": machine,
        "path": str(repo / "codex" / relative),
        "kind": kind,
        "sha256": digest,
        "line1": line1,
        "file_mtime": collect_loop_common.utc_from_ns(before.st_mtime_ns),
        "repo_origin": origin,
        "landed_count": landed,
        "parked_count": parked,
        "task_ids": task_ids,
        "protocol": protocol,
        "merged_count": None,
    }


def _run_folder(
    repo, repo_fd, codex_fd, root, parent, name, machine, origin, report
) -> Iterator[dict[str, Any]]:
    """AUTHORITY.md and CLOSEOUT.md of one run folder, through a no-follow folder descriptor.

    The closeout's row carries the census count. A census that cannot be read leaves it None.
    """
    try:
        folder_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=codex_fd)
    except OSError as error:
        report(error)
        return
    try:
        folder = (name, folder_fd, _version(os.fstat(folder_fd)))
        present = set(os.listdir(folder_fd))
        for document, kind in ((AUTHORITY, "authority"), (CLOSEOUT, "run_closeout")):
            if document not in present:
                continue
            try:
                row = _snapshot(
                    repo, repo_fd, codex_fd, root, parent, document, kind, machine, origin, folder
                )
            except OSError as error:
                report(error)
                continue
            if kind == "run_closeout":
                if CENSUS_RECEIPT in present:
                    try:
                        _, first, body, _ = _read(
                            repo, repo_fd, codex_fd, root, parent, CENSUS_RECEIPT, folder
                        )
                        if body is not None:
                            row["merged_count"] = census_receipt_merges(
                                (first + body).decode("utf-8"), run=name
                            )
                    except (OSError, UnicodeDecodeError) as error:
                        report(error)
                elif CENSUS in present:
                    try:
                        _, first, body, _ = _read(
                            repo, repo_fd, codex_fd, root, parent, CENSUS, folder
                        )
                        if body is not None:
                            row["merged_count"] = census_merges((first + body).decode("utf-8"))
                    except (OSError, UnicodeDecodeError) as error:
                        report(error)
            yield row
    finally:
        os.close(folder_fd)


def metadata(
    repo: Path, machine: str, errors: list[dict[str, str]] | None = None
) -> Iterator[dict[str, Any]]:
    """Yield stable metadata independently of legacy receipts and state-log availability.

    The configured checkout may be an alias. Its canonical root is the boundary; links below
    that boundary, special files and changed snapshots are refused and retried next run.
    """

    def report(error: Exception) -> None:
        if errors is not None:
            errors.append(
                {"repo": repo.name, "step": "loop_run_metadata", "error": type(error).__name__}
            )

    try:
        try:
            repo = repo.resolve(strict=True)
        except FileNotFoundError:
            if not repo.is_symlink():
                return  # A configured repository need not exist on every host.
            raise
        repo_fd = os.open(repo, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            root = _version(os.fstat(repo_fd))
            try:
                codex_fd = os.open(
                    "codex", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=repo_fd
                )
            except FileNotFoundError:
                return  # A configured repository need not have loop documents.
            try:
                parent = _version(os.fstat(codex_fd))
                origin = collect_loop_common.repo_origin(repo)
                for name in sorted(os.listdir(codex_fd)):
                    if run_name(name):
                        yield from _run_folder(
                            repo, repo_fd, codex_fd, root, parent, name, machine, origin, report
                        )
                        continue
                    match = SOURCE_NAME.fullmatch(name)
                    if not match:
                        continue
                    try:
                        yield _snapshot(
                            repo, repo_fd, codex_fd, root, parent, name, match[1], machine, origin
                        )
                    except OSError as error:
                        report(error)
            finally:
                os.close(codex_fd)
        finally:
            os.close(repo_fd)
    except (OSError, RuntimeError) as error:
        report(error)

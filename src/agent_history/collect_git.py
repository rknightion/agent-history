"""Collect repository, CI, tracker, installed-feature and permission-log metadata.

Reads explicitly configured repositories and homes. Stores author identity flags, not emails,
and permission command verbs, not command text. Run once with --dry-run to inspect counts.
"""

from __future__ import annotations

import argparse
import contextvars
import fcntl
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
from collections import deque
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, LiteralString, cast
from zoneinfo import ZoneInfo

from . import telemetry
from .common import clean_text, cmd_verb
from .repl_context import (
    MAX_ENTRIES,
    extract_repl_context,
    redact_description,
    sanitize_identifier,
    validate_cmd_verb,
    validate_tool_name,
)

HOME = Path.home()
ENV_FILE = (
    Path(os.environ["AGENT_HISTORY_INGEST_ENV"])
    if os.environ.get("AGENT_HISTORY_INGEST_ENV")
    else None
)
LOCK_FILE = HOME / ".local/state/agent-history/collect.lock"
RUNTIME_LIMIT_S = 540
LONDON = ZoneInfo("Europe/London")
CONTEXT = "default"
REPO_CONTEXTS = {}
ALLOWED_OWNERS = set()
ALLOWED_REPOS = set()
EXTRA_BRANCHES = {}
GITHUB_OWNERS = []


def repo_context(slug: str) -> str:
    """The configured context of a repository, else of its host/owner, else this host's default."""
    slug = slug.lower()
    return REPO_CONTEXTS.get(slug) or REPO_CONTEXTS.get(slug.rpartition("/")[0]) or CONTEXT


FIRST_RUN_DAYS = 180
RESCAN_DAYS = 14
CI_LIMIT = 100
TASK_DIRS = ("backlog/tasks", "backlog/completed", "backlog/archive/tasks")
OWNER_IDENTITIES = set()
HOMES = ()
HOME_NAMESPACES = {}
REPOSITORIES = []
REPO_ROOTS: list[Path] = []
WORKSPACE_ROOTS: list[Path] = []
MACHINE = None

REVERT = re.compile(r"This reverts commit ([0-9a-f]{7,40})")
TASK_ID = re.compile(r"^([A-Za-z]+)-(\d+)((?:\.\d+)*)$")
TASK_FILE = re.compile(r"^([A-Za-z]+-\d+(?:\.\d+)*) - ")
GIT_ENV = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}


POOL_SIZE = 6
STEP_KEYS = ("fetch", "git_log", "ci_query", "backlog", "off_branch")


class Deadline(Exception):
    pass


@dataclass
class _RunControl:
    deadline: float
    cancel_event: threading.Event


_CURRENT_RUN: contextvars.ContextVar[_RunControl | None] = contextvars.ContextVar(
    "collect_git_run", default=None
)
_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: dict[int, subprocess.Popen[Any]] = {}


@contextmanager
def _run_control(deadline: float):
    existing = _CURRENT_RUN.get()
    if existing is not None:
        yield existing
        return
    ctrl = _RunControl(deadline=deadline, cancel_event=threading.Event())
    token = _CURRENT_RUN.set(ctrl)
    try:
        yield ctrl
    finally:
        _CURRENT_RUN.reset(token)


def _pgid_alive(pgid: int) -> bool:
    if os.name != "posix":
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError, OSError:
        return True


def _proc_or_group_alive(proc: subprocess.Popen[Any]) -> bool:
    if proc.poll() is None:
        return True
    return _pgid_alive(proc.pid)


def _kill_process_tree(proc: subprocess.Popen[Any], sig: int) -> None:
    if os.name == "posix":
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError, OSError:
            if proc.poll() is None:
                try:
                    if sig == signal.SIGKILL:
                        proc.kill()
                    else:
                        proc.terminate()
                except OSError:
                    pass
        return
    if proc.poll() is not None:
        return
    try:
        proc.send_signal(sig)
    except OSError:
        try:
            if sig == signal.SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        except OSError:
            pass


def _terminate_run_procs(ctrl: _RunControl) -> None:
    with _ACTIVE_PROCS_LOCK:
        ctrl.cancel_event.set()
        procs = list(_ACTIVE_PROCS.values())
    if not procs:
        return
    for proc in procs:
        _kill_process_tree(proc, signal.SIGTERM)
    wait_until = time.monotonic() + 0.3
    while time.monotonic() < wait_until:
        with _ACTIVE_PROCS_LOCK:
            remaining = [p for p in _ACTIVE_PROCS.values() if _proc_or_group_alive(p)]
        if not remaining:
            break
        time.sleep(0.02)
    with _ACTIVE_PROCS_LOCK:
        remaining = list(_ACTIVE_PROCS.values())
    for proc in remaining:
        _kill_process_tree(proc, signal.SIGKILL)


def _kill_active_procs_from_signal() -> None:
    pids: list[int] = []
    for _ in range(3):
        try:
            pids = list(_ACTIVE_PROCS)
            break
        except RuntimeError:
            pids = []
    for pid in pids:
        try:
            if os.name == "posix":
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


# --------------------------------------------------------------------------------------------
# Pure helpers (unit-tested)
# --------------------------------------------------------------------------------------------


GITHUB_HOST = "github.com"
_HOST = r"(?P<host>[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*)"
_PATH = r"(?P<owner>[a-z0-9._-]+)/(?P<name>[a-z0-9._-]+)/?"
# Transports with a network authority, each with the userinfo its client can carry without moving
# the host. file:// and anything else names no remote host to own.
# - ssh family: git percent-decodes the whole URL before it splits host from path, and takes a
#   leading [...] as the host, so the user is a plain name: no '%', '[', ']' or ':'.
# - http(s): curl splits the URL, so userinfo is user[:password] in RFC 3986 userinfo characters
#   (percent-encoding included); it cannot hold '@', '/', '?', '#', a backslash, '[' or ']'.
# - git://: the protocol has no userinfo; git would resolve 'user@host' whole as a host name.
_USER = r"[a-z0-9._-]+"
_AUTHORITY = (
    r"(?:(?:ssh|git\+ssh|ssh\+git)://(?:" + _USER + r"@)?"
    r"|https?://(?:[a-z0-9._~!$&'()*+,;=:%-]+@)?"
    r"|git://)"
)
# Matched whole, with at most one userinfo. Checked against the host git 2.54 and 2.56 dial, with
# stubbed ssh, git:// and http(s) transports: an accepted URL reaches the parsed host or no host.
# One exception is left alone: curl reads an all-numeric or hex host as an IPv4 address, so such a
# host is reported as written, not as the address dialled. The port is ignored.
# ASCII matching: without it IGNORECASE folds U+212A KELVIN SIGN onto k.
_URL_REMOTE = re.compile(
    _AUTHORITY + _HOST + r"(?::[0-9]{1,5})?/" + _PATH, re.ASCII | re.IGNORECASE
)
_SCP_REMOTE = re.compile(
    r"(?:" + _USER + r"@)?" + _HOST + ":" + _PATH, re.ASCII | re.IGNORECASE
)  # [user@]host:owner/name


def parse_remote(remote: str | None) -> tuple[str, str, str] | None:
    """(host, owner, name), lower-cased, from a git remote URL; None unless it is exactly that shape.

    Accepts ssh://, git+ssh:// and ssh+git:// as [user@]host[:port]/owner/name, http:// and
    https:// as [user[:password]@]host[:port]/owner/name, git:// as host[:port]/owner/name, and
    scp-style [user@]host:owner/name, each with an optional .git suffix and trailing slash. Every
    character is accounted for: a query, a fragment, an encoded or empty path segment, a dot
    segment or a deeper path is not a repository this collector can attribute to an owner.
    """
    if not remote:
        return None
    url = remote.strip()
    m = _URL_REMOTE.fullmatch(url) or _SCP_REMOTE.fullmatch(url)
    if not m:
        return None
    host, owner, name = (m.group(part).lower() for part in ("host", "owner", "name"))
    name = name.removesuffix(".git")
    if not name or {owner, name} & {".", ".."}:
        return None
    return host, owner, name


def repo_slug(remote: str | None) -> str | None:
    """host/owner/name from a git remote URL (scp-like, ssh://, https://), lower-cased; None if unparseable."""
    parsed = parse_remote(remote)
    return "/".join(parsed) if parsed else None


def slug_host(slug: str | None) -> str | None:
    """The host component of a host/owner/name slug."""
    return slug.split("/", 1)[0] if slug else None


def repo_admitted(slug: str | None, owners: Iterable[str], repositories: Iterable[str]) -> bool:
    """Pure admission shared by collection and observation; aliases never confer access."""
    if not slug:
        return False
    parts = slug.lower().split("/")
    if len(parts) != 3 or not all(parts):
        return False
    return "/".join(parts) in repositories or "/".join(parts[:2]) in owners


def allowlisted(slug: str | None) -> bool:
    return repo_admitted(slug, {"/".join(owner) for owner in ALLOWED_OWNERS}, ALLOWED_REPOS)


def is_owner(email: str, extra: Iterable[str] = ()) -> bool:
    email = (email or "").strip().lower()
    return bool(email) and email in OWNER_IDENTITIES | {e.strip().lower() for e in extra if e}


def reverts_sha(body: str) -> str | None:
    m = REVERT.search(body or "")
    return m.group(1) if m else None


def parse_numstat(text: str) -> dict[str, list[int]]:
    """`git log --format=%x1e%H --numstat` -> {sha: [files, insertions, deletions]}; binary files count 0 lines.

    Split on newlines only: str.splitlines() also breaks on the \\x1e record marker.
    """
    stats: dict[str, list[int]] = {}
    current = None
    for line in text.split("\n"):
        if line.startswith("\x1e"):
            current = line[1:].strip()
            stats[current] = [0, 0, 0]
        elif current and line.count("\t") >= 2:
            ins, dele, _ = line.split("\t", 2)
            entry = stats[current]
            entry[0] += 1
            entry[1] += int(ins) if ins.isdigit() else 0
            entry[2] += int(dele) if dele.isdigit() else 0
    return stats


def parse_commit_files(repo_slug: str, text: str) -> list[dict[str, Any]]:
    """`git log --raw --numstat -z -M --diff-merges=first-parent --format=%x1e%H` -> git_commit_file rows.

    For each commit, git emits every changed file twice in the same order: first as a `--raw`
    entry (`:<oldmode> <newmode> <oldsha> <newsha> <status>\\0<path>\\0`, or `...<status>\\0<old>\\0<new>\\0`
    for a rename/copy `status` such as `R100`/`C100`), then as a `--numstat` entry (`<ins>\\t<del>\\t<path>\\0`,
    or `<ins>\\t<del>\\t\\0<old>\\0<new>\\0` for a rename/copy, `-\\t-\\t...` for a binary file). A raw entry
    always starts with `:`; a numstat entry never does, so the two blocks are told apart by that alone,
    and the raw entry's own status decides how many extra tokens its matching numstat entry consumes -
    never the numstat token's own shape, which a tab in a filename could otherwise misread.

    `--diff-merges=first-parent` makes a merge commit show its first-parent diff (one row per file,
    same as any other commit) instead of git's default of showing merge commits as empty; it changes
    nothing for a non-merge commit's diff.

    `-z` also changes how `%H` itself ends: instead of the usual blank-line separator, git terminates
    the format output with NUL, so a record is `<sha>\\0` (a commit with no diff entries; the next
    record's `\\x1e` follows straight after) or `<sha>\\0\\n<raw+numstat entries>` (one leading `\\n`
    before the diff, then no more newlines at all).
    """
    rows: list[dict[str, Any]] = []
    for record in text.split("\x1e")[1:]:
        nul = record.find("\0")
        if nul < 0:
            continue
        sha, rest = record[:nul], record[nul + 1 :]
        rest = rest.removeprefix("\n")
        tokens = rest.split("\0")
        if tokens and tokens[-1] == "":
            tokens.pop()
        i = 0
        entries: list[tuple[str, str | None, str]] = []
        while i < len(tokens) and tokens[i].startswith(":"):
            header = tokens[i]
            i += 1
            status = header.rsplit(" ", 1)[-1]
            change = status[:1] or "M"
            if change in ("R", "C"):
                old_path, path = tokens[i], tokens[i + 1]
                i += 2
            else:
                old_path, path = None, tokens[i]
                i += 1
            entries.append((change, old_path, path))
        for change, old_path, path in entries:
            ins_del = tokens[i].split("\t", 2)
            i += 1
            if change in ("R", "C"):
                i += 2  # the rename/copy numstat entry's old+new path tokens, unused (raw already has them)
            binary = ins_del[0] == "-" or ins_del[1] == "-"
            rows.append(
                {
                    "repo_slug": repo_slug,
                    "sha": sha,
                    "path": path,
                    "change": change,
                    "old_path": old_path,
                    "insertions": None if binary else int(ins_del[0]),
                    "deletions": None if binary else int(ins_del[1]),
                }
            )
    return rows


def _scalar(value: str) -> str | None:
    value = value.strip()
    if value in ("", "~", "null"):
        return None
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            return json.loads(value)
        except ValueError:
            return value[1:-1]
    if " #" in value:
        value = value.split(" #", 1)[0].rstrip()
    return value


def _inline_list(value: str) -> list[str]:
    inner = value.strip()[1:-1].strip()
    if not inner:
        return []
    items, buf, quote = [], "", None
    for ch in inner:
        if quote:
            buf += ch
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            buf += ch
        elif ch == ",":
            items.append(buf)
            buf = ""
        else:
            buf += ch
    items.append(buf)
    return [s for s in (_scalar(i) for i in items) if s is not None]


def parse_frontmatter(text: str) -> dict[str, Any] | None:
    """The leading `---` YAML block of a Backlog.md task: flat scalars, inline/block lists, block scalars."""
    lines = text.lstrip("\ufeff").replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    out: dict[str, Any] = {}
    i = 1
    while i < len(lines):
        line = lines[i]
        if line.strip() == "---":
            return out
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):\s*(.*)$", line)
        i += 1
        if not m:
            continue
        key, value = m.group(1), m.group(2).rstrip()
        if value.startswith("[") and value.endswith("]"):
            out[key] = _inline_list(value)
        elif value[:1] in (">", "|"):
            block = []
            while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                if lines[i].strip() == "---":
                    break
                block.append(lines[i].strip())
                i += 1
            out[key] = " ".join(b for b in block if b)
        elif value == "":
            items = []
            while i < len(lines) and re.match(r"^\s*-\s", lines[i] + " "):
                items.append(lines[i].strip()[1:].strip())
                i += 1
                while (
                    i < len(lines)
                    and re.match(r"^\s{3,}\S", lines[i])
                    and not re.match(r"^\s*-\s", lines[i])
                ):
                    items[-1] += " " + lines[i].strip()  # folded continuation of a list item
                    i += 1
            out[key] = [s for s in (_scalar(x) for x in items) if s is not None] if items else None
        else:
            out[key] = _scalar(value)
    return None  # unterminated


def london_ts(value: Any) -> datetime | None:
    """Backlog dates ('YYYY-MM-DD', 'YYYY-MM-DD HH:MM[:SS]', ISO with offset); naive = Europe/London."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=LONDON)
    text = str(value).strip().replace("T", " ")
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    for fmt in (
        "%Y-%m-%d %H:%M:%S%z",
        "%Y-%m-%d %H:%M%z",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
    ):
        try:
            parsed = datetime.strptime(
                text.replace(" +", "+").replace(" -", "-") if "%z" in fmt else text, fmt
            )
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=LONDON)
    return None


def zero_pad(config: dict[str, Any]) -> int | None:
    """Digits a Backlog.md tracker pads ids to (`zero_padded_ids`), or None when it does not pad."""
    raw = config.get("zero_padded_ids")
    try:
        n = int(str(raw).strip()) if raw is not None else 0
    except ValueError:
        return None
    return n if n > 0 else None


def parse_config(text: str) -> dict[str, Any]:
    """Top-level scalars of backlog/config.yml (no frontmatter fence)."""
    return parse_frontmatter("---\n" + text + "\n---") or {}


def task_key(raw_id: Any, pad: int | None) -> str | None:
    """Upper-case id with the main number padded to the tracker's width; subtask suffixes kept."""
    if raw_id is None:
        return None
    m = TASK_ID.match(str(raw_id).strip())
    if not m:
        return None
    prefix, num, rest = m.group(1).upper(), m.group(2), m.group(3)
    if pad:
        num = num.lstrip("0").zfill(pad) if num.strip("0") else "0".zfill(pad)
    return f"{prefix}-{num}{rest}"


def task_row(fm: dict[str, Any], pad: int | None, archived: bool) -> dict[str, Any] | None:
    key = task_key(fm.get("id"), pad)
    if not key:
        return None
    labels = fm.get("labels")
    if isinstance(labels, str):
        labels = [labels]
    created = london_ts(fm.get("created_date"))
    updated = london_ts(fm.get("updated_date")) or created
    status = fm.get("status")
    return {
        "task_key": key,
        "title": fm.get("title"),
        "status": "Archived" if archived else (str(status) if status is not None else None),
        "priority": fm.get("priority"),
        "labels": list(labels or []),
        "project": fm.get("project") if isinstance(fm.get("project"), str) else None,
        "created_at": created,
        "updated_at": updated,
    }


def normalise_skill(name: str) -> str:
    """Skill names as transcripts record them: 'plugin:skill'; `plugin_x_y` style is left to the reader."""
    return name.strip().strip("/")


def plugin_skill_name(plugin_key: str, skill: str) -> str:
    """'<plugin>:<skill>' from an installed plugin key '<plugin>@<marketplace>'."""
    return f"{plugin_key.split('@', 1)[0]}:{skill}"


def home_namespace(home: str, hostname: str) -> str:
    """Transcript namespace a home writes: named homes by suffix, native homes by machine."""
    name = home.rsplit("/", 1)[-1].lstrip(".")
    agent, _, suffix = name.partition("-")
    if suffix:
        return f"{agent}-{suffix}"
    return HOME_NAMESPACES.get(home, f"{agent}-{CONTEXT}")


def _validated_list(raw: object, validator: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        val = validator(item)
        if val is not None and val not in out:
            out.append(val)
            if len(out) >= MAX_ENTRIES:
                break
    return out


def permission_row(line: str) -> dict[str, Any] | None:
    """One permission-denied.jsonl line -> bounded, redacted structure only; never raw target text."""
    raw = line.rstrip("\n")
    if not raw.strip():
        return None
    try:
        d = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    try:
        # Keep the input grammar: fromisoformat alone also accepts Z as a date/time separator.
        timestamp = str(d.get("ts")).replace("Z", "+00:00")
        when = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    tool = clean_text(d["tool"]) or None if isinstance(d.get("tool"), str) else None
    mode = clean_text(d["mode"]) or None if isinstance(d.get("mode"), str) else None
    description = redact_description(
        d.get("description") if isinstance(d.get("description"), str) else None
    )
    agent_type = sanitize_identifier(d.get("agent_type"), 64)
    session_uid = sanitize_identifier(d.get("session"), 128)
    inner_tools_list: list[str] = []
    cmd_verbs_list: list[str] = []
    verb: str | None
    if tool == "REPL":
        raw_tools = d.get("inner_tools")
        raw_verbs = d.get("cmd_verbs")
        has_tools = isinstance(raw_tools, list)
        has_verbs = isinstance(raw_verbs, list)
        if has_tools:
            inner_tools_list = _validated_list(raw_tools, validate_tool_name)
        if has_verbs:
            cmd_verbs_list = _validated_list(raw_verbs, validate_cmd_verb)
        target = d.get("target")
        if (not has_tools or not has_verbs) and isinstance(target, str) and target.strip():
            ext_tools, ext_verbs = extract_repl_context(clean_text(target))
            if not has_tools:
                inner_tools_list = ext_tools
            if not has_verbs:
                cmd_verbs_list = ext_verbs
        verb = cmd_verbs_list[0] if cmd_verbs_list else None
    else:
        raw_target = d.get("target")
        if isinstance(raw_target, str):
            cleaned_target: Any = clean_text(raw_target)
        elif isinstance(raw_target, list):
            cleaned_target = [clean_text(item) for item in raw_target if isinstance(item, str)]
        else:
            cleaned_target = raw_target
        raw_verb = cmd_verb(cleaned_target) if tool == "Bash" else None
        verb = clean_text(raw_verb) or None if isinstance(raw_verb, str) else None
    return {
        "ts": when,
        "line_hash": hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest(),
        "tool_name": tool,
        "cmd_verb": verb,
        "reason": f"classifier:{mode}" if mode else "classifier",
        "is_subagent": bool(d.get("subagent")),
        "description": description,
        "agent_type": agent_type,
        "session_uid": session_uid,
        "inner_tools": inner_tools_list or None,
        "cmd_verbs": cmd_verbs_list or None,
    }


# --------------------------------------------------------------------------------------------
# Local sources
# --------------------------------------------------------------------------------------------


def _run_subprocess(
    cmd: list[str],
    *,
    check: bool = False,
    input: bytes | str | None = None,
    capture_output: bool = False,
    text: bool = False,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    errors: str | None = None,
) -> subprocess.CompletedProcess[Any]:
    ctrl = _CURRENT_RUN.get()
    if ctrl is not None and (ctrl.cancel_event.is_set() or time.monotonic() > ctrl.deadline):
        raise Deadline()
    if getattr(subprocess.run, "__module__", None) != "subprocess":
        return subprocess.run(
            cmd,
            check=check,
            input=input,
            capture_output=capture_output,
            text=text,
            env=env,
            timeout=timeout,
            errors=errors,
        )
    effective_timeout = timeout
    if ctrl is not None:
        remaining = max(0.0, ctrl.deadline - time.monotonic())
        effective_timeout = (
            remaining if effective_timeout is None else min(effective_timeout, remaining)
        )
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture_output else None,
        stderr=subprocess.PIPE if capture_output else None,
        text=text,
        env=env,
        errors=errors,
        start_new_session=(os.name == "posix"),
    )
    cancelled = False
    with _ACTIVE_PROCS_LOCK:
        if ctrl is not None and ctrl.cancel_event.is_set():
            cancelled = True
        else:
            _ACTIVE_PROCS[proc.pid] = proc
    if cancelled:
        _kill_process_tree(proc, signal.SIGKILL)
        proc.wait()
        raise Deadline()
    try:
        try:
            stdout, stderr = proc.communicate(input=input, timeout=effective_timeout)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc, signal.SIGTERM)
            try:
                proc.communicate(timeout=0.3)
            except subprocess.TimeoutExpired:
                _kill_process_tree(proc, signal.SIGKILL)
                try:
                    proc.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            else:
                if _pgid_alive(proc.pid):
                    _kill_process_tree(proc, signal.SIGKILL)
            if ctrl is not None and (
                ctrl.cancel_event.is_set() or time.monotonic() > ctrl.deadline
            ):
                raise Deadline() from None
            raise
        if ctrl is not None and ctrl.cancel_event.is_set():
            if _pgid_alive(proc.pid):
                _kill_process_tree(proc, signal.SIGKILL)
            raise Deadline()
    finally:
        try:
            if proc.poll() is None:
                _kill_process_tree(proc, signal.SIGKILL)
                proc.wait()
            elif ctrl is not None and ctrl.cancel_event.is_set() and _pgid_alive(proc.pid):
                _kill_process_tree(proc, signal.SIGKILL)
        finally:
            with _ACTIVE_PROCS_LOCK:
                _ACTIVE_PROCS.pop(proc.pid, None)
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _outbound_run(name, *args, check=False, **kwargs):
    with telemetry.operation(name, client=True) as span:
        result = _run_subprocess(*args, check=check, **kwargs)
        span.set_attribute("process.exit.code", result.returncode)
        if result.returncode:
            span.set_attributes({"agent_history.outcome": "error", "error.type": "status"})
            telemetry.emit(
                "outbound.call.failed",
                {"error.type": "status", "process.exit.code": result.returncode},
            )
        return result


def git(repo: Path, *args: str, timeout: int = 60, check: bool = True) -> str:
    with telemetry.operation("git.read") as span:
        result = _run_subprocess(
            ["git", "-C", str(repo), *args],
            check=False,
            capture_output=True,
            text=True,
            env=GIT_ENV,
            timeout=timeout,
            errors="replace",
        )
        span.set_attribute("process.exit.code", result.returncode)
    if check and result.returncode != 0:
        raise RuntimeError(f"git {args[0]} exit {result.returncode}")
    return result.stdout if result.returncode == 0 else ""


def shallow_boundary(repo: Path) -> set[str]:
    """Commits whose parents a shallow clone cut off; empty for a complete clone.

    Git reports such a commit as a root that adds its whole tree, so this clone holds no evidence of
    what the commit changed or how many parents it has.
    """
    listed = Path(git(repo, "rev-parse", "--git-path", "shallow").strip())
    path = listed if listed.is_absolute() else repo / listed
    try:
        return set(path.read_text().split())
    except FileNotFoundError:
        return set()


def discover_git_repos(
    explicit: Iterable[Path], roots: Iterable[Path] = (), check_time=None
) -> list[Path]:
    """Explicit `[git].repos` checkouts plus full clones found at bounded depth 2 under `[git].repo_roots`.

    Explicit entries keep their order and precedence (including any misconfigured linked worktree, so
    `classify_repo` still reports it as skipped). Scanned roots admit only full clones (`.git`
    directory, never linked worktrees or symlinks); `classify_repo` still enforces owner/repo
    allowlisting, fork exclusion and duplicate-slug deduplication.
    """
    found: list[Path] = []
    seen: set[Path] = set()
    for repo in explicit:
        if check_time is not None:
            check_time()
        key = _canonical_path(repo)
        if key not in seen:
            seen.add(key)
            found.append(repo)
    for base in roots:
        if check_time is not None:
            check_time()
        for candidate in _scan_workspace_root(base, check_time=check_time):
            if check_time is not None:
                check_time()
            dotgit = candidate / ".git"
            if dotgit.is_symlink() or not dotgit.is_dir():
                continue
            key = _canonical_path(candidate)
            if key not in seen:
                seen.add(key)
                found.append(candidate)
    return found


def repo_roots() -> list[Path]:
    return discover_git_repos(REPOSITORIES, REPO_ROOTS)


def _canonical_path(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def _admitted_workspace_checkout(candidate: Path) -> bool:
    """True when `candidate` is a git checkout (full clone or linked worktree) with a non-symlink
    `codex/` directory whose `origin` remote passes `allowlisted`."""
    try:
        if not candidate.is_dir() or not (candidate / ".git").exists():
            return False
        codex = candidate / "codex"
        if codex.is_symlink() or not codex.is_dir():
            return False
        remote = git(candidate, "remote", "get-url", "origin", timeout=30, check=False).strip()
    except OSError, RuntimeError, subprocess.TimeoutExpired:
        return False
    return allowlisted(repo_slug(remote))


def _scan_workspace_root(root: Path, check_time=None) -> list[Path]:
    """Bounded depth-2 scan under `root` for git checkouts (dir or linked worktree `.git` file).

    Never follows symlinks and never descends into a directory that already holds `.git`.
    """
    found: list[Path] = []
    if root.is_symlink() or not root.is_dir():
        return found

    def iter_dirs(parent: Path) -> list[Path]:
        try:
            with os.scandir(parent) as it:
                entries = sorted(
                    (
                        e
                        for e in it
                        if e.name != ".git"
                        and not e.is_symlink()
                        and e.is_dir(follow_symlinks=False)
                    ),
                    key=lambda e: e.name,
                )
            return [Path(e.path) for e in entries]
        except OSError:
            return []

    for depth1 in iter_dirs(root):
        if check_time is not None:
            check_time()
        if (depth1 / ".git").exists():
            found.append(depth1)
            continue
        for depth2 in iter_dirs(depth1):
            if check_time is not None:
                check_time()
            if (depth2 / ".git").exists():
                found.append(depth2)
    return found


def _linked_worktrees(repo: Path) -> list[Path]:
    """Worktree paths reported by `git worktree list --porcelain` for one configured repo."""
    if not (repo / ".git").exists():
        return []
    try:
        out = git(repo, "worktree", "list", "--porcelain", timeout=30, check=False)
    except OSError, RuntimeError, subprocess.TimeoutExpired:
        return []
    paths: list[Path] = []
    for line in out.splitlines():
        if line.startswith("worktree "):
            raw = line[len("worktree ") :].strip()
            if raw:
                paths.append(Path(raw))
    return paths


def metadata_roots(check_time=None) -> list[Path]:
    """Checkouts fed to loop metadata/state collection (never to `collector.repositories()`).

    Starts with every explicitly configured `[git].repos` checkout, then adds allowlisted checkouts
    holding `codex/` discovered at bounded depth 2 under `[git].repo_roots` or
    `[collector].workspace_roots`, or via `git worktree list --porcelain` on configured/discovered
    repositories.
    """
    roots = discover_git_repos(REPOSITORIES, (), check_time=check_time)
    seen = {_canonical_path(path) for path in roots}
    scanned_repos = discover_git_repos((), REPO_ROOTS, check_time=check_time)
    candidates: list[Path] = list(scanned_repos)
    for base in WORKSPACE_ROOTS:
        if check_time is not None:
            check_time()
        candidates.extend(_scan_workspace_root(base, check_time=check_time))
    for repo in [*roots, *scanned_repos]:
        if check_time is not None:
            check_time()
        candidates.extend(_linked_worktrees(repo))
    for candidate in candidates:
        if check_time is not None:
            check_time()
        key = _canonical_path(candidate)
        if key in seen:
            continue
        if _admitted_workspace_checkout(candidate):
            seen.add(key)
            roots.append(candidate)
    return roots


def default_branch(repo: Path) -> str | None:
    ref = git(
        repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", check=False
    ).strip()
    if ref.startswith("origin/"):
        return ref[len("origin/") :]
    for name in ("main", "master"):
        if git(repo, "rev-parse", "-q", "--verify", f"refs/heads/{name}", check=False).strip():
            return name
    return None


def classify_repo(repo: Path, forks: set[str] | None) -> tuple[dict[str, Any] | None, str | None]:
    """(info, None) for a repo to collect, else (None, skip reason)."""
    dotgit = repo / ".git"
    if not dotgit.exists():
        return None, "not_git"
    if dotgit.is_file():
        return None, "worktree"
    slug = repo_slug(git(repo, "remote", "get-url", "origin", check=False).strip())
    if not slug:
        return None, "no_origin"
    if not allowlisted(slug):
        return None, "not_allowlisted"
    if slug_host(slug) == GITHUB_HOST:
        if forks is None:
            return None, "fork_status_unknown"
        if slug in forks:
            return None, "fork"
    branch = default_branch(repo)
    if not branch:
        return None, "no_default_branch"
    # Read origin's default branch, not the local checkout: both Macs then describe the same
    # history, so a Mac that is behind (or ahead with unpushed commits) cannot flip on_default
    # or mark Backlog tasks removed. The fetch only updates remote-tracking refs.
    fetched = (
        _outbound_run(
            "git.fetch",
            [
                "git",
                "-C",
                str(repo),
                "fetch",
                "--quiet",
                "--no-tags",
                "origin",
                f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
            ],
            capture_output=True,
            env=GIT_ENV,
            timeout=60,
        ).returncode
        == 0
    )
    remote = f"refs/remotes/origin/{branch}"
    has_remote = bool(git(repo, "rev-parse", "-q", "--verify", remote, check=False).strip())
    refs = read_refs(repo, slug, remote if has_remote else branch)
    emails = {git(repo, "config", "user.email", check=False).strip()}
    return {
        "path": repo,
        "slug": slug,
        "branch": branch,
        "ref": remote if has_remote else branch,
        "refs": refs,
        "fetched": fetched and has_remote,
        "emails": emails,
    }, None


def read_refs(repo: Path, slug: str, default_ref: str) -> list[str]:
    """Fetch only explicitly configured extra branches into exact remote-tracking refs.

    A missing or failed extra fetch refuses the repo pass, rather than reconciling against a
    partial repository scope. The local checkout and its branches are never changed.
    """
    refs = [default_ref]
    for branch in EXTRA_BRANCHES.get(slug, ()):
        ref = f"refs/remotes/origin/{branch}"
        result = _outbound_run(
            "git.fetch",
            [
                "git",
                "-C",
                str(repo),
                "fetch",
                "--quiet",
                "--no-tags",
                "origin",
                f"+refs/heads/{branch}:{ref}",
            ],
            capture_output=True,
            env=GIT_ENV,
            timeout=60,
        )
        if (
            result.returncode
            or not git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False).strip()
        ):
            raise RuntimeError("explicit read branch unavailable")
        if ref not in refs:
            refs.append(ref)
    return refs


def branch_infos(info: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(info, ref=ref) for ref in info.get("refs", [info["ref"]])]


def off_branch(repo: Path, sha: str, ref: str) -> bool:
    """True only when this clone has `sha` and it is provably not an ancestor of `ref`.

    A shallow clone proves nothing: the path from `ref` to `sha` may run through the cut history.
    """
    if shallow_boundary(repo):
        return False
    if (
        _run_subprocess(
            ["git", "-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}"],
            check=False,
            capture_output=True,
            env=GIT_ENV,
            timeout=30,
        ).returncode
        != 0
    ):
        return False
    return (
        _run_subprocess(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", sha, ref],
            check=False,
            capture_output=True,
            env=GIT_ENV,
            timeout=30,
        ).returncode
        == 1
    )


def github_forks() -> set[str] | None:
    """Slugs of allowlisted GitHub repos that are forks; None when gh cannot answer."""
    forks: set[str] = set()
    for owner in GITHUB_OWNERS:
        try:
            out = _outbound_run(
                "github.list_repositories",
                ["gh", "repo", "list", owner, "--limit", "1000", "--json", "nameWithOwner,isFork"],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except OSError, subprocess.TimeoutExpired:
            return None
        if out.returncode != 0:
            return None
        for r in json.loads(out.stdout or "[]"):
            if r.get("isFork"):
                forks.add(f"{GITHUB_HOST}/{r['nameWithOwner']}".lower())
    # Exact-repository admission must not enumerate or admit its entire owner.
    for slug in sorted(ALLOWED_REPOS):
        if slug_host(slug) != GITHUB_HOST or slug.split("/")[1] in GITHUB_OWNERS:
            continue
        try:
            out = _outbound_run(
                "github.repository",
                ["gh", "repo", "view", slug.split("/", 1)[1], "--json", "isFork"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if out.returncode:
                return None
            fork = json.loads(out.stdout)["isFork"]
            if not isinstance(fork, bool):
                return None
            if fork:
                forks.add(slug)
        except OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError:
            return None
    return forks


# A public commit's neutral `Task: loop<N>-<lane>` alias. The private commit that consumes the work
# carries the tracker IDs, so an alias is never a landed task even when its lane is numeric.
LOOP_ALIAS = re.compile(r"loop[0-9]+-", re.IGNORECASE)


class SnapshotMismatch(RuntimeError):
    """A query of one fixed collection snapshot did not list a commit the metadata query listed."""


def commit_snapshot(repo: Path, ref: str, days: int) -> tuple[str, str]:
    """(commit SHA, absolute `--since`) fixed once per pass, so a fetch or the clock cannot move it."""
    sha = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    return sha, f"--since=@{int(time.time()) - days * 86400}"


def git_commits(info: dict[str, Any], days: int) -> list[dict[str, Any]]:
    """Union explicit read branches by SHA, preserving the literal on-default flag."""
    rows = {}
    for i, branch in enumerate(branch_infos(info)):
        for row in _git_commits_one(branch, days):
            row["on_default"] = i == 0
            rows.setdefault(row["sha"], row)
    return list(rows.values())


def _git_commits_one(info: dict[str, Any], days: int) -> list[dict[str, Any]]:
    repo = info["path"]
    # Every query reads the same immutable commit and the same absolute cutoff. A relative
    # `N.days.ago` is re-evaluated per git call, and a branch can move between calls.
    tip, since = commit_snapshot(repo, info["ref"], days)
    meta = git(
        repo, "log", tip, since, "--format=%x1e%H%x1f%ct%x1f%ae%x1f%P%x1f%s%x1f%b", timeout=120
    )
    stats = parse_numstat(git(repo, "log", tip, since, "--format=%x1e%H", "--numstat", timeout=300))
    # Read after the logs: a fetch that cuts history during the pass is then still seen.
    cut = shallow_boundary(repo)
    # Let git recognise the terminal trailer block, rather than treating body mentions as lands.
    # NUL separates the fixed SHA/trailer fields; newlines inside trailer values stay inside a field.
    trailer_log = git(
        repo,
        "log",
        tip,
        since,
        "-z",
        "--format=%H%x00%(trailers:key=Task,unfold,valueonly)",
        timeout=120,
    )
    trailer_fields = trailer_log.split("\0")
    task_ids = {
        trailer_fields[i]: sorted(
            {
                value.strip()
                for value in trailer_fields[i + 1].split("\n")
                if re.fullmatch(r"[A-Za-z][A-Za-z0-9]*-[0-9]+(?:\.[0-9]+)*", value.strip())
                and not LOOP_ALIAS.match(value.strip())
            }
        )
        for i in range(0, len(trailer_fields) - 1, 2)
    }
    rows = []
    for record in meta.split("\x1e")[1:]:
        fields = record.split("\x1f")
        if len(fields) < 6:
            continue
        sha, ct, email, parents, subject, body = (
            fields[0],
            fields[1],
            fields[2],
            fields[3],
            fields[4],
            fields[5],
        )
        if sha in cut:
            continue  # a complete clone of the repo supplies this commit; false statistics never do
        # Missing evidence is never a known zero or a known-empty trailer list: fail the repo pass
        # so its stored history stays as it was until a consistent read succeeds.
        if sha not in stats or sha not in task_ids:
            raise SnapshotMismatch("commit missing from a snapshot query")
        files, ins, dele = stats[sha]
        rows.append(
            {
                "repo_slug": info["slug"],
                "sha": sha,
                "context": repo_context(info["slug"]),
                "committed_at": datetime.fromtimestamp(int(ct), tz=UTC),
                "author_is_owner": is_owner(email, info["emails"]),
                "subject": subject[:1000],
                "task_ids": task_ids[sha],
                "parent_count": len(parents.split()),
                "files_changed": files,
                "insertions": ins,
                "deletions": dele,
                "reverts_sha": reverts_sha(body),
                "on_default": True,
            }
        )
    return rows


def git_commit_files(info: dict[str, Any], days: int) -> list[dict[str, Any]]:
    rows = {}
    for branch in branch_infos(info):
        for row in _git_commit_files_one(branch, days):
            rows.setdefault((row["sha"], row["path"]), row)
    return list(rows.values())


def _git_commit_files_one(info: dict[str, Any], days: int) -> list[dict[str, Any]]:
    """Per-file rows for every commit `git_commits` would list in the same window, one repo at a time."""
    repo, branch = info["path"], info["ref"]
    since = f"--since={days}.days.ago"
    out = git(
        repo,
        "log",
        branch,
        since,
        "--format=%x1e%H",
        "--raw",
        "--numstat",
        "-z",
        "-M",
        "--diff-merges=first-parent",
        timeout=300,
    )
    cut = shallow_boundary(repo)
    return [row for row in parse_commit_files(info["slug"], out) if row["sha"] not in cut]


class CICollectionError(RuntimeError):
    """Sanitised process-edge failure, attributable without logging raw request details."""

    def __init__(self, reason: str, exit_code: int):
        super().__init__(reason)
        self.reason, self.exit_code = reason, exit_code


def ci_runs(slug: str) -> list[dict[str, Any]]:
    owner_name = slug.split("/", 1)[1]
    out = _outbound_run(
        "github.list_runs",
        [
            "gh",
            "run",
            "list",
            "-R",
            owner_name,
            "--limit",
            str(CI_LIMIT),
            "--json",
            "databaseId,headSha,workflowName,event,status,conclusion,attempt,createdAt,updatedAt",
        ],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if out.returncode != 0:
        match = re.search(r"HTTP\s+(\d{3})\b", out.stderr)
        reason = f"http_{match.group(1)}" if match else "gh_failed"
        raise CICollectionError(reason, out.returncode)

    def ts(v: str | None) -> datetime | None:
        if not v or v.startswith("0001"):
            return None
        # Preserve the existing timestamp grammar, including rejection of an interior Z.
        timestamp = v.replace("Z", "+00:00")
        return datetime.fromisoformat(timestamp)

    return [
        {
            "run_id": int(r["databaseId"]),
            "repo_slug": slug,
            "context": repo_context(slug),
            "head_sha": r["headSha"],
            "workflow": r.get("workflowName"),
            "event": r.get("event"),
            "status": r.get("status"),
            "conclusion": r.get("conclusion") or None,
            "attempt": r.get("attempt"),
            "created_at": ts(r.get("createdAt")),
            "updated_at": ts(r.get("updatedAt")),
        }
        for r in json.loads(out.stdout or "[]")
    ]


def cat_files(repo: Path, specs: list[str]) -> dict[str, str]:
    """Blob text for many '<rev>:<path>' specs through one `git cat-file --batch`."""
    if not specs:
        return {}
    proc = _run_subprocess(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        check=False,
        input=("\n".join(specs) + "\n").encode(),
        capture_output=True,
        env=GIT_ENV,
        timeout=120,
    )
    data, pos, out = proc.stdout, 0, {}
    for spec in specs:
        nl = data.find(b"\n", pos)
        if nl < 0:
            break
        header = data[pos:nl].decode(errors="replace")
        pos = nl + 1
        fields = header.split()
        if header.endswith(" missing") or len(fields) != 3 or not fields[2].isdigit():
            continue
        size = int(fields[2])
        out[spec] = data[pos : pos + size].decode("utf-8", errors="replace")
        pos += size + 1
    return out


def backlog(
    info: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], datetime | None]:
    """Union explicit branch tips, choosing the newest task metadata, default first on ties."""
    prefix, tasks, tip = None, {}, None
    for branch in branch_infos(info):
        current, rows, when = _backlog_one(branch)
        if current is None:
            continue
        if prefix is not None and current != prefix:
            raise RuntimeError("conflicting tracker configuration across read branches")
        prefix = current
        assert when is not None  # A branch with a tracker prefix always has a tip timestamp.
        tip = max(tip, when) if tip else when
        for row in rows:
            previous = tasks.get(row["task_key"])
            minimum = datetime.min.replace(tzinfo=UTC)
            if previous is None or (row["updated_at"] or minimum) > (
                previous["updated_at"] or minimum
            ):
                tasks[row["task_key"]] = row
    return prefix, list(tasks.values()), tip


def _backlog_one(
    info: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], datetime | None]:
    """(task_prefix row, task rows, tip commit time) from the default-branch tip; (None, [], None) if no tracker."""
    repo, branch = info["path"], info["ref"]
    config_spec = f"{branch}:backlog/config.yml"
    config_text = cat_files(repo, [config_spec]).get(config_spec)
    if config_text is None:
        return None, [], None
    config = parse_config(config_text)
    prefix = str(config.get("task_prefix") or "task").upper()
    pad = zero_pad(config)
    paths = [
        p
        for p in git(repo, "ls-tree", "-r", "-z", "--name-only", branch, "--", *TASK_DIRS).split(
            "\0"
        )
        if p.endswith(".md")
    ]
    blobs = cat_files(repo, [f"{branch}:{p}" for p in paths])
    rank = {d: i for i, d in enumerate(TASK_DIRS)}
    chosen: dict[str, tuple[tuple[datetime, int], dict[str, Any]]] = {}
    for p in paths:
        fm = parse_frontmatter(blobs.get(f"{branch}:{p}", ""))
        if not fm:
            continue
        where = next(d for d in TASK_DIRS if p.startswith(d + "/"))
        row = task_row(fm, pad, archived=where == "backlog/archive/tasks")
        if not row:
            continue
        prev = chosen.get(row["task_key"])
        order = (row["updated_at"] or datetime.min.replace(tzinfo=UTC), -rank[where])
        if prev is None or order > prev[0]:
            chosen[row["task_key"]] = (order, row)
    tasks = [
        dict(r, repo_slug=info["slug"], context=repo_context(info["slug"]))
        for _, r in chosen.values()
    ]
    tip = datetime.fromtimestamp(
        int(git(repo, "log", "-1", "--format=%ct", branch).strip()), tz=UTC
    )
    return (
        {
            "prefix": prefix,
            "repo_slug": info["slug"],
            "context": repo_context(info["slug"]),
            "zero_pad": pad,
        },
        tasks,
        tip,
    )


def parse_status_changes(text: str) -> list[tuple[str, str, str, str | None, int]]:
    """`git log --first-parent --diff-merges=first-parent --name-status -z -M --format=%x1e%H%x1f%ct%x1f%P`
    -> [(sha, parent, path, old_path, committed_ts)] for modified or renamed files; root commits are skipped."""
    out = []
    for record in text.split("\x1e")[1:]:
        nul = record.find("\0")
        head, rest = (record[:nul], record[nul + 1 :]) if nul >= 0 else (record, "")
        sha, _, tail = head.partition("\x1f")
        ct, _, parents = tail.partition("\x1f")
        parent = parents.split()[0] if parents.split() else None
        if not parent or not ct.strip().isdigit():
            continue
        tokens = [t for t in rest.lstrip("\n").split("\0") if t]
        k = 0
        while k < len(tokens):
            change = tokens[k][:1]
            if change in ("R", "C"):
                if k + 2 >= len(tokens):
                    break
                if change == "R":
                    out.append((sha, parent, tokens[k + 2], tokens[k + 1], int(ct)))
                k += 3
            else:
                if k + 1 >= len(tokens):
                    break
                if change == "M":
                    out.append((sha, parent, tokens[k + 1], None, int(ct)))
                k += 2
    return out


def done_events_from(
    slug: str,
    context: str,
    changes: list[tuple[str, str, str, str | None, int]],
    blobs: dict[str, str],
    pad: int | None,
) -> list[dict[str, Any]]:
    """Done transitions: the task file's frontmatter status was not Done at the first parent and is Done at the
    commit. Only frontmatter counts, so a `status:` line in a task body is never a transition."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for sha, parent, path, old_path, ct in changes:
        name = TASK_FILE.match(path.rsplit("/", 1)[-1])
        key = task_key(name.group(1), pad) if name else None
        before = parse_frontmatter(blobs.get(f"{parent}:{old_path or path}", ""))
        after = parse_frontmatter(blobs.get(f"{sha}:{path}", ""))
        if not key or not before or not after:
            continue
        old, new = before.get("status"), after.get("status")
        if (
            isinstance(new, str)
            and new.lower() == "done"
            and isinstance(old, str)
            and old.lower() != "done"
        ):
            rows[(key, sha)] = {
                "repo_slug": slug,
                "task_key": key,
                "sha": sha,
                "context": context,
                "done_at": datetime.fromtimestamp(ct, tz=UTC),
                "from_status": old[:60],
            }
    return list(rows.values())


def backlog_done_events(info: dict[str, Any], days: int, pad: int | None) -> list[dict[str, Any]]:
    rows = {}
    for branch in branch_infos(info):
        for row in _backlog_done_events_one(branch, days, pad):
            rows.setdefault((row["task_key"], row["sha"]), row)
    return list(rows.values())


def _backlog_done_events_one(
    info: dict[str, Any], days: int, pad: int | None
) -> list[dict[str, Any]]:
    """Done transitions of the repo's backlog tasks in the same window `git_commits` uses.

    Walks first-parent history with merge diffs against the first parent, so a transition merged in counts
    once at the merge and the branch's own commits are not visited. Statuses come from the task files at
    both revisions, never from diff text.
    """
    out = git(
        info["path"],
        "-c",
        "core.quotePath=false",
        "log",
        info["ref"],
        f"--since={days}.days.ago",
        "--first-parent",
        "--diff-merges=first-parent",
        "-G",
        "^status:",
        "--diff-filter=MR",
        "-M",
        "--name-status",
        "-z",
        "--no-ext-diff",
        "--format=%x1e%H%x1f%ct%x1f%P",
        "--",
        *TASK_DIRS,
        timeout=300,
    )
    changes = parse_status_changes(out)
    specs = {f"{sha}:{path}" for sha, _, path, _, _ in changes}
    specs |= {f"{parent}:{old or path}" for _, parent, path, old, _ in changes}
    blobs = cat_files(info["path"], sorted(specs))
    return done_events_from(info["slug"], repo_context(info["slug"]), changes, blobs, pad)


def _skills_in(root: Path) -> list[str]:
    return sorted(p.parent.name for p in root.glob("*/SKILL.md")) if root.is_dir() else []


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except OSError, ValueError:
        return None


def claude_features(home: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in _skills_in(home / "skills"):
        rows.append(
            {"kind": "skill", "name": normalise_skill(name), "source": "user", "enabled": True}
        )
    for synced in (home / "skills/synced").glob("*") if (home / "skills/synced").is_dir() else []:
        for name in _skills_in(
            synced
        ):  # claude.ai-synced skills surface as anthropic-skills:<name>
            rows.append(
                {
                    "kind": "skill",
                    "name": f"anthropic-skills:{name}",
                    "source": "synced",
                    "enabled": True,
                }
            )
    settings = _json(home / "settings.json") or {}
    enabled_map = settings.get("enabledPlugins") or {}
    installed = (_json(home / "plugins/installed_plugins.json") or {}).get("plugins") or {}
    for key in sorted(set(installed) | set(enabled_map)):
        enabled = bool(enabled_map.get(key, False))
        rows.append(
            {
                "kind": "plugin",
                "name": key,
                "source": key.split("@", 1)[1] if "@" in key else None,
                "enabled": enabled,
            }
        )
        entries = installed.get(key) or []
        path = (
            Path(entries[0].get("installPath", ""))
            if entries and isinstance(entries[0], dict)
            else None
        )
        if not path or not path.is_dir():
            continue
        for skill in _skills_in(path / "skills"):
            rows.append(
                {
                    "kind": "skill",
                    "name": plugin_skill_name(key, skill),
                    "source": key,
                    "enabled": enabled,
                }
            )
        for server in sorted((_json(path / ".mcp.json") or {}).get("mcpServers") or {}):
            rows.append(
                {
                    "kind": "mcp_server",
                    "name": f"plugin:{key.split('@', 1)[0]}:{server}",
                    "source": key,
                    "enabled": enabled,
                }
            )
    denied = {
        d.get("serverName") for d in settings.get("deniedMcpServers") or [] if isinstance(d, dict)
    }
    servers: dict[str, str] = {}
    config = _json(home / ".claude.json") or {}
    for name in config.get("mcpServers") or {}:
        servers.setdefault(name, "user")
    for project in (config.get("projects") or {}).values():
        for name in (project or {}).get("mcpServers") or {}:
            servers.setdefault(name, "project")
    for name in _json(home / "mcp-servers.json") or {}:
        servers.setdefault(name, "mcp-servers.json")
    for name, source in sorted(servers.items()):
        rows.append(
            {"kind": "mcp_server", "name": name, "source": source, "enabled": name not in denied}
        )
    return rows


def _codex_plugin_dir(home: Path, key: str) -> Path | None:
    plugin, _, market = key.partition("@")
    base = home / "plugins/cache" / market / plugin
    versions = [p for p in base.iterdir() if p.is_dir()] if base.is_dir() else []
    return max(versions, key=lambda p: p.stat().st_mtime) if versions else None


def codex_features(home: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in _skills_in(home / "skills"):
        rows.append(
            {"kind": "skill", "name": normalise_skill(name), "source": "user", "enabled": True}
        )
    for name in _skills_in(home / "skills/.system"):
        rows.append(
            {"kind": "skill", "name": normalise_skill(name), "source": "system", "enabled": True}
        )
    try:
        config = tomllib.loads((home / "config.toml").read_text())
    except OSError, tomllib.TOMLDecodeError:
        config = {}
    for key, value in sorted((config.get("plugins") or {}).items()):
        enabled = bool((value or {}).get("enabled", True))
        rows.append(
            {
                "kind": "plugin",
                "name": key,
                "source": key.split("@", 1)[1] if "@" in key else None,
                "enabled": enabled,
            }
        )
        path = _codex_plugin_dir(home, key)
        if path:
            for skill in _skills_in(path / "skills"):
                rows.append(
                    {
                        "kind": "skill",
                        "name": plugin_skill_name(key, skill),
                        "source": key,
                        "enabled": enabled,
                    }
                )
    for name, value in sorted((config.get("mcp_servers") or {}).items()):
        rows.append(
            {
                "kind": "mcp_server",
                "name": name,
                "source": "config.toml",
                "enabled": bool((value or {}).get("enabled", True)),
            }
        )
    return rows


def features(home: Path) -> list[dict[str, Any]]:
    rows = claude_features(home) if home.name.startswith(".claude") else codex_features(home)
    seen: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        seen.setdefault((r["kind"], r["name"]), r)  # first source wins on duplicates
    return list(seen.values())


def permission_rows(home: Path) -> list[dict[str, Any]]:
    path = home / "logs/permission-denied.jsonl"
    if not path.is_file():
        return []
    rows, seen = [], set()
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            row = permission_row(line)
            if row and row["line_hash"] not in seen:
                seen.add(row["line_hash"])
                rows.append(row)
    return rows


# --------------------------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------------------------


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for line in ENV_FILE.read_text().splitlines() if ENV_FILE else []:
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip("'\"")
    return env


class UnsafeIngestRole(RuntimeError):
    """The hourly collector requires a dedicated, non-administrative ingest role."""


def _check_ingest_role(conn) -> None:
    # This is intentionally independent of the optional MCP dependency. Check the
    # authenticated identity as well as SET ROLE, using server facts, not DSN text.
    # Owning-role membership also permits SET ROLE even without INHERIT.
    with conn.transaction():
        safe = conn.execute(
            "SELECT session_user = 'ah_ingest' AND current_user = 'ah_ingest' "
            "AND NOT EXISTS (SELECT 1 FROM pg_roles r "
            "WHERE (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication) "
            "AND pg_has_role(session_user, r.oid, 'MEMBER')) "
            "AND NOT EXISTS (SELECT 1 FROM pg_namespace n WHERE n.nspname = 'ah' "
            "AND pg_has_role(session_user, n.nspowner, 'MEMBER')) "
            "AND NOT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'ah' AND pg_has_role(session_user, c.relowner, 'MEMBER')) "
            "AND NOT has_schema_privilege(session_user, 'ah', 'CREATE') "
            "AND NOT pg_has_role(session_user, 'pg_execute_server_program', 'MEMBER') "
            "AND NOT pg_has_role(session_user, 'pg_write_server_files', 'MEMBER') "
            "AND NOT pg_has_role(session_user, 'pg_read_server_files', 'MEMBER')"
        ).fetchone()
        if not safe or safe[0] is not True:
            raise UnsafeIngestRole(
                "refusing hourly collection: connect as dedicated ah_ingest without administrative or owner privileges"
            )
    # Ending the guard transaction is essential: Collector.write() must commit,
    # not become a savepoint within an implicit transaction left by this SELECT.


def connect(dsn=None, config=None):
    from .config import load_config

    dsn = (
        dsn
        or os.environ.get("AGENT_HISTORY_INGEST_DSN")
        or os.environ.get("AGENT_HISTORY_DSN")
        or (config or load_config()).dsn
    )
    if dsn:
        conn = telemetry.db_connect(
            dsn,
            application_name="agent-history-collect",
            connect_timeout=10,
            options="-c statement_timeout=120000",
        )
    else:
        env = load_env()
        conn = telemetry.db_connect(
            host=env.get("PGHOST"),
            port=env.get("PGPORT", "5432"),
            dbname=env.get("PGDATABASE"),
            user=env.get("PGUSER"),
            password=env.get("PGPASSWORD"),
            application_name=env.get("PGAPPNAME", "agent-history-collect"),
            connect_timeout=int(env.get("PGCONNECT_TIMEOUT", "10") or 10),
            options="-c statement_timeout=120000",
        )
    try:
        _check_ingest_role(conn)
    except Exception:
        conn.close()
        raise
    return conn


def upsert(
    cur,
    table: str,
    cols: list[tuple[str, str]],
    key: list[str],
    rows: list[dict[str, Any]],
    guard: str | None = None,
    touch: bool = True,
) -> tuple[int, int]:
    """Bulk INSERT .. ON CONFLICT DO UPDATE only where a non-key column differs. Returns (inserted, updated).

    `cols` pairs each column with its SQL array type; table/column names are constants, values are bound.
    `guard` is an extra SQL condition (constant) ANDed into the update's WHERE.
    """
    from psycopg import sql

    if not rows:
        return 0, 0
    names = [c for c, _ in cols]
    data = [c for c in names if c not in key]
    # unnest() flattens a text[][], so array-valued columns travel as jsonb and are rebuilt per row;
    # a None value stays SQL NULL rather than becoming an empty array.
    # The SQL types and optional condition are code-owned fragments supplied by callers.
    arg_types = ["jsonb" if t == "text[]" else cast(LiteralString, t) for _, t in cols]
    unnest = sql.SQL(", ").join(
        sql.SQL("{}::{}").format(sql.Placeholder(), sql.SQL(t + "[]")) for t in arg_types
    )
    select = sql.SQL(", ").join(
        sql.SQL(
            "CASE WHEN u.{0} IS NOT NULL THEN ARRAY(SELECT jsonb_array_elements_text(u.{0})) END"
        ).format(sql.Identifier(c))
        if t == "text[]"
        else sql.SQL("u.{}").format(sql.Identifier(c))
        for c, t in cols
    )
    target = sql.Identifier("ah", table)
    tbl = sql.Identifier(table)
    # Extra-only evidence may insert false, but it cannot demote a retained true row. Only the
    # successful-default-fetch reconciliation may do that, with its audit and mutation atomic.
    incoming = {
        c: sql.SQL("CASE WHEN {}.{} IS TRUE THEN true ELSE EXCLUDED.{} END").format(
            tbl, sql.Identifier(c), sql.Identifier(c)
        )
        if table == "git_commit" and c == "on_default"
        else sql.SQL("EXCLUDED.{}").format(sql.Identifier(c))
        for c in data
    }
    stmt = sql.SQL(
        "INSERT INTO {target} AS {tbl} ({cols}) SELECT {select} FROM unnest({unnest}) AS u({cols}) "
        "ON CONFLICT ({key}) DO UPDATE SET {sets}{touch} "
        "WHERE ({old}) IS DISTINCT FROM ({new}){guard} RETURNING (xmax = 0) AS inserted"
    ).format(
        target=target,
        tbl=tbl,
        select=select,
        touch=sql.SQL(", seen_at = now()" if touch else ""),
        cols=sql.SQL(", ").join(map(sql.Identifier, names)),
        unnest=unnest,
        key=sql.SQL(", ").join(map(sql.Identifier, key)),
        sets=sql.SQL(", ").join(
            sql.SQL("{} = {}").format(sql.Identifier(c), incoming[c]) for c in data
        ),
        old=sql.SQL(", ").join(sql.SQL("{}.{}").format(tbl, sql.Identifier(c)) for c in data),
        new=sql.SQL(", ").join(incoming[c] for c in data),
        guard=sql.SQL(" AND (" + cast(LiteralString, guard) + ")") if guard else sql.SQL(""),
    )
    from psycopg.types.json import Jsonb

    params = [
        [Jsonb(r[c]) if t == "text[]" and r[c] is not None else r[c] for r in rows] for c, t in cols
    ]
    cur.execute(stmt, params)
    flags = [r[0] for r in cur.fetchall()]
    return sum(1 for f in flags if f), sum(1 for f in flags if not f)


GIT_COLS = [
    ("repo_slug", "text"),
    ("sha", "text"),
    ("context", "text"),
    ("committed_at", "timestamptz"),
    ("author_is_owner", "boolean"),
    ("subject", "text"),
    ("task_ids", "text[]"),
    ("parent_count", "smallint"),
    ("files_changed", "integer"),
    ("insertions", "integer"),
    ("deletions", "integer"),
    ("reverts_sha", "text"),
    ("on_default", "boolean"),
]
GIT_FILE_COLS = [
    ("repo_slug", "text"),
    ("sha", "text"),
    ("path", "text"),
    ("change", "text"),
    ("old_path", "text"),
    ("insertions", "integer"),
    ("deletions", "integer"),
]
CI_COLS = [
    ("run_id", "bigint"),
    ("repo_slug", "text"),
    ("context", "text"),
    ("head_sha", "text"),
    ("workflow", "text"),
    ("event", "text"),
    ("status", "text"),
    ("conclusion", "text"),
    ("attempt", "integer"),
    ("created_at", "timestamptz"),
    ("updated_at", "timestamptz"),
]
DONE_COLS = [
    ("repo_slug", "text"),
    ("task_key", "text"),
    ("sha", "text"),
    ("context", "text"),
    ("done_at", "timestamptz"),
    ("from_status", "text"),
]
PREFIX_COLS = [
    ("prefix", "text"),
    ("repo_slug", "text"),
    ("context", "text"),
    ("zero_pad", "smallint"),
]
TASK_COLS = [
    ("task_key", "text"),
    ("repo_slug", "text"),
    ("context", "text"),
    ("title", "text"),
    ("status", "text"),
    ("priority", "text"),
    ("labels", "text[]"),
    ("project", "text"),
    ("created_at", "timestamptz"),
    ("updated_at", "timestamptz"),
]
FEATURE_COLS = [
    ("machine", "text"),
    ("home", "text"),
    ("namespace", "text"),
    ("kind", "text"),
    ("name", "text"),
    ("source", "text"),
    ("enabled", "boolean"),
]
PERM_COLS = [
    ("machine", "text"),
    ("home", "text"),
    ("namespace", "text"),
    ("ts", "timestamptz"),
    ("line_hash", "text"),
    ("tool_name", "text"),
    ("cmd_verb", "text"),
    ("reason", "text"),
    ("is_subagent", "boolean"),
    ("description", "text"),
    ("agent_type", "text"),
    ("session_uid", "text"),
    ("inner_tools", "text[]"),
    ("cmd_verbs", "text[]"),
]
# Rows only move forward in updated_at; a row marked removed comes back when it reappears at the tip.
TASK_GUARD = (
    "backlog_task.updated_at IS NULL OR EXCLUDED.updated_at > backlog_task.updated_at "
    "OR (EXCLUDED.updated_at = backlog_task.updated_at AND EXCLUDED.status = 'Archived') "
    "OR (backlog_task.status = 'removed' AND EXCLUDED.updated_at >= backlog_task.updated_at)"
)


class Collector:
    def __init__(
        self,
        conn,
        dry_run: bool,
        deadline: float,
        rescan_days: int | None = None,
        *,
        ci_retired: frozenset[str] = frozenset(),
    ):
        self.conn, self.dry_run, self.deadline, self.rescan_days = (
            conn,
            dry_run,
            deadline,
            rescan_days,
        )
        self.ci_retired = ci_retired
        self.counts: dict[str, dict[str, int]] = {}
        self.skipped: list[dict[str, str]] = []
        self.errors: list[dict[str, str | int]] = []
        self.repos = 0
        self._step_lock = threading.Lock()
        self.step_s: dict[str, float] = {k: 0.0 for k in STEP_KEYS}
        self._ci_getter: Callable[[], list[dict[str, Any]]] | None = None

    def add_step_time(self, step: str, elapsed: float) -> None:
        with self._step_lock:
            self.step_s[step] += max(0.0, elapsed)

    def rollback(self) -> None:
        if self.conn is not None:
            self.conn.rollback()

    def check_time(self) -> None:
        if time.monotonic() > self.deadline:
            raise Deadline()

    def add(self, table: str, **kv: int) -> None:
        bucket = self.counts.setdefault(table, {})
        for k, v in kv.items():
            bucket[k] = bucket.get(k, 0) + v

    def write(self, table, cols, key, rows, guard=None):
        if self.dry_run:
            self.add(table, rows=len(rows))
            return
        with self.conn.transaction(), self.conn.cursor() as cur:
            # permission_log and git_commit_file (migration 003) have no seen_at column to touch.
            ins, upd = upsert(
                cur,
                table,
                cols,
                key,
                rows,
                guard,
                touch=table not in ("permission_log", "git_commit_file"),
            )
        self.add(table, inserted=ins, updated=upd)

    def scalar(self, query: str, params: tuple) -> Any:
        if self.dry_run:
            return None
        with self.conn.cursor() as cur:
            cur.execute(query, params)
            row = cur.fetchone()
        self.conn.commit()
        return row[0] if row else None

    # -- repositories ------------------------------------------------------------------------
    def _collects_ci(self, slug: str) -> bool:
        return slug_host(slug) == GITHUB_HOST and slug not in self.ci_retired

    def repositories(self) -> None:
        with _run_control(self.deadline) as ctrl:
            forks = github_forks()
            if forks is None:
                self.errors.append(
                    {"step": "github", "error": "gh_unavailable"}
                )  # every github.com repo skipped
            repos = repo_roots()
            if not repos:
                return
            self.check_time()
            prefixes_seen: dict[str, str] = {}
            cond = threading.Condition()
            next_classify_idx = 0
            classified: dict[
                int, tuple[dict[str, Any] | None, str | None, float, BaseException | None]
            ] = {}
            next_slug_idx = 0
            slugs_seen: set[str] = set()
            ci_queue: deque[tuple[int, str]] = deque()
            ci_done: dict[int, tuple[list[dict[str, Any]] | None, BaseException | None, float]] = {}
            repo_plan: dict[int, tuple[str, Any, float]] = {}
            stop = False

            def worker() -> None:
                nonlocal next_classify_idx, next_slug_idx
                while True:
                    with cond:
                        if stop or ctrl.cancel_event.is_set():
                            return
                        if ci_queue:
                            idx, slug = ci_queue.popleft()
                            kind = "ci"
                        elif next_classify_idx < len(repos):
                            idx = next_classify_idx
                            next_classify_idx += 1
                            kind = "classify"
                        elif next_slug_idx < len(repos):
                            cond.wait(timeout=0.05)
                            continue
                        else:
                            return
                    if kind == "classify":
                        t0 = time.monotonic()
                        err: BaseException | None = None
                        info: dict[str, Any] | None = None
                        reason: str | None = None
                        try:
                            info, reason = classify_repo(repos[idx], forks)
                        except Deadline:
                            return
                        except RuntimeError, subprocess.TimeoutExpired, OSError:
                            reason = "git_error"
                        except BaseException as exc:  # noqa: BLE001 - Propagate unexpected error on main thread.
                            err = exc
                        fetch_dt = time.monotonic() - t0
                        with cond:
                            classified[idx] = (info, reason, fetch_dt, err)
                            while next_slug_idx in classified:
                                c_info, c_reason, c_dt, c_err = classified.pop(next_slug_idx)
                                if c_err is not None:
                                    repo_plan[next_slug_idx] = ("error", c_err, c_dt)
                                elif c_reason:
                                    repo_plan[next_slug_idx] = ("skip", c_reason, c_dt)
                                else:
                                    assert c_info is not None
                                    classified_slug = c_info["slug"]
                                    if classified_slug in slugs_seen:
                                        repo_plan[next_slug_idx] = ("dup", None, c_dt)
                                    else:
                                        slugs_seen.add(classified_slug)
                                        if self._collects_ci(classified_slug):
                                            ci_queue.append((next_slug_idx, classified_slug))
                                        repo_plan[next_slug_idx] = ("collect", c_info, c_dt)
                                next_slug_idx += 1
                            cond.notify_all()
                    else:
                        t0 = time.monotonic()
                        rows: list[dict[str, Any]] | None = None
                        ci_err: BaseException | None = None
                        try:
                            rows = ci_runs(slug)
                        except Deadline:
                            return
                        except BaseException as exc:  # noqa: BLE001 - Handled in discovery order on main thread.
                            ci_err = exc
                        ci_dt = time.monotonic() - t0
                        with cond:
                            ci_done[idx] = (rows, ci_err, ci_dt)
                            cond.notify_all()

            worker_count = min(max(1, POOL_SIZE), len(repos))
            workers = [
                threading.Thread(
                    target=contextvars.copy_context().run,
                    args=(worker,),
                    name=f"collect-git-pool-{i}",
                    daemon=True,
                )
                for i in range(worker_count)
            ]
            for thread in workers:
                thread.start()

            def get_ci_for(repo_idx: int) -> list[dict[str, Any]]:
                with cond:
                    while repo_idx not in ci_done:
                        self.check_time()
                        remaining = max(0.0, min(0.05, self.deadline - time.monotonic()))
                        cond.wait(timeout=remaining)
                    ci_rows, ci_err, ci_dt = ci_done.pop(repo_idx)
                self.add_step_time("ci_query", ci_dt)
                if ci_err is not None:
                    raise ci_err
                assert ci_rows is not None
                return ci_rows

            aborted = False
            try:
                for idx, repo in enumerate(repos):
                    with cond:
                        while idx not in repo_plan:
                            self.check_time()
                            remaining = max(0.0, min(0.05, self.deadline - time.monotonic()))
                            cond.wait(timeout=remaining)
                        action, payload, fetch_dt = repo_plan.pop(idx)
                    self.add_step_time("fetch", fetch_dt)
                    if action == "error":
                        raise payload
                    if action == "skip":
                        if payload != "not_git":
                            self.skipped.append({"repo": repo.name, "reason": payload})
                        continue
                    if action == "dup":
                        self.skipped.append({"repo": repo.name, "reason": "duplicate_slug"})
                        continue
                    self.repos += 1
                    self._ci_getter = (
                        (lambda i=idx: get_ci_for(i))
                        if self._collects_ci(payload["slug"])
                        else None
                    )
                    try:
                        self.one_repo(payload, prefixes_seen)
                    finally:
                        self._ci_getter = None
            except BaseException:
                aborted = True
                raise
            finally:
                with cond:
                    stop = True
                    cond.notify_all()
                if aborted:
                    _terminate_run_procs(ctrl)
                for thread in workers:
                    thread.join()

    def one_repo(self, info: dict[str, Any], prefixes_seen: dict[str, str]) -> None:
        slug = info["slug"]
        days = None
        try:
            known = self.scalar("SELECT 1 FROM ah.git_commit WHERE repo_slug = %s LIMIT 1", (slug,))
            days = self.rescan_days or (RESCAN_DAYS if known else FIRST_RUN_DAYS)
            t0 = time.monotonic()
            try:
                rows = git_commits(info, days)
            finally:
                self.add_step_time("git_log", time.monotonic() - t0)
            self.write("git_commit", GIT_COLS, ["repo_slug", "sha"], rows)
            # The branch union includes extra-only commits. They are observed but not on the
            # default branch, so they must remain candidates for audited off-default demotion.
            self._reconcile_off_branch(
                info, "git_commit", days, [r["sha"] for r in rows if r["on_default"]]
            )
        except Deadline:
            self.rollback()
            raise
        except Exception as error:  # noqa: BLE001 - Roll back any commit-step failure and continue the repo.
            self.rollback()
            self.errors.append({"repo": slug, "step": "git_commit", "error": type(error).__name__})
        self.check_time()
        try:
            self._git_commit_files(info, days if days is not None else RESCAN_DAYS)
        except Deadline:
            self.rollback()
            raise
        except Exception as error:  # noqa: BLE001 - A file-step failure must not stop CI or tracker collection.
            self.rollback()
            self.errors.append(
                {"repo": slug, "step": "git_commit_file", "error": type(error).__name__}
            )
        self.check_time()
        if self._collects_ci(slug):
            ci_getter = self._ci_getter
            try:
                if ci_getter is not None:
                    ci_rows = ci_getter()
                else:
                    t0 = time.monotonic()
                    try:
                        ci_rows = ci_runs(slug)
                    finally:
                        self.add_step_time("ci_query", time.monotonic() - t0)
                self.write("ci_run", CI_COLS, ["run_id"], ci_rows)
            except Deadline:
                self.rollback()
                raise
            except Exception as error:  # noqa: BLE001 - Query and write failures are step errors, not CI results.
                self.rollback()
                failure: dict[str, str | int] = {
                    "repo": slug,
                    "step": "ci_run",
                    "error": type(error).__name__,
                }
                if isinstance(error, CICollectionError):
                    failure.update(reason=error.reason, exit=error.exit_code)
                self.errors.append(failure)
        self.check_time()
        t0 = time.monotonic()
        off_before = self.step_s["off_branch"]
        try:
            self._backlog(info, prefixes_seen)
        except Deadline:
            self.rollback()
            raise
        except Exception as error:  # noqa: BLE001 - Roll back any tracker-step failure before the next repo.
            self.rollback()
            self.errors.append({"repo": slug, "step": "backlog", "error": type(error).__name__})
        finally:
            off_delta = self.step_s["off_branch"] - off_before
            self.add_step_time("backlog", max(0.0, (time.monotonic() - t0) - off_delta))

    def _reconcile_off_branch(
        self, info: dict[str, Any], table: str, days: int, observed: list[str]
    ) -> None:
        """Audit the existing off-default UPDATE or DELETE before it runs, in the same transaction."""
        if self.dry_run or not info["fetched"]:
            return
        t0 = time.monotonic()
        try:
            self._reconcile_off_branch_inner(info, table, days, observed)
        finally:
            self.add_step_time("off_branch", time.monotonic() - t0)

    def _reconcile_off_branch_inner(
        self, info: dict[str, Any], table: str, days: int, observed: list[str]
    ) -> None:
        from psycopg import sql
        from psycopg.types.json import Jsonb

        # Only these two operations are authorised. Commit rows and their file rows are retained.
        timestamp, key, operation = {
            "git_commit": ("committed_at", ("repo_slug", "sha"), "off_default"),
            "backlog_done_event": ("done_at", ("repo_slug", "task_key", "sha"), "delete"),
        }[table]
        target = sql.Identifier("ah", table)
        guard = sql.SQL(" AND on_default IS DISTINCT FROM false" if table == "git_commit" else "")
        predicate = sql.SQL("repo_slug = %s AND {} >= now() - make_interval(days => %s){}").format(
            sql.Identifier(timestamp), guard
        )
        with self.conn.cursor() as cur:
            cur.execute(
                sql.SQL("SELECT DISTINCT sha FROM {} WHERE {} AND NOT (sha = ANY(%s))").format(
                    target, predicate
                ),
                (info["slug"], days, observed),
            )
            candidates = [row[0] for row in cur.fetchall()]
        self.conn.commit()
        if not candidates:
            return
        # Prove against an immutable commit, not a ref another fetch could move during this scan.
        ref_sha = git(info["path"], "rev-parse", "--verify", f"{info['ref']}^{{commit}}").strip()
        # Done history remains valid on any configured read branch. A commit's on_default flag
        # still describes the actual default branch only, not an extra landing branch.
        refs = [ref_sha]
        if table == "backlog_done_event":
            refs = [
                git(info["path"], "rev-parse", "--verify", f"{b['ref']}^{{commit}}").strip()
                for b in branch_infos(info)
            ]
        gone = [
            sha for sha in candidates if all(off_branch(info["path"], sha, ref) for ref in refs)
        ]
        if not gone:
            return
        with self.conn.transaction(), self.conn.cursor() as cur:
            cur.execute(
                sql.SQL("SELECT {} FROM {} WHERE {} AND sha = ANY(%s) FOR UPDATE").format(
                    sql.SQL(", ").join(map(sql.Identifier, key)), target, predicate
                ),
                (info["slug"], days, gone),
            )
            keys = cur.fetchall()
            if not keys:
                return
            cur.executemany(
                "INSERT INTO ah.collector_mutation_audit (table_name, operation, row_key, repo_slug, ref, ref_sha) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                [
                    (
                        table,
                        operation,
                        Jsonb(dict(zip(key, values, strict=True))),
                        info["slug"],
                        info["ref"],
                        ref_sha,
                    )
                    for values in keys
                ],
            )
            # Restrict mutations to the exact locked and audited natural keys, including task_key.
            match = sql.SQL(" AND ").join(
                sql.SQL("{} = %s").format(sql.Identifier(column)) for column in key
            )
            if table == "git_commit":
                statement = sql.SQL("UPDATE {} SET on_default = false, seen_at = now() WHERE {}")
            else:
                statement = sql.SQL("DELETE FROM {} WHERE {}")
            cur.executemany(statement.format(target, match), keys)
            changed = cur.rowcount
        self.add(table, off_default=changed)

    def _git_commit_files(self, info: dict[str, Any], days: int) -> None:
        """Same window as `git_commit`, widened once per repo to backfill a repo with no file rows yet.

        A fresh migration 003 leaves every already-ingested commit without git_commit_file rows. Rather
        than making a full-history rescan the default for everyone, only a repo that still has zero
        git_commit_file rows gets its window widened - to cover every git_commit row already stored for
        it - on this one run; once that first pass has written rows, later runs stay on the normal
        `days` window. `--rescan-days N` still works as an explicit, operator-driven alternative.
        """
        slug = info["slug"]
        file_days = days
        if not self.dry_run:
            has_files = self.scalar(
                "SELECT 1 FROM ah.git_commit_file WHERE repo_slug = %s LIMIT 1", (slug,)
            )
            if not has_files:
                oldest = self.scalar(
                    "SELECT min(committed_at) FROM ah.git_commit WHERE repo_slug = %s", (slug,)
                )
                if oldest is not None:
                    file_days = max(file_days, (datetime.now(UTC) - oldest).days + 1)
        t0 = time.monotonic()
        try:
            file_rows = git_commit_files(info, file_days)
        finally:
            self.add_step_time("git_log", time.monotonic() - t0)
        self.write(
            "git_commit_file",
            GIT_FILE_COLS,
            ["repo_slug", "sha", "path"],
            file_rows,
        )

    def _backlog(self, info: dict[str, Any], prefixes_seen: dict[str, str]) -> None:
        slug = info["slug"]
        prefix, tasks, tip = backlog(info)
        if not prefix:
            return
        owner = prefixes_seen.get(prefix["prefix"])
        if owner and owner != slug:
            self.skipped.append({"repo": slug, "reason": f"prefix_conflict:{prefix['prefix']}"})
            return
        prefixes_seen[prefix["prefix"]] = slug
        self.write("task_prefix", PREFIX_COLS, ["prefix"], [prefix])
        self.write("backlog_task", TASK_COLS, ["task_key"], tasks, TASK_GUARD)
        self._backlog_done(info, prefix["zero_pad"])
        if not self.dry_run and info["fetched"] and len(info.get("refs", [info["ref"]])) == 1:
            # Multi-branch snapshots deliberately do not infer removal: branch tip times are not
            # a single authoritative task-removal timeline.
            # Keys gone from origin's tip become 'removed', only after a successful fetch and only when
            # the tip is newer than the task, so a stale Mac never removes a task it has not seen.
            with self.conn.transaction(), self.conn.cursor() as cur:
                cur.execute(
                    "UPDATE ah.backlog_task SET status = 'removed', seen_at = now() "
                    "WHERE repo_slug = %s AND status IS DISTINCT FROM 'removed' "
                    "AND NOT (task_key = ANY(%s)) AND coalesce(updated_at, created_at, '-infinity') <= %s",
                    (slug, [t["task_key"] for t in tasks], tip),
                )
                self.add("backlog_task", removed=cur.rowcount)

    def _backlog_done(self, info: dict[str, Any], pad: int | None) -> None:
        """Done transitions in the `git_commit` window, widened once per repo.

        The first scan of a repo covers every stored `git_commit` row; `ah.backlog_done_scan` records that
        it happened, so later runs use the normal window even when the repo has no flips.
        """
        slug = info["slug"]
        days = self.rescan_days or RESCAN_DAYS
        widened = False
        if not self.dry_run and not self.scalar(
            "SELECT 1 FROM ah.backlog_done_scan WHERE repo_slug = %s", (slug,)
        ):
            widened = True
            oldest = self.scalar(
                "SELECT min(committed_at) FROM ah.git_commit WHERE repo_slug = %s", (slug,)
            )
            if oldest is not None:
                days = max(days, (datetime.now(UTC) - oldest).days + 1)
        rows = backlog_done_events(info, days, pad)
        self.write("backlog_done_event", DONE_COLS, ["repo_slug", "task_key", "sha"], rows)
        self._reconcile_off_branch(info, "backlog_done_event", days, [r["sha"] for r in rows])
        if widened:
            with self.conn.transaction(), self.conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO ah.backlog_done_scan (repo_slug, widened_at) VALUES (%s, now()) "
                    "ON CONFLICT (repo_slug) DO NOTHING",
                    (slug,),
                )

    # -- homes -------------------------------------------------------------------------------
    def homes(self, machine: str, hostname: str) -> None:
        for home_label in HOMES:
            self.check_time()
            home = Path(os.path.expanduser(home_label))
            if not home.is_dir():
                continue
            namespace = HOME_NAMESPACES.get(home_label) or home_namespace(home_label, hostname)
            try:
                rows = [
                    dict(r, machine=machine, home=home_label, namespace=namespace)
                    for r in features(home)
                ]
            except Deadline:
                raise
            except Exception as error:  # noqa: BLE001 - Feature read failures must not stop permissions or later homes.
                self.errors.append(
                    {"home": home_label, "step": "installed_feature", "error": type(error).__name__}
                )
                rows = None
            if rows is not None:
                try:
                    self.snapshot(machine, home_label, rows)
                except Deadline:
                    self.rollback()
                    raise
                except Exception as error:  # noqa: BLE001 - Roll back any snapshot write failure and keep scanning.
                    self.rollback()
                    self.errors.append(
                        {
                            "home": home_label,
                            "step": "installed_feature",
                            "error": type(error).__name__,
                        }
                    )
            if home.name.startswith(".claude"):
                try:
                    perms = [
                        dict(r, machine=machine, home=home_label, namespace=namespace)
                        for r in permission_rows(home)
                    ]
                    self.write("permission_log", PERM_COLS, ["machine", "home", "line_hash"], perms)
                except Deadline:
                    self.rollback()
                    raise
                except Exception as error:  # noqa: BLE001 - Permission read or write failure must not stop later homes.
                    self.rollback()
                    self.errors.append(
                        {
                            "home": home_label,
                            "step": "permission_log",
                            "error": type(error).__name__,
                        }
                    )

    def snapshot(self, machine: str, home: str, rows: list[dict[str, Any]]) -> None:
        """Replace one (machine, home) feature snapshot in a single transaction, keeping first_seen_at."""
        if self.dry_run:
            self.add("installed_feature", rows=len(rows))
            return
        with self.conn.transaction(), self.conn.cursor() as cur:
            ins, upd = upsert(
                cur, "installed_feature", FEATURE_COLS, ["machine", "home", "kind", "name"], rows
            )
            cur.execute(
                "DELETE FROM ah.installed_feature f WHERE f.machine = %s AND f.home = %s AND NOT EXISTS "
                "(SELECT 1 FROM unnest(%s::text[], %s::text[]) AS k(kind, name) "
                "WHERE k.kind = f.kind AND k.name = f.name)",
                (machine, home, [r["kind"] for r in rows], [r["name"] for r in rows]),
            )
            self.add("installed_feature", inserted=ins, updated=upd, deleted=cur.rowcount)


def configure(config) -> None:
    global \
        REPOSITORIES, \
        REPO_ROOTS, \
        WORKSPACE_ROOTS, \
        ALLOWED_OWNERS, \
        ALLOWED_REPOS, \
        EXTRA_BRANCHES, \
        GITHUB_OWNERS, \
        OWNER_IDENTITIES
    global CONTEXT, REPO_CONTEXTS, HOMES, HOME_NAMESPACES, MACHINE, LOCK_FILE
    REPOSITORIES = config.git_repos
    REPO_ROOTS = list(config.git_repo_roots)
    ALLOWED_OWNERS = {tuple(owner.split("/", 1)) for owner in config.identities.git_owners}
    ALLOWED_REPOS = set(config.identities.git_repos)
    EXTRA_BRANCHES = config.git_extra_branches
    GITHUB_OWNERS = sorted(owner for host, owner in ALLOWED_OWNERS if host == GITHUB_HOST)
    OWNER_IDENTITIES = set(config.identities.owner_emails)
    setting = config.collector
    WORKSPACE_ROOTS = list(setting.workspace_roots)
    CONTEXT = config.default_context
    REPO_CONTEXTS = setting.repo_contexts
    HOMES = tuple(setting.homes)
    HOME_NAMESPACES = setting.homes
    MACHINE = os.environ.get("AGENT_HISTORY_MACHINE") or setting.machine
    LOCK_FILE = setting.lock_file


def publish_repo_aliases(conn, config) -> None:
    """Writer-only publication of explicit reader identity, without rewriting source history.

    The hourly ingest role cannot write ah.meta. Publish once with the writer's collect-git
    command before the following index refresh. Absent configuration preserves prior mappings;
    conflicting or chained historical mappings refuse rather than silently reattribute history.
    """
    if not config.git_repo_aliases:
        return
    from .config import _repo_aliases

    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('agent-history.repo-aliases'))")
        row = conn.execute("SELECT value FROM ah.meta WHERE key = 'git_repo_aliases'").fetchone()
        aliases = _repo_aliases(json.loads(row[0]) if row else {})
        for old, new in config.git_repo_aliases.items():
            if old in aliases and aliases[old] != new:
                raise ValueError("conflicting retained repository alias")
            aliases[old] = new
        aliases = _repo_aliases(aliases)
        conn.execute(
            "INSERT INTO ah.meta (key, value) VALUES ('git_repo_aliases', %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (json.dumps(aliases, sort_keys=True),),
        )


@telemetry.instrument_pass("collect_git.pass")
def collect(conn, config, context=None):
    """Compatibility entry point for collect-git, using the common commit/file parser."""
    configure(config)
    publish_repo_aliases(conn, config)
    result = {"repos": 0, "skipped": [], "commits": 0, "files": 0}
    explicit_keys = {_canonical_path(repo) for repo in config.git_repos}
    slugs_seen: set[str] = set()
    for repo in discover_git_repos(config.git_repos, config.git_repo_roots):
        if not (repo / ".git").exists():
            result["skipped"].append(f"{repo.name}: not a git checkout")
            continue
        slug = (
            repo_slug(git(repo, "remote", "get-url", "origin", check=False))
            or f"local/{repo.name.lower()}"
        )
        from_scan = _canonical_path(repo) not in explicit_keys
        if (
            from_scan or config.identities.git_owners or config.identities.git_repos
        ) and not allowlisted(slug):
            result["skipped"].append(f"{repo.name}: owner not in [identities] git_owners")
            continue
        if slug in slugs_seen:
            result["skipped"].append(f"{repo.name}: duplicate slug")
            continue
        slugs_seen.add(slug)
        ref = (
            git(
                repo, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/HEAD", check=False
            ).strip()
            or "HEAD"
        )
        info = {
            "path": repo,
            "slug": slug,
            "ref": ref,
            "refs": read_refs(repo, slug, ref),
            "emails": set(),
        }
        rows = git_commits(info, config.git_days)
        for row in rows:
            row["context"] = context or repo_context(slug)
        files = git_commit_files(info, config.git_days)
        with conn.transaction(), conn.cursor() as cur:
            upsert(cur, "git_commit", GIT_COLS, ["repo_slug", "sha"], rows)
            upsert(
                cur,
                "git_commit_file",
                GIT_FILE_COLS,
                ["repo_slug", "sha", "path"],
                files,
                touch=False,
            )
        result["repos"] += 1
        result["commits"] += len(rows)
        result["files"] += len(files)
    return result


def machine_name() -> tuple[str, str]:
    try:
        local = subprocess.run(
            ["/usr/sbin/scutil", "--get", "LocalHostName"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    except OSError, subprocess.TimeoutExpired:
        local = ""
    host = socket.gethostname()
    return (local or host.split(".")[0]).lower(), f"{local} {host}"


def main(argv: list[str] | None = None, dsn=None) -> int:
    with telemetry.lifecycle("agent-history-collect"), telemetry.pass_span("collect.pass") as span:
        result = _main(argv, dsn)
        if result:
            span.counts({"errors": 1})
        return result


@contextmanager
def _collector_alarm():
    """Own the hard deadline only during collection, without leaking it to callers."""
    if threading.current_thread() is not threading.main_thread():
        raise ValueError("collector deadline requires the main thread")
    previous_handler = signal.getsignal(signal.SIGALRM)
    saved_at = time.monotonic()
    remaining, interval = signal.setitimer(signal.ITIMER_REAL, 0)

    def on_alarm(signum, frame):  # the hard bound: never let launchd accumulate a hung run
        _kill_active_procs_from_signal()
        print(
            json.dumps({"ok": False, "error": "runtime_limit", "limit_s": RUNTIME_LIMIT_S + 60}),
            flush=True,
        )
        os._exit(124)

    try:
        signal.signal(signal.SIGALRM, on_alarm)
        signal.alarm(RUNTIME_LIMIT_S + 60)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if remaining:
            # Time spent collecting still counts against the caller's outstanding deadline.
            # An overdue alarm is delivered promptly by its original handler, not discarded.
            remaining = max(remaining - (time.monotonic() - saved_at), 0.000001)
        signal.setitimer(signal.ITIMER_REAL, remaining, interval)


def _main(argv: list[str] | None = None, dsn=None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-history-collect",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="collect without touching the database"
    )
    parser.add_argument(
        "--rescan-days",
        type=int,
        metavar="N",
        help=f"rescan N days of git history for every repo (default: {FIRST_RUN_DAYS} for a new "
        f"repo, else {RESCAN_DAYS}); upserts correct changed rows in place",
    )
    parser.add_argument("--config", type=Path)
    args = parser.parse_args(argv)
    from .config import load_config

    config = load_config(args.config)
    configure(config)
    started = time.monotonic()

    with _collector_alarm():
        LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOCK_FILE, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(json.dumps({"ok": False, "error": "already_running"}), flush=True)
                return 0
            detected, hostname = machine_name()
            machine = MACHINE or detected
            from .metrics import checkout

            summary: dict[str, Any] = {
                "ok": True,
                "machine": machine,
                "dry_run": args.dry_run,
                "loop_checkout_observation": "unavailable",
                "warnings": [],
                "step_s": dict.fromkeys(STEP_KEYS, 0.0),
            }
            conn = None
            try:
                observation_error = None
                try:
                    summary.update(checkout.collect(config))
                except Exception as error:  # noqa: BLE001 - Optional observation failures cannot stop collection.
                    observation_error = type(error).__name__
                conn = None if args.dry_run else connect(dsn, config)
                collector = Collector(
                    conn,
                    args.dry_run,
                    started + RUNTIME_LIMIT_S,
                    args.rescan_days,
                    ci_retired=config.git_ci_retired,
                )
                if observation_error:
                    collector.errors.append({"step": "loop_checkout", "error": observation_error})
                with _run_control(collector.deadline) as ctrl:
                    try:
                        from .collect_receipts import collect as collect_receipts

                        collect_receipts(
                            collector, metadata_roots(check_time=collector.check_time), machine
                        )
                        collector.repositories()
                        collector.homes(machine, hostname)
                    except Deadline:
                        _terminate_run_procs(ctrl)
                        summary.update(ok=False, error="deadline")
                    except BaseException:
                        _terminate_run_procs(ctrl)
                        raise
                summary.update(
                    repos=collector.repos,
                    tables=collector.counts,
                    skipped=collector.skipped,
                    errors=collector.errors,
                    step_s={k: round(v, 3) for k, v in collector.step_s.items()},
                )
                if any(e.get("error") == "gh_unavailable" for e in collector.errors):
                    summary["ok"] = (
                        False  # visible to a log/launchd check instead of silently skipping GitHub
                    )
            except Exception as error:  # noqa: BLE001 - Any fatal run failure becomes one bounded JSON summary.
                # The type only: a driver or OS message can quote a DSN, a path or row text into the log.
                summary.update(ok=False, error=type(error).__name__)
            finally:
                if conn is not None:
                    conn.close()
            with telemetry.pass_span("collect.pass") as span:
                span.counts({"repositories": summary.get("repos", 0)})
            summary["duration_s"] = round(time.monotonic() - started, 1)
            summary["ts"] = datetime.now(UTC).isoformat(timespec="seconds")
            print(json.dumps(summary, separators=(",", ":")), flush=True)
            return 0 if summary["ok"] else 1


def run(argv: list[str] | None = None) -> int:
    """Console entry point: a failure outside the reported run is one bounded line, never a traceback."""
    from .cli import bound_diagnostics, failure_line
    from .config import ConfigError

    bound_diagnostics()
    try:
        return main(argv)
    except ConfigError as exc:
        print(f"agent-history: config: {exc}", file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001 - Failures outside the run summary still need one redacted exit line.
        print(failure_line("collect", error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())

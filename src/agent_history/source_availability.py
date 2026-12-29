"""Metadata-only archive observations for sources admitted by the hot inventory."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import time
from collections.abc import Iterable
from contextlib import nullcontext
from pathlib import Path

from . import telemetry

CENSUS_INTERVAL = 3600
CENSUS_KEY = "cold_availability_census"
HOST_SIDECAR_SUFFIX = ".host.json"
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_MISSING = {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}


def host_sidecar_name(name: str) -> str:
    """The host sidecar's file name, or relative path, for a transcript's."""
    return name.removesuffix(".jsonl") + HOST_SIDECAR_SUFFIX


def _open_directory(path: Path) -> int:
    """Resolve every component relative to a pinned directory, without following symlinks."""
    path = path.absolute()
    fd = os.open(path.anchor, _DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _file_at(fd: int, name: str) -> bool | None:
    try:
        return stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)
    except OSError as exc:
        return False if exc.errno in _MISSING else None


def _scan_files(fd: int, pending: dict[str, str], observed: dict[str, bool | None]) -> None:
    if len(pending) == 1:
        name, rel = next(iter(pending.items()))
        observed[rel] = _file_at(fd, name)
        return
    try:
        with os.scandir(fd) as children:
            for child in children:
                if (rel := pending.pop(child.name, None)) is None:
                    continue
                try:
                    observed[rel] = child.is_file(follow_symlinks=False)
                except OSError as exc:
                    observed[rel] = False if exc.errno in _MISSING else None
                if not pending:
                    return
    except OSError:
        # A partial listing cannot establish that an unseen name is missing.
        observed.update(dict.fromkeys(pending.values()))
    else:
        observed.update(dict.fromkeys(pending.values(), False))


class Observer:
    """Pin one namespace root and open only no-follow directory handles below it."""

    def __init__(self):
        self.fd: int | None = None

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def root(self, path: Path) -> bool:
        self.close()
        try:
            self.fd = _open_directory(path)
            return True
        except OSError:
            return False

    def stable(self, path: Path) -> bool:
        if self.fd is None:
            return False
        try:
            current = _open_directory(path)
            try:
                before, after = os.fstat(self.fd), os.fstat(current)
                return (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
            finally:
                os.close(current)
        except OSError:
            return False

    def file(self, relative: Path) -> bool | None:
        root_fd = self.fd
        if root_fd is None or relative.is_absolute() or ".." in relative.parts:
            return None
        fd = root_fd
        try:
            for part in relative.parts[:-1]:
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
                if fd != root_fd:
                    os.close(fd)
                fd = child
            return _file_at(fd, relative.name)
        except OSError as exc:
            return False if exc.errno in _MISSING else None
        finally:
            if fd != root_fd:
                os.close(fd)

    def files(self, paths: Iterable[tuple[str, Path]]) -> dict[str, bool | None]:
        """Walk only admitted parents, keeping one descriptor per current path component."""
        directories: dict[tuple[str, ...], dict[str, str]] = {}
        observed: dict[str, bool | None] = {}
        for rel, relative in paths:
            if relative.is_absolute() or ".." in relative.parts or self.fd is None:
                observed[rel] = None
            else:
                directories.setdefault(relative.parts[:-1], {})[relative.name] = rel

        # Sorted parent paths share a prefix with the previous one. Keep both pinned
        # descriptors and failed prefixes on the stack until leaving that branch.
        stack: list[tuple[int | None, bool | None]] = [(self.fd, None)]
        previous: tuple[str, ...] = ()
        try:
            for parts in sorted(directories):
                shared = 0
                for left, right in zip(previous, parts):
                    if left != right:
                        break
                    shared += 1
                while len(stack) > shared + 1:
                    fd, _ = stack.pop()
                    if fd is not None:
                        os.close(fd)
                for part in parts[shared:]:
                    fd, unavailable = stack[-1]
                    if fd is not None:
                        try:
                            fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
                        except OSError as exc:
                            fd, unavailable = None, False if exc.errno in _MISSING else None
                    stack.append((fd, unavailable))
                previous = parts
                fd, unavailable = stack[-1]
                names = directories[parts]
                if fd is None:
                    observed.update(dict.fromkeys(names.values(), unavailable))
                else:
                    _scan_files(fd, names, observed)
        finally:
            for fd, _ in stack[1:]:
                if fd is not None:
                    os.close(fd)
        return observed


def reconcile(conn, entries, existing, sources, cold_sources, log=print):
    """Batch observations without parser writes; never admit cold-only source files."""
    row = conn.execute("SELECT value FROM ah.meta WHERE key=%s", (CENSUS_KEY,)).fetchone()
    now = time.time()
    try:
        cached = json.loads(row[0]) if row else {}
        if not isinstance(cached, dict):
            cached = {}
    except ValueError, TypeError:
        cached = {}
    # cold_sources is the complete configured map, whereas sources may be --source-filtered.
    # Remove retired mappings even when the last one is removed, but retain filtered namespaces.
    cached = {ns: value for ns, value in cached.items() if ns in cold_sources}
    groups = {}
    for rel, entry in entries.items():
        if entry.hot is not None and entry.namespace in sources:
            groups.setdefault(entry.namespace, []).append((rel, entry))
    changes = []
    unknown = 0
    for ns, group in groups.items():
        root = cold_sources.get(ns)
        observed = {}
        if root is not None:
            fingerprint = hashlib.sha256(
                json.dumps((str(sources[ns]), str(root))).encode()
            ).hexdigest()
            previous = cached.get(ns, {})
            try:
                age = now - float(previous.get("checked_at", 0))
                census = previous.get("mapping") != fingerprint or not 0 <= age < CENSUS_INTERVAL
            except ValueError, TypeError, AttributeError:
                census = True
            observer = Observer()
            with (
                telemetry.operation("index.cold_availability.census", {"files": len(group)})
                if census
                else nullcontext()
            ):
                try:
                    healthy = observer.root(root)
                    if healthy:
                        if census:
                            observed = observer.files(
                                (rel, Path(rel).relative_to(ns)) for rel, _ in group
                            )
                        else:
                            for rel, _ in group:
                                prior = existing.get(rel)
                                if prior is None or prior["status"] != "indexed":
                                    observed[rel] = observer.file(Path(rel).relative_to(ns))
                        healthy = observer.stable(root)
                finally:
                    observer.close()
            if not healthy:
                # A disappeared or replaced root invalidates every observation from this pass.
                observed.clear()
                unknown += 1
            else:
                unknown += sum(value is None for value in observed.values())
                if census:
                    cached[ns] = {"mapping": fingerprint, "checked_at": now}
        for rel, entry in group:
            prior = existing.get(rel)
            available = bool(prior and prior["available_cold"])
            if root is None:
                available = False
            elif observed.get(rel) is not None:
                available = observed[rel]
            entry.cold = (
                root / Path(rel).relative_to(ns) if available and root is not None else None
            )
            if (
                entry.cold is not None
                and entry.host_sidecar is None
                and entry.namespace_machine is None
            ):
                # A shared namespace's sidecar may already be pruned to the archive; reading is bounded
                # and refuses anything but a small regular file, so an absent one names no machine.
                entry.host_sidecar = entry.cold.with_name(host_sidecar_name(entry.cold.name))
            if prior is not None and prior["available_cold"] != available:
                changes.append((prior["id"], available))
    # A first census can update the whole catalogue. Avoid per-file parser transactions and reads.
    for start in range(0, len(changes), 512):
        batch = changes[start : start + 512]
        conn.execute(
            "UPDATE ah.source_file s SET available_cold=o.available "
            "FROM unnest(%s::bigint[], %s::boolean[]) AS o(id,available) WHERE s.id=o.id",
            ([item[0] for item in batch], [item[1] for item in batch]),
        )
    conn.execute(
        "INSERT INTO ah.meta VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value=excluded.value "
        "WHERE ah.meta.value IS DISTINCT FROM excluded.value",
        (CENSUS_KEY, json.dumps(cached)),
    )
    conn.commit()
    for group in groups.values():
        for rel, entry in group:
            if rel in existing:
                existing[rel]["available_cold"] = bool(entry.cold)
    if unknown:
        log(json.dumps({"cold_availability": "unknown", "observations": unknown}))

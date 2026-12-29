"""Filesystem and receipt health for the hot and cold transcript archive."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from stat import S_ISREG

from agent_history.config import MetricsLabels

from . import Family, Sample
from .catalogue import gauge

RECEIPT = re.compile(r"\d{8}T\d{6}\.\d+Z\.json\Z")
NAMESPACE = re.compile(r"(pi|claude|codex)-[a-z0-9-]{1,48}\Z")
COLD_CACHE_MAX_AGE_SECONDS = 300.0
_DEFAULT_LABELS = MetricsLabels()


@dataclass(frozen=True)
class _ColdCache:
    root: Path
    monotonic: float
    marker: tuple[str | None, str | None]
    files: dict[str, tuple[int, int]]
    namespaces: frozenset[str]


@dataclass(frozen=True)
class _VersionsCache:
    root: Path
    monotonic: float
    marker: tuple[str | None, str | None]
    snapshots: int
    files: int
    bytes: int
    newest: float


def _receipt_marker(cold: Path | None) -> tuple[str | None, str | None] | None:
    if cold is None:
        return (None, None)
    receipt_root = cold / ".archive-receipts"
    try:
        if receipt_root.is_symlink() or not receipt_root.is_dir():
            return (None, None)
        newest_archived: str | None = None
        newest_any: str | None = None
        with os.scandir(receipt_root) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    return None
                name = entry.name
                if newest_any is None or name > newest_any:
                    newest_any = name
                if RECEIPT.fullmatch(name) and (newest_archived is None or name > newest_archived):
                    newest_archived = name
        return (newest_archived, newest_any)
    except OSError:
        return None


def family(name: str, help_text: str, values: list[tuple[dict[str, str], float]]) -> Family:
    return Family(
        name,
        "gauge",
        help_text,
        tuple(Sample(tuple(sorted(labels.items())), value) for labels, value in values),
    )


def namespace_labels(namespace: str, trusted: MetricsLabels = _DEFAULT_LABELS) -> dict[str, str]:
    agent, profile = namespace.split("-", 1)
    machine = "shared"
    if profile.startswith("standalone-"):
        machine = profile.removeprefix("standalone-")
        profile = "standalone"
        if machine not in trusted.machines:
            machine = "other"
            namespace = agent + "-standalone"  # No untrusted host suffix in a label.
    return {"namespace": namespace, "agent": agent, "profile": profile, "machine": machine}


ADMIN_DIRS = frozenset({".versions", ".archive-receipts"})


@dataclass
class DiscoveryBudget:
    """Optional shared discovery bound; default archive/efficiency scans remain unchanged.

    Memory charges conservatively include path payload and container overhead, cumulatively
    across roots, queued directories and emitted files. No directory is materialised at once.
    A filesystem operation already in progress cannot be interrupted by this cooperative clock.
    """

    deadline: float
    monotonic: Callable[[], float] = time.monotonic
    max_entries: int = 8192
    max_dirs: int = 256
    max_files: int = 1024
    max_memory: int = 1024 * 1024
    entries: int = 0
    directories: int = 0
    files: int = 0
    memory: int = 0
    complete: bool = True
    errors: set[str] = field(default_factory=set)

    def fail(self, reason):
        self.complete = False
        self.errors.add(reason)

    def check(self):
        if self.monotonic() >= self.deadline:
            self.fail("deadline")
            return False
        return True

    def reserve(self, *paths):
        # Charge more than a Python path tuple/dictionary entry, not just its string bytes.
        amount = 512 + sum(len(os.fsencode(path)) for path in paths)
        if self.memory + amount > self.max_memory:
            self.fail("memory")
            return False
        self.memory += amount
        return True


def _bounded_scan_jsonl(top, prefix, prune, budget):
    if not budget.check() or not budget.reserve(top, prefix):
        return
    pending = [(top, prefix)]
    while pending and budget.check():
        if budget.directories >= budget.max_dirs:
            budget.fail("directories")
            return
        folder, rel = pending.pop()
        budget.directories += 1
        try:
            with os.scandir(folder) as entries:
                while budget.check():
                    if budget.entries >= budget.max_entries:
                        budget.fail("entries")
                        return
                    try:
                        entry = next(entries)
                    except StopIteration:
                        break
                    budget.entries += 1
                    if not budget.check():
                        return
                    try:
                        is_directory = entry.is_dir(follow_symlinks=False)
                        if not budget.check():
                            return
                        if is_directory:
                            if entry.name not in prune:
                                child = rel + entry.name + "/"
                                if not budget.reserve(entry.path, child):
                                    return
                                pending.append((entry.path, child))
                        elif entry.name.endswith(".jsonl") and not entry.is_symlink():
                            if not budget.check():
                                return
                            stat = entry.stat(follow_symlinks=False)
                            if not budget.check():
                                return
                            if S_ISREG(stat.st_mode):
                                if budget.files >= budget.max_files:
                                    budget.fail("files")
                                    return
                                name = rel + entry.name
                                if not budget.reserve(entry.path, name):
                                    return
                                budget.files += 1
                                yield name, stat
                    except OSError:
                        budget.fail("filesystem")
        except OSError:
            budget.fail("filesystem")


def scan_jsonl(
    top: str,
    prefix: str = "",
    prune: frozenset[str] = frozenset(),
    *,
    budget=None,
    on_error: Callable[[], None] | None = None,
):
    """Yield (relative path, lstat) for every regular, non-symlink `*.jsonl` file below `top`.

    Never follows a symlink and skips directories named in `prune` at any depth. An unreadable
    directory below `top` is skipped, as os.walk does. Runs on every metrics refresh over ~10^5
    files, partly on NFS, so it uses scandir entries and plain strings: one lstat per file and no
    pathlib objects.
    """
    if budget is not None:
        yield from _bounded_scan_jsonl(top, prefix, prune, budget)
        return
    stack = [(top, prefix)]
    while stack:
        folder, rel = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            if on_error is not None:
                on_error()
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in prune:
                        stack.append((entry.path, rel + entry.name + "/"))
                elif entry.name.endswith(".jsonl") and not entry.is_symlink():
                    stat = entry.stat(follow_symlinks=False)
                    if S_ISREG(stat.st_mode):
                        yield rel + entry.name, stat
            except OSError:  # An active transcript can vanish between the directory and file reads.
                if on_error is not None:
                    on_error()
                continue


def _walk_jsonl(
    root: Path | None, *, exclude_admin: bool = False
) -> tuple[dict[str, tuple[int, int]], frozenset[str], bool]:
    files: dict[str, tuple[int, int]] = {}
    namespaces: set[str] = set()
    complete = True
    if root is None or root.is_symlink() or not root.is_dir():
        return files, frozenset(), True
    prune = ADMIN_DIRS if exclude_admin else frozenset()

    def mark_incomplete() -> None:
        nonlocal complete
        complete = False

    for entry in sorted(os.scandir(root), key=lambda e: e.name):
        try:
            if entry.is_symlink():
                continue
            # Root-level JSONL files also contribute to archive totals, but not namespace labels.
            if (
                entry.name.endswith(".jsonl")
                and len(entry.name) > len(".jsonl")
                and entry.is_file()
            ):
                stat = entry.stat()
                files[entry.name] = (stat.st_size, stat.st_mtime_ns)
                continue
            if not NAMESPACE.fullmatch(entry.name) or not entry.is_dir():
                continue
            namespaces.add(entry.name)
        except OSError:
            complete = False
            continue
        for rel, stat in scan_jsonl(entry.path, entry.name + "/", prune, on_error=mark_incomplete):
            files[rel] = (stat.st_size, stat.st_mtime_ns)
    return files, frozenset(namespaces), complete


def walk_jsonl(root: Path | None, *, exclude_admin: bool = False) -> dict[str, tuple[int, int]]:
    return _walk_jsonl(root, exclude_admin=exclude_admin)[0]


def nfs_mounted(path: Path | None) -> bool:
    if path is None:
        return False
    target = path.resolve()
    try:
        mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return False
    candidates = []
    for line in mounts:
        left, right = line.split(" - ", 1)
        mount_point = Path(left.split()[4].replace("\\040", " "))
        if target == mount_point or mount_point in target.parents:
            candidates.append((len(str(mount_point)), right.split()[0]))
    return bool(candidates and max(candidates)[1].startswith("nfs"))


class ArchiveCollector:
    name = "archive"

    def __init__(
        self,
        hot: Path | None,
        cold: Path | None,
        incoming: Path | None,
        conflicts: Path | None,
        retention_days: int = 90,
        *,
        retention_exclude_namespaces=(),
        namespaces=(),
        labels: MetricsLabels = _DEFAULT_LABELS,
    ):
        self.paths = {"hot": hot, "cold": cold, "incoming": incoming, "conflicts": conflicts}
        self.retention_days = retention_days
        self.retention_exclude_namespaces = frozenset(retention_exclude_namespaces)
        self.namespaces = tuple(n for n in namespaces if NAMESPACE.fullmatch(n))
        self.labels = labels
        self.section_health: dict[str, tuple[float, bool]] = {}
        self._cold_cache: _ColdCache | None = None
        self._versions_cache: _VersionsCache | None = None

    def collect(self):
        result = []
        by_tier = {"hot": {}, "cold": {}}
        self.section_health = {}
        started = time.monotonic()
        try:
            storage, by_tier = self._storage()
            result.extend(storage)
            failed = False
        except Exception:  # noqa: BLE001 - An opaque storage failure must not stop archive collection.
            self._cold_cache = None
            self._versions_cache = None
            failed = True
        self.section_health["storage"] = (time.monotonic() - started, failed)
        started = time.monotonic()
        try:
            result.extend(self._archive(by_tier))
            failed = False
        except Exception:  # noqa: BLE001 - Keep storage metrics when archive collection fails opaquely.
            self._versions_cache = None
            failed = True
        self.section_health["archive"] = (time.monotonic() - started, failed)
        return tuple(result)

    def _storage(self):
        hot, cold = self.paths["hot"], self.paths["cold"]
        roots = {"hot": hot, "cold": cold}
        result = []
        root_available, filesystem_bytes, filesystem_inodes = [], [], []
        by_tier = {}
        tier_namespaces: set[str] = set()
        for tier, root in roots.items():
            available = bool(root and root.is_dir() and not root.is_symlink())
            root_available.append(({"tier": tier}, int(available)))
            if available:
                stat = os.statvfs(root)
                for kind, value in {
                    "total": stat.f_blocks * stat.f_frsize,
                    "free": stat.f_bfree * stat.f_frsize,
                    "available": stat.f_bavail * stat.f_frsize,
                    "used": (stat.f_blocks - stat.f_bfree) * stat.f_frsize,
                }.items():
                    filesystem_bytes.append(({"tier": tier, "kind": kind}, value))
                for kind, value in {"total": stat.f_files, "free": stat.f_ffree}.items():
                    filesystem_inodes.append(({"tier": tier, "kind": kind}, value))
            if tier == "cold":
                if not available:
                    self._cold_cache = None
                    self._versions_cache = None
                    by_tier[tier] = {}
                else:
                    assert root is not None
                    now = time.monotonic()
                    marker = _receipt_marker(root)
                    cache = self._cold_cache
                    if (
                        cache is not None
                        and cache.root == root
                        and marker is not None
                        and cache.marker == marker
                        and 0 <= now - cache.monotonic < COLD_CACHE_MAX_AGE_SECONDS
                    ):
                        by_tier[tier] = cache.files
                        tier_namespaces.update(cache.namespaces)
                    else:
                        self._cold_cache = None
                        files, cold_namespaces, complete = _walk_jsonl(root, exclude_admin=True)
                        by_tier[tier] = files
                        tier_namespaces.update(cold_namespaces)
                        if marker is not None and complete:
                            self._cold_cache = _ColdCache(
                                root=root,
                                monotonic=now,
                                marker=marker,
                                files=files,
                                namespaces=cold_namespaces,
                            )
            else:
                files, hot_namespaces, _ = _walk_jsonl(root, exclude_admin=False)
                by_tier[tier] = files
                tier_namespaces.update(hot_namespaces)
        result.extend(
            (
                family(
                    "agent_sessions_storage_root_available",
                    "Whether the configured agent session storage root is an available real directory.",
                    root_available,
                ),
                family(
                    "agent_sessions_filesystem_bytes",
                    "Filesystem capacity for an agent session storage tier by byte kind.",
                    filesystem_bytes,
                ),
                family(
                    "agent_sessions_filesystem_inodes",
                    "Filesystem inode capacity for an agent session storage tier.",
                    filesystem_inodes,
                ),
            )
        )
        groups = {
            key: [] for key in ("files", "bytes", "oldest_mtime_seconds", "newest_mtime_seconds")
        }
        namespaces = sorted(
            set(self.namespaces)
            | {path.split("/", 1)[0] for files in by_tier.values() for path in files if "/" in path}
            | tier_namespaces
        )[:64]  # Hard cap even if an untrusted mount grows arbitrary namespace directories.
        for tier, files in by_tier.items():
            # One pass over the files, not one per namespace: a namespace name holds no "/".
            by_namespace: dict[str, list[tuple[int, int]]] = {
                namespace: [] for namespace in namespaces
            }
            for path, value in files.items():
                head, slash, _ = path.partition("/")
                if slash and head in by_namespace:
                    by_namespace[head].append(value)
            for namespace, values in by_namespace.items():
                labels = {"tier": tier, **namespace_labels(namespace, self.labels)}
                groups["files"].append((labels, len(values)))
                groups["bytes"].append((labels, sum(size for size, _ in values)))
                if values:
                    mtimes = [mtime / 1e9 for _, mtime in values]
                    groups["oldest_mtime_seconds"].append((labels, min(mtimes)))
                    groups["newest_mtime_seconds"].append((labels, max(mtimes)))
        for suffix, help_text in (
            ("files", "JSONL files in the main agent session storage tree."),
            ("bytes", "JSONL bytes in the main agent session storage tree."),
            (
                "oldest_mtime_seconds",
                "Oldest JSONL modification time in an agent session namespace.",
            ),
            (
                "newest_mtime_seconds",
                "Newest JSONL modification time in an agent session namespace.",
            ),
        ):
            merged = {}
            for labels, value in groups[suffix]:
                key = tuple(sorted(labels.items()))
                if key not in merged:
                    merged[key] = value
                elif suffix == "oldest_mtime_seconds":
                    merged[key] = min(merged[key], value)
                elif suffix == "newest_mtime_seconds":
                    merged[key] = max(merged[key], value)
                else:
                    merged[key] += value
            result.append(
                family(
                    "agent_sessions_storage_" + suffix,
                    help_text,
                    [(dict(k), v) for k, v in merged.items()],
                )
            )
        hot_files, cold_files = by_tier["hot"], by_tier["cold"]
        pending = [
            size - cold_files.get(path, (0, 0))[0]
            for path, (size, _) in hot_files.items()
            if size > cold_files.get(path, (0, 0))[0]
        ]
        now_wall = time.time()
        window_seconds = self.retention_days * 86400
        cutoff_ns = (now_wall - window_seconds) * 1e9
        pruned_hot = [
            (size, mtime)
            for path, (size, mtime) in hot_files.items()
            if path.partition("/")[0] not in self.retention_exclude_namespaces
        ]
        eligible = [size for size, mtime in pruned_hot if mtime < cutoff_ns]
        overdue_seconds = (
            max(0.0, now_wall - min(mtime for _, mtime in pruned_hot) / 1e9 - window_seconds)
            if pruned_hot
            else 0.0
        )
        result.extend(
            (
                gauge(
                    "agent_sessions_archive_pending_files",
                    "Hot JSONL files absent from or larger than the corresponding current cold copy.",
                    len(pending),
                ),
                gauge(
                    "agent_sessions_archive_pending_bytes",
                    "Hot JSONL bytes not yet represented in the corresponding current cold copy.",
                    sum(pending),
                ),
                gauge(
                    "agent_sessions_hot_retention_eligible_files",
                    "Hot JSONL files older than the configured retention period.",
                    len(eligible),
                ),
                gauge(
                    "agent_sessions_hot_retention_eligible_bytes",
                    "Hot JSONL bytes older than the configured retention period.",
                    sum(eligible),
                ),
                gauge(
                    "agent_sessions_hot_retention_overdue_seconds",
                    "Seconds past the configured hot retention period for the oldest file in a pruned hot namespace, or zero when none is overdue.",
                    overdue_seconds,
                ),
                gauge(
                    "agent_sessions_cold_nfs_mounted",
                    "Whether the cold agent session root resolves to an NFS mount.",
                    int(nfs_mounted(cold)),
                ),
            )
        )
        return result, by_tier

    def _archive(self, by_tier):
        cold = self.paths["cold"]
        result = []
        receipt_root = cold / ".archive-receipts" if cold else None
        receipts = (
            sorted(p for p in receipt_root.glob("*.json") if p.is_file() and not p.is_symlink())
            if receipt_root and receipt_root.is_dir()
            else []
        )
        result.append(
            gauge(
                "agent_sessions_archive_receipts",
                "Archive receipt files retained on the cold tier.",
                len(receipts),
            )
        )
        archived = [p for p in receipts if RECEIPT.fullmatch(p.name)]
        if archived:
            latest = archived[-1]
            try:
                payload = json.loads(latest.read_text(encoding="utf-8"))
                receipt_files = int(payload.get("jsonl_files", 0))
                receipt_bytes = int(payload.get("jsonl_bytes", 0))
                receipt_mtime = latest.stat().st_mtime
            except ValueError, AttributeError, TypeError, OSError:
                pass  # A malformed or concurrently removed receipt is not a collection failure.
            else:
                result.extend(
                    (
                        gauge(
                            "agent_sessions_archive_last_success_timestamp_seconds",
                            "Modification time of the latest successful archive receipt.",
                            receipt_mtime,
                        ),
                        gauge(
                            "agent_sessions_archive_receipt_jsonl_files",
                            "JSONL file count recorded by the latest archive receipt.",
                            receipt_files,
                        ),
                        gauge(
                            "agent_sessions_archive_receipt_jsonl_bytes",
                            "JSONL byte count recorded by the latest archive receipt.",
                            receipt_bytes,
                        ),
                    )
                )
        cold_available = bool(cold and cold.is_dir() and not cold.is_symlink())
        versions = cold / ".versions" if cold_available else None
        snapshots = version_files = version_bytes = 0
        newest = 0.0
        if versions and versions.is_dir():
            now = time.monotonic()
            marker = _receipt_marker(cold)
            vcache = self._versions_cache
            if (
                vcache is not None
                and vcache.root == versions
                and marker is not None
                and vcache.marker == marker
                and 0 <= now - vcache.monotonic < COLD_CACHE_MAX_AGE_SECONDS
            ):
                snapshots = vcache.snapshots
                version_files = vcache.files
                version_bytes = vcache.bytes
                newest = vcache.newest
            else:
                self._versions_cache = None
                versions_complete = True

                def mark_versions_incomplete() -> None:
                    nonlocal versions_complete
                    versions_complete = False

                snapshots = 0
                for p in versions.iterdir():
                    try:
                        if p.is_dir() and not p.is_symlink():
                            snapshots += 1
                    except OSError:
                        versions_complete = False
                for _rel, stat in scan_jsonl(str(versions), on_error=mark_versions_incomplete):
                    version_files += 1
                    version_bytes += stat.st_size
                    newest = max(newest, stat.st_mtime)
                if marker is not None and versions_complete:
                    self._versions_cache = _VersionsCache(
                        root=versions,
                        monotonic=now,
                        marker=marker,
                        snapshots=snapshots,
                        files=version_files,
                        bytes=version_bytes,
                        newest=newest,
                    )
        else:
            self._versions_cache = None
        result.extend(
            (
                gauge(
                    "agent_sessions_archive_version_snapshots",
                    "Version snapshot directories retained on the cold tier.",
                    snapshots,
                ),
                gauge(
                    "agent_sessions_archive_version_files",
                    "Versioned JSONL files retained on the cold tier.",
                    version_files,
                ),
                gauge(
                    "agent_sessions_archive_version_bytes",
                    "Versioned JSONL bytes retained on the cold tier.",
                    version_bytes,
                ),
            )
        )
        if newest:
            result.append(
                gauge(
                    "agent_sessions_archive_version_newest_mtime_seconds",
                    "Newest versioned JSONL modification time on the cold tier.",
                    newest,
                )
            )
        # Additional bounded deployment health beyond the private collector's families.
        available, counts, sizes = [], [], []
        for tier, root in self.paths.items():
            ok = bool(root and root.is_dir() and not root.is_symlink())
            available.append(({"tier": tier}, int(ok)))
            file_sizes = [size for size, _ in by_tier[tier].values()] if tier in by_tier else []
            if ok and tier not in by_tier:
                file_sizes = [stat.st_size for _rel, stat in scan_jsonl(str(root))]
            counts.append(({"tier": tier}, len(file_sizes)))
            sizes.append(({"tier": tier}, sum(file_sizes)))
        all_receipts = (
            [p for p in receipt_root.iterdir() if p.is_file() and not p.is_symlink()]
            if receipt_root and receipt_root.is_dir()
            else []
        )
        receipt_mtimes = []
        for receipt in all_receipts:
            try:
                receipt_mtimes.append(receipt.stat().st_mtime)
            except OSError:
                continue
        newest_receipt = max(receipt_mtimes, default=0)
        result.extend(
            (
                family("agent_sessions_archive_available", "Archive tier is mounted.", available),
                family("agent_sessions_archive_files", "JSONL files in each archive tier.", counts),
                family("agent_sessions_archive_bytes", "JSONL bytes in each archive tier.", sizes),
                gauge(
                    "agent_sessions_archive_receipt_timestamp_seconds",
                    "Newest archive receipt timestamp.",
                    newest_receipt,
                ),
                gauge(
                    "agent_history_cold_tier_available",
                    "Cold archive has fresh receipts.",
                    int(
                        bool(
                            cold
                            and cold.is_dir()
                            and receipt_mtimes
                            and time.time() - newest_receipt < 48 * 3600
                        )
                    ),
                ),
            )
        )
        return tuple(result)

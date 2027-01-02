"""Loader: source inventory, incremental parsing, idempotent upserts, post-passes, metrics.

Owns every database write. Parsers (parse_claude, parse_codex, parse_pi) are pure and only yield rows.
One transaction per source-file batch covers the rows, the dirty-session marks and the source
offset/state update, so a crash can never double-count or lose a batch.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat as stat_mode
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from typing import Any, LiteralString, cast

import psycopg
from psycopg.types.json import Jsonb

from . import locks, model, source_availability, telemetry
from .common import clean_text, parse_ts
from .model import (
    KEEP,
    MAX,
    MERGE,
    MIN,
    NOTHING,
    OR,
    UPDATE,
    AttachmentRow,
    FileContext,
    LinePos,
    MessageRow,
    ParseIssueRow,
    RecordTypeRow,
    Row,
    SessionKey,
    SessionRow,
    ToolIoRow,
)

HOT_ROOT: Path | None = None    # archive layout: <root>/<namespace>/... (optional)
COLD_ROOT: Path | None = None   # second archive tier, checked for fresh receipts (optional)
TEXTFILE: Path | None = None    # Prometheus textfile output (optional)
CHECKPOINT_BYTES = 64 * 1024
BATCH_LINES = 20_000
BATCH_BYTES = 64 * 1024 * 1024
SCHEMA_VERSION = "1"
PACKAGE_DIR = Path(__file__).resolve().parent
SQL_DIR = PACKAGE_DIR / "sql"


# --- inventory ---------------------------------------------------------------------------------


NAMESPACE_PREFIXES = ("claude-", "codex-", "pi-", "opencode-", "antigravity-")
OPENCODE_V2_SUFFIX = ".v2.jsonl"
OPENCODE_HOOKS_SUFFIX = ".hooks.jsonl"
# The Antigravity capture's raw file, one per conversation (parse_antigravity).
ANTIGRAVITY_RAW_SUFFIX = ".agy.jsonl"
# A shared namespace (no machine in its name) holds several machines' uploads in one tree. The uploader
# puts `<transcript stem>.host.json` beside each new transcript, holding {"version": 1, "machine": "<name>"}.
HOST_SIDECAR_MAX_BYTES = 4096
MACHINE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def read_host_sidecar(path: Path) -> str | None:
    """The machine a host sidecar names, or None for anything but a small regular file holding
    exactly version 1 and a lowercase machine name."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat_mode.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            raw = handle.read(HOST_SIDECAR_MAX_BYTES + 1)
        data = json.loads(raw) if len(raw) <= HOST_SIDECAR_MAX_BYTES else None
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    machine = data.get("machine") if isinstance(data, dict) and data.get("version") == 1 else None
    return machine if isinstance(machine, str) and MACHINE_NAME.fullmatch(machine) else None


def namespace_details(namespace: str) -> tuple[str, str, str | None]:
    agent = next((a for a in ("claude", "opencode", "antigravity", "pi") if namespace.startswith(a + "-")), "codex")
    rest = namespace.removeprefix(agent + "-")
    if rest.startswith("standalone-"):
        return agent, "standalone", rest.removeprefix("standalone-")
    return agent, rest, None


def file_role(agent: str, parts: tuple[str, ...]) -> str | None:
    """Role of a transcript path relative to its namespace directory, or None to skip it."""
    if agent == "pi" and len(parts) == 2 and parts[0] == "progress" and parts[1].endswith(".json"):
        from .parse_pi import PROGRESS_SESSION
        return "pi_progress" if PROGRESS_SESSION.fullmatch(parts[1][:-5]) else None
    if (model.claude_family(agent) and len(parts) >= 4 and parts[0] == "projects" and "subagents" in parts
            and parts[-1].startswith("agent-") and parts[-1].endswith(".meta.json") and "_history" not in parts):
        return "claude_subagent_meta"
    if not parts or not parts[-1].endswith(".jsonl") or "_history" in parts:
        return None
    if agent == "codex":
        return "main" if parts[0] in {"sessions", "archived_sessions"} else None
    if agent == "pi":
        # sessions/<cwd-slug>/<file> is a session; pi-subagents children live under
        # <root base>/<run dir>/run-<i>/ (parse_pi.lineage). Artifact transcript copies contribute
        # run/response evidence only, never messages or LLM calls.
        if parts[0] != "sessions":
            return None
        if len(parts) == 4 and parts[2] == "subagent-artifacts":
            return "pi_artifact" if parts[3].endswith("_transcript.jsonl") else None
        if "subagent-artifacts" in parts:
            return None
        if len(parts) == 3:
            return "main"
        from .parse_pi import lineage
        return "subagent" if lineage("/".join(parts)).get("depth", 0) > 0 else None
    if parts[0] != "projects":
        return None
    if agent == "opencode" and len(parts) == 3:
        # OpenCode spools a native export and a hooks file beside the older Claude-shaped file.
        if parts[-1].endswith(OPENCODE_V2_SUFFIX):
            return "opencode_v2"
        if parts[-1].endswith(OPENCODE_HOOKS_SUFFIX):
            return "opencode_hooks"
    if agent == "antigravity" and len(parts) == 3 and parts[-1].endswith(ANTIGRAVITY_RAW_SUFFIX):
        return "antigravity_raw"
    if "subagents" in parts:
        if "workflows" in parts:
            return "workflow_journal" if parts[-1] == "journal.jsonl" else "workflow_agent"
        return "subagent" if parts[-1].startswith("agent-") else None
    return "main" if len(parts) == 3 else None


def logical_uid(agent: str, role: str, parts: tuple[str, ...]) -> str | None:
    stem = parts[-1].removesuffix(".meta.json" if role == "claude_subagent_meta" else ".jsonl")
    if agent == "pi":
        if role == "pi_progress":
            return parts[-1].removesuffix(".json")
        if role == "pi_artifact":
            return None
        from .parse_pi import lineage
        found = lineage("/".join(parts))
        return found.get("path") or found.get("root")
    if agent == "codex":
        return stem[-36:] if len(stem) >= 36 else stem
    if role in ("opencode_v2", "opencode_hooks"):
        return parts[-1].removesuffix(OPENCODE_V2_SUFFIX if role == "opencode_v2" else OPENCODE_HOOKS_SUFFIX)
    if role == "antigravity_raw":
        return parts[-1].removesuffix(ANTIGRAVITY_RAW_SUFFIX)
    if role == "main":
        return stem
    try:
        session = parts[parts.index("subagents") - 1]
    except ValueError:
        return None
    return f"{session}/{stem.removeprefix('agent-')}"


@dataclass
class SourceEntry:
    rel_path: str
    namespace: str
    agent: str
    profile: str
    namespace_machine: str | None   # a standalone namespace's machine; None for a shared one
    role: str
    logical_uid: str | None
    hot: Path | None = None
    cold: Path | None = None
    superseded: bool = False   # a legacy file whose native (OpenCode .v2.jsonl, Antigravity .agy.jsonl) sibling exists
    host_sidecar: Path | None = None   # a shared namespace's <stem>.host.json, in either tier
    skip_nested_calls: bool = False   # an opencode_hooks file whose session has a covering .v2.jsonl export

    @property
    def machine(self) -> str | None:
        """The namespace's machine, else the one the host sidecar names (read only when a row is written)."""
        if self.namespace_machine is not None or self.host_sidecar is None:
            return self.namespace_machine
        return read_host_sidecar(self.host_sidecar)

    @property
    def path(self) -> Path:
        found = self.hot or self.cold
        if found is None:
            raise ValueError(f"source entry {self.rel_path!r} has neither hot nor cold path")
        return found

    @property
    def tier(self) -> str:
        return "hot" if self.hot else "cold"


def list_namespaces(*roots: Path | None) -> list[str]:
    names: set[str] = set()
    for root in roots:
        if root is None or not root.is_dir():
            continue
        for child in root.iterdir():
            if child.is_dir() and not child.is_symlink() and child.name.startswith(NAMESPACE_PREFIXES):
                names.add(child.name)
    return sorted(names)


def inventory(hot: Path | None, cold: Path | None, namespaces: Iterable[str] | None = None,
              *, strict: bool = False) -> dict[str, SourceEntry]:
    result: dict[str, SourceEntry] = {}
    if strict:
        selected = set(namespaces) if namespaces else None
        for tier, root in (("cold", cold), ("hot", hot)):
            if root is None:
                continue
            try:
                with os.scandir(root) as children:
                    mapped = {child.name: Path(child.path) for child in children
                              if child.name.startswith(NAMESPACE_PREFIXES)
                              and (selected is None or child.name in selected)
                              and not child.is_symlink() and child.is_dir()}
            except FileNotFoundError:
                if tier == "hot":  # A cold-backed deployment may have no optional hot tree.
                    continue
                raise
            for rel, entry in inventory_map(mapped, strict=True).items():
                source_path = entry.path
                sidecar = entry.host_sidecar
                if rel not in result:
                    result[rel] = entry
                    entry.hot, entry.cold = None, None
                setattr(result[rel], tier, source_path)
                if sidecar is not None:
                    result[rel].host_sidecar = sidecar
        return mark_superseded(result)
    selected = list(namespaces) if namespaces else list_namespaces(hot, cold)
    for tier, root in (("cold", cold), ("hot", hot)):
        if root is None or not root.is_dir():
            continue
        for namespace in selected:
            base = root / namespace
            if not base.is_dir() or base.is_symlink():
                continue
            agent, profile, machine = namespace_details(namespace)
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "_history"]
                names = set(filenames)
                for name in filenames:
                    if not name.endswith((".jsonl", ".json")):
                        continue
                    path = Path(dirpath) / name
                    if path.is_symlink():
                        continue
                    parts = path.relative_to(base).parts
                    role = file_role(agent, parts)
                    if role is None:
                        continue
                    rel = f"{namespace}/{'/'.join(parts)}"
                    entry = result.get(rel)
                    if entry is None:
                        entry = result[rel] = SourceEntry(rel, namespace, agent, profile, machine, role,
                                                          logical_uid(agent, role, parts))
                    setattr(entry, tier, path)
                    if machine is None and (sidecar := source_availability.host_sidecar_name(name)) in names:
                        entry.host_sidecar = Path(dirpath) / sidecar
    return mark_superseded(result)


def inventory_map(sources: dict[str, Path], *, strict: bool = False) -> dict[str, SourceEntry]:
    """Inventory from a namespace -> agent home map (config.py), e.g. claude-local -> ~/.claude.

    Only the subtrees a parser reads are walked: Claude projects/, Codex sessions/ and
    archived_sessions/, pi sessions/. Symlinked files are skipped, as in the archive layout.
    """
    result: dict[str, SourceEntry] = {}
    for namespace, base in sorted(sources.items()):
        if strict:
            with os.scandir(base):
                pass
        if not base.is_dir():
            continue
        agent, profile, machine = namespace_details(namespace)
        tops = {"claude": ("projects",), "opencode": ("projects",), "antigravity": ("projects",), "codex": ("sessions", "archived_sessions"),
                "pi": ("sessions", "progress")}[agent]
        for top in tops:
            start = base / top
            if strict:
                import stat
                try:
                    is_directory = stat.S_ISDIR(start.stat().st_mode)
                except FileNotFoundError:
                    continue
            else:
                is_directory = start.is_dir()
            if not is_directory or start.is_symlink():
                continue
            def walk_error(exc):
                if strict:
                    raise exc
            for dirpath, dirnames, filenames in os.walk(start, onerror=walk_error):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != "_history")
                names = set(filenames)
                for name in sorted(filenames):
                    if not name.endswith((".jsonl", ".json")):
                        continue
                    path = Path(dirpath) / name
                    if path.is_symlink():
                        continue
                    parts = path.relative_to(base).parts
                    role = file_role(agent, parts)
                    if role is None:
                        continue
                    if strict:
                        with path.open('rb'):
                            pass
                    rel = f"{namespace}/{'/'.join(parts)}"
                    sidecar = source_availability.host_sidecar_name(name)
                    result[rel] = SourceEntry(rel, namespace, agent, profile, machine, role,
                                              logical_uid(agent, role, parts), hot=path,
                                              host_sidecar=Path(dirpath) / sidecar
                                              if machine is None and sidecar in names else None)
    return mark_superseded(result)


# Claude-shaped OpenCode roles a native export replaces: the legacy session file and anything the
# older plugin wrote under that session's directory.
OPENCODE_LEGACY_ROLES = ("main", "subagent", "workflow_agent", "workflow_journal")


def _opencode_session_split(rel_path: str) -> tuple[int, str]:
    """(path parts up to and including the project directory, session id) of a legacy OpenCode file."""
    parts = rel_path.split("/")
    if "subagents" in parts:
        index = parts.index("subagents")
        return index - 1, parts[index - 1]
    return len(parts) - 1, parts[-1].removesuffix(".jsonl")


# Claude-shaped Antigravity roles a raw capture replaces: the retired converter's main and lane files.
ANTIGRAVITY_LEGACY_ROLES = ("main", "subagent")


def _antigravity_conversation(rel_path: str, role: str) -> str:
    """The conversation a legacy Antigravity file holds: a main file's stem, or the child id of a lane
    file (`agent-<childId>.jsonl`), never the root conversation it was filed under."""
    name = rel_path.rsplit("/", 1)[-1].removesuffix(".jsonl")
    return name.removeprefix("agent-") if role == "subagent" else name


def _antigravity_raw_on_disk(base: Path, cache: dict[Path, set[str]]) -> set[str]:
    """Conversation ids with a raw file anywhere under one namespace directory's `projects/`."""
    found = cache.get(base)
    if found is None:
        found = cache[base] = {path.name.removesuffix(ANTIGRAVITY_RAW_SUFFIX)
                               for path in base.glob(f"projects/*/*{ANTIGRAVITY_RAW_SUFFIX}")
                               if path.is_file() and not path.is_symlink()}
    return found


def _has_opencode_v2(
    rel: str,
    entry: SourceEntry,
    kept: int,
    session: str,
    entries: dict[str, SourceEntry],
    known: set[str],
) -> bool:
    parts = rel.split("/")
    levels = len(parts) - kept   # directories between the file and its project directory, plus one
    sibling = "/".join([*parts[:kept], session + OPENCODE_V2_SUFFIX])
    if sibling in entries or sibling in known:
        return True
    return any(
        copy is not None and (copy.parents[levels - 1] / (session + OPENCODE_V2_SUFFIX)).is_file()
        for copy in (entry.hot, entry.cold)
    )


def mark_superseded(entries: dict[str, SourceEntry], known: Iterable[str] = ()) -> dict[str, SourceEntry]:
    """Flag each legacy file a native capture replaces: an OpenCode file whose session has a
    `<session>.v2.jsonl`, and an Antigravity file whose conversation has a `<conversationId>.agy.jsonl`
    anywhere in its namespace (the raw file's directory need not match the legacy one). Also flag
    each `opencode_hooks` file whose session has a `<session>.v2.jsonl` so it skips `nested_call`
    rows. The native file counts when it is in this inventory, among the sources the catalogue
    already holds, or on disk beside either tier's copy. The flags only ever turn on, so a native
    file seen on one tier covers both tiers' copies."""
    known = set(known)
    raw = {(e.namespace, e.logical_uid) for e in entries.values() if e.role == "antigravity_raw" and e.logical_uid}
    for rel in known:
        parts = rel.split("/")
        if len(parts) == 4 and parts[1] == "projects" and parts[3].endswith(ANTIGRAVITY_RAW_SUFFIX):
            raw.add((parts[0], parts[3].removesuffix(ANTIGRAVITY_RAW_SUFFIX)))
    disk: dict[Path, set[str]] = {}
    for rel, entry in entries.items():
        if entry.agent == "antigravity" and entry.role in ANTIGRAVITY_LEGACY_ROLES:
            if entry.superseded:
                continue
            conversation = _antigravity_conversation(rel, entry.role)
            if (entry.namespace, conversation) in raw:
                entry.superseded = True
                continue
            depth = len(rel.split("/")) - 2   # the namespace directory, from the file
            for copy in (entry.hot, entry.cold):
                if copy is not None and conversation in _antigravity_raw_on_disk(copy.parents[depth], disk):
                    entry.superseded = True
                    break
            continue
        if entry.agent != "opencode":
            continue
        if entry.role == "opencode_hooks":
            if not entry.skip_nested_calls:
                parts = rel.split("/")
                session = entry.logical_uid or parts[-1].removesuffix(OPENCODE_HOOKS_SUFFIX)
                if _has_opencode_v2(rel, entry, len(parts) - 1, session, entries, known):
                    entry.skip_nested_calls = True
            continue
        if entry.superseded or entry.role not in OPENCODE_LEGACY_ROLES:
            continue
        kept, session = _opencode_session_split(rel)
        if _has_opencode_v2(rel, entry, kept, session, entries, known):
            entry.superseded = True
    return entries


# Whole-file sidecar roles: optional bounded observations with no transcript rows of their own.
SIDECAR_ROLES = ("pi_progress", "claude_subagent_meta")


def check_rebuild_sources(conn: psycopg.Connection, sources: dict[str, Path],
                          cold_sources: dict[str, Path] | None = None
                          ) -> tuple[dict[str, SourceEntry], dict[str, dict[str, int | bool]]]:
    """Read-only preflight: no lock or mutation; diagnostics contain counts, never paths."""
    cold_sources = cold_sources or {}
    if set(cold_sources) - set(sources):
        raise ValueError("cold_sources namespaces must have a hot source")
    entries = inventory_map(sources)
    report: dict[str, dict[str, int | bool]] = {}
    catalogued: dict[str, set[str]] = {n: set() for n in cold_sources}
    if cold_sources:
        # Sidecars are optional observations, not transcripts: a lost one never refuses a rebuild.
        for namespace, rel in conn.execute("SELECT namespace, rel_path FROM ah.source_file "
                                           "WHERE file_role <> ALL(%s)", (list(SIDECAR_ROLES),)):
            if namespace in catalogued:
                catalogued[namespace].add(rel)
    for namespace in sorted(sources):
        hot_keys = {rel for rel, e in entries.items() if e.namespace == namespace}
        cold_entries: dict[str, SourceEntry] = {}
        unreadable = 0
        if namespace in cold_sources:
            try:
                cold_entries = inventory_map({namespace: cold_sources[namespace]}, strict=True)
            except OSError:
                unreadable = 1
        cold_keys = set(cold_entries)
        missing = len(catalogued.get(namespace, set()) - hot_keys - cold_keys)
        # An unreadable tree has unknown coverage; do not double-count its missing files.
        count = unreadable or missing
        report[namespace] = {"hot": len(hot_keys), "cold": len(cold_keys),
                             "cold_only": len(cold_keys - hot_keys), "missing": missing,
                             "unreadable": unreadable, "count": count, "refused": bool(count)}
        for rel, cold_entry in cold_entries.items():
            if rel in entries:
                entries[rel].cold = cold_entry.path
                if entries[rel].host_sidecar is None:
                    entries[rel].host_sidecar = cold_entry.host_sidecar
            else:
                cold_entry.cold, cold_entry.hot = cold_entry.path, None
                entries[rel] = cold_entry
    return mark_superseded(entries), report


def cold_tier_ok(cold: Path | None, max_age_s: int = 48 * 3600) -> bool:
    """The cold tree is mounted and its archive receipts are fresh."""
    if cold is None or not cold.is_dir():
        return False
    receipts = cold / ".archive-receipts"
    try:
        newest = max((p.stat().st_mtime for p in receipts.iterdir()), default=0)
    except OSError:
        return False
    return time.time() - newest < max_age_s


# --- digests -----------------------------------------------------------------------------------


def file_digest(path: Path, start: int, end: int) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        handle.seek(start)
        remaining = max(0, end - start)
        while remaining:
            block = handle.read(min(1 << 20, remaining))
            if not block:
                break
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


def checkpoints(path: Path, offset: int) -> tuple[int, str, str]:
    start = max(0, offset - CHECKPOINT_BYTES)
    return start, file_digest(path, start, offset), file_digest(path, 0, min(offset, CHECKPOINT_BYTES))


def _readable_through(path: Path, size: int) -> bool:
    """Whether every byte up to `size` can be read now (a precondition before purging a source)."""
    try:
        with open(path, "rb") as f:
            remaining = size
            while remaining > 0:
                chunk = f.read(min(remaining, 1 << 20))
                if not chunk:
                    return False
                remaining -= len(chunk)
        return True
    except OSError:
        return False


def prefix_verified(row: dict[str, Any], path: Path) -> bool:
    offset = row["indexed_offset"]
    if not offset:
        return False
    try:
        return (file_digest(path, row["checkpoint_start"], offset) == row["checkpoint_sha256"]
                and file_digest(path, 0, min(offset, CHECKPOINT_BYTES)) == row["head_sha256"])
    except OSError:
        return False


# --- value adaptation --------------------------------------------------------------------------


def adapt(value: Any) -> Any:
    if isinstance(value, Jsonb):
        return value
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, dict):
        return Jsonb(json.loads(clean_text(json.dumps(value, ensure_ascii=False, default=str))))
    if isinstance(value, list):
        return [adapt(v) for v in value]
    return value


def policy_sql(table: str, column: str, policy: str) -> str:
    old, new = f"{table}.{column}", f"EXCLUDED.{column}"
    if policy == KEEP:
        return f"{column} = COALESCE({old}, {new})"
    if policy == UPDATE:
        return f"{column} = COALESCE({new}, {old})"
    if policy == MAX:
        return f"{column} = GREATEST({old}, {new})"
    if policy == MIN:
        return f"{column} = LEAST({old}, {new})"
    if policy == OR:
        return f"{column} = CASE WHEN {old} IS NULL AND {new} IS NULL THEN NULL ELSE (COALESCE({old}, false) OR COALESCE({new}, false)) END"
    if policy == MERGE:
        return f"{column} = CASE WHEN {old} IS NULL THEN {new} WHEN {new} IS NULL THEN {old} ELSE {old} || {new} END"
    raise ValueError(policy)


# --- writer ------------------------------------------------------------------------------------


SESSION_REF_COLUMN = {"subagent_spawn": "parent_session_id"}
# tool_io text column -> prefix of the derived <prefix>_bytes / <prefix>_sha256 columns
TOOL_IO_TEXT = {"input_text": "input", "output_text": "output", "stdout_text": "stdout",
                "stderr_text": "stderr", "result_json": "result"}


def _one_row(cursor: psycopg.Cursor) -> tuple[Any, ...]:
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError("expected a single database row")
    return row


class Writer:
    """Turns row objects into upserts inside the caller's transaction."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn
        self.session_ids: dict[SessionKey, int] = {}
        self._sql: dict[tuple[type[Row], tuple[str, ...]], LiteralString] = {}

    def session_id(self, key: SessionKey) -> int:
        cached = self.session_ids.get(key)
        if cached is not None:
            return cached
        params = (key.agent, key.session_uid, key.agent_id)
        row = self.conn.execute("SELECT id FROM ah.session WHERE agent=%s AND session_uid=%s AND agent_id=%s",
                                params).fetchone()
        if row is None:
            row = self.conn.execute(
                "INSERT INTO ah.session (agent, session_uid, agent_id) VALUES (%s,%s,%s) "
                "ON CONFLICT (agent, session_uid, agent_id) DO NOTHING RETURNING id", params).fetchone()
        if row is None:
            row = self.conn.execute("SELECT id FROM ah.session WHERE agent=%s AND session_uid=%s AND agent_id=%s",
                                    params).fetchone()
        assert row is not None
        self.session_ids[key] = row[0]
        return row[0]

    @staticmethod
    def key_columns(row_cls: type[Row]) -> tuple[str, ...]:
        if row_cls is ParseIssueRow:
            return ("source_id", "byte_offset", "kind", "detail")
        ref = SESSION_REF_COLUMN.get(row_cls.TABLE, "session_id")
        return tuple(ref if k == "session" else k for k in row_cls.KEY)

    def _statement(self, cls: type[Row], columns: tuple[str, ...]) -> LiteralString:
        cache_key = (cls, columns)
        sql = self._sql.get(cache_key)
        if sql:
            return sql
        key_columns = self.key_columns(cls)
        forwarded = f"{cls.TABLE}.api = '{model.CODEX_GUARDIAN_API}'"
        head = (f"INSERT INTO ah.{cls.TABLE} AS {cls.TABLE} ({','.join(columns)}) "
                f"VALUES ({','.join(['%s'] * len(columns))}) ON CONFLICT ({','.join(key_columns)}) ")
        updates = []
        for column in columns:
            if cls is model.LlmCallRow and column in {"session_id", "turn_key", "byte_offset", "source_id", "api"}:
                # The answering thread's own record takes over a forwarded stand-in.
                keep = f"{cls.TABLE}.{column}"
                if column != "source_id":
                    keep = f"COALESCE({keep}, EXCLUDED.{column})" if column != "api" else \
                        f"COALESCE(EXCLUDED.{column}, {keep})"
                updates.append(f"{column} = CASE WHEN {forwarded} THEN EXCLUDED.{column} ELSE {keep} END")
                continue
            if column in key_columns or column == "source_id":
                continue
            field_name = "session" if column in {"session_id", "parent_session_id"} else column
            if column in {"namespace", "profile"}:
                field_name = "session"   # KEEP: first observer's filter columns win
            policy = cls.POLICY.get(field_name, cls.DEFAULT_POLICY)
            # Immutable content rows may still enrich explicitly opted-in telemetry fields.
            if policy != NOTHING:
                updates.append(policy_sql(cls.TABLE, column, policy))
        if cls in (model.RequestProgressRow, model.RequestRecoveryRow, model.RequestIncidentRow):
            stamp = "written_at" if cls is model.RequestProgressRow else "observed_at"
            immutable = {"started_at", "producer_version", "provenance", "namespace"}
            envelope = ({"response_id", "effort", "pid", "turn_ordinal", "provider", "model", "api"}
                        if cls is model.RequestProgressRow else set())
            accept = f"EXCLUDED.{stamp}>{cls.TABLE}.{stamp}"
            guard = ""
            if cls is model.RequestProgressRow:
                # Millisecond stamps can tie at completion. Select the entire snapshot once:
                # terminal beats active at a tie, and an accepted terminal is immutable.
                # Envelope identity/effort enrichment is independent of activity acceptance.
                accept = ("request_progress.state='active' AND "
                          "(EXCLUDED.written_at>request_progress.written_at OR "
                          "(EXCLUDED.written_at=request_progress.written_at AND EXCLUDED.state<>'active')) "
                          "AND (EXCLUDED.ended_at IS NULL OR EXCLUDED.ended_at>=request_progress.written_at)")
                cumulative = {"model_events", "provider_events", "provider_responses", "keepalives"}
                cumulative.update(f"{group}_{kind}" for group in ("reasoning", "text", "tool_calls")
                                  for kind in ("started", "deltas", "completed"))
                cumulative.update({"last_model_event_at", "last_provider_event_at", "last_keepalive_at",
                                   "reasoning_last_at", "text_last_at", "tool_calls_last_at"})
                for column in sorted(cumulative):
                    accept += (f" AND (EXCLUDED.{column} IS NULL OR request_progress.{column} IS NULL "
                               f"OR EXCLUDED.{column}>=request_progress.{column})")
                guard = (" WHERE request_progress.started_at=EXCLUDED.started_at "
                         "AND (request_progress.response_id IS NULL OR EXCLUDED.response_id IS NULL "
                         "OR request_progress.response_id=EXCLUDED.response_id)")
                for column in ("pid", "turn_ordinal", "provider", "model", "api"):
                    guard += (f" AND (EXCLUDED.{column} IS NULL OR request_progress.{column} IS NULL "
                              f"OR EXCLUDED.{column}=request_progress.{column})")
            updates = []
            for column in columns:
                if column in key_columns or column in {"source_id", "byte_offset"} or column in immutable:
                    continue
                old, new = f"{cls.TABLE}.{column}", f"EXCLUDED.{column}"
                if column in envelope:
                    updates.append(f"{column}=COALESCE({old},{new})")
                else:
                    # Never manufacture a mixed-version activity observation by filling NULLs
                    # from another snapshot. Unsupported fields in the accepted snapshot stay NULL.
                    value = new if cls is model.RequestProgressRow else f"COALESCE({new},{old})"
                    updates.append(f"{column}=CASE WHEN {accept} THEN {value} ELSE {old} END")
            sql = head + "DO UPDATE SET " + ", ".join(updates) + guard
        else:
            sql = head + ("DO UPDATE SET " + ", ".join(updates) if updates else "DO NOTHING")
        self._sql[cache_key] = cast(LiteralString, sql)
        return self._sql[cache_key]

    def write(self, rows: list[Row], source_id: int, ctx: FileContext) -> set[int]:
        """Upsert rows; return the session ids they touched."""
        touched: set[int] = set()
        grouped: dict[tuple[type[Row], tuple[str, ...]], list[tuple]] = {}
        for row in rows:
            if isinstance(row, SessionRow):
                self._write_session(row, ctx)
                touched.add(self.session_id(row.session))
                continue
            if isinstance(row, RecordTypeRow):
                self._write_record_type(row)
                continue
            out: dict[str, Any] = {}
            for name, value in row.columns().items():
                if name == "session":
                    sid = self.session_id(value)
                    touched.add(sid)
                    out[SESSION_REF_COLUMN.get(row.TABLE, "session_id")] = sid
                else:
                    out[name] = value
            if isinstance(row, MessageRow):
                text = clean_text(row.text)
                out["text"] = text
                out["content_sha256"] = out["text_sha256"] = hashlib.sha256(text.encode()).hexdigest()
                out["namespace"] = ctx.namespace
                out["profile"] = ctx.profile
            elif isinstance(row, ToolIoRow):
                for column, prefix in TOOL_IO_TEXT.items():
                    value = out.get(column)
                    if value is not None:
                        value = out[column] = clean_text(value)
                        raw = value.encode()
                        out[f"{prefix}_bytes"] = len(raw)
                        out[f"{prefix}_sha256"] = hashlib.sha256(raw).hexdigest()
                    else:
                        out[f"{prefix}_bytes"] = out[f"{prefix}_sha256"] = None
                out["namespace"] = ctx.namespace
                out["profile"] = ctx.profile
                if out.get("output_parts") is not None:   # a JSON list, not a Postgres array
                    out["output_parts"] = Jsonb(json.loads(clean_text(json.dumps(out["output_parts"], default=str))))
            elif isinstance(row, AttachmentRow):
                if out.get("text") is not None:
                    out["text"] = clean_text(out["text"])
                    out["text_sha256"] = hashlib.sha256(out["text"].encode()).hexdigest()
                out["namespace"] = ctx.namespace
            if isinstance(row, (model.RequestProgressRow, model.RequestRecoveryRow, model.RequestIncidentRow)):
                out["namespace"] = ctx.namespace
            if isinstance(row, ParseIssueRow) and out.get("detail"):
                out["detail"] = str(out["detail"])[:120]
            out["source_id"] = source_id
            columns = tuple(out.keys())
            grouped.setdefault((type(row), columns), []).append(tuple(adapt(out[c]) for c in columns))
        with self.conn.cursor() as cur:
            for (cls, columns), params in grouped.items():
                if cls is model.LlmCallRow and ctx.agent == "codex":
                    # A session losing a stand-in call needs a new rollup too.
                    ids = [p[columns.index("response_id")] for p in params]
                    cur.execute("SELECT session_id FROM ah.llm_call WHERE agent = 'codex' AND response_id = ANY(%s) "
                                "AND api = %s", (ids, model.CODEX_GUARDIAN_API))
                    touched.update(row[0] for row in cur.fetchall())
                cur.executemany(self._statement(cls, columns), params)
        return touched

    def _write_session(self, row: SessionRow, ctx: FileContext) -> None:
        sid = self.session_id(row.session)
        cols = {k: v for k, v in row.columns().items() if k not in {"session", "byte_offset"}}
        sets = ["is_stub = false", "namespace = COALESCE(namespace, %s)", "profile = COALESCE(profile, %s)",
                "machine = COALESCE(machine, %s)"]
        params: list[Any] = [ctx.namespace, ctx.profile, ctx.machine]
        for name, value in cols.items():
            if value is None:
                continue
            policy = type(row).POLICY.get(name, type(row).DEFAULT_POLICY)
            if policy == KEEP:
                sets.append(f"{name} = COALESCE({name}, %s)")
            elif policy == MAX:
                sets.append(f"{name} = GREATEST({name}, %s)")
            elif policy == MIN:
                sets.append(f"{name} = LEAST({name}, %s)")
            elif policy == OR:
                sets.append(f"{name} = (COALESCE({name}, false) OR %s)")
            else:
                sets.append(f"{name} = %s")
            params.append(adapt(value))
        params.append(sid)
        self.conn.execute(cast(LiteralString, f"UPDATE ah.session SET {', '.join(sets)} WHERE id = %s"), params)

    def _write_record_type(self, row: RecordTypeRow) -> None:
        self.conn.execute(
            "INSERT INTO ah.record_type_seen (agent, record_type, subtype, key_set, first_seen, last_seen, "
            "seen_count, cli_version) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (agent, record_type, subtype) DO UPDATE SET "
            "first_seen = LEAST(record_type_seen.first_seen, EXCLUDED.first_seen), "
            "last_seen = GREATEST(record_type_seen.last_seen, EXCLUDED.last_seen), "
            "seen_count = record_type_seen.seen_count + EXCLUDED.seen_count, "
            "key_set = COALESCE(EXCLUDED.key_set, record_type_seen.key_set), "
            "cli_version = COALESCE(EXCLUDED.cli_version, record_type_seen.cli_version)",
            (row.agent, row.record_type, row.subtype or "", row.key_set, row.ts, row.ts, row.count,
             row.cli_version),
        )


# --- parsing driver ----------------------------------------------------------------------------


def parser_for(agent: str, role: str | None = None) -> tuple[type, str]:
    if agent == "antigravity" and role == "antigravity_raw":
        from .parse_antigravity import PARSER_VERSION, AntigravityParser
        return AntigravityParser, PARSER_VERSION
    if agent == "opencode" and role in ("opencode_v2", "opencode_hooks"):
        from .parse_opencode import (
            HOOKS_PARSER_VERSION,
            PARSER_VERSION,
            OpenCodeHooksParser,
            OpenCodeParser,
        )
        if role == "opencode_hooks":
            return OpenCodeHooksParser, HOOKS_PARSER_VERSION
        return OpenCodeParser, PARSER_VERSION
    if model.claude_family(agent):
        from .parse_claude import ClaudeParser
        return ClaudeParser, model.PARSER_VERSION_CLAUDE
    if agent == "pi":
        from .parse_pi import ARTIFACT_PARSER_VERSION, PARSER_VERSION, PiArtifactParser, PiParser
        return (PiArtifactParser, ARTIFACT_PARSER_VERSION) if role == "pi_artifact" else (PiParser, PARSER_VERSION)
    from .parse_codex import CodexParser
    return CodexParser, model.PARSER_VERSION_CODEX


NUL_TAIL_LIMIT = 1024 * 1024


def nul_tail_bytes(path: Path, offset: int, observed: os.stat_result) -> int:
    """Classify only a bounded, stable, wholly NUL tail, without consuming or repairing it.

    Unknown, changed, mixed and ordinary unfinished JSON tails remain actionable lag. Checking
    the opened inode and the path again prevents a replacement from inheriting this observation.
    """
    length = observed.st_size - offset
    if not 0 < length <= NUL_TAIL_LIMIT:
        return 0
    def identity(st):
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    try:
        with path.open("rb") as handle:
            if identity(os.fstat(handle.fileno())) != identity(observed):
                return 0
            handle.seek(offset)
            tail = handle.read(length + 1)
            stable = identity(os.fstat(handle.fileno())) == identity(observed)
        stable = stable and identity(path.stat()) == identity(observed)
    except OSError:
        return 0
    return length if stable and len(tail) == length and not any(tail) else 0


def read_batches(path: Path, offset: int, line_base: int, *,
                 whole: bool = False) -> Iterator[list[tuple[bytes, LinePos]]]:
    """Complete lines from `offset` in bounded batches; `whole` reads them all as one batch."""
    with path.open("rb") as handle:
        handle.seek(offset)
        batch: list[tuple[bytes, LinePos]] = []
        size = 0
        line_number = line_base
        while True:
            raw = handle.readline()
            if not raw or not raw.endswith(b"\n"):
                break
            line_number += 1
            batch.append((raw, LinePos(offset, len(raw), line_number)))
            offset += len(raw)
            size += len(raw)
            if not whole and (len(batch) >= BATCH_LINES or size >= BATCH_BYTES):
                yield batch
                batch, size = [], 0
        if batch:
            yield batch


@dataclass
class RunStats:
    started: float = field(default_factory=time.time)
    files_seen: int = 0
    files_parsed: int = 0
    files_rewritten: int = 0
    files_tier_only: int = 0
    lines: int = 0
    bytes: int = 0
    rows: int = 0
    errors: int = 0
    lock_held: bool = False
    # The fixed label of a usage source that could not be read this pass (e.g. "litellm.connect"):
    # its usage stays unknown and the pass carries on.
    usage_fill_failed: str | None = None
    # (source id -> machine) a late host sidecar supplied this pass. Nothing is written per source: the end of
    # the pass applies them and fills the sessions in one transaction, so an interrupted pass loses nothing.
    machine_fills: dict[int, str] = field(default_factory=dict)


AGENT_PI = "pi"
# pi transcript roles whose rows the source owns outright, so a parser upgrade reparses them per file.
PI_REPARSE_ROLES = ("main", "subagent")
# (agent, role) of every source that owns its rows outright and is reparsed from zero on a parser
# upgrade instead of being refused: pi sessions and lanes, OpenCode native export and hooks files,
# Antigravity raw files.
REPARSE_ROLES = {(AGENT_PI, role) for role in PI_REPARSE_ROLES} | {("opencode", "opencode_v2"),
                                                                  ("opencode", "opencode_hooks"),
                                                                  ("antigravity", "antigravity_raw")}
# Roles whose parser folds the lines of a pass before interpreting them: each pass is read as one
# batch, and a parser that meets a record it has already interpreted sets `reparse`, which purges the
# source and parses the whole file again in one fold (parse_antigravity).
FOLD_ROLES = ("antigravity_raw",)
# parser_version of a legacy file a native capture superseded (OpenCode or Antigravity): it owns no rows.
OPENCODE_SUPERSEDED = "superseded"

OWNED_TABLES = ("message", "llm_call", "tool_call", "tool_op", "subagent_spawn", "pi_run_response", "hook_event", "compaction",
                "git_event", "artifact", "session_event", "rate_limit_sample", "cost_state", "turn", "parse_issue",
                "tool_io", "attachment", "file_touch", "session_continuation")


def process_source(conn: psycopg.Connection, writer: Writer, entry: SourceEntry,
                   existing: dict[str, Any] | None, stats: RunStats) -> None:
    """Index one source. Any failure is contained to this file: rolled back, recorded, skipped."""
    try:
        _process_source(conn, writer, entry, existing, stats)
    except Exception as exc:  # noqa: BLE001 - One bad file must never stop the run.
        conn.rollback()
        writer.session_ids.clear()
        stats.errors += 1
        try:
            row = conn.execute("SELECT id FROM ah.source_file WHERE rel_path = %s", (entry.rel_path,)).fetchone()
            if row:
                conn.execute(
                    "INSERT INTO ah.parse_issue (source_id, byte_offset, kind, detail) VALUES (%s,-1,'load_error',%s) "
                    "ON CONFLICT (source_id, byte_offset, kind) WHERE byte_offset = -1 OR kind = 'nul_tail' "
                    "DO UPDATE SET detail = EXCLUDED.detail, created_at = now()",
                    (row[0], f"{type(exc).__name__}:{getattr(exc, 'sqlstate', '') or ''}"))
                conn.execute("UPDATE ah.source_file SET status='error' WHERE id=%s", (row[0],))
            conn.commit()
        except psycopg.Error:
            conn.rollback()


def purge_source(conn: psycopg.Connection, source_id: int) -> None:
    """Delete every row this source owns and reset its bookkeeping (inside the caller's transaction)."""
    conn.execute("INSERT INTO ah.dirty_session (session_id) "
                 "SELECT DISTINCT session_id FROM ah.llm_call WHERE source_id = %s "
                 "UNION SELECT DISTINCT session_id FROM ah.message WHERE source_id = %s ON CONFLICT DO NOTHING",
                 (source_id, source_id))
    for table in OWNED_TABLES:
        conn.execute(f"DELETE FROM ah.{table} WHERE source_id = %s", (source_id,))
    conn.execute("UPDATE ah.source_file SET indexed_offset = 0, line_count = 0, checkpoint_start = 0, "
                 "checkpoint_sha256 = NULL, head_sha256 = NULL, parser_state = '{}', status = 'pending', "
                 "nul_tail_bytes = 0, rewrite_count = rewrite_count + 1 WHERE id = %s", (source_id,))


def _parser_state(conn: psycopg.Connection, existing: dict[str, Any]) -> dict[str, Any]:
    """The stored resume state of a source: the row's own value when the caller loaded it, else read now."""
    if "parser_state" in existing:
        return existing["parser_state"] or {}
    row = conn.execute("SELECT parser_state FROM ah.source_file WHERE id = %s", (existing["id"],)).fetchone()
    return (row[0] if row else None) or {}


def _process_source(conn: psycopg.Connection, writer: Writer, entry: SourceEntry,
                    existing: dict[str, Any] | None, stats: RunStats) -> None:
    if entry.role == "pi_progress":
        _process_progress_source(conn, writer, entry, stats)
        return
    if entry.role == "claude_subagent_meta":
        _process_subagent_meta_source(conn, writer, entry, existing, stats)
        return
    if entry.superseded:
        _process_superseded_source(conn, entry, existing, stats)
        return
    path = entry.path
    try:
        stat = path.stat()
    except OSError:
        return
    parser_cls, parser_version = parser_for(entry.agent, entry.role)
    ctx = FileContext(str(path), entry.rel_path, entry.namespace, entry.agent, entry.profile,
                      entry.machine, entry.role)
    tier_cols = (entry.tier, entry.hot is not None, entry.cold is not None, stat.st_size, stat.st_mtime_ns)

    if existing is None:
        source_id = _one_row(
            conn.execute(
                "INSERT INTO ah.source_file (rel_path, namespace, agent, profile, machine, file_role, logical_uid, "
                "tier, available_hot, available_cold, size_bytes, mtime_ns, parser_version) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (entry.rel_path, entry.namespace, entry.agent, entry.profile, entry.machine, entry.role,
                 entry.logical_uid, *tier_cols, parser_version),
            )
        )[0]
        conn.commit()
        offset, line_base, state = 0, 0, {}
    else:
        source_id = existing["id"]
        offset = existing["indexed_offset"]
        if existing.get("machine") is None and entry.host_sidecar is not None and entry.namespace_machine is None:
            _fill_machine(source_id, entry.machine, stats)
        if entry.role == "pi_artifact" and existing["parser_version"] == "6" and parser_version == "6-links1":
            # Additive metadata-only replay: PiArtifactParser emits no session/content rows. KEEP
            # fills only the previously unknown agent name, without replacing known evidence.
            offset = 0
        if existing["parser_version"] != parser_version and offset and (entry.agent, entry.role) in REPARSE_ROLES \
                and _readable_through(path, stat.st_size):
            # A pi session or lane file, or an OpenCode native file, owns all its rows: drop them and reparse from zero under the
            # new parser, as for a rewritten source. Session rows keep their identity. The whole file
            # is read first, so an unreadable source keeps its rows and is refused below instead.
            stats.files_rewritten += 1
            with conn.transaction():
                indexed_tiers = []
                if entry.agent == AGENT_PI and stat.st_size >= offset and prefix_verified(existing, path):
                    indexed_tiers = conn.execute(
                        "SELECT session_id, response_id, byte_offset, service_tier FROM ah.llm_call "
                        "WHERE source_id=%s AND agent='pi' AND byte_offset<%s AND service_tier IS NOT NULL",
                        (source_id, offset)).fetchall()
                purge_source(conn, source_id)
                conn.execute(
                    "INSERT INTO ah.parse_issue (source_id, byte_offset, kind, detail) VALUES (%s,-1,'parser_reparsed',%s) "
                    "ON CONFLICT (source_id, byte_offset, kind) WHERE byte_offset = -1 OR kind = 'nul_tail' "
                    "DO UPDATE SET detail = EXCLUDED.detail, created_at = now()",
                    (source_id, f"{existing['parser_version']}->{parser_version}"))
                if entry.agent == AGENT_PI:
                    # Commit the purge, replay and tier restoration together so a failed replay
                    # can retry with the same indexed evidence. Never restore parser runtime hints.
                    _parse_batches(conn, writer, path, ctx, source_id, stat, tier_cols, parser_cls, parser_version,
                                   0, 0, {}, stats, commit=False)
                    if indexed_tiers:
                        if not prefix_verified(existing, path):
                            raise OSError("indexed prefix changed during pi parser replay")
                        conn.execute(
                            "UPDATE ah.llm_call AS c SET service_tier = prior.tier "
                            "FROM unnest(%s::bigint[], %s::text[], %s::bigint[], %s::text[]) "
                            "AS prior(session_id, response_id, byte_offset, tier) "
                            "WHERE c.agent='pi' AND c.source_id=%s AND c.session_id=prior.session_id "
                            "AND c.response_id=prior.response_id AND c.byte_offset=prior.byte_offset "
                            "AND c.service_tier IS DISTINCT FROM prior.tier",
                            (*map(list, zip(*indexed_tiers)), source_id))
            conn.commit()
            if entry.agent == AGENT_PI:
                return
            offset = 0
            existing = {**existing, "indexed_offset": 0, "parser_version": parser_version, "status": "pending"}
        if existing["parser_version"] != parser_version and offset:
            # Reparsing in place cannot correct DO NOTHING / KEEP rows: a parser upgrade needs
            # `agent-history rebuild`. Refuse, loudly, rather than mix parser versions.
            conn.execute(
                "INSERT INTO ah.parse_issue (source_id, byte_offset, kind, detail) VALUES (%s,-1,'parser_upgraded',%s) "
                "ON CONFLICT (source_id, byte_offset, kind) WHERE byte_offset = -1 OR kind = 'nul_tail' DO NOTHING",
                (source_id, f"{existing['parser_version']}->{parser_version}"))
            conn.execute("UPDATE ah.source_file SET status='error' WHERE id=%s", (source_id,))
            conn.commit()
            stats.errors += 1
            return
        if (
            entry.agent == "opencode"
            and entry.role == "opencode_hooks"
            and entry.skip_nested_calls
            and offset
        ):
            hooks_skip = (
                existing["hooks_skip_nested"]
                if "hooks_skip_nested" in existing
                else bool(_parser_state(conn, existing).get("skip_nested_calls"))
            )
            if not hooks_skip and _readable_through(path, stat.st_size):
                # A covering .v2.jsonl export arrived after this hooks file was indexed: purge
                # duplicate hooks inner calls and reparse from byte 0 while preserving contexts.
                stats.files_rewritten += 1
                with conn.transaction():
                    purge_source(conn, source_id)
                    _parse_batches(
                        conn, writer, path, ctx, source_id, stat, tier_cols,
                        parser_cls, parser_version, 0, 0, {}, stats,
                        commit=False, skip_nested_calls=True,
                    )
                conn.commit()
                return
        unchanged = (existing["parser_version"] == parser_version and stat.st_size == offset and existing["status"] == "indexed"
                     and existing["mtime_ns"] == stat.st_mtime_ns and existing["tier"] == entry.tier
                     and existing.get("available_hot") == (entry.hot is not None)
                     and existing.get("available_cold") == (entry.cold is not None))
        if unchanged:
            return
        if offset and stat.st_size >= offset and prefix_verified(existing, path):
            if stat.st_size == offset:
                conn.execute(
                    "UPDATE ah.source_file SET tier=%s, available_hot=%s, available_cold=%s, size_bytes=%s, "
                    "mtime_ns=%s, nul_tail_bytes=0, status='indexed' WHERE id=%s", (*tier_cols, source_id))
                conn.commit()
                stats.files_tier_only += 1
                return
            line_base, state = existing["line_count"], _parser_state(conn, existing)
        else:
            # Rewritten or truncated: drop what this source contributed and reparse from zero.
            if offset:
                stats.files_rewritten += 1
                with conn.transaction():
                    purge_source(conn, source_id)
                    conn.execute(
                        "INSERT INTO ah.parse_issue (source_id, byte_offset, kind, detail) VALUES (%s,-1,'source_rewritten',%s) "
                        "ON CONFLICT (source_id, byte_offset, kind) WHERE byte_offset = -1 OR kind = 'nul_tail' "
                        "DO UPDATE SET detail = EXCLUDED.detail, created_at = now()",
                        (source_id, f"size={stat.st_size} offset={offset}"))
                conn.commit()
            offset, line_base, state = 0, 0, {}

    _parse_batches(conn, writer, path, ctx, source_id, stat, tier_cols, parser_cls, parser_version,
                   offset, line_base, state, stats, skip_nested_calls=entry.skip_nested_calls)


def _fill_machine(source_id: int, machine: str | None, stats: RunStats) -> None:
    """A host sidecar that appeared after the source was indexed: record its machine for the end of the pass
    (_apply_machine_fills). Nothing is written here, so a pass interrupted before the end leaves the source
    machine NULL and the next pass records it again. No reparse."""
    if machine is not None:
        stats.machine_fills[source_id] = machine


def _apply_machine_fills(conn: psycopg.Connection, stats: RunStats) -> None:
    """One transaction: set the recorded machines on their sources, only where NULL, then fill the sessions
    they feed (a per-source session update seq-scanned the unindexed source_id of the big tables)."""
    if not stats.machine_fills:
        return
    ids = list(stats.machine_fills)
    with conn.transaction():
        cur = conn.execute(
            "UPDATE ah.source_file sf SET machine = v.machine "
            "FROM unnest(%s::bigint[], %s::text[]) AS v(id, machine) WHERE sf.id = v.id AND sf.machine IS NULL",
            (ids, [stats.machine_fills[i] for i in ids]))
        if cur.rowcount:
            _fill_session_machines(conn)
    stats.machine_fills.clear()


def _fill_session_machines(conn: psycopg.Connection) -> int:
    """One set-based statement: a session without a machine takes the machine of the sources feeding it, only
    when every machine-bearing source agrees on one. A set machine is never replaced."""
    with conn.transaction():
        cur = conn.execute(
            "UPDATE ah.session s SET machine = f.machine FROM ("
            "SELECT u.session_id, min(sf.machine) AS machine FROM ("
            "SELECT DISTINCT session_id, source_id FROM ah.message "
            "UNION SELECT DISTINCT session_id, source_id FROM ah.llm_call "
            "UNION SELECT DISTINCT session_id, source_id FROM ah.session_event "
            "UNION SELECT DISTINCT session_id, source_id FROM ah.turn) u "
            "JOIN ah.source_file sf ON sf.id = u.source_id AND sf.machine IS NOT NULL "
            "GROUP BY u.session_id HAVING count(DISTINCT sf.machine) = 1) f "
            "WHERE s.id = f.session_id AND s.machine IS NULL")
        return cur.rowcount


# Rows of a superseded line are deleted from these tables. Turn and spawn rows merge across lines and
# stay: a spawn's completion arrives on a later line but carries the launch line's offset.
RETRACT_TABLES = tuple(t for t in OWNED_TABLES if t not in ("turn", "subagent_spawn"))


def apply_retractions(rows: list[Row]) -> tuple[list[Row], list[int]]:
    """Drop the rows a later RetractRow supersedes and return the line offsets to delete as well."""
    if not any(isinstance(row, model.RetractRow) for row in rows):
        return rows, []
    kept: list[Row] = []
    offsets: list[int] = []
    keep_types = (SessionRow, model.TurnRow, model.SubagentSpawnRow, RecordTypeRow)
    for row in rows:
        if isinstance(row, model.RetractRow):
            offsets.append(row.byte_offset)
            kept = [r for r in kept if isinstance(r, keep_types) or getattr(r, "byte_offset", None) != row.byte_offset]
        else:
            kept.append(row)
    return kept, offsets


def retract_lines(conn: psycopg.Connection, source_id: int, offsets: list[int]) -> None:
    """Delete what this source wrote from superseded lines (inside the caller's transaction)."""
    conn.execute("INSERT INTO ah.dirty_session (session_id) SELECT DISTINCT session_id FROM ah.message "
                 "WHERE source_id = %s AND byte_offset = ANY(%s) ON CONFLICT DO NOTHING", (source_id, offsets))
    for table in RETRACT_TABLES:
        conn.execute(f"DELETE FROM ah.{table} WHERE source_id = %s AND byte_offset = ANY(%s)", (source_id, offsets))


def _supersede(conn: psycopg.Connection, source_id: int, prior_version: str | None,
               tier_cols: tuple[Any, ...], stats: RunStats) -> None:
    """Inside the caller's transaction: drop what a superseded legacy file owns and record it read."""
    if prior_version != OPENCODE_SUPERSEDED:
        purge_source(conn, source_id)
        stats.files_rewritten += 1
    conn.execute(
        "UPDATE ah.source_file SET tier=%s, available_hot=%s, available_cold=%s, size_bytes=%s, mtime_ns=%s, "
        "indexed_offset=%s, line_count=0, checkpoint_start=0, checkpoint_sha256=NULL, head_sha256=NULL, "
        "parser_version=%s, parser_state='{}', status='indexed', nul_tail_bytes=0, indexed_at=now() WHERE id=%s",
        (*tier_cols, tier_cols[3], OPENCODE_SUPERSEDED, source_id))


def _process_superseded_source(conn: psycopg.Connection, entry: SourceEntry, existing: dict[str, Any] | None,
                               stats: RunStats) -> None:
    """A legacy file whose session has a native capture (OpenCode or Antigravity): it owns no rows and parses nothing.

    Rows it contributed under an earlier run are purged once; its `source_file.parser_version` records that.
    Later passes only refresh its size and tier, so it never shows as lag or as a missing source.
    """
    try:
        stat = entry.path.stat()
    except OSError:
        return
    tier_cols = (entry.tier, entry.hot is not None, entry.cold is not None, stat.st_size, stat.st_mtime_ns)
    if (existing is not None and existing["parser_version"] == OPENCODE_SUPERSEDED and existing["status"] == "indexed"
            and existing["indexed_offset"] == stat.st_size and existing["mtime_ns"] == stat.st_mtime_ns
            and existing["tier"] == entry.tier and existing.get("available_hot") == (entry.hot is not None)
            and existing.get("available_cold") == (entry.cold is not None)):
        return
    with conn.transaction():
        if existing is None:
            source_id = _one_row(
                conn.execute(
                    "INSERT INTO ah.source_file (rel_path, namespace, agent, profile, machine, file_role, logical_uid, "
                    "tier, available_hot, available_cold, size_bytes, mtime_ns, parser_version) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                    (entry.rel_path, entry.namespace, entry.agent, entry.profile, entry.machine, entry.role,
                     entry.logical_uid, *tier_cols, OPENCODE_SUPERSEDED))
            )[0]
            prior = OPENCODE_SUPERSEDED
        else:
            source_id, prior = existing["id"], existing["parser_version"]
        _supersede(conn, source_id, prior, tier_cols, stats)
    conn.commit()
    stats.files_tier_only += 1


def _parse_batches(conn: psycopg.Connection, writer: Writer, path: Path, ctx: FileContext, source_id: int,
                   stat: os.stat_result, tier_cols: tuple[Any, ...], parser_cls, parser_version: str,
                   offset: int, line_base: int, state: dict[str, Any], stats: RunStats, *,
                   commit: bool = True, skip_nested_calls: bool = False) -> None:
    """Parse `path` from `offset` and write each batch; `commit=False` keeps the caller's transaction."""
    if ctx.agent == "opencode" and ctx.file_role == "opencode_hooks":
        parser = parser_cls(ctx, dict(state), skip_nested_calls=skip_nested_calls)
    else:
        parser = parser_cls(ctx, dict(state))
    consumed = offset
    stats.files_parsed += 1
    for batch in read_batches(path, offset, line_base, whole=ctx.file_role in FOLD_ROLES):
        rows: list[Row] = []
        for raw, pos in batch:
            try:
                record = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                rows.append(ParseIssueRow(byte_offset=pos.byte_offset, kind="json_error", line_number=pos.line_number))
                continue
            if not isinstance(record, dict):
                rows.append(ParseIssueRow(byte_offset=pos.byte_offset, kind="not_object", line_number=pos.line_number))
                continue
            try:
                rows.extend(parser.line(record, pos))
            except Exception as exc:  # noqa: BLE001 - Parser bug on one record must not stop the file.
                rows.append(ParseIssueRow(byte_offset=pos.byte_offset, kind="parser_exception",
                                          line_number=pos.line_number, detail=type(exc).__name__))
        rows.extend(parser.flush())
        if offset and getattr(parser, "reparse", False):
            # A record this source already interpreted came again: nothing of this pass is written.
            # Purge the source and parse the whole file again, in one transaction, so readers see
            # the old rows or the new ones. purge_source counts it in rewrite_count; agy rewrites
            # steps as a matter of course, so it is not a parse issue.
            stats.files_parsed -= 1
            stats.files_rewritten += 1
            with conn.transaction():
                purge_source(conn, source_id)
                _parse_batches(conn, writer, path, ctx, source_id, stat, tier_cols, parser_cls, parser_version,
                               0, 0, {}, stats, commit=False, skip_nested_calls=skip_nested_calls)
            if commit:
                conn.commit()
            return
        rows, retracted = apply_retractions(rows)
        last = batch[-1][1]
        end = last.byte_offset + last.byte_length
        new_state = json.loads(json.dumps(parser.state(), default=str))
        start, tail, head = checkpoints(path, end)
        with conn.transaction():
            if retracted:
                retract_lines(conn, source_id, retracted)
            touched = writer.write(rows, source_id, ctx)
            if touched:
                with conn.cursor() as cur:
                    cur.executemany("INSERT INTO ah.dirty_session (session_id) VALUES (%s) ON CONFLICT DO NOTHING",
                                    [(sid,) for sid in touched])
            conn.execute(
                "UPDATE ah.source_file SET tier=%s, available_hot=%s, available_cold=%s, size_bytes=%s, "
                "mtime_ns=%s, indexed_offset=%s, line_count=%s, checkpoint_start=%s, checkpoint_sha256=%s, "
                "head_sha256=%s, parser_version=%s, parser_state=%s, status=%s, nul_tail_bytes=0, indexed_at=now() WHERE id=%s",
                (*tier_cols, end, last.line_number, start, tail, head, parser_version,
                 Jsonb(new_state), "indexed" if end >= stat.st_size else "partial", source_id))
        if commit:
            conn.commit()
        stats.lines += len(batch)
        stats.bytes += end - batch[0][1].byte_offset
        stats.rows += len(rows)
        consumed = end
    # No complete line still constitutes a source observation. Keep archive availability fresh,
    # but never advance parser state, offsets or indexed_at without indexing a complete record.
    nul_bytes = nul_tail_bytes(path, consumed, stat)
    with conn.transaction():
        conn.execute(
            "UPDATE ah.source_file SET tier=%s, available_hot=%s, available_cold=%s, size_bytes=%s, "
            "mtime_ns=%s, nul_tail_bytes=%s, status=%s WHERE id=%s AND "
            "(tier,available_hot,available_cold,size_bytes,mtime_ns,nul_tail_bytes,status) "
            "IS DISTINCT FROM (%s,%s,%s,%s,%s,%s,%s)",
            (*tier_cols, nul_bytes, "indexed" if consumed >= stat.st_size else "partial", source_id,
             *tier_cols, nul_bytes, "indexed" if consumed >= stat.st_size else "partial"))
        if nul_bytes:
            conn.execute(
                "INSERT INTO ah.parse_issue (source_id,byte_offset,kind,detail) VALUES (%s,%s,'nul_tail',%s) "
                "ON CONFLICT (source_id,byte_offset,kind) WHERE byte_offset=-1 OR kind='nul_tail' "
                "DO UPDATE SET detail=EXCLUDED.detail,created_at=now() "
                "WHERE ah.parse_issue.detail IS DISTINCT FROM EXCLUDED.detail",
                (source_id, consumed, f"bytes={nul_bytes}"))
    if commit:
        conn.commit()
    if offset == 0 and stat.st_size == 0:
        conn.execute("UPDATE ah.source_file SET status='indexed', parser_version=%s, indexed_at=now() WHERE id=%s",
                     (parser_version, source_id))
        if commit:
            conn.commit()


def _process_progress_source(conn: psycopg.Connection, writer: Writer, entry: SourceEntry, stats: RunStats) -> None:
    """Bounded, no-follow replacement ingestion. Never purge earlier requests on file replacement.

    Checkpoint freshness is not model/transport activity or process liveness. Lost checkpoints do
    not delete observed history. Archive delivery is external: only explicitly supplied files are
    read, never a lookup in a different home. The source hash describes the exact opened snapshot.
    """
    import stat as stat_module

    from .parse_pi import PROGRESS_PARSER_VERSION, progress_row
    try:
        fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            if not stat_module.S_ISREG(before.st_mode) or before.st_size > 32768:
                return
            raw = handle.read(32769)
            after = os.fstat(handle.fileno())
        if len(raw) > 32768 or (before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_ino, after.st_size, after.st_mtime_ns):
            return
        data = json.loads(raw)
    except (OSError, ValueError, UnicodeDecodeError):
        return
    session = SessionKey("pi", entry.logical_uid or "")
    row = progress_row(data, session, LinePos(0, len(raw), 1))
    if row is None:
        return
    ctx = FileContext(str(entry.path), entry.rel_path, entry.namespace, entry.agent, entry.profile,
                      entry.machine, entry.role)
    with conn.transaction():
        source_id = _one_row(
            conn.execute(
                "INSERT INTO ah.source_file (rel_path, namespace, agent, profile, machine, file_role, logical_uid, "
                "tier, available_hot, available_cold, size_bytes, mtime_ns, parser_version, indexed_offset, "
                "line_count, head_sha256, status, indexed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,'indexed',now()) "
                "ON CONFLICT (rel_path) DO UPDATE SET size_bytes=EXCLUDED.size_bytes, mtime_ns=EXCLUDED.mtime_ns, "
                "head_sha256=EXCLUDED.head_sha256, indexed_offset=EXCLUDED.indexed_offset, indexed_at=now(), "
                "tier=EXCLUDED.tier, available_hot=EXCLUDED.available_hot, available_cold=EXCLUDED.available_cold, "
                "status='indexed' RETURNING id",
                (entry.rel_path, entry.namespace, entry.agent, entry.profile, entry.machine, entry.role,
                 entry.logical_uid, entry.tier, entry.hot is not None, entry.cold is not None, len(raw), after.st_mtime_ns,
                 PROGRESS_PARSER_VERSION, len(raw), hashlib.sha256(raw).hexdigest()))
        )[0]
        touched = writer.write([row], source_id, ctx)
        for sid in touched:
            # A checkpoint can precede the session file. Identify its stub without fabricating
            # any first/last event or human activity timestamp.
            conn.execute("UPDATE ah.session SET namespace=COALESCE(namespace,%s), profile=COALESCE(profile,%s), "
                         "machine=COALESCE(machine,%s) WHERE id=%s", (entry.namespace, entry.profile, entry.machine, sid))
            conn.execute("INSERT INTO ah.dirty_session (session_id) VALUES (%s) ON CONFLICT DO NOTHING", (sid,))
    conn.commit()
    stats.files_parsed += 1
    stats.lines += 1
    stats.bytes += len(raw)
    stats.rows += 1


SUBAGENT_META_PARSER_VERSION = "1"
SUBAGENT_META_MAX_BYTES = 65536
SUBAGENT_META_COLUMNS = ("agent_type", "model", "picked_effort_model", "effort", "spawn_depth", "request_shape",
                         "request_non_interactive", "workflow_phase", "tool_use_id", "parent_agent_id", "finished",
                         "stopped_by_user", "launched_with_defaults", "is_fork", "unknown_keys")


def _process_subagent_meta_source(conn: psycopg.Connection, writer: Writer, entry: SourceEntry,
                                  existing: dict[str, Any] | None, stats: RunStats) -> None:
    """A Claude subagent sidecar is a whole-file snapshot the harness rewrites in place: an
    unchanged file is skipped on its stat alone, and a changed one replaces its session's row.
    spawnDepth is also copied to the session; no other session column is touched."""
    import stat as stat_module

    from .parse_claude import subagent_meta
    try:
        current = entry.path.stat()
    except OSError:
        return
    if (existing and existing["status"] == "indexed" and existing["parser_version"] == SUBAGENT_META_PARSER_VERSION
            and existing["mtime_ns"] == current.st_mtime_ns and existing["indexed_offset"] == current.st_size
            and (existing["tier"], existing["available_hot"], existing["available_cold"])
            == (entry.tier, entry.hot is not None, entry.cold is not None)):
        return  # a tier move or a lost copy re-reads the file, refreshing its source_file row
    try:
        fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(handle.fileno())
            if not stat_module.S_ISREG(before.st_mode) or before.st_size > SUBAGENT_META_MAX_BYTES:
                return
            raw = handle.read(SUBAGENT_META_MAX_BYTES + 1)
            after = os.fstat(handle.fileno())
        if len(raw) > SUBAGENT_META_MAX_BYTES or (before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_ino, after.st_size, after.st_mtime_ns):
            return  # mid-rewrite: the next pass reads the settled file
        row = subagent_meta(json.loads(raw))
    except (OSError, ValueError, UnicodeDecodeError):
        return
    session_uid, _, agent_id = (entry.logical_uid or "").partition("/")
    if row is None or not session_uid or not agent_id:
        return
    with conn.transaction():
        source_id = _one_row(
            conn.execute(
                "INSERT INTO ah.source_file (rel_path, namespace, agent, profile, machine, file_role, logical_uid, "
                "tier, available_hot, available_cold, size_bytes, mtime_ns, parser_version, indexed_offset, "
                "line_count, head_sha256, status, indexed_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,'indexed',now()) "
                "ON CONFLICT (rel_path) DO UPDATE SET size_bytes=EXCLUDED.size_bytes, mtime_ns=EXCLUDED.mtime_ns, "
                "head_sha256=EXCLUDED.head_sha256, indexed_offset=EXCLUDED.indexed_offset, indexed_at=now(), "
                "parser_version=EXCLUDED.parser_version, tier=EXCLUDED.tier, available_hot=EXCLUDED.available_hot, "
                "available_cold=EXCLUDED.available_cold, status='indexed' RETURNING id",
                (entry.rel_path, entry.namespace, entry.agent, entry.profile, entry.machine, entry.role,
                 entry.logical_uid, entry.tier, entry.hot is not None, entry.cold is not None, len(raw), after.st_mtime_ns,
                 SUBAGENT_META_PARSER_VERSION, len(raw), hashlib.sha256(raw).hexdigest()))
        )[0]
        sid = writer.session_id(SessionKey(entry.agent, session_uid, agent_id))
        values = [row[c] for c in SUBAGENT_META_COLUMNS]
        conn.execute(
            f"INSERT INTO ah.subagent_meta (session_id, source_id, namespace, {', '.join(SUBAGENT_META_COLUMNS)}) "
            f"VALUES (%s, %s, %s, {', '.join(['%s'] * len(SUBAGENT_META_COLUMNS))}) "
            "ON CONFLICT (session_id) DO UPDATE SET source_id = EXCLUDED.source_id, namespace = EXCLUDED.namespace, "
            + ", ".join(f"{c} = EXCLUDED.{c}" for c in SUBAGENT_META_COLUMNS) + ", observed_at = now()",
            (sid, source_id, entry.namespace, *values))
        # A sidecar can precede its transcript: identify the stub without fabricating activity.
        conn.execute("UPDATE ah.session SET namespace=COALESCE(namespace,%s), profile=COALESCE(profile,%s), "
                     "machine=COALESCE(machine,%s), spawn_depth=COALESCE(%s, spawn_depth) WHERE id=%s",
                     (entry.namespace, entry.profile, entry.machine, row["spawn_depth"], sid))
        conn.execute("INSERT INTO ah.dirty_session (session_id) VALUES (%s) ON CONFLICT DO NOTHING", (sid,))
    conn.commit()
    stats.files_parsed += 1
    stats.lines += 1
    stats.bytes += len(raw)
    stats.rows += 1


# --- post passes -------------------------------------------------------------------------------


LINK_SQL: list[LiteralString] = [
    # Claude-family subagents (claude, opencode, antigravity; parent and child share the agent): root = the main session with the same sessionId; parent = the session
    # that spawned it (nested agents), else the main session. Runs over every unresolved row so a
    # parent that arrives in a later run still links its children.
    """
    UPDATE ah.session c SET root_session_id = p.id, parent_session_id = COALESCE(c.parent_session_id, p.id)
    FROM ah.session p
    WHERE c.agent IN ('claude', 'opencode', 'antigravity') AND c.agent_id <> '' AND c.root_session_id IS NULL
      AND p.agent = c.agent AND p.session_uid = c.session_uid AND p.agent_id = ''
    """,
    # Codex: parent by thread id, root by root session uid.
    """
    UPDATE ah.session c SET parent_session_id = p.id
    FROM ah.session p
    WHERE c.agent = 'codex' AND c.parent_session_id IS NULL AND c.parent_session_uid IS NOT NULL
      AND p.agent = 'codex' AND p.session_uid = c.parent_session_uid AND p.agent_id = ''
    """,
    """
    UPDATE ah.session c SET root_session_id = r.id
    FROM ah.session r
    WHERE c.agent = 'codex' AND c.root_session_id IS NULL AND c.root_session_uid IS NOT NULL
      AND c.root_session_uid <> c.session_uid
      AND r.agent = 'codex' AND r.session_uid = c.root_session_uid AND r.agent_id = ''
    """,
    # Top-level sessions are their own root.
    """
    UPDATE ah.session c SET root_session_id = c.id
    FROM ah.dirty_now d
    WHERE c.id = d.session_id AND c.root_session_id IS NULL AND NOT c.is_subagent
      AND c.parent_session_uid IS NULL AND (c.root_session_uid IS NULL OR c.root_session_uid = c.session_uid)
    """,
    # Spawns -> child sessions: exact ids first (Claude agentId, Codex child thread id), then the
    # Codex parent-thread + agent_path suffix rule.
    """
    UPDATE ah.subagent_spawn s SET child_session_id = c.id
    FROM ah.session c
    WHERE s.child_session_id IS NULL AND s.agent IN ('claude', 'opencode', 'antigravity') AND s.child_agent_id IS NOT NULL
      AND c.agent = s.agent AND c.session_uid = s.child_session_uid AND c.agent_id = s.child_agent_id
    """,
    """
    UPDATE ah.subagent_spawn s SET child_session_id = c.id
    FROM ah.session c
    WHERE s.child_session_id IS NULL AND s.agent = 'codex' AND s.child_session_uid IS NOT NULL
      AND c.agent = 'codex' AND c.session_uid = s.child_session_uid AND c.agent_id = ''
    """,
    # OpenCode native and Antigravity raw: the subagent call names its child session, which names the
    # spawning session as its parent. Requiring both keeps a Claude-shaped spawn (child_session_uid =
    # its own session) from ever linking to a session.
    """
    UPDATE ah.subagent_spawn s SET child_session_id = c.id
    FROM ah.session p, ah.session c
    WHERE s.child_session_id IS NULL AND s.agent IN ('opencode', 'antigravity') AND s.child_agent_id IS NULL
      AND s.child_session_uid IS NOT NULL AND p.id = s.parent_session_id
      AND c.agent = s.agent AND c.session_uid = s.child_session_uid AND c.agent_id = ''
      AND c.parent_session_uid = p.session_uid
    """,
    """
    UPDATE ah.subagent_spawn s SET child_session_id = c.id
    FROM ah.session p, ah.session c
    WHERE s.child_session_id IS NULL AND s.agent = 'codex' AND s.child_task_name IS NOT NULL
      AND p.id = s.parent_session_id
      AND c.agent = 'codex' AND c.parent_session_uid = p.session_uid
      AND c.agent_path LIKE '%%/' || s.child_task_name
    """,
    # pi: a spawn names its child by "<run dir>/run-<i>", the tail of the child's agent_path.
    """
    UPDATE ah.subagent_spawn s SET child_session_id = c.id
    FROM ah.session p, ah.session c
    WHERE s.child_session_id IS NULL AND s.agent = 'pi' AND s.child_task_name IS NOT NULL
      AND p.id = s.parent_session_id
      AND c.agent = 'pi' AND c.parent_session_id = p.id
      AND c.agent_path = COALESCE(p.agent_path, p.session_uid) || '/' || s.child_task_name
    """,
    # Pi artifact copies pair run id with the child's API response id. The response is indexed
    # only in the real child session, so this is an exact link even when notifications truncate
    # the child path. A run mapping to multiple children or conflicting agent files is ignored.
    """
    UPDATE ah.subagent_spawn s SET child_session_id = m.child_id,
           requested_type = COALESCE(s.requested_type, m.agent_type),
           requested_type_source = CASE WHEN s.requested_type IS NULL AND m.agent_type IS NOT NULL
                                        THEN 'explicit' ELSE s.requested_type_source END
    FROM pi_pending_match m JOIN ah.session c ON c.id = m.child_id
    WHERE s.agent = 'pi' AND s.parent_session_id = c.parent_session_id
      AND (s.workflow_id = m.run_id OR s.spawn_uid = m.run_id)
      AND (s.child_session_id IS NULL OR s.child_session_id = m.child_id)
      AND (s.requested_type IS NULL OR m.agent_type IS NULL OR s.requested_type = m.agent_type)
      AND (s.child_session_id IS NULL OR (s.requested_type IS NULL AND m.agent_type IS NOT NULL))
    """,
    # An artifact can identify a completed child even when no launch notification survived in
    # the parent JSONL. Preserve that evidence as one spawn keyed by the recorded run id, with no
    # invented launch timestamp; direct launch rows above always win when present.
    """
    INSERT INTO ah.subagent_spawn (agent, spawn_uid, parent_session_id, child_session_id,
                                   requested_type, requested_type_source, workflow_id,
                                   launch_status, source_id, byte_offset)
    SELECT 'pi', m.run_id, c.parent_session_id, m.child_id, m.agent_type,
           CASE WHEN m.agent_type IS NOT NULL THEN 'explicit' END, m.run_id,
           'launched', m.origin[1], m.origin[2]
    FROM pi_pending_match m JOIN ah.session c ON c.id = m.child_id
    WHERE c.parent_session_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM ah.subagent_spawn s WHERE s.agent = 'pi'
          AND s.parent_session_id = c.parent_session_id
          AND (s.workflow_id = m.run_id OR s.spawn_uid = m.run_id))
    ON CONFLICT (agent, spawn_uid) DO NOTHING
    """,
    # A child learns its spawning call and its real parent (nested Claude agents) from the spawn.
    """
    UPDATE ah.session c SET parent_call_uid = COALESCE(c.parent_call_uid, s.spawn_uid),
           agent_type = COALESCE(c.agent_type, s.requested_type),
           agent_type_source = CASE WHEN c.agent_type IS NOT NULL AND c.agent_type = s.requested_type
                                      THEN COALESCE(c.agent_type_source, s.requested_type_source, 'explicit')
                                    WHEN c.agent_type IS NOT NULL THEN COALESCE(c.agent_type_source, 'explicit')
                                    WHEN s.requested_type IS NOT NULL THEN COALESCE(s.requested_type_source, 'explicit')
                                    ELSE c.agent_type_source END,
           parent_session_id = s.parent_session_id
    FROM ah.subagent_spawn s
    WHERE s.child_session_id = c.id
      AND (c.agent <> 'pi' OR c.parent_session_id = s.parent_session_id)
      AND (s.spawn_uid = c.parent_call_uid OR
           (c.parent_call_uid IS NULL AND
            (SELECT count(*) FROM ah.subagent_spawn o WHERE o.child_session_id = c.id) = 1))
      AND (c.parent_call_uid IS NULL OR c.parent_session_id IS DISTINCT FROM s.parent_session_id
           OR (c.agent_type IS NULL AND s.requested_type IS NOT NULL)
           OR (c.agent_type IS NOT NULL AND c.agent_type_source IS NULL))
    """,
    # Some harnesses report the same child in more than one spawn result without preserving a
    # parent call id. A unanimous linked request is still evidence; conflicting requests are not.
    """
    WITH agreed AS (
        SELECT child_session_id, min(requested_type) AS agent_type,
               min(requested_type_source) AS agent_type_source
        FROM ah.subagent_spawn
        WHERE child_session_id IS NOT NULL
        GROUP BY child_session_id
        HAVING bool_and(requested_type IS NOT NULL AND requested_type_source IS NOT NULL)
           AND count(DISTINCT requested_type) = 1 AND count(DISTINCT requested_type_source) = 1
    )
    UPDATE ah.session c SET agent_type = a.agent_type, agent_type_source = a.agent_type_source
    FROM agreed a WHERE c.id = a.child_session_id AND c.is_subagent AND c.agent_type IS NULL
    """,
    # A later spawn result can name the same child. Only a single request preceding the child's
    # first source event is causally eligible; never choose among competing earlier requests.
    """
    WITH eligible AS (
        SELECT c.id AS child_id, min(s.requested_type) AS agent_type,
               min(s.requested_type_source) AS agent_type_source
        FROM ah.session c JOIN ah.subagent_spawn s ON s.child_session_id = c.id
        WHERE c.is_subagent AND c.agent_type IS NULL AND c.first_event_at IS NOT NULL
          AND s.spawned_at <= c.first_event_at
        GROUP BY c.id HAVING count(*) = 1
           AND bool_and(s.requested_type IS NOT NULL AND s.requested_type_source IS NOT NULL)
    )
    UPDATE ah.session c SET agent_type = e.agent_type, agent_type_source = e.agent_type_source
    FROM eligible e WHERE c.id = e.child_id AND c.agent_type IS NULL
    """,
    # Depth from the resolved parent chain (bounded: agent trees are shallow).
    """
    WITH RECURSIVE chain AS (
        SELECT c.id, c.parent_session_id, 1 AS depth FROM ah.session c
        WHERE c.agent <> 'pi' AND c.parent_session_id IS NOT NULL AND c.spawn_depth IS NULL
          AND NOT (c.agent IN ('opencode', 'antigravity') AND c.agent_id = '' AND c.is_subagent)
        UNION ALL
        SELECT chain.id, p.parent_session_id, chain.depth + 1 FROM chain JOIN ah.session p ON p.id = chain.parent_session_id
        WHERE p.parent_session_id IS NOT NULL AND p.parent_session_id <> p.id AND chain.depth < 16
    )
    UPDATE ah.session s SET spawn_depth = d.depth
    FROM (SELECT id, max(depth) AS depth FROM chain GROUP BY id) d WHERE s.id = d.id
    """,
]

# Set once a pass has covered every pi child. Rename it when the lineage rules change.
PI_LINEAGE_MARKER = "pi_lineage_converged_v1"


def _select_pi_lineage(conn: psycopg.Connection) -> bool:
    """Fill `pi_lineage_now` with the pi sessions whose own links this pass must resolve again.

    A changed session can be the parent that a child's header names, or can alter the match of any
    child that has no header parent and so relies on recorded paths. A top-level session that no
    longer continues another run also counts: withdrawing a run does not mark it dirty, yet its
    descendants still carry the run's root. Returns False when there is nothing to resolve.
    """
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS pi_lineage_now (session_id bigint PRIMARY KEY) ON COMMIT DELETE ROWS")
    conn.execute("DELETE FROM pi_lineage_now")
    if conn.execute("SELECT 1 FROM ah.meta WHERE key = %s", (PI_LINEAGE_MARKER,)).fetchone() is None:
        conn.execute("INSERT INTO pi_lineage_now SELECT id FROM ah.session WHERE agent='pi' AND is_subagent AND NOT is_stub")
        conn.execute("INSERT INTO ah.meta (key, value) VALUES (%s, now()::text)", (PI_LINEAGE_MARKER,))
    else:
        conn.execute("ANALYZE dirty_now")  # see post_passes: a default estimate can choose full scans
        # OFFSET 0, here and in the family walk, keeps each lookup one index probe per selected session.
        # Without it a low estimate can make the planner start from every pi child.
        conn.execute("""
            WITH changed AS MATERIALIZED (
                SELECT s.id, s.session_uid FROM dirty_now d JOIN ah.session s ON s.id=d.session_id WHERE s.agent='pi'
                UNION ALL
                SELECT x.id, x.session_uid FROM ah.session x
                WHERE x.agent='pi' AND x.parent_session_uid IS NULL AND NOT x.is_subagent
                  AND x.root_session_id<>x.id AND x.loop_link_method IS DISTINCT FROM 'relaunch'
                  AND EXISTS (SELECT 1 FROM ah.session k WHERE k.agent='pi' AND k.is_subagent
                              AND k.root_session_id=x.root_session_id AND k.root_session_uid=x.session_uid OFFSET 0)
            )
            INSERT INTO pi_lineage_now
            SELECT id FROM changed
            UNION
            SELECT c.id FROM changed x CROSS JOIN LATERAL (
                SELECT id FROM ah.session WHERE agent='pi' AND parent_session_uid=x.session_uid OFFSET 0
            ) c
            UNION
            SELECT c.id FROM ah.session c
            WHERE c.agent='pi' AND c.parent_session_uid IS NULL AND c.is_subagent AND EXISTS (SELECT 1 FROM changed)
        """)
    conn.execute("ANALYZE pi_lineage_now")
    return conn.execute("SELECT 1 FROM pi_lineage_now LIMIT 1").fetchone() is not None


def _link_pi_lineage(conn: psycopg.Connection) -> None:
    """Resolve the parser's existing SessionRow lineage seam, without opening header paths.

    The first pass covers every pi child, even without dirty transcripts, so a catalogue indexed by
    an older loader converges on what a fresh index produces without any reparse. Later passes cover
    only the families of changed sessions (see `_select_pi_lineage`). Parent arrivals repair
    parent/root/depth, and a spawn link (with the call, type and parent the child copied from it)
    that disagrees with the child's resolved parent is retracted. agent_path remains recorded
    location evidence, not a second family. Changed children enter the ordinary post-pass queue so
    loop/lane projections see the repair.
    """
    # The planner's estimates are far above the real work, so compiling these would cost more than running them.
    conn.execute("SET LOCAL jit = off")
    if _select_pi_lineage(conn):
        _resolve_pi_lineage(conn)
    conn.execute("SET LOCAL jit = DEFAULT")


def _resolve_pi_lineage(conn: psycopg.Connection) -> None:
    """Apply the rules of `_link_pi_lineage` to the sessions in `pi_lineage_now`."""
    # A child whose header parentSession names a file with no uid in its basename (a lane's own
    # `run-0/session.jsonl`) kept that path in its parser state. The parent is the one session
    # whose indexed file ends with that path, below the namespace directory; a path matching no
    # file, or more than one session, resolves nothing and leaves the directory fallback below.
    # MATERIALIZED makes the planner find the (usually empty) set of unresolved children first.
    # Inlined, it started from every candidate parent file and rescanned the namespace's source
    # files for each one: ~40 s on every pass, to update nothing.
    conn.execute("""
        WITH hdr AS MATERIALIZED (
            SELECT c.id, c.namespace, sf.parser_state->>'parent_file' AS parent_file
            FROM pi_lineage_now n JOIN ah.session c ON c.id=n.session_id JOIN ah.source_file sf
              ON sf.agent='pi' AND sf.file_role='subagent' AND sf.namespace=c.namespace
             AND sf.parser_state->>'sid'=c.session_uid
            WHERE c.agent='pi' AND c.agent_id='' AND c.is_subagent AND NOT c.is_stub
              AND c.parent_session_uid IS NULL AND sf.parser_state->>'parent_file' IS NOT NULL
        ), resolved AS (
            SELECT h.id, min(p.session_uid) AS parent_uid
            FROM hdr h JOIN ah.source_file pf
              ON pf.agent='pi' AND pf.file_role IN ('main','subagent') AND pf.namespace=h.namespace
             AND starts_with(pf.rel_path, pf.namespace || '/')
             AND right(h.parent_file, length(pf.rel_path) - length(pf.namespace))
                 = substr(pf.rel_path, length(pf.namespace) + 1)
            JOIN ah.session p ON p.agent='pi' AND p.agent_id='' AND p.namespace=h.namespace
             AND p.session_uid=pf.parser_state->>'sid' AND NOT p.is_stub AND p.id<>h.id
            GROUP BY h.id HAVING count(DISTINCT p.id)=1
        ), changed AS (
            UPDATE ah.session c SET parent_session_uid=r.parent_uid
            FROM resolved r WHERE c.id=r.id AND c.parent_session_uid IS NULL
            RETURNING c.id
        ) INSERT INTO dirty_now SELECT id FROM changed ON CONFLICT DO NOTHING
    """)
    # MATERIALIZED keeps the parent lookups on the selected children: inlined, the planner joined every child.
    conn.execute("""
        WITH wanted AS MATERIALIZED (
            SELECT c.id, CASE WHEN c.parent_session_uid IS NOT NULL THEN (
                SELECT p.id FROM ah.session p
                WHERE p.agent='pi' AND p.agent_id='' AND p.session_uid=c.parent_session_uid
                  AND p.id<>c.id AND NOT p.is_stub
            ) ELSE (
                SELECT min(p.id) FROM ah.session p
                WHERE p.agent='pi' AND NOT p.is_stub AND p.id<>c.id
                  AND p.agent_path=regexp_replace(c.agent_path, '/[^/]+(/run-[0-9]+)?$', '')
                HAVING count(*)=1
            ) END AS parent_id
            FROM pi_lineage_now n JOIN ah.session c ON c.id=n.session_id
            WHERE c.agent='pi' AND c.is_subagent AND NOT c.is_stub
        ), changed AS (
            UPDATE ah.session c SET parent_session_id=w.parent_id
            FROM wanted w WHERE c.id=w.id AND c.parent_session_id IS DISTINCT FROM w.parent_id
            RETURNING c.id
        ) INSERT INTO dirty_now SELECT id FROM changed ON CONFLICT DO NOTHING
    """)
    # Root and depth come from the whole chain, so they can change for every descendant.
    conn.execute("""
        WITH RECURSIVE family AS (
            SELECT session_id AS id FROM pi_lineage_now
            UNION
            SELECT c.id FROM family f CROSS JOIN LATERAL (
                SELECT id FROM ah.session WHERE parent_session_id=f.id AND agent='pi' OFFSET 0
            ) c
        ) INSERT INTO pi_lineage_now SELECT id FROM family ON CONFLICT DO NOTHING
    """)
    conn.execute("ANALYZE pi_lineage_now")
    # A pi spawn only links to a child of its own parent. Retract older links that name another
    # parent, and clear what the child copied from them: the pi parser never sets agent_type, so
    # parent_call_uid, agent_type and its source on a pi subagent come only from a linked spawn.
    # Any remaining valid link re-derives them in the ordinary link statements.
    conn.execute("""
        WITH stale AS (
            UPDATE ah.subagent_spawn s SET child_session_id = NULL
            FROM pi_lineage_now n JOIN ah.session c ON c.id=n.session_id
            WHERE s.agent='pi' AND s.child_session_id=c.id AND c.agent='pi' AND c.is_subagent
              AND NOT c.is_stub AND c.parent_session_id IS DISTINCT FROM s.parent_session_id
            RETURNING c.id AS child_id, s.parent_session_id AS spawn_parent_id
        ), cleared AS (
            UPDATE ah.session c SET parent_call_uid=NULL, agent_type=NULL, agent_type_source=NULL
            FROM (SELECT DISTINCT child_id FROM stale) d WHERE c.id=d.child_id
              AND (c.parent_call_uid IS NOT NULL OR c.agent_type IS NOT NULL OR c.agent_type_source IS NOT NULL)
            RETURNING c.id
        )
        INSERT INTO dirty_now SELECT child_id FROM stale
        UNION SELECT spawn_parent_id FROM stale WHERE spawn_parent_id IS NOT NULL
        UNION SELECT id FROM cleared
        ON CONFLICT DO NOTHING
    """)
    conn.execute("""
        -- Walk subagent rows only: the first non-subagent row reached is the end of the family,
        -- whatever parent a stale row gives it. Reported depth never exceeds the 16-edge bound.
        WITH RECURSIVE chain AS (
            SELECT c.id AS child_id, c.id AS current_id, ARRAY[c.id] AS seen, 0 AS depth
            FROM pi_lineage_now n JOIN ah.session c ON c.id=n.session_id
            WHERE c.agent='pi' AND c.is_subagent AND NOT c.is_stub
            UNION ALL
            SELECT chain.child_id, p.id, chain.seen || p.id, chain.depth+1
            FROM chain JOIN ah.session c ON c.id=chain.current_id
            JOIN ah.session p ON p.id=c.parent_session_id AND p.agent='pi' AND NOT p.is_stub
            WHERE c.is_subagent AND chain.depth<16 AND NOT p.id=ANY(chain.seen)
        ), terminal AS (
            SELECT chain.child_id, c.session_uid AS root_uid,
                   CASE WHEN c.loop_link_method='relaunch' THEN c.root_session_id ELSE c.id END AS root_id,
                   chain.depth
            FROM chain JOIN ah.session c ON c.id=chain.current_id
            WHERE NOT c.is_subagent AND c.parent_session_uid IS NULL
              AND (c.root_session_uid IS NULL OR c.root_session_uid=c.session_uid)
            UNION ALL
            SELECT chain.child_id, split_part(c.agent_path, '/', 1), r.id, chain.depth+c.spawn_depth
            FROM chain JOIN ah.session c ON c.id=chain.current_id
            LEFT JOIN ah.session r ON r.agent='pi' AND r.agent_id=''
              AND r.session_uid=split_part(c.agent_path, '/', 1) AND NOT r.is_stub AND NOT r.is_subagent
            WHERE c.is_subagent AND c.parent_session_id IS NULL AND c.agent_path IS NOT NULL
              AND c.spawn_depth IS NOT NULL
              AND (c.parent_session_uid IS NULL OR
                   (c.parent_session_uid=split_part(c.agent_path, '/', 1) AND c.spawn_depth=1))
              AND c.session_uid<>split_part(c.agent_path, '/', 1)
              AND NOT EXISTS (SELECT 1 FROM ah.session p WHERE p.agent='pi' AND p.agent_id=''
                  AND p.session_uid=split_part(c.agent_path, '/', 1) AND p.is_subagent)
        ), wanted AS (
            SELECT c.id, t.root_uid, t.root_id, CASE WHEN t.depth > 16 THEN 16 ELSE t.depth END AS depth
            FROM pi_lineage_now n JOIN ah.session c ON c.id=n.session_id LEFT JOIN terminal t ON t.child_id=c.id
            WHERE c.agent='pi' AND c.is_subagent AND NOT c.is_stub
        ), changed AS (
            UPDATE ah.session c SET root_session_uid=w.root_uid, root_session_id=w.root_id, spawn_depth=w.depth
            FROM wanted w WHERE c.id=w.id AND
              (c.root_session_uid, c.root_session_id, c.spawn_depth) IS DISTINCT FROM
              (w.root_uid, w.root_id, w.depth)
            RETURNING c.id
        ) INSERT INTO dirty_now SELECT id FROM changed ON CONFLICT DO NOTHING
    """)


# Agents whose native captures make every conversation its own session naming its parent by id.
NATIVE_LINEAGE_AGENTS = ["opencode", "antigravity"]


def _link_native_lineage(conn: psycopg.Connection) -> None:
    """OpenCode native and Antigravity raw sessions: each is its own catalogue session naming its
    parent by session id.

    Parent, root and depth are resolved here, after every source of the pass is loaded, so a child
    indexed before its parent (or a grandchild before its grandparent) links once the missing
    session arrives. Root and depth are written only when the whole chain up to a top-level session
    is known, and are corrected if an earlier pass saw less. An Antigravity lane with no workspace of
    its own (its raw file's parser state holds an empty `ws`) takes the cwd of its nearest ancestor
    that has one of its own, and follows it when that ancestor's cwd changes in a later pass, so an
    incremental load agrees with a fresh one. Changed sessions join the pass.
    """
    conn.execute("""
        WITH changed AS (
            UPDATE ah.session c SET parent_session_id = p.id
            FROM ah.session p
            WHERE c.agent = ANY(%s) AND c.agent_id = '' AND c.parent_session_uid IS NOT NULL
              AND c.parent_session_id IS DISTINCT FROM p.id
              AND p.agent = c.agent AND p.agent_id = '' AND p.session_uid = c.parent_session_uid AND p.id <> c.id
            RETURNING c.id
        ) INSERT INTO dirty_now SELECT id FROM changed ON CONFLICT DO NOTHING
    """, (NATIVE_LINEAGE_AGENTS,))
    conn.execute("""
        WITH RECURSIVE chain AS (
            SELECT c.id AS child_id, c.parent_session_id AS current_id, ARRAY[c.id] AS seen, 1 AS depth
            FROM ah.session c
            WHERE c.agent = ANY(%s) AND c.agent_id = '' AND c.parent_session_uid IS NOT NULL
              AND c.parent_session_id IS NOT NULL
            UNION ALL
            SELECT chain.child_id, p.parent_session_id, chain.seen || p.id, chain.depth + 1
            FROM chain JOIN ah.session p ON p.id = chain.current_id
            WHERE p.parent_session_uid IS NOT NULL AND p.parent_session_id IS NOT NULL
              AND NOT p.id = ANY(chain.seen) AND chain.depth < 16
        ), resolved AS (
            SELECT chain.child_id, r.id AS root_id, r.session_uid AS root_uid, chain.depth
            FROM chain JOIN ah.session r ON r.id = chain.current_id
            WHERE r.parent_session_uid IS NULL AND NOT r.is_stub
        ), changed AS (
            UPDATE ah.session c SET root_session_id = v.root_id, root_session_uid = v.root_uid, spawn_depth = v.depth
            FROM resolved v
            WHERE c.id = v.child_id
              AND (c.root_session_id, c.root_session_uid, c.spawn_depth) IS DISTINCT FROM (v.root_id, v.root_uid, v.depth)
            RETURNING c.id
        ) INSERT INTO dirty_now SELECT id FROM changed ON CONFLICT DO NOTHING
    """, (NATIVE_LINEAGE_AGENTS,))
    conn.execute("""
        WITH RECURSIVE inheriting AS (
            -- lanes whose own raw file names no workspace: their cwd, if any, was inherited here
            SELECT s.id
            FROM ah.session s
            JOIN ah.source_file f ON f.logical_uid = s.session_uid AND f.agent = 'antigravity'
                AND f.file_role = 'antigravity_raw'
            WHERE s.agent = 'antigravity' AND s.agent_id = '' AND s.parent_session_id IS NOT NULL
              AND f.parser_state -> 'ws' = '{}'::jsonb
        ), up AS (
            SELECT c.id AS child_id, c.parent_session_id AS current_id, ARRAY[c.id] AS seen, 1 AS depth
            FROM ah.session c
            WHERE c.agent = 'antigravity' AND c.agent_id = '' AND c.parent_session_id IS NOT NULL
              AND (c.cwd IS NULL OR c.id IN (SELECT id FROM inheriting))
            UNION ALL
            SELECT up.child_id, p.parent_session_id, up.seen || p.id, up.depth + 1
            FROM up JOIN ah.session p ON p.id = up.current_id
            WHERE (p.cwd IS NULL OR p.id IN (SELECT id FROM inheriting))
              AND p.parent_session_id IS NOT NULL AND NOT p.id = ANY(up.seen) AND up.depth < 16
        ), found AS (
            SELECT DISTINCT ON (up.child_id) up.child_id, p.cwd
            FROM up JOIN ah.session p ON p.id = up.current_id
            WHERE p.cwd IS NOT NULL AND p.id NOT IN (SELECT id FROM inheriting)
            ORDER BY up.child_id, up.depth
        ), changed AS (
            UPDATE ah.session c SET cwd = f.cwd FROM found f
            WHERE c.id = f.child_id AND c.cwd IS DISTINCT FROM f.cwd
            RETURNING c.id
        ) INSERT INTO dirty_now SELECT id FROM changed ON CONFLICT DO NOTHING
    """)


TASK_MENTION_SQL = """
WITH prefixes AS (SELECT string_agg(prefix, '|') AS alt FROM ah.task_prefix),
hits AS (
    SELECT m.session_id, m.ts, m.message_class, upper(x.match[1]) AS prefix, x.match[2]::int AS num
    FROM {sessions} d
    JOIN ah.message m ON m.session_id = d.session_id
    CROSS JOIN prefixes p
    CROSS JOIN LATERAL regexp_matches(m.text, '\\m(' || p.alt || ')-([0-9]{{1,6}})\\M', 'gi') AS x(match)
    WHERE p.alt IS NOT NULL
      -- lower case only in the tracker's own padded filename form (abc-0091 - Title.md); upper case otherwise
      AND (x.match[1] = upper(x.match[1]) OR length(x.match[2]) >= 3)
),
keyed AS (
    SELECT h.session_id, h.ts, h.message_class,
           h.prefix || '-' || CASE WHEN tp.zero_pad IS NULL THEN h.num::text
                                   ELSE lpad(h.num::text, tp.zero_pad, '0') END AS task_key
    FROM hits h JOIN ah.task_prefix tp ON tp.prefix = h.prefix
)
INSERT INTO ah.task_mention (session_id, task_key, first_ts, last_ts, mentions, in_human, in_brief)
SELECT k.session_id, k.task_key, min(k.ts), max(k.ts), count(*),
       bool_or(k.message_class IN ('human_prompt', 'queued_prompt')), bool_or(k.message_class = 'subagent_brief')
FROM keyed k
GROUP BY k.session_id, k.task_key
"""

# ah.task_ref is ah.task_mention restricted to known, unremoved tasks. These three statements bring
# it to exactly that within {scope} and write only the rows that differ, so a task created or
# removed on a board touches its own refs, not all ~10^5 of them.
_KNOWN = ("EXISTS (SELECT 1 FROM ah.backlog_task b WHERE b.task_key = {k}.task_key "
          "AND b.status IS DISTINCT FROM 'removed')")
TASK_REF_SYNC_SQL = (
    "DELETE FROM ah.task_ref r WHERE r.session_id IN {scope} AND NOT (" + _KNOWN.format(k="r") + " AND EXISTS ("
    "SELECT 1 FROM ah.task_mention k WHERE k.session_id = r.session_id AND k.task_key = r.task_key))",
    (
        "UPDATE ah.task_ref r SET first_ts = k.first_ts, last_ts = k.last_ts, mentions = k.mentions, "
        "in_human = k.in_human, in_brief = k.in_brief FROM ah.task_mention k "
        "WHERE r.session_id IN {scope} AND k.session_id = r.session_id AND k.task_key = r.task_key "
        "AND (r.first_ts, r.last_ts, r.mentions, r.in_human, r.in_brief) "
        "IS DISTINCT FROM (k.first_ts, k.last_ts, k.mentions, k.in_human, k.in_brief)"
    ),
    "INSERT INTO ah.task_ref (session_id, task_key, first_ts, last_ts, mentions, in_human, in_brief) "
    "SELECT k.session_id, k.task_key, k.first_ts, k.last_ts, k.mentions, k.in_human, k.in_brief "
    "FROM ah.task_mention k WHERE k.session_id IN {scope} AND " + _KNOWN.format(k="k") + " "
    "AND NOT EXISTS (SELECT 1 FROM ah.task_ref r WHERE r.session_id = k.session_id AND r.task_key = k.task_key)",
)


def task_refs(conn: psycopg.Connection) -> str:
    """Mentions incremental over dirty_now, rescanning message text only when the prefixes change.

    A change to the known task set (a task created or removed on a board, many times a day) only
    re-derives task_ref from the stored mentions. Returns "full" for a message rescan, else
    "incremental".
    """
    with telemetry.operation("postpass.task_refs"):
        prefixes, tasks = _one_row(
            conn.execute(
                "SELECT md5(COALESCE((SELECT string_agg(prefix || ':' || COALESCE(zero_pad, 0), ',' ORDER BY prefix) "
                "FROM ah.task_prefix), '')), md5(COALESCE((SELECT string_agg(task_key, ',' ORDER BY task_key) "
                "FROM ah.backlog_task WHERE status IS DISTINCT FROM 'removed'), ''))")
        )
        stored = dict(conn.execute(
            "SELECT key, value FROM ah.meta WHERE key IN ('task_mention_hash', 'task_ref_hash')").fetchall())
        dirty = "(SELECT session_id FROM dirty_now)"
        if stored.get("task_mention_hash") != prefixes:
            conn.execute("DELETE FROM ah.task_mention")
            conn.execute(TASK_MENTION_SQL.format(sessions="(SELECT id AS session_id FROM ah.session WHERE NOT is_stub)"))
            scope, mode = "(SELECT id FROM ah.session)", "full"
        else:
            conn.execute("DELETE FROM ah.task_mention WHERE session_id IN " + dirty)
            conn.execute(TASK_MENTION_SQL.format(sessions="dirty_now"))
            scope = "(SELECT id FROM ah.session)" if stored.get("task_ref_hash") != tasks else dirty
            mode = "incremental"
        for statement in TASK_REF_SYNC_SQL:
            conn.execute(statement.format(scope=scope))
        for key, value in (("task_mention_hash", prefixes), ("task_ref_hash", tasks)):
            conn.execute("INSERT INTO ah.meta VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                         (key, value))
        return mode


def _queue_pi_lane_usage_owners(conn: psycopg.Connection) -> None:
    # The indexed path still identifies the owner to invalidate after a child is rewritten
    # to zero calls, or its header or resolved parent changes. Do not require a positive match
    # here: a resume can use a different run id from the original child file.
    conn.execute("""
        INSERT INTO dirty_now (session_id)
        SELECT summary.session_id
        FROM dirty_now d JOIN ah.session child ON child.id = d.session_id
        JOIN ah.source_file child_source ON child_source.logical_uid = child.agent_path
          AND child_source.namespace = child.namespace AND child_source.agent = 'pi'
          AND child_source.file_role = 'subagent'
        JOIN ah.source_file own_source ON own_source.rel_path =
             regexp_replace(child_source.rel_path, '/[^/]+/run-[0-9]+/session[.]jsonl$', '.jsonl')
          AND own_source.id <> child_source.id AND own_source.namespace = child_source.namespace
        JOIN LATERAL (
            SELECT session_id FROM ah.llm_call
            WHERE source_id = own_source.id AND agent = 'pi' AND stop_reason = 'usage:subagent'
            LIMIT 1
        ) summary ON true
        WHERE child.agent = 'pi' AND child.is_subagent
        ON CONFLICT DO NOTHING
    """)


_REPL_BACKFILL_BATCH = 200


def _backfill_repl_context(conn: psycopg.Connection) -> int:
    """One-off historical backfill of denied Claude REPL tool_call.meta from retained ah.tool_io."""
    if conn.execute("SELECT 1 FROM ah.meta WHERE key = 'repl_context_backfill_v1'").fetchone():
        return 0
    from .repl_context import extract_repl_context, redact_description

    updated = 0
    last_id = 0
    while True:
        rows = conn.execute(
            """
            SELECT c.id, c.meta, i.input_text
            FROM ah.tool_call c
            JOIN ah.tool_io i ON i.agent = c.agent AND i.io_uid = c.call_uid AND i.kind = 'call'
            WHERE c.agent = 'claude'
              AND c.tool_name = 'REPL'
              AND (c.denial_kind IS NOT NULL OR c.outcome = 'denied')
              AND i.input_text IS NOT NULL
              AND c.id > %s
            ORDER BY c.id
            LIMIT %s
            """,
            (last_id, _REPL_BACKFILL_BATCH),
        ).fetchall()
        if not rows:
            break
        last_id = rows[-1][0]
        updates: list[tuple[Jsonb, int]] = []
        for call_id, meta, input_text in rows:
            try:
                inp = json.loads(input_text)
            except ValueError:
                continue
            if not isinstance(inp, dict):
                continue
            patch: dict[str, Any] = {}
            code = inp.get("code")
            inner_tools, cmd_verbs = extract_repl_context(
                clean_text(code) if isinstance(code, str) else None)
            if inner_tools:
                patch["inner_tools"] = inner_tools
            if cmd_verbs:
                patch["cmd_verbs"] = cmd_verbs
                patch["cmd_verb"] = cmd_verbs[0]
            raw_desc = inp.get("description")
            desc = redact_description(raw_desc if isinstance(raw_desc, str) else None)
            if desc:
                patch["description"] = desc
            if not patch:
                continue
            existing = meta if isinstance(meta, dict) else {}
            missing = {k: v for k, v in patch.items() if k not in existing}
            if missing:
                updates.append((adapt(missing), call_id))
        if updates:
            with conn.cursor() as cur:
                cur.executemany(
                    "UPDATE ah.tool_call "
                    "SET meta = %s::jsonb || COALESCE(meta, '{}'::jsonb) "
                    "WHERE id = %s",
                    updates,
                )
            updated += len(updates)
        if len(rows) < _REPL_BACKFILL_BATCH:
            break
    conn.execute(
        "INSERT INTO ah.meta (key, value) VALUES ('repl_context_backfill_v1', now()::text) "
        "ON CONFLICT DO NOTHING"
    )
    return updated


@telemetry.instrument_pass("postpass.pass")
def post_passes(conn: psycopg.Connection, refresh_id: int | None = None) -> dict[str, Any]:
    """Link, roll up and loop-tag the sessions dirty at the start; marks added meanwhile survive.

    Also runs the v4 structure passes (structure.py) and appends one change_log row per changed
    session under refresh_id (allocated here when the caller did not)."""
    from . import guard_codes, loops, structure
    result: dict[str, Any] = {}
    with conn.transaction():
        standalone = refresh_id is None
        if refresh_id is None:
            refresh_id = new_refresh(conn, "refresh")
        with telemetry.operation("postpass.dirty_queue"):
            conn.execute(
                "CREATE TEMP TABLE IF NOT EXISTS dirty_now (session_id bigint PRIMARY KEY) ON COMMIT DELETE ROWS"
            )
            conn.execute("INSERT INTO dirty_now SELECT session_id FROM ah.dirty_session ON CONFLICT DO NOTHING")
        with telemetry.operation("postpass.prepare_errors"):
            structure.prepare_errors(conn)
        with telemetry.operation("postpass.repl_context_backfill"):
            result["repl_context_backfill"] = _backfill_repl_context(conn)
        # Repair historical loop/lane projections in bounded transactional batches.
        with telemetry.operation("postpass.loops_backfill"):
            loops.enqueue_backfill(conn)
        with telemetry.operation("postpass.loops_retract_relaunches"):
            loops.retract_unproven_relaunches(conn)
        # Retract disproven relaunch projections before resolving physical lineage; valid
        # relaunch roots retain their existing orchestration-root projection in the chain.
        with telemetry.operation("postpass.link_pi_lineage"):
            _link_pi_lineage(conn)
        # Artifact copies can arrive after the child JSONL. Their run/response evidence can
        # resolve an existing child without a further transcript append, so enqueue those
        # children and parents before the ordinary dirty-session early return.
        with telemetry.operation("postpass.pi_run_response_enqueue"):
            conn.execute("""
                CREATE TEMP TABLE IF NOT EXISTS pi_pending_match (
                    run_id text PRIMARY KEY, child_id bigint, agent_type text, origin bigint[]
                ) ON COMMIT DELETE ROWS
            """)
            # A caller can run several passes in one transaction. Rebuild after lineage
            # repair so a changed parent cannot leave a formerly complete link hidden.
            conn.execute("DELETE FROM pi_pending_match")
            conn.execute("""
                -- Check every response for conflicting children or types before excluding
                -- settled pairs. Both keys are non-null in the anti-join. The smallest
                -- (source, offset) pair keeps the two coordinates from the same row.
                INSERT INTO pi_pending_match
                WITH spawn_keys AS (
                    SELECT unnest(ARRAY[s.workflow_id, s.spawn_uid]) AS run_id, s.child_session_id,
                           (s.requested_type IS NOT NULL AND c.agent_type IS NOT NULL
                            AND s.parent_session_id = c.parent_session_id) IS TRUE AS complete
                    FROM ah.subagent_spawn s LEFT JOIN ah.session c ON c.id = s.child_session_id
                    WHERE s.agent = 'pi'
                ), settled AS (
                    SELECT run_id, min(child_session_id) AS child_id
                    FROM spawn_keys WHERE run_id IS NOT NULL
                    GROUP BY run_id HAVING bool_and(complete) AND min(child_session_id) = max(child_session_id)
                )
                SELECT e.run_id, min(l.session_id) AS child_id, min(e.agent_type) AS agent_type,
                       min(ARRAY[e.source_id, e.byte_offset]) AS origin
                FROM ah.pi_run_response e
                JOIN ah.llm_call l ON l.agent = 'pi' AND l.response_id = e.response_id
                JOIN ah.session c ON c.id = l.session_id AND c.agent = 'pi' AND c.spawn_kind = 'pi_subagent'
                GROUP BY e.run_id
                HAVING min(l.session_id) = max(l.session_id)
                   AND min(e.agent_type) IS NOT DISTINCT FROM max(e.agent_type)
                   AND (e.run_id, min(l.session_id)) NOT IN (SELECT run_id, child_id FROM settled)
            """)
            conn.execute("""
                WITH pending AS (
                    SELECT DISTINCT c.id AS child_id, c.parent_session_id
                    FROM pi_pending_match m JOIN ah.session c ON c.id = m.child_id
                    WHERE (c.agent_type IS NULL AND m.agent_type IS NOT NULL AND EXISTS (
                           SELECT 1 FROM ah.subagent_spawn s WHERE s.agent = 'pi'
                             AND s.child_session_id = c.id
                             AND (s.workflow_id = m.run_id OR s.spawn_uid = m.run_id)
                             AND (s.requested_type IS NULL OR s.requested_type = m.agent_type)))
                       OR EXISTS (
                           SELECT 1 FROM ah.subagent_spawn s WHERE s.agent = 'pi'
                             AND s.parent_session_id = c.parent_session_id
                             AND (s.workflow_id = m.run_id OR s.spawn_uid = m.run_id)
                             AND s.child_session_id IS NULL
                             AND (s.requested_type IS NULL OR m.agent_type IS NULL
                                  OR s.requested_type = m.agent_type))
                       OR NOT EXISTS (
                           SELECT 1 FROM ah.subagent_spawn s WHERE s.agent = 'pi'
                             AND s.parent_session_id = c.parent_session_id
                             AND (s.workflow_id = m.run_id OR s.spawn_uid = m.run_id))
                )
                INSERT INTO dirty_now (session_id)
                SELECT child_id FROM pending
                UNION SELECT parent_session_id FROM pending WHERE parent_session_id IS NOT NULL
                ON CONFLICT DO NOTHING
            """)
        with telemetry.operation("postpass.loops_prepared_enqueue"):
            loops.enqueue_prepared_roots(conn)
        # Autovacuum cannot analyse a temporary table. Without the batch size even a handful
        # of sessions can cause full scans of tool_io and message, including on quiet passes.
        conn.execute("ANALYZE dirty_now")
        dirty = _one_row(conn.execute("SELECT count(*) FROM dirty_now"))[0]
        result["dirty_sessions"] = dirty
        if not dirty:
            structure.sync_repos(conn)
            result.update(loops.refresh_live(conn))
            # A collected closeout can extend the window to include an already indexed worker.
            loops.refresh_orca_lanes(conn)
            result["task_refs"] = task_refs(conn)
            result.update(structure.session_embeddings(conn))
            if standalone:
                finish_refresh(conn, refresh_id, True)
            return result
        with telemetry.operation("postpass.loops_repair_pi_spawns"):
            loops.repair_pi_spawns(conn)
        with telemetry.operation("postpass.link_native_lineage"):
            _link_native_lineage(conn)
        with telemetry.operation("postpass.link_sessions"):
            for statement in LINK_SQL:
                conn.execute(statement.replace("ah.dirty_now", "dirty_now"))
        with telemetry.operation("postpass.queue_pi_lane_usage_owners"):
            _queue_pi_lane_usage_owners(conn)
        with telemetry.operation("postpass.prepare_rollup"):
            structure.prepare_rollup(conn)
        result["task_refs"] = task_refs(conn)
        previous_loops = [row[0] for row in conn.execute("""
            SELECT DISTINCT l.launch_uid FROM dirty_now d JOIN ah.session s ON s.id = d.session_id
            JOIN ah.loop_run l ON l.id = s.loop_run_id WHERE s.agent = 'pi'
        """)]
        structure.sync_repos(conn)
        with telemetry.operation("postpass.loops_run"):
            result.update(loops.run(conn))
        result.update(loops.refresh_live(conn, previous_loops))
        with telemetry.operation("postpass.guard_codes"):
            guard_codes.project_pending(conn)
        result.update(structure.run(conn, refresh_id, include_repos=False))
        loops.refresh_orca_lanes(conn)
        with telemetry.operation("postpass.clear_dirty"):
            conn.execute("DELETE FROM ah.dirty_session d USING dirty_now n WHERE d.session_id = n.session_id")
        if standalone:
            finish_refresh(conn, refresh_id, True)
    return result


def new_refresh(conn: psycopg.Connection, kind: str) -> int:
    """Allocate a refresh id (ah.refresh_id_seq, never reset) and open its refresh_log row."""
    refresh_id = _one_row(conn.execute("SELECT nextval('ah.refresh_id_seq')"))[0]
    conn.execute("INSERT INTO ah.refresh_log (refresh_id, kind) VALUES (%s, %s)", (refresh_id, kind))
    return refresh_id


def finish_refresh(conn: psycopg.Connection, refresh_id: int, ok: bool) -> None:
    """Close the refresh_log row and NOTIFY ah_refresh with the id; delivered when this commits."""
    conn.execute(
        "UPDATE ah.refresh_log SET finished_at = now(), ok = %s, "
        "sessions_changed = (SELECT count(*) FROM ah.change_log WHERE refresh_id = %s) WHERE refresh_id = %s",
        (ok, refresh_id, refresh_id))
    conn.execute("INSERT INTO ah.meta VALUES ('last_refresh_id', %s) "
                 "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (str(refresh_id),))
    conn.execute("SELECT pg_notify('ah_refresh', %s)", (str(refresh_id),))


# --- metrics -----------------------------------------------------------------------------------


def write_metrics(conn: psycopg.Connection | None, stats: RunStats, cold_ok: bool, success: bool,
                  path: Path | None = TEXTFILE, previous_success: float | None = None) -> None:
    lines = [
        "# HELP agent_history_run_success Whether the last index run succeeded.",
        "# TYPE agent_history_run_success gauge",
        f"agent_history_run_success {int(success)}",
        "# TYPE agent_history_run_duration_seconds gauge",
        f"agent_history_run_duration_seconds {time.time() - stats.started:.3f}",
        "# TYPE agent_history_cold_tier_available gauge",
        f"agent_history_cold_tier_available {int(cold_ok)}",
        "# TYPE agent_history_lock_held gauge",
        f"agent_history_lock_held {int(stats.lock_held)}",
        "# TYPE agent_history_run_files gauge",
        f'agent_history_run_files{{result="parsed"}} {stats.files_parsed}',
        f'agent_history_run_files{{result="rewritten"}} {stats.files_rewritten}',
        f'agent_history_run_files{{result="tier_only"}} {stats.files_tier_only}',
        f'agent_history_run_files{{result="load_error"}} {stats.errors}',
        "# TYPE agent_history_run_lines gauge",
        f"agent_history_run_lines {stats.lines}",
        "# TYPE agent_history_run_rows gauge",
        f"agent_history_run_rows {stats.rows}",
    ]
    last_success = time.time() if success else previous_success
    if last_success:
        lines += ["# TYPE agent_history_last_success_timestamp_seconds gauge",
                  f"agent_history_last_success_timestamp_seconds {last_success:.0f}"]
    if conn is not None:
        try:
            lines += ["# TYPE agent_history_sources gauge"]
            for status, count in conn.execute("SELECT status, count(*) FROM ah.source_file GROUP BY 1"):
                lines.append(f'agent_history_sources{{status="{status}"}} {count}')
            lag = _one_row(
                conn.execute("SELECT COALESCE(sum(GREATEST(size_bytes - indexed_offset, 0)),0) FROM ah.source_file "
                             "WHERE status <> 'unavailable'")
            )[0]
            lines += ["# TYPE agent_history_lag_bytes gauge", f"agent_history_lag_bytes {lag}"]
            lines += ["# TYPE agent_history_parse_issues_total gauge"]
            for kind, count in conn.execute("SELECT kind, count(*) FROM ah.parse_issue GROUP BY 1"):
                lines.append(f'agent_history_parse_issues_total{{kind="{kind}"}} {count}')
            unresolved = _one_row(
                conn.execute(
                    "SELECT count(*) FROM ah.subagent_spawn WHERE child_session_id IS NULL "
                    "AND (child_agent_id IS NOT NULL OR child_task_name IS NOT NULL)")
            )[0]
            orphans = _one_row(
                conn.execute(
                    "SELECT count(*) FROM ah.session WHERE NOT is_stub AND root_session_id IS NULL")
            )[0]
            lines += ["# TYPE agent_history_unresolved_links gauge",
                      f'agent_history_unresolved_links{{kind="spawn_child"}} {unresolved}',
                      f'agent_history_unresolved_links{{kind="session_root"}} {orphans}']
            dirty = _one_row(conn.execute("SELECT count(*) FROM ah.dirty_session"))[0]
            lines += ["# TYPE agent_history_dirty_sessions gauge", f"agent_history_dirty_sessions {dirty}"]
            lines += ["# TYPE agent_history_rows gauge"]
            for table in ("session", "turn", "message", "llm_call", "tool_call", "tool_op", "subagent_spawn",
                          "git_event", "loop_run", "lane", "tool_io", "attachment", "file_touch"):
                est = _one_row(
                    conn.execute("SELECT reltuples::bigint FROM pg_class WHERE oid = %s::regclass",
                                 (f"ah.{table}",))
                )[0]
                lines.append(f'agent_history_rows{{table="{table}"}} {max(est, 0)}')
            conn.rollback()
        except psycopg.Error:
            conn.rollback()
    if path is not None and path.parent.is_dir():
        tmp = path.with_suffix(".prom.tmp")
        tmp.write_text("\n".join(lines) + "\n")
        os.replace(tmp, path)


def previous_success_timestamp(path: Path | None = TEXTFILE) -> float | None:
    if path is None:
        return None
    try:
        for line in path.read_text().splitlines():
            if line.startswith("agent_history_last_success_timestamp_seconds "):
                return float(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


# --- entry points ------------------------------------------------------------------------------


class MissingDSN(SystemExit):
    """No writer connection is configured."""


def connect(dsn: str | None = None) -> psycopg.Connection:
    """Writer connection: an explicit DSN, else $AGENT_HISTORY_DSN, else the config file's dsn.

    Only None looks those up. A caller that has already read its config passes "" when it found
    no DSN, so that no other config file is read.
    """
    if dsn is None:
        from .config import load_config
        dsn = os.environ.get("AGENT_HISTORY_DSN") or load_config().dsn
    if not dsn:
        raise MissingDSN("agent-history: no database DSN (set AGENT_HISTORY_DSN or dsn in the config)")
    return telemetry.db_connect(dsn, application_name="agent-history-index", autocommit=False)


ANALYTICS_FILES = ("analytics.sql", "search.sql", "structure.sql", "efficiency.sql")


def schema_sources() -> list[Path]:
    files = [SQL_DIR / "baseline.sql"]
    migrations = SQL_DIR / "migrations"
    if migrations.is_dir():
        files += sorted(migrations.glob("*.sql"))
    files += [SQL_DIR / name for name in ANALYTICS_FILES]
    return [f for f in files if f.exists()]


def request_progress_code_hash() -> str:
    """Exact seam implementation identity, available in an installed package without Git.

    Stored by the writer, not inferred from a client checkout or a package version alias.
    Combined with SQL hashes this supports exact-version readback without reading content.
    """
    digest = hashlib.sha256()
    for name in ("model.py", "parse_pi.py", "load.py"):
        digest.update(name.encode() + b"\0" + (PACKAGE_DIR / name).read_bytes())
    return digest.hexdigest()


def schema_hash() -> str:
    digest = hashlib.sha256()
    for path in schema_sources():
        digest.update(path.name.encode() + b"\0" + path.read_bytes())
    from .parse_antigravity import PARSER_VERSION as ANTIGRAVITY_PARSER_VERSION
    from .parse_opencode import HOOKS_PARSER_VERSION
    from .parse_opencode import PARSER_VERSION as OPENCODE_PARSER_VERSION
    from .parse_pi import PARSER_VERSION as PI_PARSER_VERSION
    digest.update(f"{SCHEMA_VERSION}:{model.PARSER_VERSION_CLAUDE}:{model.PARSER_VERSION_CODEX}:{PI_PARSER_VERSION}".encode())
    digest.update(f":opencode:{OPENCODE_PARSER_VERSION}:{HOOKS_PARSER_VERSION}".encode())
    digest.update(f":antigravity:{ANTIGRAVITY_PARSER_VERSION}".encode())
    digest.update(request_progress_code_hash().encode())
    return digest.hexdigest()


def apply_schema(conn: psycopg.Connection, force: bool = False) -> bool:
    """Apply the baseline (once), new migrations (once each) and the analytics files when their
    content changed. Returns True if applied.

    The baseline is the squashed schema, applied only to a database without schema `ah`.
    Migrations after it are numbered and recorded in ah.meta as `migration:<file>`.
    """
    from .parse_antigravity import PARSER_VERSION as ANTIGRAVITY_PARSER_VERSION
    from .parse_opencode import HOOKS_PARSER_VERSION
    from .parse_opencode import PARSER_VERSION as OPENCODE_PARSER_VERSION
    from .parse_pi import PARSER_VERSION as PI_PARSER_VERSION
    wanted = schema_hash()
    if not force:
        try:
            row = conn.execute("SELECT value FROM ah.meta WHERE key = 'schema_hash'").fetchone()
            conn.commit()
            if row and row[0] == wanted:
                return False
        except psycopg.Error:
            conn.rollback()
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (locks.ADVISORY_LOCK + 1,))
        conn.execute("SET LOCAL lock_timeout = '30s'")
        present = _one_row(conn.execute("SELECT to_regclass('ah.meta') IS NOT NULL"))[0]
        if not present:
            conn.execute(cast(LiteralString, (SQL_DIR / "baseline.sql").read_text()))
            conn.execute("SET LOCAL search_path = ah, public")
        applied = {r[0] for r in conn.execute("SELECT key FROM ah.meta WHERE key LIKE 'migration:%%'")}
        migrations = SQL_DIR / "migrations"
        if migrations.is_dir():
            for script in sorted(migrations.glob("*.sql")):
                key = f"migration:{script.name}"
                if key not in applied:
                    conn.execute(cast(LiteralString, script.read_text()))
                    conn.execute("INSERT INTO ah.meta VALUES (%s, now()::text)", (key,))
        for name in ANALYTICS_FILES:
            script = SQL_DIR / name
            if script.exists():
                conn.execute(cast(LiteralString, script.read_text()))
        for key, value in (("schema_version", SCHEMA_VERSION),
                           ("parser_version_claude", model.PARSER_VERSION_CLAUDE),
                           ("parser_version_codex", model.PARSER_VERSION_CODEX),
                           ("parser_version_pi", PI_PARSER_VERSION),
                           ("parser_version_opencode", f"{OPENCODE_PARSER_VERSION}:{HOOKS_PARSER_VERSION}"),
                           ("parser_version_antigravity", ANTIGRAVITY_PARSER_VERSION),
                           ("request_progress_code_hash", request_progress_code_hash()),
                           ("schema_hash", wanted)):
            conn.execute("INSERT INTO ah.meta VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                         (key, value))
    return True


def create_post_load_indexes(conn: psycopg.Connection) -> None:
    conn.autocommit = True
    try:
        conn.execute("SET maintenance_work_mem = '2GB'")
        conn.execute("SET max_parallel_maintenance_workers = 4")
        for table in ("message", "llm_call", "tool_call", "session", "turn", "tool_io"):
            conn.execute(f"ANALYZE ah.{table}")
        conn.execute(cast(LiteralString, (SQL_DIR / "indexes_post_load.sql").read_text()))
    finally:
        conn.autocommit = False


@telemetry.instrument_pass("index.pass")
def refresh(conn: psycopg.Connection, hot: Path | None = HOT_ROOT, cold: Path | None = COLD_ROOT,
            namespaces: Iterable[str] | None = None, limit_files: int | None = None,
            textfile: Path | None = TEXTFILE, log=print, kind: str = "refresh",
            sources: dict[str, Path] | None = None,
            source_entries: dict[str, SourceEntry] | None = None,
            usage_fill=None, cold_sources: dict[str, Path] | None = None) -> RunStats:
    """Index new transcript bytes from `sources` (namespace -> agent home) or the hot/cold archive.

    `usage_fill(conn)`, when given, fills unknown usage from an external source under the index
    lock before the post passes. Any failure of it is rolled back, leaves that usage unknown (never
    a stored zero), is recorded as `stats.usage_fill_failed`, and never fails the pass."""
    stats = RunStats()
    previous = previous_success_timestamp(textfile) if textfile else None
    got = _one_row(conn.execute("SELECT pg_try_advisory_lock(%s)", (locks.ADVISORY_LOCK,)))[0]
    conn.commit()
    if not got:
        stats.lock_held = True
        log("another index run holds the lock; exiting")
        if textfile:
            write_metrics(None, stats, cold_tier_ok(cold), False, textfile, previous)
        return stats
    success = False
    cold_ok = cold_tier_ok(cold)
    refresh_id: int | None = None
    try:
        apply_schema(conn)
        refresh_id = new_refresh(conn, kind)
        conn.commit()
        entries = (source_entries if source_entries is not None else
                   inventory_map(sources) if sources is not None else
                   inventory(hot, cold if cold_ok else None, namespaces))
        # parser_state is fetched per file, only for a file that resumes: carried for every source it
        # was hundreds of megabytes read on every pass for the few files that actually grew.
        existing = {r[1]: dict(zip(("id", "rel_path", "indexed_offset", "line_count", "checkpoint_start",
                                     "checkpoint_sha256", "head_sha256", "parser_version",
                                     "status", "mtime_ns", "tier", "available_hot", "available_cold", "machine"), r))
                    for r in conn.execute(
                        "SELECT id, rel_path, indexed_offset, line_count, checkpoint_start, checkpoint_sha256, "
                        "head_sha256, parser_version, status, mtime_ns, tier, available_hot, available_cold, machine "
                        "FROM ah.source_file")}
        conn.commit()
        mark_superseded(entries, existing)
        if any(e.agent == "opencode" and e.role == "opencode_hooks" and e.skip_nested_calls for e in entries.values()):
            for rel_path, skip_nested in conn.execute(
                "SELECT rel_path, COALESCE((parser_state->>'skip_nested_calls')::boolean, false) "
                "FROM ah.source_file WHERE file_role = 'opencode_hooks'"
            ):
                if rel_path in existing:
                    existing[rel_path]["hooks_skip_nested"] = bool(skip_nested)
            conn.commit()
        if sources is not None and cold_sources is not None:
            source_availability.reconcile(conn, entries, existing, sources, cold_sources, log)
        writer = Writer(conn)
        # Main files first so parents exist before children; stable order otherwise.
        order = sorted(entries.values(), key=lambda e: (e.role != "main", e.rel_path))
        artifact_replays = 0
        for entry in order:
            if limit_files is not None and stats.files_parsed >= limit_files:
                break
            prior = existing.get(entry.rel_path)
            if entry.role == "pi_artifact" and prior and prior["parser_version"] == "6":
                if artifact_replays >= 128:
                    continue
                artifact_replays += 1
            stats.files_seen += 1
            process_source(conn, writer, entry, prior, stats)
            if len(writer.session_ids) > 200_000:
                writer.session_ids.clear()
        if cold_ok and not namespaces:
            missing = set(existing) - set(entries)
            if missing:
                with conn.cursor() as cur:
                    cur.executemany("UPDATE ah.source_file SET status='unavailable', available_hot=false, "
                                    "available_cold=false WHERE rel_path=%s", [(m,) for m in missing])
        _apply_machine_fills(conn, stats)
        conn.commit()
        filled = None
        if usage_fill is not None:
            try:
                filled = usage_fill(conn)
                conn.commit()
            except Exception as exc:  # noqa: BLE001 - Optional usage fill failures must not fail the pass.
                # An optional external source: whatever went wrong, its writes are dropped and the
                # pass goes on. Only fixed names are logged, never the exception's text.
                from .litellm_usage import SourceUnavailable

                conn.rollback()
                source, stage = (exc.source, exc.stage) if isinstance(exc, SourceUnavailable) else ("usage_fill", "error")
                stats.usage_fill_failed = f"{source}.{stage}"
                log(json.dumps({"usage_fill": "failed", "source": source, "stage": stage}))
        post = post_passes(conn, refresh_id)
        if filled is not None:
            post["usage_fill"] = filled
        if stats.usage_fill_failed:
            post["usage_fill_failed"] = stats.usage_fill_failed
        conn.execute("INSERT INTO ah.meta VALUES ('last_refresh_at', now()::text) "
                     "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
        success = stats.errors == 0
        finish_refresh(conn, refresh_id, success)
        conn.commit()
        post["refresh_id"] = refresh_id
        log(json.dumps({"files_seen": stats.files_seen, "parsed": stats.files_parsed,
                        "rewritten": stats.files_rewritten, "tier_only": stats.files_tier_only,
                        "lines": stats.lines, "rows": stats.rows, "errors": stats.errors,
                        "seconds": round(time.time() - stats.started, 1), **post}))
    finally:
        if refresh_id is not None and not success:
            try:
                conn.rollback()
                conn.execute("UPDATE ah.refresh_log SET finished_at = now(), ok = false "
                             "WHERE refresh_id = %s AND finished_at IS NULL", (refresh_id,))
                conn.commit()
            except psycopg.Error:
                conn.rollback()
        try:
            conn.execute("SELECT pg_advisory_unlock(%s)", (locks.ADVISORY_LOCK,))
            conn.commit()
        except psycopg.Error:
            conn.rollback()
        if textfile:
            write_metrics(conn, stats, cold_ok, success, textfile, previous)
    return stats


def stats_report(conn: psycopg.Connection) -> dict[str, Any]:
    from .loops import ORCA_CHECKED_MARKER
    out: dict[str, Any] = {}
    for table in ("source_file", "session", "turn", "message", "llm_call", "tool_call", "tool_op",
                  "subagent_spawn", "hook_event", "compaction", "git_event", "artifact", "session_event",
                  "rate_limit_sample", "cost_state", "loop_run", "lane", "parse_issue", "tool_io", "attachment",
                  "file_touch", "session_continuation", "session_embedding", "change_log"):
        out[table] = _one_row(conn.execute(f"SELECT count(*) FROM ah.{table}"))[0]
    # The Orca marker holds a digest per unlinked worker: too long to read, and no use in a report.
    out["meta"] = dict(conn.execute("SELECT key, value FROM ah.meta WHERE key NOT LIKE 'migration:%%' "
                                    "AND key <> %s", (ORCA_CHECKED_MARKER,)).fetchall())
    out["sources"] = dict(conn.execute("SELECT status, count(*) FROM ah.source_file GROUP BY 1").fetchall())
    conn.rollback()
    return out


def _same_number(a: Any, b: Any) -> bool:
    a = float(a) if isinstance(a, (int, float, Decimal)) and not isinstance(a, bool) else None
    b = float(b) if isinstance(b, (int, float, Decimal)) and not isinstance(b, bool) else None
    return a == b or (a is not None and b is not None and math.isclose(a, b, rel_tol=1e-9))


def _cost_state_start(path: Path, offset: int, stored: tuple[Any, Any, Any]) -> datetime | None:
    """startTime of the cost-state line at offset, if it is still the record stored with these totals."""
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            rec = json.loads(handle.readline())
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict) or rec.get("type") != "cost-state":
        return None
    seen = (rec.get("totalCostUSD"), rec.get("totalAPIDuration"), rec.get("totalDuration"))
    if not all(_same_number(x, y) for x, y in zip(seen, stored)):
        return None
    return parse_ts(rec.get("startTime"))


def backfill_cost_start(conn: psycopg.Connection, hot: Path | None = HOT_ROOT,
                        cold: Path | None = COLD_ROOT) -> dict[str, int]:  # archive layout only
    """Fill ah.cost_state.start_time for Claude rows parsed before migration 006.

    CostStateRow is DO NOTHING on conflict, so a refresh never revisits an old row: reread each row's
    own source line at its byte_offset instead of rebuilding. The line must still be the stored record:
    a cost-state whose total cost, API duration and total duration match the row. The hot copy is
    tried first, then the cold one. Idempotent; a source on neither tier counts as unavailable, one
    where no copy yields a matching record as unreadable, and either leaves the row untouched.
    """
    rows = conn.execute(
        "SELECT c.id, c.byte_offset, f.rel_path, c.total_cost_usd, c.api_duration_ms, c.total_duration_ms "
        "FROM ah.cost_state c JOIN ah.source_file f ON f.id = c.source_id "
        "WHERE c.agent = 'claude' AND c.start_time IS NULL ORDER BY f.rel_path, c.byte_offset").fetchall()
    stats = {"updated": 0, "unavailable": 0, "unreadable": 0}
    updates: list[tuple[datetime, int]] = []
    for row_id, offset, rel_path, *stored in rows:
        paths = [root / rel_path for root in (hot, cold) if root is not None and (root / rel_path).is_file()]
        if not paths:
            stats["unavailable"] += 1
            continue
        start = next((found for path in paths if (found := _cost_state_start(path, offset, tuple(stored)))), None)
        if start is None:
            stats["unreadable"] += 1
            continue
        updates.append((start, row_id))
    if updates:
        with conn.cursor() as cur:
            cur.executemany("UPDATE ah.cost_state SET start_time = %s WHERE id = %s AND start_time IS NULL", updates)
        conn.commit()
    stats["updated"] = len(updates)
    return stats


def _pi_lane_summary_metadata(
    entry: SourceEntry, source: dict[str, Any], uid: str, rows: list[tuple[int, str, int]]
) -> list[tuple[int, str, int, str | None]]:
    """Read only the exact indexed summary records, through the normal pi parser."""
    path = entry.path
    offset = source["indexed_offset"]
    parser_cls, version = parser_for(entry.agent, entry.role)
    if (
        entry.agent != "pi"
        or entry.role not in PI_REPARSE_ROLES
        or source["parser_version"] != version
    ):
        raise ValueError("not an indexed pi transcript")
    ctx = FileContext(
        str(path),
        entry.rel_path,
        entry.namespace,
        entry.agent,
        entry.profile,
        entry.machine,
        entry.role,
    )

    def identity(st: os.stat_result) -> tuple[int, ...]:
        return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    def read_record(handle, pos: int) -> tuple[dict[str, Any], LinePos]:
        if not 0 <= pos < offset:
            raise ValueError("offset outside indexed prefix")
        if pos:
            handle.seek(pos - 1)
            if handle.read(1) != b"\n":
                raise ValueError("offset not at a record boundary")
        else:
            handle.seek(0)
        raw = handle.readline(min(BATCH_BYTES, offset - pos))
        if not raw.endswith(b"\n"):
            raise ValueError("incomplete record")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise TypeError("record is not an object")
        return value, LinePos(pos, len(raw), 0)

    patched = []
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        st = os.fstat(handle.fileno())
        if (
            not stat_mode.S_ISREG(st.st_mode)
            or st.st_size != offset
            or st.st_mtime_ns != source["mtime_ns"]
            or identity(st) != identity(path.lstat())
            or not prefix_verified(source, path)
        ):
            raise ValueError("source differs from indexed observation")
        header, hpos = read_record(handle, 0)
        if header.get("type") != "session" or header.get("id") != uid:
            raise ValueError("source does not own this session")
        parser = parser_cls(ctx, {})
        list(parser.line(header, hpos))
        for call_id, response_id, pos in rows:
            record, record_pos = read_record(handle, pos)
            if (
                record.get("type") != "usage"
                or record.get("kind") != "subagent"
                or not parse_ts(record.get("timestamp"))
            ):
                raise ValueError("not a dated lane summary")
            parsed = [r for r in parser.line(record, record_pos) if isinstance(r, model.LlmCallRow)]
            if len(parsed) != 1 or parsed[0].response_id != response_id:
                raise ValueError("stored summary key differs")
            row = parsed[0]
            if row.pi_lane_run_id is not None and row.pi_lane_step is not None:
                patched.append((call_id, row.pi_lane_run_id, row.pi_lane_step, row.provider))
        if identity(st) != identity(os.fstat(handle.fileno())) or identity(st) != identity(
            path.lstat()
        ):
            raise ValueError("source changed during read")
    return patched


def backfill_pi_lane_usage(
    conn: psycopg.Connection,
    sources: dict[str, Path],
    namespace: str,
    uid: str,
    *,
    dry_run: bool = False,
    log=print,
) -> dict[str, int | bool]:
    """Fill missing lane-summary identity for one existing pi session, without replay or new sources."""
    if not namespace.startswith("pi-") or namespace not in sources:
        raise SystemExit("pi lane usage repair needs one configured pi namespace")
    if not try_lock(conn):
        raise SystemExit("pi lane usage repair refused: another index run holds the lock")
    try:
        if _one_row(
            conn.execute("SELECT EXISTS (SELECT 1 FROM ah.meta WHERE key='rebuild_in_progress')")
        )[0]:
            raise SystemExit("pi lane usage repair refused: catalogue rebuild in progress")
        columns = (
            "id",
            "rel_path",
            "indexed_offset",
            "checkpoint_start",
            "checkpoint_sha256",
            "head_sha256",
            "mtime_ns",
            "parser_version",
        )
        candidates = conn.execute(
            """
            SELECT f.id, f.rel_path, f.indexed_offset, f.checkpoint_start, f.checkpoint_sha256,
                   f.head_sha256, f.mtime_ns, f.parser_version, c.id, c.response_id, c.byte_offset
            FROM ah.session s JOIN ah.llm_call c ON c.session_id = s.id
            JOIN ah.source_file f ON f.id = c.source_id AND f.namespace = s.namespace
            WHERE s.agent='pi' AND s.agent_id='' AND s.namespace=%s AND s.session_uid=%s AND NOT s.is_stub
              AND c.agent='pi' AND c.stop_reason='usage:subagent'
              AND c.pi_lane_run_id IS NULL AND c.pi_lane_step IS NULL
            ORDER BY f.id, c.byte_offset
        """,
            (namespace, uid),
        ).fetchall()
        entries = inventory_map({namespace: sources[namespace]}) if candidates else {}
        report: dict[str, int | bool] = {
            "candidate_rows": len(candidates),
            "eligible_rows": 0,
            "refused_sources": 0,
            "updated_rows": 0,
            "dry_run": dry_run,
        }
        plan = []
        for key, group in groupby(candidates, key=lambda r: r[: len(columns)]):
            source = dict(zip(columns, key))
            entry = entries.get(source["rel_path"])
            rows = [r[len(columns) :] for r in group]
            try:
                if entry is None:
                    raise ValueError("source is not in the hot inventory")
                found = _pi_lane_summary_metadata(entry, source, uid, rows)
            except OSError, TypeError, ValueError:
                report["refused_sources"] += 1
                continue
            report["eligible_rows"] += len(found)
            plan.extend(
                (run, step, provider, call_id, source["id"])
                for call_id, run, step, provider in found
            )
        if plan and not dry_run and not report["refused_sources"]:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    UPDATE ah.llm_call SET pi_lane_run_id=%s, pi_lane_step=%s, provider=COALESCE(provider,%s)
                    WHERE id=%s AND source_id=%s AND agent='pi' AND stop_reason='usage:subagent'
                      AND pi_lane_run_id IS NULL AND pi_lane_step IS NULL
                """,
                    plan,
                )
                if cur.rowcount != len(plan):
                    raise ValueError("lane usage changed during repair")
            conn.execute(
                """
                INSERT INTO ah.dirty_session (session_id)
                SELECT id FROM ah.session WHERE agent='pi' AND agent_id='' AND namespace=%s AND session_uid=%s
                ON CONFLICT DO NOTHING
            """,
                (namespace, uid),
            )
            post_passes(conn)
            conn.commit()
            report["updated_rows"] = len(plan)
        log(json.dumps(report))
        return report
    finally:
        conn.rollback()
        unlock(conn)


# Progress observations survive source rewrites (multiple independent sources can observe a
# request), but remain derived data and are explicitly truncated on a full rebuild.
DATA_TABLES = ("request_progress", "request_recovery", "request_incident", "loops", "lane", "loop_run", "orca_task_run", "session_rollup", "dirty_session", "parse_issue", "record_type_seen", "cost_state",
               "pi_run_response", "rate_limit_sample", "session_event", "artifact", "git_event", "compaction", "hook_event",
               "subagent_spawn", "subagent_meta", "tool_op", "tool_call", "llm_call", "message", "turn", "tool_io", "attachment",
               "file_touch", "session_continuation", "session_embedding", "session", "repo", "source_file")
# Never truncated: change_log, refresh_log (consumer cursors), collector tables, ah.embedding (paid cache).
POST_LOAD_INDEXES = ("message_search_idx", "tool_io_search_idx")


def try_lock(conn: psycopg.Connection) -> bool:
    got = _one_row(conn.execute("SELECT pg_try_advisory_lock(%s)", (locks.ADVISORY_LOCK,)))[0]
    conn.commit()
    return bool(got)


def unlock(conn: psycopg.Connection) -> None:
    try:
        conn.execute("SELECT pg_advisory_unlock(%s)", (locks.ADVISORY_LOCK,))
        conn.commit()
    except psycopg.Error:
        conn.rollback()


def rebuild(conn: psycopg.Connection, hot: Path | None = HOT_ROOT, cold: Path | None = COLD_ROOT,
            textfile: Path | None = TEXTFILE, log=print, sources: dict[str, Path] | None = None,
            cold_sources: dict[str, Path] | None = None) -> RunStats:
    """Empty every derived table and re-index from JSONL (parser upgrades, breaking fixes).

    The reader fence stays closed until the complete load, relink and indexes succeed.
    Operators must drain whole logical consumer reads before starting (see CONTRACT.md).
    With the archive layout it refuses unless
    the cold archive is mounted with fresh receipts, so a rebuild can never silently drop cold-only
    history. Source maps optionally union cold directories, preferring hot copies, and refuse
    before mutation if protected namespaces have unreadable cold trees or missing transcripts.
    """
    source_entries = None
    if sources is not None and cold_sources:
        source_entries, report = check_rebuild_sources(conn, sources, cold_sources)
        failures = [f'{n} count={r["count"]}' for n, r in report.items() if r['refused']]
        if failures:
            raise SystemExit('rebuild refused: ' + '; '.join(failures))
        conn.commit()
    if sources is None and not cold_tier_ok(cold):
        raise SystemExit("rebuild refused: cold archive missing or receipts older than 48 h")
    if not try_lock(conn):
        raise SystemExit("rebuild refused: another index run holds the lock")
    try:
        if sources is None and not cold_tier_ok(cold):
            raise SystemExit("rebuild refused: cold archive missing or receipts older than 48 h")
        # A writer may have added protected paths after the read-only preflight.
        # Re-inventory and validate the current catalogue while holding its lock,
        # before dropping indexes, updating rows, or truncating any table.
        if sources is not None and cold_sources:
            source_entries, report = check_rebuild_sources(conn, sources, cold_sources)
            failures = [f'{n} count={r["count"]}' for n, r in report.items() if r['refused']]
            if failures:
                raise SystemExit('rebuild refused: ' + '; '.join(failures))
            conn.commit()
        # Freeze a readable source inventory before removing any catalogue content.
        # Optional missing hot tiers may use their protected cold source.
        if sources is not None:
            hot_sources = {n: p for n, p in sources.items()
                           if p.exists() or n not in (cold_sources or {})}
            strict_hot = inventory_map(hot_sources, strict=True)
            if source_entries is None:
                source_entries = strict_hot
            else:
                for rel, entry in strict_hot.items():
                    if rel in source_entries:
                        entry.cold = source_entries[rel].cold
                        if entry.host_sidecar is None:
                            entry.host_sidecar = source_entries[rel].host_sidecar
                    source_entries[rel] = entry
        else:
            source_entries = inventory(hot, cold, strict=True)
        mark_superseded(source_entries)
        # Deploying this package must install its SQL guard before the destructive commit,
        # even when the periodic indexer has not yet applied the new analytics hash.
        apply_schema(conn)
        conn.commit()
        with conn.transaction():
            for index in POST_LOAD_INDEXES:
                conn.execute(f"DROP INDEX IF EXISTS ah.{index}")
            # Remember stable session keys before IDs are recycled. The columns also survive an
            # interrupted rebuild, unlike a temporary map confined to this connection.
            for table, agent_col, agent_id_col in (("session_summary", "agent", "agent_id"),
                                                    ("session_topic", "session_agent", "session_agent_id")):
                conn.execute(f"UPDATE ah.{table} j SET {agent_col} = s.agent, "
                             f"session_uid = s.session_uid, {agent_id_col} = s.agent_id "
                             "FROM ah.session s WHERE j.session_id = s.id")
                conn.execute(f"UPDATE ah.{table} SET session_id = NULL WHERE session_id IS NOT NULL")
            conn.execute("TRUNCATE " + ", ".join(f"ah.{t}" for t in DATA_TABLES) + " RESTART IDENTITY CASCADE")
            # Derived enrichment is re-derived from scratch; collector-owned tables are kept.
            conn.execute("DELETE FROM ah.meta WHERE key IN ('task_ref_hash', 'task_mention_hash', 'loops_links_projection_v1', 'loops_links_projection_v2', 'loops_links_projection_v3', 'loops_identity_v3_projection_v1')")
            # The embedder skips while this is set (it never holds the refresh lock across API calls).
            conn.execute("INSERT INTO ah.meta (key, value) VALUES ('rebuild_in_progress', now()::text) "
                         "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
            # Durable: embed-gc never deletes vectors within 7 days of ah.chunk being emptied.
            conn.execute("INSERT INTO ah.meta (key, value) VALUES ('chunks_reset_at', now()::text) "
                         "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
            # Consumers of the change feed see one marker, then every session again as it reloads.
            marker = new_refresh(conn, "rebuild")
            conn.execute("INSERT INTO ah.change_log (refresh_id, agent, session_uid, agent_id, kind) "
                         "VALUES (%s, '*', '*', '', 'rebuild')", (marker,))
            finish_refresh(conn, marker, True)
        # Keep the outer session lock through refresh and finalisation. refresh takes its own
        # re-entrant lock on this connection and releases only that nested acquisition.
        stats = refresh(conn, hot, cold, None, None, textfile, log, kind="rebuild",
                        sources=sources, source_entries=source_entries)
        if stats.lock_held:
            raise SystemExit("rebuild incomplete: another run holds the lock; reader fence retained")
        if stats.errors:
            return stats  # Failed source loads must not advertise a complete generation.
        # A path may disappear after inventory. process_source can skip a failed stat,
        # so verify that each retained transcript/artifact produced its source row.
        # Progress and subagent-meta sidecars are optional bounded observations and may validly be skipped.
        expected = {rel for rel, entry in source_entries.items() if entry.role not in SIDECAR_ROLES}
        loaded = {row[0] for row in conn.execute("SELECT rel_path FROM ah.source_file")}
        conn.commit()
        missing = expected - loaded
        if missing:
            stats.errors += len(missing)
            log(json.dumps({"rebuild_incomplete_sources": len(missing)}))
            return stats
        with conn.transaction():
            for table, agent_col, agent_id_col in (("session_summary", "agent", "agent_id"),
                                                    ("session_topic", "session_agent", "session_agent_id")):
                conn.execute(f"UPDATE ah.{table} j SET session_id = s.id FROM ah.session s "
                             f"WHERE j.{agent_col} = s.agent AND j.session_uid = s.session_uid "
                             f"AND j.{agent_id_col} = s.agent_id AND j.session_id IS DISTINCT FROM s.id")
        create_post_load_indexes(conn)
        # Publish availability only after every source and all derived projections succeeded.
        # An exception anywhere above keeps the already-committed fence, without an age expiry.
        with conn.transaction():
            conn.execute("INSERT INTO ah.meta (key, value) VALUES ('chunks_reset_at', now()::text) "
                         "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
            conn.execute("DELETE FROM ah.meta WHERE key = 'rebuild_in_progress'")
        return stats
    finally:
        unlock(conn)


# --- prompt reclassification -------------------------------------------------------------------

# Parsers whose prompt rows a reclassify run may reparse: the shared prompt classifier splits injected
# text (common.split_prompt_injections) and sets the prompt origin, including 'automation'.
RECLASSIFY_AGENTS = ("claude", "codex", "pi", "opencode", "antigravity")
# Of those, the parsers whose prompt rows the injection splitter classifies.
INJECTION_AGENTS = ("claude", "codex")
# Tables whose rows name the source that contributed them to a session.
_SESSION_SOURCE_TABLES = ("message", "llm_call", "tool_call", "tool_op", "turn", "session_event",
                          "hook_event", "compaction")


def reclassify_candidates(conn: psycopg.Connection) -> list[int]:
    """Sessions holding a stored prompt row that the current prompt classifier would split.

    Read-only. A cheap text prefilter bounds the scan; the classifier itself decides. The
    stored text carries no record provenance, so this may over-select a typed prompt: its
    reparse is then a no-op. The reparse, not this selection, is authoritative."""
    from .common import (
        LEGACY_PEER_PREFIX,
        PROMPT_INJECTION_CLASSES,
        automation_prefixes,
        prompt_origin,
        split_prompt_injections,
    )

    tags = "|".join(re.escape(tag) for tag in PROMPT_INJECTION_CLASSES)
    sessions: set[int] = set()
    with conn.cursor(name="reclassify_candidates") as cur:
        cur.execute(
            "SELECT m.session_id, m.text FROM ah.message m JOIN ah.session s ON s.id = m.session_id "
            "WHERE s.agent = ANY(%s) AND m.message_class IN ('human_prompt', 'queued_prompt') "
            "AND (strpos(m.text, %s) > 0 OR m.text ~ %s)",
            (list(INJECTION_AGENTS), LEGACY_PEER_PREFIX.rstrip("\n"), f"</?({tags})[\\s>]"))
        for session_id, text in cur:
            if session_id not in sessions and text and split_prompt_injections(text, legacy_peer=True)[1]:
                sessions.add(session_id)
    # Automation origin takes precedence over pasted, typed and (Codex) skill, so a stored prompt with any of
    # those origins that now starts with a configured prefix, and a prompt
    # stored as automation that no longer does (the prefix list changed). Both need the reparse.
    prefixes = automation_prefixes()
    like = [p.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for p in prefixes]
    with conn.cursor(name="reclassify_automation") as cur:
        cur.execute(
            "SELECT m.session_id, m.text, m.prompt_origin FROM ah.message m JOIN ah.session s ON s.id = m.session_id "
            "WHERE s.agent = ANY(%s) AND m.message_class IN ('human_prompt', 'queued_prompt') "
            "AND (m.prompt_origin = 'automation' OR (m.prompt_origin IN ('typed', 'pasted', 'skill') "
            "AND ltrim(m.text, E' \\t\\r\\n\\f\\013') LIKE ANY(%s)))",
            (list(RECLASSIFY_AGENTS), like))
        for session_id, text, stored in cur:
            if session_id not in sessions and text and (prompt_origin(text) == "automation") != (stored == "automation"):
                sessions.add(session_id)
    conn.commit()
    return sorted(sessions)


def _prompt_rows(conn: psycopg.Connection, sessions: list[int]) -> int:
    return _one_row(
        conn.execute("SELECT count(*) FROM ah.message WHERE session_id = ANY(%s) "
                     "AND message_class IN ('human_prompt', 'queued_prompt')", (sessions,))
    )[0]


def reclassify_prompts(conn: psycopg.Connection, hot: Path | None = HOT_ROOT, cold: Path | None = COLD_ROOT,
                       *, sources: dict[str, Path] | None = None, cold_sources: dict[str, Path] | None = None,
                       dry_run: bool = False, log=print) -> dict[str, int]:
    """Reparse, from their unchanged sources, the sessions whose stored prompts predate the classifier.

    Historical prompt rows keep the class an older classifier gave them; an incremental index never
    revisits indexed bytes. This reparses every source contributing to an affected session from
    byte zero with the current parser and runs the post-pass, in ONE transaction under the writer
    lock: readers see the old complete rows or the new complete rows, never a partial transcript,
    and no rebuild marker is involved. Each changed session gets a `content` change_log row and a
    new fingerprint. Refuses before any write while a rebuild is marked, when another run holds the
    lock, or when any required source is missing, unreadable or no longer matches its indexed
    prefix. Session human-activity bounds are reset first so they are recomputed, not merged."""
    if _one_row(conn.execute("SELECT EXISTS (SELECT 1 FROM ah.meta WHERE key = 'rebuild_in_progress')"))[0]:
        conn.rollback()
        raise SystemExit("reclassify refused: catalogue rebuild in progress")
    conn.commit()
    if not try_lock(conn):
        raise SystemExit("reclassify refused: another index run holds the lock")
    try:
        if _one_row(conn.execute("SELECT EXISTS (SELECT 1 FROM ah.meta WHERE key = 'rebuild_in_progress')"))[0]:
            raise SystemExit("reclassify refused: catalogue rebuild in progress")
        sessions = reclassify_candidates(conn)
        union = " UNION ".join(f"SELECT source_id FROM ah.{t} WHERE session_id = ANY(%(s)s)"
                               for t in _SESSION_SOURCE_TABLES)
        columns = ("id", "rel_path", "indexed_offset", "line_count", "checkpoint_start", "checkpoint_sha256",
                   "head_sha256", "parser_version", "parser_state", "status", "mtime_ns", "tier")
        existing = [dict(zip(columns, row)) for row in conn.execute(
            f"SELECT {', '.join(columns)} FROM ah.source_file WHERE id IN ({union}) ORDER BY rel_path",
            {"s": sessions})]
        before = _prompt_rows(conn, sessions)
        conn.commit()
        report = {"sessions": len(sessions), "sources": len(existing), "prompt_rows_before": before,
                  "refused_sources": 0}
        if sources is not None:
            entries = check_rebuild_sources(conn, sources, cold_sources)[0] if cold_sources else inventory_map(sources)
        else:
            entries = inventory(hot, cold)
        known_v2 = [
            r[0]
            for r in conn.execute(
                "SELECT rel_path FROM ah.source_file WHERE agent = 'opencode' AND file_role = 'opencode_v2'"
            )
        ]
        mark_superseded(entries, known_v2)
        conn.commit()
        plan: list[tuple[dict[str, Any], SourceEntry, os.stat_result]] = []
        for row in existing:
            entry = entries.get(row["rel_path"])
            stat = None
            if entry is not None:
                try:
                    stat = entry.path.stat()
                except OSError:
                    stat = None
            if (entry is None or stat is None or entry.role in SIDECAR_ROLES
                    or entry.agent not in RECLASSIFY_AGENTS
                    or row["status"] != "indexed" or stat.st_size < (row["indexed_offset"] or 0)
                    # A parser upgrade needs a rebuild (see _process_source); never mix versions here.
                    or row["parser_version"] != parser_for(entry.agent, entry.role)[1]
                    or not prefix_verified(row, entry.path) or not _readable_through(entry.path, stat.st_size)):
                report["refused_sources"] += 1
                continue
            plan.append((row, entry, stat))
        if report["refused_sources"]:
            log(json.dumps(report))
            raise SystemExit(f"reclassify refused: {report['refused_sources']} source(s) missing, "
                             "unreadable or changed since indexing; index them first")
        if dry_run or not sessions:
            log(json.dumps({**report, "dry_run": dry_run}))
            return report
        stats = RunStats()
        writer = Writer(conn)
        with conn.transaction():
            refresh_id = new_refresh(conn, "refresh")
            conn.execute("UPDATE ah.session SET first_human_at = NULL, last_human_at = NULL WHERE id = ANY(%s)",
                         (sessions,))
            conn.execute("INSERT INTO ah.dirty_session (session_id) SELECT unnest(%s::bigint[]) "
                         "ON CONFLICT DO NOTHING", (sessions,))
            for row, entry, stat in plan:
                source_id = row["id"]
                tier_cols = (entry.tier, entry.hot is not None, entry.cold is not None, stat.st_size, stat.st_mtime_ns)
                if entry.superseded:
                    # A legacy OpenCode file whose native export arrived since it was indexed: drop
                    # its rows rather than reparse them beside the native ones.
                    _supersede(conn, source_id, row["parser_version"], tier_cols, stats)
                    continue
                purge_source(conn, source_id)
                parser_cls, parser_version = parser_for(entry.agent, entry.role)
                ctx = FileContext(str(entry.path), entry.rel_path, entry.namespace, entry.agent, entry.profile,
                                  entry.machine, entry.role)
                _parse_batches(conn, writer, entry.path, ctx, source_id, stat, tier_cols, parser_cls, parser_version,
                               0, 0, {}, stats, commit=False, skip_nested_calls=entry.skip_nested_calls)
                conn.execute(
                    "INSERT INTO ah.parse_issue (source_id, byte_offset, kind, detail) VALUES (%s,-1,'prompt_reclassified',%s) "
                    "ON CONFLICT (source_id, byte_offset, kind) WHERE byte_offset = -1 OR kind = 'nul_tail' "
                    "DO UPDATE SET detail = EXCLUDED.detail, created_at = now()",
                    (source_id, parser_version))
            post_passes(conn, refresh_id)
            finish_refresh(conn, refresh_id, True)
            report["prompt_rows_after"] = _prompt_rows(conn, sessions)
            report["change_log_rows"] = _one_row(
                conn.execute("SELECT count(*) FROM ah.change_log WHERE refresh_id = %s", (refresh_id,))
            )[0]
            report["refresh_id"] = refresh_id
        conn.commit()
        log(json.dumps(report))
        return report
    finally:
        conn.rollback()
        unlock(conn)

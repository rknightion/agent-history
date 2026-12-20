"""OpenCode native transcripts: the "opencode.v2" exporter file and the plugin's hooks file.

An OpenCode session is spooled as up to three append-only files in one project directory:

- `<session>.v2.jsonl`, written by the exporter from OpenCode's own database (role `opencode_v2`);
- `<session>.hooks.jsonl`, written by the plugin with what the database does not hold (role `opencode_hooks`);
- `<session>.jsonl`, the older Claude-shaped plugin file, superseded by a `.v2.jsonl` sibling (load.py).

Every line is an envelope `{"format": "opencode.v2", "record", "uuid", "timestamp", "sessionId", ...}`.
A later line with the same record key supersedes an earlier one. A message that is written again
(its content changed, or it settled after being exported unsettled) is retracted first: the parser
yields a `RetractRow` naming the earlier line, and the loader deletes every row that line wrote before
it writes the new ones. CONTRACT.md ("OpenCode native transcripts") is the mapping.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from typing import Any, ClassVar

from .common import (
    BOUNDED_STATE_SECONDS,
    artifact_kind,
    as_int,
    as_str,
    cmd_verb,
    git_event_extras,
    git_from_output,
    git_ops_from_command,
    json_size,
    linked_paths,
    parse_ts,
    prompt_origin,
    ssh_target,
)
from .model import (
    ArtifactRow,
    AttachmentRow,
    CompactionRow,
    ContinuationRow,
    FileContext,
    FileTouchRow,
    GitEventRow,
    LinePos,
    LlmCallRow,
    MessageRow,
    ParseIssueRow,
    RecordTypeRow,
    RetractRow,
    Row,
    SessionEventRow,
    SessionKey,
    SessionRow,
    SubagentSpawnRow,
    ToolCallRow,
    ToolIoRow,
    TurnRow,
)

AGENT = "opencode"
FORMAT = "opencode.v2"
# Bump when a change must reach rows already indexed: the loader purges and reparses each native
# file whose stored version differs (the files own all their rows).
# 2: MCP server and tool on direct MCP calls, and Code Mode inner calls as their own rows.
# 3: adopt OpenCode 2.4.6+/2.5.0 schema tables (artifact, codemode_repl_*) and automation records.
PARSER_VERSION = "3"
# 2: skip nested_call rows when an opencode_v2 export covers the session.
HOOKS_PARSER_VERSION = "2"

EXPORT_RECORDS = {
    "session",
    "message",
    "instructions",
    "blob",
    "job",
    "removed",
    "schema",
    "inbox",
    "instruction_entry",
    "blob_v2",
    "automation",
}
# Every table and column OpenCode 2.5.0 holds (read live on 9 December 2026), plus the `env_secret`
# table OpenCode 2.5.1 adds, the `automation.timeout` column and `blob_ref_v2` table a newer
# OpenCode adds (seen in 2.6.4), the `session_asset` table (seen in 2.6.6) and the
# `session_v2.doorbell` column (upstream migration 20261218030000), exported or not.
# These are names only: nothing here reads a table's rows. A name outside the set is drift: an
# `unknown_field` (column) or `unknown_type` (table) parse issue. Update it in the change that
# adopts a new OpenCode version.
KNOWN_COLUMNS: dict[str, frozenset[str]] = {
    "account_state": frozenset(
        (
            "active_account_id",
            "active_org_id",
            "id",
        )
    ),
    "account": frozenset(
        (
            "access_token",
            "email",
            "id",
            "refresh_token",
            "time_created",
            "time_updated",
            "token_expiry",
            "url",
        )
    ),
    "control_account": frozenset(
        (
            "access_token",
            "active",
            "email",
            "refresh_token",
            "time_created",
            "time_updated",
            "token_expiry",
            "url",
        )
    ),
    "automation": frozenset(
        (
            "action",
            "directory",
            "event_position",
            "expires_at",
            "failures",
            "id",
            "last_message_id",
            "last_outcome",
            "last_output",
            "last_run_at",
            "name",
            "next_due_at",
            "project_id",
            "retry_at",
            "run_count",
            "session_id",
            "state",
            "status",
            "time_created",
            "time_updated",
            "timeout",
            "trigger",
            "tz",
        )
    ),
    "credential": frozenset(
        (
            "active",
            "connector_id",
            "id",
            "integration_id",
            "label",
            "method_id",
            "time_created",
            "time_updated",
            "value",
        )
    ),
    "event_sequence": frozenset(
        (
            "aggregate_id",
            "owner_id",
            "seq",
        )
    ),
    "event": frozenset(
        (
            "aggregate_id",
            "created",
            "data",
            "id",
            "seq",
            "type",
        )
    ),
    "job": frozenset(
        (
            "child_session_id",
            "error",
            "id",
            "kind",
            "notification_id",
            "output",
            "recovery",
            "session_id",
            "status",
            "time_created",
            "time_updated",
            "title",
        )
    ),
    "kv": frozenset(
        (
            "key",
            "time_created",
            "time_updated",
            "value",
        )
    ),
    "machine": frozenset(
        (
            "id",
            "key",
            "time_created",
        )
    ),
    "permission": frozenset(
        (
            "action",
            "id",
            "project_id",
            "resource",
            "time_created",
            "time_updated",
        )
    ),
    "project_directory": frozenset(
        (
            "directory",
            "project_id",
            "strategy",
            "time_created",
            "type",
        )
    ),
    "project": frozenset(
        (
            "commands",
            "icon_color",
            "icon_url",
            "icon_url_override",
            "id",
            "name",
            "sandboxes",
            "time_active",
            "time_archived",
            "time_created",
            "time_initialized",
            "time_updated",
            "vcs",
            "worktree",
        )
    ),
    "blob_ref": frozenset(
        (
            "hash",
            "message_id",
            "seq",
            "session_id",
        )
    ),
    "blob": frozenset(
        (
            "bytes",
            "data",
            "hash",
            "height",
            "mime",
            "time_created",
            "width",
        )
    ),
    "instruction_blob": frozenset(
        (
            "hash",
            "value",
        )
    ),
    "instruction_entry": frozenset(
        (
            "key",
            "removed",
            "session_id",
            "time_created",
            "time_updated",
            "value",
        )
    ),
    "instruction_state": frozenset(
        (
            "current_values",
            "epoch_start",
            "initial_values",
            "session_id",
            "through_seq",
        )
    ),
    "session_inbox": frozenset(
        (
            "delivery",
            "enqueued_seq",
            "id",
            "payload",
            "session_id",
            "time_created",
            "type",
            "wake_on_restart",
        )
    ),
    "session_message": frozenset(
        (
            "data",
            "id",
            "seq",
            "session_id",
            "time_created",
            "time_updated",
            "type",
        )
    ),
    "session_part": frozenset(
        (
            "call_id",
            "data",
            "message_id",
            "ordinal",
            "session_id",
            "time_created",
            "time_updated",
            "type",
        )
    ),
    "session_v2": frozenset(
        (
            "agent",
            "cost",
            "directory",
            "doorbell",
            "fork_boundary",
            "fork_session_id",
            "id",
            "idle_outcome",
            "metadata",
            "model",
            "parent_id",
            "path",
            "permission",
            "project_id",
            "resume_attempts",
            "revert",
            "share_url",
            "slug",
            "summary_additions",
            "summary_deletions",
            "summary_diffs",
            "summary_files",
            "time_archived",
            "time_busy",
            "time_compacting",
            "time_created",
            "time_idle",
            "time_suspended",
            "time_updated",
            "time_viewed",
            "title",
            "tokens_cache_read",
            "tokens_cache_write",
            "tokens_input",
            "tokens_output",
            "tokens_reasoning",
            "version",
            "workspace_id",
        )
    ),
    "space": frozenset(
        (
            "key",
            "revision",
            "space",
            "value",
        )
    ),
    "workspace": frozenset(
        (
            "binding",
            "created_at",
            "id",
            "last_used_at",
            "provider",
        )
    ),
    "worktree": frozenset(
        (
            "directory",
            "project_id",
            "strategy",
            "time_created",
        )
    ),
    "migration": frozenset(
        (
            "id",
            "time_completed",
        )
    ),
    "blob_v2": frozenset(
        (
            "bytes",
            "duration_ms",
            "hash",
            "height",
            "id",
            "metadata",
            "mime",
            "name",
            "session_id",
            "time_created",
            "time_updated",
            "width",
        )
    ),
    "artifact": frozenset(
        (
            "destination",
            "directory",
            "entry",
            "id",
            "manifest",
            "project_id",
            "provider",
            "receipt",
            "session_id",
            "time_created",
            "time_updated",
            "title",
            "url",
            "visibility",
        )
    ),
    "codemode_repl_blob": frozenset(
        (
            "bytes",
            "data",
            "hash",
        )
    ),
    "codemode_repl_blob_ref": frozenset(
        (
            "hash",
            "session_id",
        )
    ),
    "codemode_repl_session": frozenset(
        (
            "bytes",
            "metadata",
            "root_blob",
            "session_id",
            "time_updated",
            "visible_seq",
        )
    ),
    "env_secret": frozenset(
        (
            "id",
            "name",
            "project_id",
            "scope",
            "scope_key",
            "time_created",
            "time_updated",
            "value",
        )
    ),
    "blob_ref_v2": frozenset(
        (
            "blob_id",
            "message_id",
            "seq",
            "session_id",
        )
    ),
    "session_asset": frozenset(
        (
            "blob_id",
            "bytes",
            "call_id",
            "duration_ms",
            "environment_id",
            "height",
            "id",
            "key",
            "message_id",
            "mime",
            "name",
            "path",
            "position",
            "seq",
            "session_id",
            "source",
            "text",
            "time_created",
            "time_updated",
            "type",
            "width",
        )
    ),
}
# The table an export record's body (or each of a message's `parts`) carries the columns of. `blob` has
# its columns beside the envelope, and `blob_v2` adds the exporter's base64 `data`.
BODY_TABLE = {
    "session": "session_v2",
    "message": "session_message",
    "job": "job",
    "inbox": "session_inbox",
    "instruction_entry": "instruction_entry",
    "blob_v2": "blob_v2",
    "automation": "automation",
}
ENVELOPE_KEYS = frozenset(("format", "record", "uuid", "timestamp", "sessionId"))
BLOB_EXTRA = frozenset(("messageID",))
BLOB_V2_EXTRA = frozenset(("data",))
DRIFT_MAX = 1024  # distinct drift details remembered per file
HOOK_RECORDS = {"context", "nested_call"}
MESSAGE_TYPES = {
    "user",
    "assistant",
    "synthetic",
    "system",
    "skill",
    "shell",
    "compaction",
    "idle",
    "agent-switched",
    "model-switched",
    "location-switched",
}
TURN_STATUS = {"succeeded": "completed", "failed": "error", "interrupted": "aborted"}
BUILTIN_TOOLS = {
    "shell",
    "read",
    "write",
    "edit",
    "patch",
    "glob",
    "grep",
    "webfetch",
    "websearch",
    "todo",
    "question",
    "skill",
    "execute",
    "subagent",
    "cd",
    "artifact",
    "automation",
    "image-generate",
    "video-generate",
    "session-search",
    "session-interrupt",
    "mcp-resource",
}
SHELL_TOOLS = {"shell"}
SPAWN_TOOL = "subagent"
CODEMODE_TOOL = "execute"
# The instructions that name a session's MCP servers, and OpenCode's own Code Mode namespace.
MCP_GUIDANCE_KEY = "core/mcp-guidance"
CODEMODE_KEY = "core/codemode"
OPENCODE_NAMESPACE = "opencode"
MCP_PENDING_MAX = 4096  # calls kept waiting for a server list; the oldest go first
MCP_UNSAFE = re.compile(r"[^a-zA-Z0-9_-]")
READ_TOOLS = {"read"}
CHANGE_STATUS = {"added": "create", "deleted": "delete", "modified": "edit"}
ARTIFACT_ACTION = {"read": "read", "write": "written", "edit": "edited"}
PENDING_STATES = {"running", "streaming"}
MESSAGES_MAX = (
    4096  # retraction offsets kept per file; older than a day of transcript time are dropped first
)
SPAWNS_MAX = 512
REASONING_SECRET_KEYS = ("encrypt", "signature", "redact")


def _dt(value: Any) -> datetime | None:
    """OpenCode's epoch milliseconds (or an ISO string) as an aware UTC datetime."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000, UTC)
        except OverflowError, OSError, ValueError:
            return None
    return parse_ts(value)


def _ms_between(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None:
        return None
    value = int((end - start).total_seconds() * 1000)
    return value if value >= 0 else None


def _dumps(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _usd(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _b64_bytes(data: Any) -> int | None:
    if not isinstance(data, str):
        return None
    return (len(data) * 3) // 4 - data.count("=", max(0, len(data) - 2))


def _textual(mime: str | None) -> bool:
    return bool(mime) and (
        mime.startswith("text/") or mime in {"application/json", "application/xml"}
    )


def _decode_text(data: Any, mime: str | None) -> str | None:
    if not _textual(mime) or not isinstance(data, str):
        return None
    try:
        return base64.b64decode(data, validate=False).decode("utf-8")
    except ValueError, UnicodeDecodeError:
        return None


def _attachment_kind(mime: str | None) -> str:
    if mime and mime.startswith("image/"):
        return "image"
    if mime == "application/pdf":
        return "document"
    return "file"


def _content_text(content: Any) -> str | None:
    """Text of a Tool.Content list: the text parts joined, exactly as recorded."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    texts = [
        p["text"]
        for p in content
        if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
    ]
    return "\n".join(texts) if texts else None


def _content_files(content: Any) -> list[dict[str, Any]]:
    """Binary parts of a Tool.Content list as metadata: index, type, mime, name and decoded size."""
    if not isinstance(content, list):
        return []
    out = []
    for index, part in enumerate(content):
        if not isinstance(part, dict) or part.get("type") != "file":
            continue
        uri = as_str(part.get("uri")) or ""
        size = None
        if uri.startswith("data:") and ";base64," in uri:
            size = _b64_bytes(uri.split(";base64,", 1)[1])
        entry: dict[str, Any] = {
            "index": index,
            "type": "file",
            "mime": as_str(part.get("mime")),
            "bytes": size,
        }
        if as_str(part.get("name")):
            entry["name"] = part["name"][:200]
        if uri.startswith("media:"):
            entry["hash"] = uri.removeprefix("media:")[:64]
        out.append(entry)
    return out


def mcp_namespace(server: str) -> str:
    """OpenCode's tool namespace for an MCP server: every character outside [a-zA-Z0-9_-] becomes _.

    A direct MCP tool is named `<namespace>_<tool>`, a Code Mode one `<namespace>.<tool>`.
    """
    return MCP_UNSAFE.sub("_", server)


def mcp_servers(guidance: Any, codemode: Any) -> tuple[dict[str, str], list[str]]:
    """The MCP namespaces a session's instructions name, each mapped to its server's name, and the
    Code Mode namespaces that are OpenCode's own.

    `core/mcp-guidance` lists the MCP servers that have instructions. A `core/codemode` namespace
    is an MCP server's unless it is `opencode` or carries a description: OpenCode describes only
    the namespaces it registers itself (`automation`, `opencode`), never an MCP server's.
    """
    servers: dict[str, str] = {}
    own: list[str] = []
    for item in guidance if isinstance(guidance, list) else []:
        server = as_str(item.get("server")) if isinstance(item, dict) else None
        if server:
            servers[mcp_namespace(server)] = server
    namespaces = _obj(codemode).get("namespaces")
    for item in namespaces if isinstance(namespaces, list) else []:
        name = as_str(item.get("name")) if isinstance(item, dict) else None
        if not name or name in servers:
            continue
        if name == OPENCODE_NAMESPACE or "description" in item:
            own.append(name)
        else:
            servers[name] = name
    return servers, own


def _decoded(value: Any) -> Any:
    """An instruction value as stored: structured, or the same structure as JSON text."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def tool_family(name: str) -> str:
    if name == SPAWN_TOOL:
        return "collaboration"
    if name in BUILTIN_TOOLS:
        return "builtin"
    return "extension"


def tool_outcome(status: str | None, error: Any, metadata: Any) -> dict[str, Any]:
    """Outcome columns of a settled tool state, a nested call, or nothing for a pending one.

    error when the state is "error", metadata.error is true or metadata.exit is non-zero;
    denied for a permission rejection, interrupted for an aborted call, timeout when the shell
    recorded one. exit_code is metadata.exit whenever it is an integer.
    """
    if status in PENDING_STATES or status is None:
        return {}
    meta = _obj(metadata)
    err = _obj(error)
    exit_code = meta.get("exit") if type(meta.get("exit")) is int else None
    kind = as_str(err.get("type"))
    out: dict[str, Any] = {"exit_code": exit_code}
    if status == "error":
        if kind == "permission.rejected":
            out.update(outcome="denied", is_error=True, denial_kind="rejected")
        elif kind == "aborted":
            out.update(outcome="interrupted", is_error=True, interrupted=True)
        else:
            out.update(outcome="error", is_error=True)
    elif meta.get("timeout") is True:
        out.update(outcome="timeout", is_error=True, timed_out=True)
    elif meta.get("error") is True or (exit_code is not None and exit_code != 0):
        out.update(outcome="error", is_error=True)
    elif meta.get("killed") is True:
        out.update(outcome="interrupted", is_error=True, interrupted=True)
    else:
        out.update(outcome="ok", is_error=False)
    return out


def _system_text(parts: Any) -> str:
    if isinstance(parts, str):
        return parts
    if not isinstance(parts, list):
        return ""
    return "\n\n".join(
        p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)
    )


class _Base:
    """Envelope handling shared by the two OpenCode parsers."""

    known: ClassVar[set[str]] = set()

    def __init__(self, ctx: FileContext, state: dict[str, Any]) -> None:
        self.ctx = ctx
        self.s: dict[str, Any] = {"sid": None, "last_iso": None}
        self.s.update(state or {})
        self._types: dict[tuple[str, str], tuple[int, str, datetime | None]] = {}
        self._first: datetime | None = None
        self._last: datetime | None = None
        self._touched = False

    def state(self) -> dict[str, Any]:
        return self.s

    def _key(self) -> SessionKey:
        return SessionKey(
            AGENT, self.s["sid"] or self.ctx.rel_path.rsplit("/", 1)[-1].split(".", 1)[0], ""
        )

    def _count(self, kind: str, sub: str, record: dict[str, Any], ts: datetime | None) -> None:
        key = (kind, sub)
        entry = self._types.get(key)
        if entry is None:
            self._types[key] = (1, ",".join(sorted(record.keys())), ts)
        else:
            count, keys, last_ts = entry
            self._types[key] = (count + 1, keys, ts if ts is not None else last_ts)

    def _seen(self, ts: datetime | None) -> None:
        if ts is None:
            return
        self._touched = True
        if self._first is None or ts < self._first:
            self._first = ts
        if self._last is None or ts > self._last:
            self._last = ts

    def _envelope(
        self, record: dict[str, Any], pos: LinePos
    ) -> tuple[str | None, datetime | None, list[Row]]:
        rows: list[Row] = []
        kind = as_str(record.get("record"))
        ts = parse_ts(record.get("timestamp"))
        if ts is not None:
            self.s["last_iso"] = ts.isoformat()
        sid = as_str(record.get("sessionId"))
        if sid and self.s["sid"] is None:
            self.s["sid"] = sid
        if record.get("format") != FORMAT:
            rows.append(
                ParseIssueRow(
                    pos.byte_offset,
                    "unknown_type",
                    pos.line_number,
                    f"format/{as_str(record.get('format'))}",
                )
            )
            return None, ts, rows
        if kind not in self.known:
            rows.append(
                ParseIssueRow(pos.byte_offset, "unknown_type", pos.line_number, f"record/{kind}")
            )
            self._count(kind or "?", "", record, ts)
            return None, ts, rows
        if sid and sid != self.s["sid"]:
            rows.append(ParseIssueRow(pos.byte_offset, "session_mismatch", pos.line_number))
            return None, ts, rows
        return kind, ts, rows

    def _drift_issue(self, kind: str, detail: str, pos: LinePos) -> list[Row]:
        """One parse issue per file and detail, however many lines or batches repeat it."""
        seen: list[str] = self.s.setdefault("drift", [])
        if detail in seen or len(seen) >= DRIFT_MAX:
            return []
        seen.append(detail)
        return [ParseIssueRow(pos.byte_offset, kind, pos.line_number, detail)]

    def _columns(
        self, table: str, body: Any, pos: LinePos, extra: frozenset[str] = frozenset()
    ) -> list[Row]:
        known = KNOWN_COLUMNS[table] | extra
        rows: list[Row] = []
        if isinstance(body, dict):
            for column in sorted(k for k in body if isinstance(k, str) and k not in known):
                rows.extend(self._drift_issue("unknown_field", f"column/{table}.{column}", pos))
        return rows

    def _flush_common(self) -> list[Row]:
        rows: list[Row] = []
        fallback = parse_ts(self.s.get("last_iso"))
        for (kind, sub), (count, keys, ts) in self._types.items():
            row_ts = ts or fallback
            if row_ts:
                rows.append(RecordTypeRow(AGENT, kind, sub, row_ts, count, keys, None))
        self._types = {}
        return rows

    def _system_message(
        self,
        text: str,
        ts: datetime,
        pos: LinePos,
        cls: str,
        detail: dict[str, Any],
        turn: str | None = None,
    ) -> MessageRow:
        """System prompts and listings are keyed by their content, so a repeat adds nothing."""
        prefix = "system" if cls == "system_prompt" else "context"
        uid = f"{self._key().session_uid}:{prefix}:{_sha(text)[:24]}"
        return MessageRow(
            AGENT,
            uid,
            self._key(),
            ts,
            "system",
            cls,
            text,
            pos.byte_offset,
            pos.byte_length,
            pos.line_number,
            turn,
            None,
            bool(self.s.get("child")),
            None,
            detail,
        )

    def _tool_rows(
        self,
        call_id: str,
        name: str,
        status: str | None,
        args: Any,
        content: Any,
        metadata: Any,
        error: Any,
        extra_result: dict[str, Any],
        started: datetime | None,
        ended: datetime | None,
        ts: datetime,
        pos: LinePos,
        turn: str | None,
        response_id: str | None,
        meta: dict[str, Any],
        mcp: tuple[str, str] | None = None,
    ) -> list[Row]:
        key = self._key()
        result = {
            k: v
            for k, v in (*extra_result.items(), ("metadata", metadata), ("error", error))
            if v is not None
        }
        files = _content_files(content)
        output = _content_text(content)
        if output is None and status == "error":
            output = as_str(_obj(error).get("message"))
        settled = status not in PENDING_STATES and status is not None
        md = _obj(metadata)
        background = True if _obj(args).get("background") is True else None
        outcome = tool_outcome(status, error, metadata)
        rows: list[Row] = [
            ToolCallRow(
                AGENT,
                call_id,
                key,
                name,
                pos.byte_offset,
                turn_key=turn,
                response_id=response_id,
                tool_family="mcp" if mcp else tool_family(name),
                mcp_server=mcp[0] if mcp else None,
                mcp_tool=mcp[1] if mcp else None,
                started_at=started or ts,
                ended_at=ended if settled else None,
                duration_ms=_ms_between(started, ended) if settled else None,
                input_bytes=json_size(args) if args is not None else None,
                output_bytes=json_size(content) if settled and content is not None else None,
                background=background,
                meta=meta or None,
                **outcome,
            ),
            ToolIoRow(
                AGENT,
                call_id,
                key,
                started or ts,
                pos.byte_offset,
                "call",
                tool_name=name,
                call_uid=call_id,
                turn_key=turn,
                input_text=args if isinstance(args, str) else _dumps(args),
                output_text=output if settled else None,
                output_truncated=True if md.get("truncated") is True else None,
                result_json=_dumps(result) if result else None,
                output_parts=files or None,
                output_at=ended if settled else None,
                output_byte_offset=pos.byte_offset if settled else None,
            ),
        ]
        for part in files:
            rows.append(
                AttachmentRow(
                    AGENT,
                    f"{call_id}:att:{part['index']}",
                    key,
                    ended or ts,
                    pos.byte_offset,
                    _attachment_kind(part.get("mime")),
                    "tool_result",
                    call_uid=call_id,
                    turn_key=turn,
                    mime=part.get("mime"),
                    file_name=part.get("name"),
                    size_bytes=part.get("bytes"),
                    detail={"hash": part["hash"]} if part.get("hash") else None,
                )
            )
        if name in SHELL_TOOLS and settled:
            rows.extend(
                self._git(
                    call_id,
                    _obj(args),
                    output or "",
                    outcome.get("outcome") == "ok",
                    ended or ts,
                    pos,
                    turn,
                )
            )
        return rows

    def _git(
        self,
        call_id: str,
        args: dict[str, Any],
        output: str,
        ok: bool,
        ts: datetime,
        pos: LinePos,
        turn: str | None,
    ) -> list[Row]:
        """The same commit and push extraction as a Claude Bash call: output lines, then the command."""
        if not ok:
            return []
        key = self._key()
        cwd = as_str(args.get("workdir")) or as_str(args.get("cwd")) or self.s.get("cwd")
        rows: list[Row] = []
        commits, pushes = git_from_output(output)
        command = as_str(args.get("command")) or ""
        op = "cherry_pick" if "cherry-pick" in command else "commit"
        for branch, sha in commits:
            rows.append(
                GitEventRow(
                    AGENT,
                    f"{call_id}:commit:{sha[:7]}",
                    key,
                    ts,
                    op,
                    "output_regex",
                    pos.byte_offset,
                    turn,
                    call_id,
                    cwd,
                    branch,
                    sha[:12],
                )
            )
        for _old, new, _src, dst in pushes:
            branch = dst.removeprefix("refs/heads/")
            rows.append(
                GitEventRow(
                    AGENT,
                    f"{call_id}:push:{branch}",
                    key,
                    ts,
                    "push",
                    "output_regex",
                    pos.byte_offset,
                    turn,
                    call_id,
                    cwd,
                    branch,
                    new[:12],
                )
            )
        for extra, n in git_event_extras(git_ops_from_command(command), len(commits), len(pushes)):
            rows.append(
                GitEventRow(
                    AGENT,
                    f"{call_id}:{'push' if extra == 'push' else 'commit'}:cmd{n}",
                    key,
                    ts,
                    extra,
                    "command",
                    pos.byte_offset,
                    turn,
                    call_id,
                    cwd,
                )
            )
        return rows


class OpenCodeParser(_Base):
    """The exporter's `<session>.v2.jsonl`: session, message, instructions, blob, job, removed."""

    known = EXPORT_RECORDS

    def __init__(self, ctx: FileContext, state: dict[str, Any]) -> None:
        super().__init__(ctx, state)
        for name, default in (
            ("child", False),
            ("parent", None),
            ("cwd", None),
            ("model", None),
            ("provider", None),
            ("effort", None),
            ("turn", None),
            ("turn_ts", None),
            ("pend", None),
            ("users", 0),
            ("msgs", {}),
            ("spawns", {}),
            ("mcp", {}),
            ("mcp_own", []),
            ("mcp_pending", []),
        ):
            self.s.setdefault(name, default)
        self._first_human: datetime | None = None
        self._last_human: datetime | None = None
        self._prev: list[Any] | None = None
        self._mark: tuple[str | None, str | None] | None = None

    # --- protocol -----------------------------------------------------------------------------

    def line(self, record: dict[str, Any], pos: LinePos) -> Iterable[Row]:
        kind, ts, rows = self._envelope(record, pos)
        if kind is None:
            return rows
        rows.extend(self._drift(kind, record, pos))
        if kind == "session":
            return rows + self._session(record, ts, pos)
        if kind == "message":
            return rows + self._message(record, ts, pos)
        if ts is None:
            rows.append(
                ParseIssueRow(
                    pos.byte_offset, "missing_field", pos.line_number, f"timestamp/{kind}"
                )
            )
            return rows
        self._count(kind, "", record, ts)
        if kind == "instructions":
            rows.extend(self._instructions(record, ts, pos))
        elif kind == "blob":
            rows.extend(self._blob(record, ts, pos))
        elif kind == "job":
            rows.extend(self._job(record, ts, pos))
        elif kind == "inbox":
            rows.extend(self._inbox(record, ts, pos))
        elif kind == "instruction_entry":
            rows.extend(self._instruction_entry(record, ts, pos))
        elif kind == "blob_v2":
            rows.extend(self._blob_v2(record, ts, pos))
        elif kind == "automation":
            rows.extend(self._automation(record, ts, pos))
        elif kind == "removed":
            mid = as_str(record.get("messageID")) or ""
            rows.append(
                SessionEventRow(
                    AGENT,
                    f"removed:{mid}",
                    self._key(),
                    ts,
                    "message_removed",
                    pos.byte_offset,
                    self.s["turn"],
                    as_str(record.get("type")),
                    {"message": mid},
                )
            )
        return rows

    def flush(self) -> Iterable[Row]:
        rows = self._flush_common()
        if self.s["sid"] and self._touched:
            rows.append(
                SessionRow(
                    session=self._key(),
                    first_event_at=self._first,
                    last_event_at=self._last,
                    first_human_at=self._first_human,
                    last_human_at=self._last_human,
                )
            )
        self._first = self._last = self._first_human = self._last_human = None
        self._touched = False
        self._prune()
        return rows

    # --- helpers ------------------------------------------------------------------------------

    def _prune(self) -> None:
        now = parse_ts(self.s.get("last_iso"))
        if now is None:
            return
        horizon = now.timestamp() - BOUNDED_STATE_SECONDS
        msgs = self.s["msgs"]
        for mid, entry in list(msgs.items()):
            if entry[2] and entry[1] is not None and entry[1] < horizon:
                del msgs[mid]
        if len(msgs) > MESSAGES_MAX:
            for mid in sorted(msgs, key=lambda m: msgs[m][1] or 0)[: len(msgs) - MESSAGES_MAX]:
                del msgs[mid]
        spawns = self.s["spawns"]
        for child, entry in list(spawns.items()):
            if entry[3] is not None and entry[3] < horizon:
                del spawns[child]
        if len(spawns) > SPAWNS_MAX:
            for child in sorted(spawns, key=lambda c: spawns[c][3] or 0)[
                : len(spawns) - SPAWNS_MAX
            ]:
                del spawns[child]

    def _human(self, ts: datetime) -> None:
        if self._first_human is None or ts < self._first_human:
            self._first_human = ts
        if self._last_human is None or ts > self._last_human:
            self._last_human = ts

    def _msg(
        self,
        uid: str,
        ts: datetime,
        role: str,
        cls: str,
        text: str,
        pos: LinePos,
        turn: str | None,
        model: str | None = None,
        origin: str | None = None,
        detail: dict[str, Any] | None = None,
        raw: str | None = None,
    ) -> MessageRow:
        return MessageRow(
            AGENT,
            uid,
            self._key(),
            ts,
            role,
            cls,
            text,
            pos.byte_offset,
            pos.byte_length,
            pos.line_number,
            turn,
            model,
            bool(self.s["child"]),
            origin,
            detail,
            raw,
        )

    def _open_turn(self, key: str, origin: str, ts: datetime, pos: LinePos) -> TurnRow:
        self.s["turn"], self.s["turn_ts"], self.s["pend"] = key, ts.isoformat(), None
        return TurnRow(
            self._key(),
            key,
            pos.byte_offset,
            origin=origin,
            started_at=ts,
            status="open",
            model=self.s["model"],
            effort=self.s["effort"],
        )

    def _turn_for_event(self, mid: str, origin: str, ts: datetime) -> str | None:
        """The turn a non-prompt message belongs to: the open turn, else a pending one it may start."""
        if self._prev is not None:
            return self._prev[3]
        if self.s["turn"] is not None:
            return self.s["turn"]
        if self.s["pend"] is None:
            self.s["pend"] = {"k": mid, "o": origin, "ts": ts.isoformat()}
        return self.s["pend"]["k"]

    # --- session ------------------------------------------------------------------------------

    def _session(self, record: dict[str, Any], ts: datetime | None, pos: LinePos) -> list[Row]:
        session = _obj(record.get("session"))
        sid = as_str(session.get("id")) or self.s["sid"]
        if not sid:
            return [ParseIssueRow(pos.byte_offset, "missing_field", pos.line_number, "session.id")]
        self.s["sid"] = self.s["sid"] or sid
        self._count("session", "", record, ts)
        parent = as_str(session.get("parent_id"))
        fork = as_str(session.get("fork_session_id"))
        model = _obj(session.get("model"))
        self.s["child"] = parent is not None
        self.s["parent"] = parent
        self.s["cwd"] = (
            as_str(record.get("cwd")) or as_str(session.get("directory")) or self.s["cwd"]
        )
        if self.s["model"] is None:
            self.s["model"] = as_str(model.get("id"))
        if self.s["provider"] is None:
            self.s["provider"] = as_str(model.get("providerID"))
        created = _dt(session.get("time_created"))
        updated = _dt(session.get("time_updated"))
        self._seen(created)
        self._seen(updated or ts)
        key = self._key()
        title = as_str(session.get("title"))
        rows: list[Row] = [
            SessionRow(
                session=key,
                byte_offset=pos.byte_offset,
                is_subagent=parent is not None,
                parent_session_uid=parent,
                spawn_kind="subagent" if parent else None,
                agent_type=as_str(session.get("agent")) if parent else None,
                agent_type_source="explicit" if parent and as_str(session.get("agent")) else None,
                forked_from_uid=fork,
                title=title,
                cwd=self.s["cwd"],
                git_branch=as_str(record.get("gitBranch")),
                cli_version_first=as_str(session.get("version")),
                cli_version_last=as_str(session.get("version")),
                entrypoint="opencode",
                model_provider=as_str(model.get("providerID")),
                first_event_at=created,
                last_event_at=updated or ts,
            )
        ]
        if fork and created is not None:
            rows.append(
                ContinuationRow(
                    AGENT,
                    key.session_uid,
                    fork,
                    "fork",
                    key,
                    created,
                    pos.byte_offset,
                    "fork_session_id",
                )
            )
        return rows

    # --- messages -----------------------------------------------------------------------------

    def _message(self, record: dict[str, Any], env_ts: datetime | None, pos: LinePos) -> list[Row]:
        message = _obj(record.get("message"))
        mid = as_str(message.get("id"))
        mtype = as_str(message.get("type")) or "?"
        data = _obj(message.get("data"))
        self._count("message", mtype, record, env_ts)
        if not mid:
            return [ParseIssueRow(pos.byte_offset, "missing_field", pos.line_number, "message.id")]
        ts = (
            _dt(_obj(data.get("time")).get("created")) or _dt(message.get("time_created")) or env_ts
        )
        if ts is None:
            return [
                ParseIssueRow(
                    pos.byte_offset, "missing_field", pos.line_number, f"timestamp/{mtype}"
                )
            ]
        self.s["last_iso"] = max(self.s["last_iso"] or "", ts.isoformat())
        rows: list[Row] = []
        settled = record.get("settled") is not False
        previous = self.s["msgs"].get(mid)
        if previous is not None and previous[0] != pos.byte_offset:
            # A later line for the same message supersedes the earlier one: its rows go first, and
            # the message keeps the turn it was first written in.
            rows.append(RetractRow(previous[0]))
            self._mcp_forget(previous[0])
        else:
            previous = None
        if mtype not in MESSAGE_TYPES:
            rows.append(
                ParseIssueRow(pos.byte_offset, "unknown_type", pos.line_number, f"message/{mtype}")
            )
            self.s["msgs"][mid] = [pos.byte_offset, ts.timestamp(), settled, None, None]
            return rows
        self._seen(ts)
        self._prev, self._mark = previous, None
        handler = getattr(self, "_m_" + mtype.replace("-", "_"))
        rows.extend(handler(mid, data, record, ts, pos, settled))
        turn, flag = self._mark or (self.s["turn"] or (self.s["pend"] or {}).get("k"), None)
        self.s["msgs"][mid] = [pos.byte_offset, ts.timestamp(), settled, turn, flag]
        return rows

    def _m_user(self, mid, data, record, ts, pos, settled) -> list[Row]:
        rows: list[Row] = []
        text = data.get("text") if isinstance(data.get("text"), str) else ""
        if self._prev is not None:
            turn, flag = self._prev[3], self._prev[4]
            idle, first = flag in ("open", "first"), flag == "first"
        else:
            self.s["users"] += 1
            idle = self.s["turn"] is None
            first = bool(self.s["child"]) and self.s["users"] == 1
            if idle:
                origin = ("subagent_brief" if first else "peer") if self.s["child"] else "human"
                rows.append(self._open_turn(mid, origin, ts, pos))
            turn = self.s["turn"]
            flag = "first" if first else ("open" if idle else None)
        self._mark = (turn, flag)
        if self.s["child"]:
            rows.append(
                self._msg(
                    mid,
                    ts,
                    "user",
                    "subagent_brief" if first else "agent_message",
                    text,
                    pos,
                    turn,
                    detail={"source": "subagent_task" if first else "parent_message"},
                    raw="user",
                )
            )
        else:
            origin = prompt_origin(text)
            if origin != "automation":
                self._human(ts)
            rows.append(
                self._msg(
                    mid,
                    ts,
                    "user",
                    "human_prompt" if idle else "queued_prompt",
                    text,
                    pos,
                    turn,
                    origin=origin,
                    raw="user",
                )
            )
        for n, item in enumerate(data.get("files") or []):
            if not isinstance(item, dict):
                continue
            mime = as_str(item.get("mime"))
            uri = as_str(item.get("uri")) or ""
            detail: dict[str, Any] = {}
            if uri.startswith("media:"):
                detail["hash"] = uri.removeprefix("media:")[:64]
            source = _obj(item.get("source"))
            if as_str(source.get("type")):
                detail["source"] = source["type"]
            rows.append(
                AttachmentRow(
                    AGENT,
                    f"{mid}:att:{n}",
                    self._key(),
                    ts,
                    pos.byte_offset,
                    _attachment_kind(mime),
                    "prompt",
                    event_uid=mid,
                    turn_key=turn,
                    mime=mime,
                    file_name=as_str(item.get("name")),
                    size_bytes=_b64_bytes(item.get("data"))
                    if "data" in item
                    else as_int(item.get("bytes")),
                    text=_decode_text(item.get("data"), mime),
                    detail=detail or None,
                )
            )
        for n, skill in enumerate(data.get("skills") or []):
            if isinstance(skill, dict) and isinstance(skill.get("text"), str) and skill["text"]:
                rows.append(
                    self._msg(
                        f"{mid}:skill:{n}",
                        ts,
                        "user",
                        "skill_body",
                        skill["text"],
                        pos,
                        turn,
                        detail={"source": "prompt_skill", "skill": as_str(skill.get("name"))},
                    )
                )
        return rows

    def _m_synthetic(self, mid, data, record, ts, pos, settled) -> list[Row]:
        meta = _obj(data.get("metadata"))
        source = as_str(meta.get("source"))
        text = data.get("text") if isinstance(data.get("text"), str) else ""
        description = as_str(data.get("description"))
        if source == "subagent":
            turn = self._turn_for_event(mid, "task_notification", ts)
            child = as_str(meta.get("childID"))
            detail = {
                "source": "subagent",
                "child": child,
                "agent": as_str(meta.get("agent")),
                "state": as_str(meta.get("state")),
            }
            rows: list[Row] = [
                self._msg(
                    mid,
                    ts,
                    "user",
                    "subagent_report",
                    text,
                    pos,
                    turn,
                    detail={k: v for k, v in detail.items() if v is not None},
                    raw="synthetic",
                )
            ]
            spawn = self.s["spawns"].get(child or "")
            state = as_str(meta.get("state"))
            if spawn and state in {"completed", "error", "cancelled"}:
                rows.append(
                    SubagentSpawnRow(
                        AGENT,
                        spawn[0],
                        self._key(),
                        spawn[1],
                        completion_status=state,
                        completed_at=ts,
                    )
                )
            return rows
        turn = self._turn_for_event(mid, "other", ts)
        detail = {"source": source or "synthetic"}
        if description:
            detail["description"] = description[:200]
        return [
            self._msg(
                mid, ts, "user", "system_reminder", text, pos, turn, detail=detail, raw="synthetic"
            )
        ]

    def _m_system(self, mid, data, record, ts, pos, settled) -> list[Row]:
        text = data.get("text") if isinstance(data.get("text"), str) else ""
        detail = {"source": "system"}
        if as_str(data.get("description")):
            detail["description"] = data["description"][:200]
        return [
            self._msg(
                mid,
                ts,
                "user",
                "context_injection",
                text,
                pos,
                self._turn_for_event(mid, "other", ts),
                detail=detail,
                raw="system",
            )
        ]

    def _m_skill(self, mid, data, record, ts, pos, settled) -> list[Row]:
        text = data.get("text") if isinstance(data.get("text"), str) else ""
        turn = self._turn_for_event(mid, "other", ts)
        rows: list[Row] = [
            self._msg(
                mid,
                ts,
                "user",
                "skill_body",
                text,
                pos,
                turn,
                detail={"source": "skill", "skill": as_str(data.get("name"))},
                raw="skill",
            )
        ]
        if as_str(data.get("name")):
            rows.append(
                SessionEventRow(
                    AGENT,
                    mid,
                    self._key(),
                    ts,
                    "skill_invoke",
                    pos.byte_offset,
                    turn,
                    data["name"][:120],
                )
            )
        return rows

    def _m_shell(self, mid, data, record, ts, pos, settled) -> list[Row]:
        """A command the user ran: its command line and output, never a prompt or a model call."""
        command = data.get("command") if isinstance(data.get("command"), str) else ""
        output = _obj(data.get("output"))
        body = output.get("output") if isinstance(output.get("output"), str) else ""
        text = command + ("\n" + body if body else "")
        detail = {
            "source": "shell",
            "status": as_str(data.get("status")),
            "exit": data.get("exit") if type(data.get("exit")) is int else None,
            "truncated": output.get("truncated") if type(output.get("truncated")) is bool else None,
        }
        turn = self.s["turn"]
        return [
            self._msg(
                mid,
                ts,
                "user",
                "local_command_output",
                text,
                pos,
                turn,
                detail={k: v for k, v in detail.items() if v is not None},
                raw="shell",
            )
        ]

    def _m_compaction(self, mid, data, record, ts, pos, settled) -> list[Row]:
        status = as_str(data.get("status"))
        reason = as_str(data.get("reason"))
        turn = self.s["turn"]
        key = self._key()
        rows: list[Row] = []
        if status == "completed":
            rows.append(CompactionRow(AGENT, mid, key, ts, pos.byte_offset, turn, trigger=reason))
            rows.append(
                SessionEventRow(
                    AGENT,
                    mid,
                    key,
                    ts,
                    "compaction",
                    pos.byte_offset,
                    turn,
                    reason,
                    {
                        "before_tokens": None,
                        "before_tokens_source": None,
                        "after_tokens": None,
                        "after_tokens_source": None,
                    },
                )
            )
            summary = data.get("summary")
            if isinstance(summary, str) and summary:
                rows.append(
                    self._msg(
                        mid,
                        ts,
                        "user",
                        "compaction_summary",
                        summary,
                        pos,
                        turn,
                        detail={"source": "compaction", "reason": reason},
                        raw="compaction",
                    )
                )
        elif status == "failed":
            error = _obj(data.get("error"))
            rows.append(
                SessionEventRow(
                    AGENT,
                    mid,
                    key,
                    ts,
                    "compaction_failed",
                    pos.byte_offset,
                    turn,
                    as_str(error.get("type")),
                    {"reason": reason},
                )
            )
        else:
            rows.append(
                SessionEventRow(
                    AGENT,
                    mid,
                    key,
                    ts,
                    "compaction_unsettled",
                    pos.byte_offset,
                    turn,
                    status,
                    {"reason": reason},
                )
            )
        tokens = _obj(data.get("tokens"))
        if tokens:
            model = _obj(data.get("model"))
            error = _obj(data.get("error"))
            rows.append(
                self._llm_call(
                    mid,
                    ts,
                    pos,
                    turn,
                    tokens,
                    data.get("cost"),
                    as_str(model.get("id")),
                    as_str(model.get("providerID")),
                    as_str(model.get("variant")),
                    stop="compaction",
                    error=error or None,
                )
            )
        return rows

    def _m_idle(self, mid, data, record, ts, pos, settled) -> list[Row]:
        outcome = as_str(data.get("outcome"))
        error = _obj(data.get("error"))
        revised = self._prev is not None
        turn = self._prev[3] if revised else self.s["turn"] or (self.s["pend"] or {}).get("k")
        self._mark = (turn, None)
        rows: list[Row] = []
        if turn is not None:
            started = (
                None
                if revised
                else parse_ts(self.s.get("turn_ts")) or parse_ts((self.s["pend"] or {}).get("ts"))
            )
            rows.append(
                TurnRow(
                    self._key(),
                    turn,
                    pos.byte_offset,
                    completed_at=ts,
                    status=TURN_STATUS.get(outcome or "", outcome),
                    duration_ms=_ms_between(started, ts),
                    abort_reason=as_str(error.get("type"))
                    or (outcome if outcome == "interrupted" else None),
                )
            )
        if outcome == "interrupted":
            rows.append(
                SessionEventRow(
                    AGENT, mid, self._key(), ts, "interrupt", pos.byte_offset, turn, "interrupted"
                )
            )
        if not revised:  # a rewritten marker closes a turn that is already closed
            self.s["turn"] = self.s["turn_ts"] = self.s["pend"] = None
        return rows

    def _m_agent_switched(self, mid, data, record, ts, pos, settled) -> list[Row]:
        return [
            SessionEventRow(
                AGENT,
                mid,
                self._key(),
                ts,
                "agent_switch",
                pos.byte_offset,
                self.s["turn"],
                as_str(data.get("agent")),
                {"from": as_str(data.get("previous"))},
            )
        ]

    def _m_model_switched(self, mid, data, record, ts, pos, settled) -> list[Row]:
        model, previous = _obj(data.get("model")), _obj(data.get("previous"))
        self.s["model"] = as_str(model.get("id")) or self.s["model"]
        self.s["provider"] = as_str(model.get("providerID")) or self.s["provider"]
        variant = as_str(model.get("variant"))
        self.s["effort"] = variant if variant and variant != "default" else None
        rows: list[Row] = [
            SessionEventRow(
                AGENT,
                mid,
                self._key(),
                ts,
                "model_switch",
                pos.byte_offset,
                self.s["turn"],
                as_str(model.get("id")),
                {
                    "from": as_str(previous.get("id")),
                    "provider": as_str(model.get("providerID")),
                    "variant": variant,
                },
            )
        ]
        if as_str(model.get("providerID")):
            rows.append(SessionRow(session=self._key(), model_provider=model["providerID"]))
        return rows

    def _m_location_switched(self, mid, data, record, ts, pos, settled) -> list[Row]:
        detail = {
            "location": data.get("location"),
            "project": as_str(data.get("projectID")),
            "subpath": as_str(data.get("subpath")),
            "previous": data.get("previous"),
        }
        return [
            SessionEventRow(
                AGENT,
                mid,
                self._key(),
                ts,
                "location_switch",
                pos.byte_offset,
                self.s["turn"],
                as_str(data.get("subpath")),
                {k: v for k, v in detail.items() if v is not None},
            )
        ]

    # --- assistant ----------------------------------------------------------------------------

    def _llm_call(
        self,
        mid: str,
        ts: datetime,
        pos: LinePos,
        turn: str | None,
        tokens: dict[str, Any],
        cost: Any,
        model: str | None,
        provider: str | None,
        variant: str | None,
        *,
        stop: str | None = None,
        raw_stop: str | None = None,
        error: dict[str, Any] | None = None,
        retry: dict[str, Any] | None = None,
        time: dict[str, Any] | None = None,
    ) -> LlmCallRow:
        cache = _obj(tokens.get("cache"))
        output, reasoning = as_int(tokens.get("output")), as_int(tokens.get("reasoning"))
        err = error or _obj((retry or {}).get("error")) or {}
        time = time or {}
        created, first = _dt(time.get("created")), _dt(time.get("firstToken"))
        ended = _dt(time.get("streamed")) or _dt(time.get("completed"))
        duration = _ms_between(created, ended)
        attempt = as_int((retry or {}).get("attempt"))
        return LlmCallRow(
            AGENT,
            mid,
            self._key(),
            ts,
            pos.byte_offset,
            turn_key=turn,
            model=model or self.s["model"],
            stop_reason=stop,
            raw_stop_reason=raw_stop,
            input_uncached=as_int(tokens.get("input")),
            cache_read=as_int(cache.get("read")),
            cache_write_5m=as_int(cache.get("write")),
            cache_write_1h=None if as_int(cache.get("write")) is None else 0,
            output=None
            if output is None and reasoning is None
            else (output or 0) + (reasoning or 0),
            reasoning=reasoning,
            effort=variant if variant and variant != "default" else None,
            is_api_error=bool(error),
            error_kind=as_str(err.get("type")) if err else None,
            api_error_status=as_int(err.get("status")) if err else None,
            is_sidechain=bool(self.s["child"]),
            line_count=1,
            duration_ms=duration,
            latency_basis="opencode_created_to_streamed" if duration is not None else None,
            ttft_ms=_ms_between(created, first),
            cost_usd=_usd(cost),
            provider=provider or self.s["provider"],
            attempts=attempt + 1 if attempt is not None else None,
        ).unknown_if_zero()

    def _m_assistant(self, mid, data, record, ts, pos, settled) -> list[Row]:
        rows: list[Row] = []
        model = _obj(data.get("model"))
        model_id, provider = as_str(model.get("id")), as_str(model.get("providerID"))
        variant = as_str(model.get("variant"))
        if model_id:
            self.s["model"] = model_id
        if provider:
            self.s["provider"] = provider
        self.s["effort"] = variant if variant and variant != "default" else None
        if self._prev is not None:
            turn = self._prev[3]
        else:
            if self.s["turn"] is None:
                pend = self.s["pend"]
                if pend is not None:
                    rows.append(
                        self._open_turn(pend["k"], pend["o"], parse_ts(pend["ts"]) or ts, pos)
                    )
                else:
                    rows.append(self._open_turn(mid, "unknown", ts, pos))
            turn = self.s["turn"]
        self._mark = (turn, None)
        error = _obj(data.get("error")) or None
        time = _obj(data.get("time"))
        tokens = _obj(data.get("tokens"))
        rows.append(
            self._llm_call(
                mid,
                ts,
                pos,
                turn,
                tokens,
                data.get("cost"),
                model_id,
                provider,
                variant,
                stop=as_str(data.get("finish")),
                raw_stop=as_str(data.get("rawFinish")),
                error=error,
                retry=_obj(data.get("retry")) or None,
                time=time,
            )
        )
        if error:
            rows.append(
                SessionEventRow(
                    AGENT,
                    mid,
                    self._key(),
                    ts,
                    "api_error",
                    pos.byte_offset,
                    turn,
                    as_str(error.get("type")),
                    {"status": as_int(error.get("status"))},
                )
            )
        parts = (
            record.get("parts")
            if isinstance(record.get("parts"), list) and record.get("parts")
            else None
        )
        if parts is not None:
            items = sorted(
                (p for p in parts if isinstance(p, dict)),
                key=lambda p: as_int(p.get("ordinal")) or 0,
            )
            content = [(as_int(p.get("ordinal")), _obj(p.get("data")), p) for p in items]
        else:
            inline = data.get("content") if isinstance(data.get("content"), list) else []
            content = [(n, p, None) for n, p in enumerate(inline) if isinstance(p, dict)]
        for ordinal, part, row in content:
            ptype = as_str(part.get("type")) or as_str((row or {}).get("type"))
            if ptype == "text":
                text = part.get("text") if isinstance(part.get("text"), str) else ""
                if not text:
                    continue
                uid = f"{mid}:text:{ordinal}"
                rows.append(
                    self._msg(
                        uid,
                        ts,
                        "assistant",
                        "assistant_text",
                        text,
                        pos,
                        turn,
                        model_id,
                        raw="assistant",
                    )
                )
                for path in linked_paths(text):
                    rows.append(
                        ArtifactRow(
                            AGENT,
                            uid,
                            self._key(),
                            ts,
                            artifact_kind(path),
                            "linked",
                            path,
                            "assistant_link",
                            pos.byte_offset,
                            turn,
                            display_name=path.rsplit("/", 1)[-1] or None,
                        )
                    )
            elif ptype == "reasoning":
                rows.append(self._reasoning(mid, ordinal, part, ts, pos, turn, model_id))
            elif ptype == "tool":
                rows.extend(self._tool(mid, part, ts, pos, turn, settled))
            else:
                rows.append(
                    ParseIssueRow(pos.byte_offset, "unknown_type", pos.line_number, f"part/{ptype}")
                )
        return rows

    def _reasoning(self, mid, ordinal, part, ts, pos, turn, model) -> MessageRow:
        text = part.get("text") if isinstance(part.get("text"), str) else ""
        detail: dict[str, Any] | None = None
        native = _obj(part.get("native"))
        if not text.strip() and native:
            keys = sorted(native)[:16]
            secret = any(word in k.lower() for k in keys for word in REASONING_SECRET_KEYS) or any(
                isinstance(v, dict)
                and any(word in str(x).lower() for x in v for word in REASONING_SECRET_KEYS)
                for v in native.values()
            )
            detail = (
                {"source": "native", "encrypted": True}
                if secret
                else {"source": "native", "opaque": True}
            )
            detail["native_keys"] = keys
        return self._msg(
            f"{mid}:reasoning:{ordinal}",
            ts,
            "assistant",
            "reasoning",
            text,
            pos,
            turn,
            model,
            detail=detail,
            raw="assistant",
        )

    def _tool(
        self,
        mid: str,
        part: dict[str, Any],
        ts: datetime,
        pos: LinePos,
        turn: str | None,
        settled_message: bool,
    ) -> list[Row]:
        call_id = as_str(part.get("id"))
        name = as_str(part.get("name")) or "unknown"
        if not call_id:
            return [ParseIssueRow(pos.byte_offset, "missing_field", pos.line_number, "tool.id")]
        state = _obj(part.get("state"))
        status = as_str(state.get("status"))
        args = state.get("input")
        inp = _obj(args)
        time = _obj(part.get("time"))
        started = _dt(time.get("ran")) or _dt(time.get("created")) or ts
        ended = _dt(time.get("completed"))
        metadata = state.get("metadata")
        md = _obj(metadata)
        meta: dict[str, Any] = {}
        if part.get("executed") is False:
            meta["executed"] = False
        if name in SHELL_TOOLS:
            verb = cmd_verb(inp.get("command"))
            if verb:
                meta["cmd_verb"] = verb
            remote = ssh_target(inp.get("command"))
            if remote:
                meta["target_host"] = remote[0]
                if remote[1]:
                    meta["remote_verb"] = remote[1]
        elif name == SPAWN_TOOL:
            if as_str(inp.get("agent")):
                meta["subagent_type"] = inp["agent"][:120]
            if as_str(inp.get("sessionID")):
                meta["followup_session"] = inp["sessionID"]
        elif name == CODEMODE_TOOL and isinstance(md.get("toolCalls"), list):
            meta["nested_calls"] = len(md["toolCalls"])
        if status is None:
            return [
                ParseIssueRow(
                    pos.byte_offset, "missing_field", pos.line_number, "tool.state.status"
                )
            ]
        mcp = self._mcp_split(name, inner=False)
        if mcp is None and self._mcp_candidate(name, inner=False):
            self._mcp_wait(call_id, name, pos.byte_offset, inner=False)
        rows = self._tool_rows(
            call_id,
            name,
            status,
            args,
            state.get("content"),
            metadata,
            state.get("error"),
            {},
            started,
            ended,
            ts,
            pos,
            turn,
            mid,
            meta,
            mcp,
        )
        if name == CODEMODE_TOOL and isinstance(md.get("toolCalls"), list):
            settled = status not in PENDING_STATES
            rows.extend(
                self._inner_calls(
                    call_id, md["toolCalls"], started, ended if settled else None, pos, turn
                )
            )
        rows.extend(
            self._touches(call_id, name, inp, md, status, state.get("content"), started, pos, turn)
        )
        if name == SPAWN_TOOL and not as_str(inp.get("sessionID")):
            rows.extend(
                self._spawn(call_id, inp, md, status, state.get("error"), started, ended, pos, turn)
            )
        return rows

    def _inner_calls(
        self,
        call_id: str,
        items: list[Any],
        started: datetime,
        ended: datetime | None,
        pos: LinePos,
        turn: str | None,
    ) -> list[Row]:
        """One tool_call and tool_io row per call an `execute` script made (`metadata.toolCalls`).

        The uid is `<execute call id>/<index>`, the call runs in the parent's turn and window, and
        `meta.nested_in` names the parent. OpenCode records only the tool, its status and its input
        (already capped for display by OpenCode when long), stored as recorded; a call recorded
        without an input has none. No file touch, artifact or git event comes from an inner call.
        """
        key = self._key()
        rows: list[Row] = []
        for index, item in enumerate(items):
            name = as_str(item.get("tool")) if isinstance(item, dict) else None
            if not name or not isinstance(item, dict):
                continue
            uid = f"{call_id}/{index}"
            status = as_str(item.get("status"))
            args = item.get("input")
            mcp = self._mcp_split(name, inner=True)
            if mcp is None and self._mcp_candidate(name, inner=True):
                self._mcp_wait(uid, name, pos.byte_offset, inner=True)
            outcome = tool_outcome(status, None, None)
            rows.append(
                ToolCallRow(
                    AGENT,
                    uid,
                    key,
                    name,
                    pos.byte_offset,
                    turn_key=turn,
                    tool_family="mcp" if mcp else tool_family(name),
                    mcp_server=mcp[0] if mcp else None,
                    mcp_tool=mcp[1] if mcp else None,
                    started_at=started,
                    ended_at=ended if outcome else None,
                    input_bytes=json_size(args) if args is not None else None,
                    meta={"codemode": True, "nested_in": call_id, "nested_index": index},
                    **outcome,
                )
            )
            rows.append(
                ToolIoRow(
                    AGENT,
                    uid,
                    key,
                    started,
                    pos.byte_offset,
                    "call",
                    tool_name=name,
                    call_uid=uid,
                    turn_key=turn,
                    input_text=_dumps(args) if args is not None else None,
                )
            )
        return rows

    # --- MCP servers ---------------------------------------------------------------------------
    # The export writes a session's instructions, which name its MCP servers, after the messages
    # they apply to. A call that may be an MCP call waits in the parser state until a server list
    # names it, and is then updated in place: same key, same line offset, only the MCP columns.

    def _mcp_split(self, name: str, inner: bool) -> tuple[str, str] | None:
        """(server, tool) of a call to a known MCP server, else None. A Code Mode call is
        `<namespace>.<tool>`; a direct one `<namespace>_<tool>`, matched on the longest known
        namespace, since server names may themselves hold `_` or `-`."""
        servers: dict[str, str] = self.s["mcp"]
        if inner:
            namespace, dot, tool = name.partition(".")
            return (servers[namespace], tool) if dot and tool and namespace in servers else None
        best = max(
            (ns for ns in servers if name.startswith(ns + "_") and len(name) > len(ns) + 1),
            key=len,
            default=None,
        )
        return (servers[best], name[len(best) + 1 :]) if best else None

    def _mcp_candidate(self, name: str, inner: bool) -> bool:
        """Whether a call no known server names could still be an MCP call."""
        if inner:
            namespace, dot, tool = name.partition(".")
            return (
                bool(dot and tool)
                and namespace != OPENCODE_NAMESPACE
                and namespace not in self.s["mcp_own"]
            )
        return name not in BUILTIN_TOOLS and "_" in name

    def _mcp_wait(self, uid: str, name: str, offset: int, inner: bool) -> None:
        pending = [p for p in self.s["mcp_pending"] if p[0] != uid]
        pending.append([uid, name, offset, inner])
        self.s["mcp_pending"] = pending[-MCP_PENDING_MAX:]

    def _mcp_forget(self, offset: int) -> None:
        """A retracted line's calls stop waiting: an update must never recreate a deleted row."""
        self.s["mcp_pending"] = [p for p in self.s["mcp_pending"] if p[2] != offset]

    def _mcp_learn(self, guidance: Any, codemode: Any, resolve: bool = True) -> list[Row]:
        """Learn MCP servers; with `resolve`, split the calls waiting for them. A record holding several
        server lists learns them all first, so no call splits against a shorter server name."""
        servers, own = mcp_servers(_decoded(guidance), _decoded(codemode))
        known: dict[str, str] = self.s["mcp"]
        for namespace, server in servers.items():
            if namespace not in known or server != namespace:
                known[namespace] = server
        self.s["mcp_own"] = sorted({*self.s["mcp_own"], *own} - set(known))
        rows: list[Row] = []
        if not resolve:
            return rows
        waiting = []
        for uid, name, offset, inner in self.s["mcp_pending"]:
            mcp = self._mcp_split(name, inner)
            if mcp is not None:
                rows.append(
                    ToolCallRow(
                        AGENT,
                        uid,
                        self._key(),
                        name,
                        offset,
                        tool_family="mcp",
                        mcp_server=mcp[0],
                        mcp_tool=mcp[1],
                    )
                )
            elif self._mcp_candidate(name, inner):
                waiting.append([uid, name, offset, inner])
        self.s["mcp_pending"] = waiting
        return rows

    def _touches(self, call_id, name, inp, md, status, content, ts, pos, turn) -> list[Row]:
        """read, write, edit and patch name their file in `path`; patch and execute list changes in metadata.

        Line counts come from the metadata's additions and deletions where recorded. A call that never
        ran (a pending state, or input still streaming as text) touches nothing.
        """
        if status in PENDING_STATES and not md:
            return []
        key = self._key()
        found: list[tuple[str, str, int | None, int | None]] = []
        path = as_str(inp.get("path"))
        changes = (
            [c for c in md.get("files") or [] if isinstance(c, dict)]
            if isinstance(md.get("files"), list)
            else []
        )
        if name in READ_TOOLS and path:
            found.append((path, "read", None, None))
        elif name == "write" and path:
            text = _content_text(content) or ""
            op = "edit" if text.startswith("Wrote") else "create"
            body = inp.get("content")
            lines = (
                (body.count("\n") + (0 if body.endswith("\n") else 1))
                if isinstance(body, str) and body
                else None
            )
            found.append((path, op, lines, None))
        elif name == "edit" and path:
            change = changes[0] if changes else {}
            found.append(
                (path, "edit", as_int(change.get("additions")), as_int(change.get("deletions")))
            )
        elif name in {"patch", CODEMODE_TOOL}:
            for change in changes:
                file = as_str(change.get("file"))
                if file:
                    found.append(
                        (
                            file,
                            CHANGE_STATUS.get(as_str(change.get("status")) or "", "edit"),
                            as_int(change.get("additions")),
                            as_int(change.get("deletions")),
                        )
                    )
        rows: list[Row] = []
        for n, (file, op, added, removed) in enumerate(found):
            rows.append(
                FileTouchRow(
                    AGENT,
                    f"{call_id}:{n}",
                    key,
                    ts,
                    pos.byte_offset,
                    file,
                    op,
                    name,
                    call_uid=call_id,
                    turn_key=turn,
                    lines_added=added,
                    lines_removed=removed,
                )
            )
        action = ARTIFACT_ACTION.get(name)
        if action and path and path.startswith("/"):
            rows.append(
                ArtifactRow(
                    AGENT,
                    call_id,
                    key,
                    ts,
                    artifact_kind(path),
                    action,
                    path,
                    "tool_input",
                    pos.byte_offset,
                    turn,
                    call_id,
                    display_name=PurePosixPath(path).name or path,
                )
            )
        return rows

    def _spawn(self, call_id, inp, md, status, error, started, ended, pos, turn) -> list[Row]:
        key = self._key()
        child = as_str(md.get("sessionID"))
        description = as_str(inp.get("description"))
        launch = None
        if status == "completed":
            launch = "launched" if child else None
        elif status == "error":
            launch = "failed"
        rows: list[Row] = [
            SubagentSpawnRow(
                AGENT,
                call_id,
                key,
                pos.byte_offset,
                turn_key=turn,
                child_session_uid=child,
                spawned_at=started,
                requested_type=as_str(inp.get("agent")),
                requested_type_source="explicit" if as_str(inp.get("agent")) else None,
                requested_model=as_str(inp.get("model")),
                background=True,
                description=description[:200] if description else None,
                launch_status=launch,
                completion_status="failed" if status == "error" else None,
                completed_at=ended if status == "error" else None,
            )
        ]
        prompt = inp.get("prompt")
        if isinstance(prompt, str) and prompt.strip():
            rows.append(
                self._msg(
                    f"{call_id}:brief",
                    started,
                    "user",
                    "subagent_brief",
                    prompt,
                    pos,
                    turn,
                    detail={"source": "subagent_tool"},
                    raw="assistant",
                )
            )
        if child:
            self.s["spawns"][child] = [call_id, pos.byte_offset, turn, started.timestamp()]
        return rows

    # --- other records ------------------------------------------------------------------------

    def _body(self, record: dict[str, Any], kind: str) -> dict[str, Any]:
        """The table row a record carries: under its own name, else beside the envelope."""
        nested = record.get(kind)
        if isinstance(nested, dict):
            return nested
        return {k: v for k, v in record.items() if k not in ENVELOPE_KEYS}

    def _drift(self, kind: str, record: dict[str, Any], pos: LinePos) -> list[Row]:
        """Columns and tables this parser has not been taught, as parse issues (never a crash)."""
        rows: list[Row] = []
        if kind == "schema":
            tables = _obj(record.get("tables"))
            for name in sorted(tables):
                if name not in KNOWN_COLUMNS:
                    rows.extend(self._drift_issue("unknown_type", f"table/{name}", pos))
                    continue
                listed = tables[name]
                columns = listed if isinstance(listed, list) else []
                known = KNOWN_COLUMNS[name]
                for column in sorted(c for c in columns if isinstance(c, str) and c not in known):
                    rows.extend(self._drift_issue("unknown_field", f"column/{name}.{column}", pos))
        elif kind == "blob":
            body = {k: v for k, v in record.items() if k not in ENVELOPE_KEYS}
            rows.extend(self._columns("blob", body, pos, BLOB_EXTRA))
        elif kind in BODY_TABLE:
            extra = BLOB_V2_EXTRA if kind == "blob_v2" else frozenset()
            rows.extend(self._columns(BODY_TABLE[kind], self._body(record, kind), pos, extra))
            if kind == "message":
                for part in record.get("parts") or ():
                    rows.extend(self._columns("session_part", part, pos))
        return rows

    def _inbox(self, record: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        item = self._body(record, "inbox")
        iid = as_str(item.get("id"))
        if not iid:
            return [ParseIssueRow(pos.byte_offset, "missing_field", pos.line_number, "inbox.id")]
        payload = item.get("payload")
        text = payload if isinstance(payload, str) else _dumps(payload)
        when = _dt(item.get("time_created")) or ts
        kind, delivery = as_str(item.get("type")), as_str(item.get("delivery"))
        rows: list[Row] = []
        uid = None
        if text:
            # An inbox row is work admitted but not yet delivered: outside the model-visible
            # history, so it is not a prompt (delivery writes the visible message). Its whole
            # payload is content, kept on a message row; the event holds structure only.
            uid = f"{self._key().session_uid}:inbox:{iid}"
            shape = {"source": "inbox", "type": kind, "delivery": delivery}
            rows.append(
                MessageRow(
                    AGENT,
                    uid,
                    self._key(),
                    when,
                    "user",
                    "context_injection",
                    text,
                    pos.byte_offset,
                    pos.byte_length,
                    pos.line_number,
                    None,
                    None,
                    bool(self.s.get("child")),
                    None,
                    {k: v for k, v in shape.items() if v is not None},
                )
            )
        detail: dict[str, Any] = {
            "type": kind,
            "delivery": delivery,
            "enqueued_seq": as_int(item.get("enqueued_seq")),
            "wake_on_restart": item.get("wake_on_restart"),
            "message": uid,
        }
        rows.append(
            SessionEventRow(
                AGENT,
                f"inbox:{iid}",
                self._key(),
                when,
                "inbox",
                pos.byte_offset,
                self.s["turn"],
                delivery,
                {k: v for k, v in detail.items() if v is not None},
            )
        )
        return rows

    def _instruction_entry(self, record: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        """One instruction's value. Keyed by content like `instructions`, so a value the resolved
        state already holds adds nothing; an entry added and later removed is kept here only."""
        item = self._body(record, "instruction_entry")
        value = item.get("value")
        text = value if isinstance(value, str) else _dumps(value)
        if not text:
            return []
        detail: dict[str, Any] = {
            "source": "instruction_entry",
            "removed": bool(item.get("removed")),
        }
        key = as_str(item.get("key"))
        if key:
            detail["key"] = key[:200]
        rows: list[Row] = [self._system_message(text, ts, pos, "system_prompt", detail)]
        if not item.get("removed") and key == MCP_GUIDANCE_KEY:
            rows.extend(self._mcp_learn(value, None))
        elif not item.get("removed") and key == CODEMODE_KEY:
            rows.extend(self._mcp_learn(None, value))
        return rows

    def _blob_v2(self, record: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        item = self._body(record, "blob_v2")
        bid = as_str(item.get("id"))
        if not bid:
            return [ParseIssueRow(pos.byte_offset, "missing_field", pos.line_number, "blob_v2.id")]
        mime = as_str(item.get("mime"))
        size = as_int(item.get("bytes"))
        if size is None:
            size = _b64_bytes(item.get("data"))
        detail = {"id": bid, "hash": as_str(item.get("hash")), "name": as_str(item.get("name"))}
        return [
            AttachmentRow(
                AGENT,
                f"{self._key().session_uid}:blob_v2:{bid[:64]}",
                self._key(),
                _dt(item.get("time_created")) or ts,
                pos.byte_offset,
                _attachment_kind(mime),
                "attachment_record",
                mime=mime,
                size_bytes=size,
                text=_decode_text(item.get("data"), mime),
                detail={k: v for k, v in detail.items() if v is not None},
            )
        ]

    def _instructions(self, record: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        rows: list[Row] = []
        seen: set[str] = set()
        for which in ("initial", "current"):
            values = _obj(record.get(which))
            for name in sorted(values):
                value = values[name]
                text = value if isinstance(value, str) else _dumps(value)
                if not text or text in seen:
                    continue
                seen.add(text)
                rows.append(
                    self._system_message(
                        text,
                        ts,
                        pos,
                        "system_prompt",
                        {"source": "instructions", "key": name[:200], "set": which},
                    )
                )
            self._mcp_learn(values.get(MCP_GUIDANCE_KEY), values.get(CODEMODE_KEY), resolve=False)
        rows.extend(self._mcp_learn(None, None))
        return rows

    def _blob(self, record: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        digest = as_str(record.get("hash"))
        if not digest:
            return [ParseIssueRow(pos.byte_offset, "missing_field", pos.line_number, "blob.hash")]
        mime = as_str(record.get("mime"))
        size = as_int(record.get("bytes"))
        if size is None:
            size = _b64_bytes(record.get("data"))
        return [
            AttachmentRow(
                AGENT,
                f"{self._key().session_uid}:blob:{digest[:64]}",
                self._key(),
                ts,
                pos.byte_offset,
                _attachment_kind(mime),
                "attachment_record",
                event_uid=as_str(record.get("messageID")),
                mime=mime,
                size_bytes=size,
                text=_decode_text(record.get("data"), mime),
                detail={"hash": digest[:64]},
            )
        ]

    def _job(self, record: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        job = _obj(record.get("job"))
        nid = as_str(job.get("notification_id")) or ""
        status = as_str(job.get("status"))
        child = as_str(job.get("child_session_id"))
        detail = {
            "kind": as_str(job.get("kind")),
            "job": as_str(job.get("id")),
            "child": child,
            "notification": nid,
        }
        rows: list[Row] = [
            SessionEventRow(
                AGENT,
                f"job:{nid}:{status}",
                self._key(),
                ts,
                "job",
                pos.byte_offset,
                self.s["turn"],
                status,
                {k: v for k, v in detail.items() if v is not None},
            )
        ]
        spawn = self.s["spawns"].get(child or "")
        if spawn and status in {"completed", "error", "cancelled"}:
            rows.append(
                SubagentSpawnRow(
                    AGENT,
                    spawn[0],
                    self._key(),
                    spawn[1],
                    completion_status=status,
                    completed_at=_dt(job.get("time_updated")) or ts,
                )
            )
        return rows

    def _automation(self, record: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        item = self._body(record, "automation")
        aid = as_str(item.get("id"))
        if not aid:
            return [
                ParseIssueRow(pos.byte_offset, "missing_field", pos.line_number, "automation.id")
            ]
        name = as_str(item.get("name"))
        status = as_str(item.get("status"))
        run_count = as_int(item.get("run_count"))
        failures = as_int(item.get("failures"))
        raw_trigger = item.get("trigger")
        trigger: str | None = None
        if isinstance(raw_trigger, str) and raw_trigger:
            trigger = raw_trigger[:120]
        elif isinstance(raw_trigger, dict):
            t_kind = as_str(raw_trigger.get("type")) or as_str(raw_trigger.get("kind"))
            if t_kind:
                trigger = t_kind[:120]
            else:
                dumped = _dumps(raw_trigger)
                if dumped and len(dumped) <= 200:
                    trigger = dumped
        last_run_at = item.get("last_run_at")
        if (
            not isinstance(last_run_at, (int, str))
            or isinstance(last_run_at, bool)
            or last_run_at == ""
        ):
            last_run_at = None
        last_message_id = as_str(item.get("last_message_id"))
        last_outcome = as_str(item.get("last_outcome"))
        detail: dict[str, Any] = {
            "id": aid[:120],
            "name": name[:200] if name else None,
            "trigger": trigger,
            "status": status[:80] if status else None,
            "run_count": run_count,
            "failures": failures,
            "last_run_at": last_run_at,
            "last_message_id": last_message_id[:120] if last_message_id else None,
            "last_outcome": last_outcome[:120] if last_outcome else None,
        }
        uid_parts = ["automation", aid[:80]]
        if status:
            uid_parts.append(status[:40])
        if run_count is not None:
            uid_parts.append(str(run_count))
        when = _dt(item.get("time_updated")) or _dt(item.get("time_created")) or ts
        value = status or name
        return [
            SessionEventRow(
                AGENT,
                ":".join(uid_parts),
                self._key(),
                when,
                "automation",
                pos.byte_offset,
                self.s["turn"],
                value[:200] if value else None,
                {k: v for k, v in detail.items() if v is not None},
            )
        ]


class OpenCodeHooksParser(_Base):
    """The plugin's `<session>.hooks.jsonl`: request contexts and Code Mode inner calls."""

    known = HOOK_RECORDS

    def __init__(
        self,
        ctx: FileContext,
        state: dict[str, Any],
        *,
        skip_nested_calls: bool | None = None,
    ) -> None:
        super().__init__(ctx, state)
        if skip_nested_calls is not None:
            self.s["skip_nested_calls"] = bool(skip_nested_calls)
        self._skip_nested_calls = bool(self.s.get("skip_nested_calls"))

    def line(self, record: dict[str, Any], pos: LinePos) -> Iterable[Row]:
        kind, ts, rows = self._envelope(record, pos)
        if kind is None:
            return rows
        if ts is None:
            rows.append(
                ParseIssueRow(
                    pos.byte_offset, "missing_field", pos.line_number, f"timestamp/{kind}"
                )
            )
            return rows
        self._count(
            kind, as_str(record.get("kind")) or as_str(record.get("tool")) or "", record, ts
        )
        if kind == "context":
            rows.extend(self._context(record, ts, pos))
        elif not self._skip_nested_calls:
            rows.extend(self._nested(record, ts, pos))
        return rows

    def flush(self) -> Iterable[Row]:
        self._touched = False
        return self._flush_common()

    def _context(self, record: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        model = _obj(record.get("model"))
        detail = {
            "source": "context",
            "kind": as_str(record.get("kind")),
            "agent": as_str(record.get("agent")),
            "model": as_str(model.get("id")),
            "provider": as_str(model.get("providerID")),
            "variant": as_str(model.get("variant")),
        }
        detail = {k: v for k, v in detail.items() if v is not None}
        rows: list[Row] = []
        text = _system_text(record.get("system"))
        if text:
            rows.append(self._system_message(text, ts, pos, "system_prompt", detail))
        tools = _obj(record.get("tools"))
        if tools:
            listing = json.dumps(tools, ensure_ascii=False, sort_keys=True, default=str)
            rows.append(
                self._system_message(
                    listing,
                    ts,
                    pos,
                    "context_injection",
                    {**detail, "source": "tool_listing", "tools": len(tools)},
                )
            )
        return rows

    def _nested(self, record: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        call_id = as_str(record.get("callID"))
        name = as_str(record.get("tool")) or "unknown"
        if not call_id:
            return [
                ParseIssueRow(
                    pos.byte_offset, "missing_field", pos.line_number, "nested_call.callID"
                )
            ]
        parent = as_str(record.get("parentCallID"))
        meta: dict[str, Any] = {"codemode": True}
        if parent:
            meta["nested_in"] = parent
        status = as_str(record.get("status")) or "completed"
        started, ended = _dt(record.get("startedAt")), _dt(record.get("endedAt"))
        extra = {"output": record.get("output")} if record.get("output") is not None else {}
        args = record.get("input")
        if name in SHELL_TOOLS:
            verb = cmd_verb(_obj(args).get("command"))
            if verb:
                meta["cmd_verb"] = verb
        return self._tool_rows(
            call_id,
            name,
            status,
            args,
            record.get("content"),
            record.get("metadata"),
            record.get("error"),
            extra,
            started,
            ended or ts,
            ts,
            pos,
            None,
            None,
            meta,
        )

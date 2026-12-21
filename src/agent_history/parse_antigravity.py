"""Antigravity raw transcripts: the capture's `<conversationId>.agy.jsonl` (format "agy.raw.v1").

The client copies agy's own records and interprets nothing; this parser does the interpretation.
Every line is an envelope `{"format": "agy.raw.v1", "record", "key", "uuid", "capturedAt",
"conversationId", <body>}` around one record:

- `step` (key the step index, body `step`): one line of agy's `transcript_full.jsonl`, unchanged;
- `workspace` (key `hook`, `history` or `cli_log`, body `paths`): workspace paths a client-side
  source names for this conversation;
- `capture` (key `capture`, body `capture`): `{captureVersion, agyVersion}`.

A later line with a key already written supersedes the earlier one. agy pairs a tool result with
its call by order only, so steps are never interpreted line by line: each pass folds its lines into
a last-wins table keyed by step index and interprets that table in step order. A pass that meets a
step at or below the highest step already interpreted sets `reparse`; the loader then purges the
file's rows and parses the whole file again in one fold. CONTRACT.md ("Antigravity raw
transcripts") is the mapping.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, ClassVar
from urllib.parse import unquote, urlparse

from .common import (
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
from .model import UPDATE as LATEST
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
    Row,
    SessionEventRow,
    SessionKey,
    SessionRow,
    SubagentSpawnRow,
    ToolCallRow,
    ToolIoRow,
    TurnRow,
)
from .parse_claude import _diff_counts, _nlines

AGENT = "antigravity"
FORMAT = "agy.raw.v1"
SUFFIX = ".agy.jsonl"
# Bump when a change must reach rows already indexed: the loader purges and reparses each raw file
# whose stored version differs (the files own all their rows).
# 2: call_mcp_tool records its MCP server and tool.
# 3: CHECKPOINT records compaction pre_tokens and compaction LlmCallRow usage.
# 4: the session's model_provider, named from its latest planner model.
# 5: run_command exit_code parsing and empty subagent_report rows.
# 6: forked .agy.jsonl files ingest as distinct sessions with fork continuations.
PARSER_VERSION = "6"

# agy records no provider, only each planner response's model id. The id's family names the vendor
# that serves it; a family not listed leaves the provider unset rather than guessing.
MODEL_PROVIDERS = (("gemini-", "google"), ("claude-", "anthropic"))


def model_provider(model: str | None) -> str | None:
    lowered = model.lower() if model else ""
    return next((vendor for prefix, vendor in MODEL_PROVIDERS if lowered.startswith(prefix)), None)


# Record kind -> the envelope field that carries its body.
RECORDS = {"step": "step", "workspace": "paths", "capture": "capture", "raw_line": "line"}
# Workspace sources, most trusted first: the Stop hook's workspacePaths, history.jsonl, the CLI log.
WORKSPACE_KEYS = ("hook", "history", "cli_log")


class AgySessionRow(SessionRow):
    """A conversation's session row. The parser keeps every workspace source in its state and
    always emits the best one, so its `cwd` replaces the stored one (the latest non-null wins)
    instead of the first observation winning: a hook workspace that arrives in a later pass
    replaces a history or CLI-log one, and an ancestor's cwd a lane inherited in the lineage
    post-pass. A lane with no workspace emits no cwd and keeps what it inherited."""

    POLICY: ClassVar[dict[str, str]] = {**SessionRow.POLICY, "cwd": LATEST}


# What agy 1.5.25 writes (6 December 2026), plus the step status INVALID agy has since written.
# Anything else is a parse issue, and the step still fills what rows it can.
STEP_TYPES = {
    "USER_INPUT",
    "PLANNER_RESPONSE",
    "GENERIC",
    "SYSTEM_MESSAGE",
    "CHECKPOINT",
    "ERROR_MESSAGE",
}
STEP_SOURCES = {"USER_EXPLICIT", "MODEL", "SYSTEM", "SYSTEM_SDK"}
STEP_STATUSES = {"DONE", "RUNNING", "ERROR", "CANCELED", "INVALID"}
STEP_FIELDS = {
    "step_index",
    "source",
    "type",
    "status",
    "created_at",
    "content",
    "thinking",
    "tool_calls",
    "model",
    "input_tokens",
    "cache_read_tokens",
    "output_tokens",
    "error",
    "error_code",  # recognised only: nothing is stored from it
    "media",
    "exit_code",
}
TOOL_CALL_FIELDS = {"name", "args"}

SPAWN_TOOL = "invoke_subagent"
COLLAB_TOOLS = {SPAWN_TOOL, "send_message"}
SHELL_TOOLS = {"run_command"}
# agy's one MCP tool: args {"ServerName", "ToolName", "Arguments"}.
MCP_TOOL = "call_mcp_tool"
ARTIFACT_ACTION = {"read_file": "read", "write_file": "written", "edit_file": "edited"}
# A tool result's status -> (outcome, is_error, interrupted). RUNNING has no outcome yet, and
# INVALID none at all.
RESULT_OUTCOME = {
    "DONE": ("ok", False, None),
    "ERROR": ("error", True, None),
    "CANCELED": ("interrupted", True, True),
}
SPAWNS_MAX = 1024

CONVERSATION_ID = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{7,95}$")
# Diverged copy settled under `<conversationId>.fork-<machine>-<12 hex>.agy.jsonl` (or without a
# machine segment): records keep the original `conversationId`, while the catalogue keys the fork
# under its full file stem and records a `fork` continuation back to the origin conversation.
FORK_STEM = re.compile(r"^([0-9A-Za-z][0-9A-Za-z_-]*)\.fork-(?:[A-Za-z0-9_-]+-)?[0-9a-f]{12}$")
USER_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
SYSTEM_MSG_WRAPPER = re.compile(
    r"<SYSTEM_MESSAGE>\s*(\[Message\]\s.*)\s*</SYSTEM_MESSAGE>", re.DOTALL
)
AGY_MESSAGE = re.compile(
    r"^\[Message\]\s+(?P<headers>(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*?)content=(?P<body>.*)$",
    re.DOTALL,
)
MESSAGE_SENDER = re.compile(r"(?:^|\s)sender=(\S+)")
SUBAGENT_IDLE = re.compile(
    r"^Subagent\s+([0-9A-Za-z][0-9A-Za-z_-]{7,95})\s+has gone idle\.\s*"
    r"(?:This was the subagent's most recent response:\s*)?(.*)$",
    re.DOTALL,
)
_AGY_TS_PAIR = r"Created At: [^\r\n]*\r?\nCompleted At: [^\r\n]*\r?\n(?:Duration: [^\r\n]*\r?\n)?"
_AGY_FRAMED_EXIT = re.compile(
    rf"\A(?:{_AGY_TS_PAIR}){{1,2}}"
    r"(?:The tool's output was truncated[^\r\n]*\r?\n(?:\r?\n)?Here is a preview[^\r\n]*\r?\n"
    r"(?:(?:Created At|Completed At|Duration): [^\r\n]*\r?\n){0,6})?"
    r"Command exited with code (-?[0-9]+)\.(?:\r?\n|\Z)"
)


def _int32(value: Any) -> int | None:
    return value if type(value) is int and -(2**31) <= value < 2**31 else None


def _framed_exit_code(output: str) -> int | None:
    match = _AGY_FRAMED_EXIT.match(output)
    return _int32(int(match.group(1))) if match else None


def text_of(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def parse_message(content: Any) -> tuple[str, str] | None:
    """(sender, body) of an agy SYSTEM_MESSAGE `[Message] sender=... content=...` envelope."""
    raw = text_of(content)
    wrapped = SYSTEM_MSG_WRAPPER.search(raw)
    candidate = wrapped.group(1).rstrip() if wrapped else raw.lstrip()
    match = AGY_MESSAGE.match(candidate)
    if not match:
        return None
    sender = MESSAGE_SENDER.search(match.group("headers"))
    return (sender.group(1), match.group("body")) if sender else None


def subagent_id(content: Any) -> str | None:
    """The child conversationId an invoke_subagent result names (a JSON object in its text)."""
    if isinstance(content, dict):
        cid = content.get("conversationId")
        return cid if isinstance(cid, str) and CONVERSATION_ID.match(cid) else None
    text = text_of(content)
    decoder = json.JSONDecoder()
    pos = 0
    while (idx := text.find("{", pos)) != -1:
        try:
            obj, end = decoder.raw_decode(text, idx)
        except ValueError, RecursionError:
            pos = idx + 1
            continue
        if isinstance(obj, dict):
            cid = obj.get("conversationId")
            if isinstance(cid, str) and CONVERSATION_ID.match(cid):
                return cid
        pos = end
    return None


def _attachment_kind(mime: str | None) -> str:
    if mime and mime.startswith("image/"):
        return "image"
    if mime == "application/pdf":
        return "document"
    return "file"


def _file_name(uri: str) -> str | None:
    path = unquote(urlparse(uri).path) if "://" in uri else uri
    return PurePosixPath(path).name or None


class AntigravityParser:
    """One `.agy.jsonl` file: one catalogue session `(antigravity, conversationId, '')`."""

    def __init__(self, ctx: FileContext, state: dict[str, Any]) -> None:
        self.ctx = ctx
        self.sid = ctx.rel_path.rsplit("/", 1)[-1].removesuffix(SUFFIX)
        fork = FORK_STEM.fullmatch(self.sid)
        self.fork_origin = fork[1] if fork else None
        self.expected_conv_id = self.fork_origin or self.sid
        self.key = SessionKey(AGENT, self.sid, "")
        self.s: dict[str, Any] = {
            "max": -1,  # highest step index interpreted
            "parent": None,  # the conversation that spawned this one (step 0's sender)
            "pending": [],  # calls awaiting a result, oldest first: [call, name, ts, turn, offset, ops]
            "spawns": {},  # child conversationId -> [spawn call, ts]
            "turn": None,
            "model": None,
            "ws": {},  # workspace source -> first path
            "version": None,
            "issues": [],  # "<kind>:<detail>" already reported in this file
            "last_iso": None,
            "fork_linked": False,
        }
        self.s.update(state or {})
        self.reparse = False
        self._fold: dict[int, tuple[dict[str, Any], LinePos, datetime | None]] = {}
        self._types: dict[tuple[str, str], tuple[int, str, datetime | None]] = {}
        self._touched = False
        self._fork_seen: tuple[int, datetime | None] | None = None
        self._first: datetime | None = None
        self._last: datetime | None = None
        self._first_human: datetime | None = None
        self._last_human: datetime | None = None

    # --- protocol -----------------------------------------------------------------------------

    def state(self) -> dict[str, Any]:
        return self.s

    def line(self, record: dict[str, Any], pos: LinePos) -> Iterable[Row]:
        rows: list[Row] = []
        captured = parse_ts(record.get("capturedAt"))
        if record.get("format") != FORMAT:
            self._issue(rows, pos, "unknown_type", f"format/{as_str(record.get('format'))}")
            return rows
        kind = as_str(record.get("record"))
        if kind not in RECORDS:
            self._issue(rows, pos, "unknown_type", f"record/{kind}")
            self._count(kind or "?", "", record, captured)
            return rows
        if record.get("conversationId") != self.expected_conv_id:
            rows.append(ParseIssueRow(pos.byte_offset, "session_mismatch", pos.line_number))
            return rows
        body = record.get(RECORDS[kind])
        self._touched = True
        if self.fork_origin is not None and self._fork_seen is None and not self.s["fork_linked"]:
            self._fork_seen = (pos.byte_offset, captured)
        if kind == "step":
            step = body if isinstance(body, dict) else None
            index = step.get("step_index") if step is not None else None
            if step is None or type(index) is not int:
                rows.append(
                    ParseIssueRow(
                        pos.byte_offset, "missing_field", pos.line_number, "step.step_index"
                    )
                )
                return rows
            self._count(
                "step", as_str(step.get("type")) or "?", step, parse_ts(step.get("created_at"))
            )
            if index <= self.s["max"]:
                # A step this file already interpreted was written again, or a missing one arrived
                # late: pairing is by order, so only a whole-file fold can place it.
                self.reparse = True
            elif not self.reparse:
                self._fold[index] = (step, pos, captured)
        elif kind == "workspace":
            self._count("workspace", as_str(record.get("key")) or "?", record, captured)
            source = as_str(record.get("key"))
            if source not in WORKSPACE_KEYS:
                self._issue(rows, pos, "unknown_type", f"workspace/{source}")
            elif isinstance(body, list):
                path = next((p for p in body if isinstance(p, str) and p), None)
                if path:
                    self.s["ws"][source] = path
        elif kind == "raw_line":
            self._count("raw_line", "", record, captured)
            self._issue(rows, pos, "unknown_type", "capture/unkeyed_line")
        else:
            self._count("capture", "", record, captured)
            version = as_str(body.get("agyVersion")) if isinstance(body, dict) else None
            if version:
                self.s["version"] = version
        return rows

    def flush(self) -> Iterable[Row]:
        rows: list[Row] = []
        if not self.reparse:
            for index in sorted(self._fold):
                rows.extend(self._interpret(index, *self._fold[index]))
        self._fold = {}
        fallback = parse_ts(self.s.get("last_iso"))
        for (kind, sub), (count, keys, ts) in self._types.items():
            when = ts or fallback
            if when:
                rows.append(RecordTypeRow(AGENT, kind, sub, when, count, keys, None))
        self._types = {}
        if self._touched:
            parent = self.s["parent"]
            rows.append(
                AgySessionRow(
                    session=self.key,
                    is_subagent=parent is not None,
                    parent_session_uid=parent,
                    spawn_kind="subagent" if parent else None,
                    cwd=self._cwd(),
                    cli_version_first=self.s["version"],
                    cli_version_last=self.s["version"],
                    entrypoint="antigravity",
                    model_provider=model_provider(self.s["model"]),
                    first_event_at=self._first,
                    last_event_at=self._last,
                    first_human_at=self._first_human,
                    last_human_at=self._last_human,
                )
            )
            if not self.reparse and self.fork_origin is not None and not self.s["fork_linked"]:
                when = self._first or (self._fork_seen[1] if self._fork_seen else None) or fallback
                if when is not None:
                    fork_offset = self._fork_seen[0] if self._fork_seen else 0
                    rows.append(
                        ContinuationRow(
                            AGENT,
                            self.sid,
                            self.fork_origin,
                            "fork",
                            self.key,
                            when,
                            fork_offset,
                            "fork_filename",
                        )
                    )
                    self.s["fork_linked"] = True
        self._touched = False
        self._fork_seen = None
        self._first = self._last = self._first_human = self._last_human = None
        return rows

    # --- helpers ------------------------------------------------------------------------------

    def _cwd(self) -> str | None:
        return next((self.s["ws"][k] for k in WORKSPACE_KEYS if self.s["ws"].get(k)), None)

    def _issue(self, rows: list[Row], pos: LinePos, kind: str, detail: str) -> None:
        """Once per file and value."""
        mark = f"{kind}:{detail}"
        if mark in self.s["issues"]:
            return
        self.s["issues"].append(mark)
        rows.append(ParseIssueRow(pos.byte_offset, kind, pos.line_number, detail))

    def _count(self, kind: str, sub: str, body: dict[str, Any], ts: datetime | None) -> None:
        entry = self._types.get((kind, sub))
        if entry is None:
            self._types[(kind, sub)] = (1, ",".join(sorted(body.keys())), ts)
        else:
            self._types[(kind, sub)] = (entry[0] + 1, entry[1], ts or entry[2])

    def _seen(self, ts: datetime) -> None:
        if self._first is None or ts < self._first:
            self._first = ts
        if self._last is None or ts > self._last:
            self._last = ts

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
        raw: str | None,
        *,
        model: str | None = None,
        origin: str | None = None,
        detail: dict[str, Any] | None = None,
        turn: str | None = None,
    ) -> MessageRow:
        return MessageRow(
            AGENT,
            uid,
            self.key,
            ts,
            role,
            cls,
            text,
            pos.byte_offset,
            pos.byte_length,
            pos.line_number,
            turn if turn is not None else self.s["turn"],
            model,
            self.s["parent"] is not None,
            origin,
            detail,
            raw,
        )

    def _open_turn(self, rows: list[Row], key: str, origin: str, ts: datetime, pos: LinePos) -> str:
        self.s["turn"] = key
        rows.append(
            TurnRow(
                self.key, key, pos.byte_offset, origin=origin, started_at=ts, model=self.s["model"]
            )
        )
        return key

    def _turn(self, rows: list[Row], uid: str, ts: datetime, pos: LinePos) -> str:
        """The open turn, or a new one (origin other) when nothing opened one."""
        return self.s["turn"] or self._open_turn(rows, uid, "other", ts, pos)

    # --- steps --------------------------------------------------------------------------------

    def _interpret(
        self, index: int, step: dict[str, Any], pos: LinePos, captured: datetime | None
    ) -> list[Row]:
        rows: list[Row] = []
        if index != self.s["max"] + 1:
            self._issue(rows, pos, "unknown_type", "capture/step_gap")
        self.s["max"] = index
        for name in sorted(set(step) - STEP_FIELDS):
            self._issue(rows, pos, "unknown_field", f"step/{name}")
        kind, source, status = (
            as_str(step.get("type")),
            as_str(step.get("source")),
            as_str(step.get("status")),
        )
        if kind not in STEP_TYPES:
            self._issue(rows, pos, "unknown_type", f"step/{kind}")
        if source not in STEP_SOURCES:
            self._issue(rows, pos, "unknown_type", f"source/{source}")
        if status not in STEP_STATUSES:
            self._issue(rows, pos, "unknown_type", f"status/{status}")
        ts = parse_ts(step.get("created_at")) or captured or parse_ts(self.s["last_iso"])
        if ts is None:
            rows.append(
                ParseIssueRow(pos.byte_offset, "missing_field", pos.line_number, "step.created_at")
            )
            return rows
        self.s["last_iso"] = max(self.s["last_iso"] or "", ts.isoformat())
        self._seen(ts)
        uid = f"{self.sid}:{index}"
        if index == 0 and kind == "SYSTEM_MESSAGE":
            parsed = parse_message(step.get("content"))
            sender = parsed[0] if parsed else None
            if (
                sender
                and sender not in ("system", self.sid, self.fork_origin)
                and CONVERSATION_ID.match(sender)
            ):
                self.s["parent"] = sender
        handler = {
            "USER_INPUT": self._user,
            "PLANNER_RESPONSE": self._planner,
            "GENERIC": self._generic,
            "SYSTEM_MESSAGE": self._system,
            "CHECKPOINT": self._checkpoint,
            "ERROR_MESSAGE": self._error,
        }.get(kind or "")
        if handler is None:
            text = text_of(step.get("content"))
            if text:
                rows.append(
                    self._msg(
                        uid,
                        ts,
                        "system",
                        "system_reminder",
                        text,
                        pos,
                        kind,
                        detail={"source": "unknown_step", "type": kind},
                        turn=self._turn(rows, uid, ts, pos),
                    )
                )
        else:
            rows.extend(handler(uid, step, ts, pos))
        if kind != "GENERIC" and step.get("error") is not None:
            rows.append(
                self._msg(
                    f"{uid}:error",
                    ts,
                    "system",
                    "system_reminder",
                    text_of(step["error"]),
                    pos,
                    kind,
                    detail={"source": "step_error"},
                )
            )
        media = step.get("media")
        if isinstance(media, list):
            rows.extend(self._media(uid, kind, media, ts, pos))
        if self.s["turn"]:
            rows.append(TurnRow(self.key, self.s["turn"], pos.byte_offset, completed_at=ts))
        return rows

    def _user(self, uid: str, step: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        rows: list[Row] = []
        self.s["pending"] = []
        content = text_of(step.get("content"))
        match = USER_REQUEST.search(content)
        text = match.group(1) if match else content
        origin = prompt_origin(text)
        if origin != "automation":
            self._human(ts)
        self._open_turn(rows, uid, "human", ts, pos)
        rows.append(
            self._msg(uid, ts, "user", "human_prompt", text, pos, "USER_INPUT", origin=origin)
        )
        rest = (content[: match.start()] + content[match.end() :]).strip() if match else ""
        if rest:
            # The harness wrapper around the request (metadata agy adds): kept, never dropped.
            rows.append(
                self._msg(
                    f"{uid}:context",
                    ts,
                    "user",
                    "context_injection",
                    rest,
                    pos,
                    "USER_INPUT",
                    detail={"source": "user_input_wrapper"},
                )
            )
        return rows

    def _planner(self, uid: str, step: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        rows: list[Row] = []
        self.s["pending"] = []  # a new model turn: results the last one left unanswered never come
        turn = self._turn(rows, uid, ts, pos)
        model = as_str(step.get("model")) or self.s["model"]
        if model and model != self.s["model"]:
            self.s["model"] = model
            rows.append(TurnRow(self.key, turn, pos.byte_offset, model=model))
        status = as_str(step.get("status"))
        raw_calls = step.get("tool_calls")
        calls = raw_calls if isinstance(raw_calls, list) else []
        rows.append(
            LlmCallRow(
                AGENT,
                uid,
                self.key,
                ts,
                pos.byte_offset,
                turn_key=turn,
                model=model,
                stop_reason=("tool_use" if calls else "end_turn") if status == "DONE" else None,
                raw_stop_reason=status,
                input_uncached=as_int(step.get("input_tokens")),
                cache_read=as_int(step.get("cache_read_tokens")),
                output=as_int(step.get("output_tokens")),
                is_api_error=status == "ERROR",
                is_sidechain=self.s["parent"] is not None,
                line_count=1,
            ).unknown_if_zero()
        )
        thinking = step.get("thinking")
        if isinstance(thinking, str) and thinking.strip():
            rows.append(
                self._msg(
                    f"{uid}:think",
                    ts,
                    "assistant",
                    "reasoning",
                    thinking,
                    pos,
                    "PLANNER_RESPONSE",
                    model=model,
                )
            )
        content = step.get("content")
        if isinstance(content, str) and content.strip():
            rows.append(
                self._msg(
                    uid,
                    ts,
                    "assistant",
                    "assistant_text",
                    content,
                    pos,
                    "PLANNER_RESPONSE",
                    model=model,
                )
            )
            for path in linked_paths(content):
                rows.append(
                    ArtifactRow(
                        AGENT,
                        uid,
                        self.key,
                        ts,
                        artifact_kind(path),
                        "linked",
                        path,
                        "assistant-markdown",
                        pos.byte_offset,
                        turn,
                        display_name=PurePosixPath(path).name or path,
                    )
                )
        for number, call in enumerate(calls):
            rows.extend(self._call(f"{uid}:{number}", call, ts, pos, turn, uid))
        if status == "CANCELED":
            rows.append(
                TurnRow(self.key, turn, pos.byte_offset, status="aborted", abort_reason="canceled")
            )
            rows.append(
                SessionEventRow(
                    AGENT, uid, self.key, ts, "interrupt", pos.byte_offset, turn, "canceled"
                )
            )
        elif status == "ERROR":
            rows.append(
                SessionEventRow(
                    AGENT, uid, self.key, ts, "api_error", pos.byte_offset, turn, "error"
                )
            )
        return rows

    def _call(
        self, call_id: str, call: Any, ts: datetime, pos: LinePos, turn: str, response_id: str
    ) -> list[Row]:
        call = call if isinstance(call, dict) else {}
        rows: list[Row] = []
        for field in sorted(set(call) - TOOL_CALL_FIELDS):
            self._issue(rows, pos, "unknown_field", f"tool_call/{field}")
        name = as_str(call.get("name")) or "unknown"
        args = call.get("args")
        inp = args if isinstance(args, dict) else {}
        meta: dict[str, Any] = {}
        ops: list[str] = []
        if name in SHELL_TOOLS:
            command = inp.get("CommandLine")
            ops = git_ops_from_command(command)
            verb = cmd_verb(command)
            if verb:
                meta["cmd_verb"] = verb
            remote = ssh_target(command)
            if remote:
                meta["target_host"] = remote[0]
                if remote[1]:
                    meta["remote_verb"] = remote[1]
        elif name == SPAWN_TOOL and as_str(inp.get("TypeName")):
            meta["subagent_type"] = inp["TypeName"].strip()[:120]
        family = "collaboration" if name in COLLAB_TOOLS else "builtin"
        mcp_server = mcp_tool = None
        if name == MCP_TOOL:
            mcp_server, mcp_tool = as_str(inp.get("ServerName")), as_str(inp.get("ToolName"))
            if mcp_server:
                family = "mcp"
        rows.append(
            ToolCallRow(
                AGENT,
                call_id,
                self.key,
                name,
                pos.byte_offset,
                turn_key=turn,
                response_id=response_id,
                tool_family=family,
                mcp_server=mcp_server,
                mcp_tool=mcp_tool if mcp_server else None,
                started_at=ts,
                input_bytes=json_size(args) if args is not None else None,
                meta=meta or None,
            )
        )
        rows.append(
            ToolIoRow(
                AGENT,
                call_id,
                self.key,
                ts,
                pos.byte_offset,
                "call",
                tool_name=name,
                call_uid=call_id,
                turn_key=turn,
                input_text=json.dumps(args, ensure_ascii=False) if args is not None else None,
            )
        )
        path = as_str(inp.get("Path"))
        touch: tuple[str, int | None, int | None] | None = None
        if path and name == "read_file":
            touch = ("read", None, None)
        elif path and name == "write_file":
            touch = ("create", _nlines(inp.get("Content")), None)
        elif path and name == "edit_file":
            added, removed = _diff_counts(inp.get("Target"), inp.get("Replacement"))
            touch = ("edit", added, removed)
        if path and touch:
            rows.append(
                FileTouchRow(
                    AGENT,
                    f"{call_id}:0",
                    self.key,
                    ts,
                    pos.byte_offset,
                    path,
                    touch[0],
                    name,
                    call_uid=call_id,
                    turn_key=turn,
                    lines_added=touch[1],
                    lines_removed=touch[2],
                )
            )
            if path.startswith("/"):
                rows.append(
                    ArtifactRow(
                        AGENT,
                        call_id,
                        self.key,
                        ts,
                        artifact_kind(path),
                        ARTIFACT_ACTION[name],
                        path,
                        "tool_input",
                        pos.byte_offset,
                        turn,
                        call_id,
                        display_name=PurePosixPath(path).name or path,
                    )
                )
        if name == SPAWN_TOOL:
            kind = as_str(inp.get("TypeName"))
            kind = kind.strip() if kind else None
            role = as_str(inp.get("Role"))
            role = role.strip() if role else None
            workspace = inp.get("Workspace")
            rows.append(
                SubagentSpawnRow(
                    AGENT,
                    call_id,
                    self.key,
                    pos.byte_offset,
                    turn_key=turn,
                    spawned_at=ts,
                    requested_type=kind,
                    requested_type_source="explicit" if kind else None,
                    requested_model=as_str(inp.get("Model")),
                    background=True,
                    isolation="worktree"
                    if workspace == "branch"
                    else ("share" if workspace == "share" else None),
                    name=role,
                    description=role[:200] if role else None,
                )
            )
            prompt = inp.get("Prompt")
            if isinstance(prompt, str) and prompt.strip():
                rows.append(
                    self._msg(
                        f"{call_id}:brief",
                        ts,
                        "user",
                        "subagent_brief",
                        prompt.strip(),
                        pos,
                        "PLANNER_RESPONSE",
                        detail={"source": "subagent_tool"},
                        turn=turn,
                    )
                )
        self.s["pending"].append([call_id, name, ts.isoformat(), turn, pos.byte_offset, ops])
        return rows

    def _generic(self, uid: str, step: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        source = as_str(step.get("source"))
        if source != "MODEL" or not self.s["pending"]:
            rows: list[Row] = []
            text = text_of(step.get("content"))
            if text or step.get("error") is not None:
                detail = {"source": "generic", "step_source": source}
                body = (
                    text
                    if step.get("error") is None
                    else "\n".join(t for t in (text, text_of(step.get("error"))) if t)
                )
                rows.append(
                    self._msg(
                        uid,
                        ts,
                        "system",
                        "system_reminder",
                        body,
                        pos,
                        "GENERIC",
                        detail=detail,
                        turn=self._turn(rows, uid, ts, pos),
                    )
                )
            return rows
        call_id, name, call_iso, turn, offset, ops = self.s["pending"].pop(0)
        status = as_str(step.get("status"))
        outcome, is_error, interrupted = RESULT_OUTCOME.get(status or "", (None, None, None))
        content = step.get("content")
        output = text_of(content)
        exit_code = _int32(step.get("exit_code"))
        if exit_code is None and name in SHELL_TOOLS and status == "DONE":
            exit_code = _framed_exit_code(output)
        if exit_code is not None and exit_code != 0 and not interrupted:
            outcome = "error"
            is_error = True
        started = parse_ts(call_iso)
        settled = outcome is not None
        duration = (
            max(0, int((ts - started).total_seconds() * 1000)) if settled and started else None
        )
        result = {
            k: v
            for k, v in (
                ("status", status),
                ("exit_code", exit_code),
                ("error", step.get("error")),
            )
            if v is not None
        }
        rows = [
            ToolCallRow(
                AGENT,
                call_id,
                self.key,
                name,
                offset,
                turn_key=turn,
                ended_at=ts if settled else None,
                duration_ms=duration,
                output_bytes=json_size(content) if settled else None,
                outcome=outcome,
                is_error=is_error,
                exit_code=exit_code,
                interrupted=interrupted,
                background=True if status == "RUNNING" else None,
            ),
            ToolIoRow(
                AGENT,
                call_id,
                self.key,
                ts,
                offset,
                "call",
                tool_name=name,
                call_uid=call_id,
                turn_key=turn,
                output_text=output,
                result_json=json.dumps(result, ensure_ascii=False),
                output_at=ts,
                output_byte_offset=pos.byte_offset,
            ),
        ]
        if name == SPAWN_TOOL:
            if status == "ERROR":
                rows.append(
                    SubagentSpawnRow(AGENT, call_id, self.key, offset, launch_status="error")
                )
            else:
                child = subagent_id(content)
                if child:
                    self.s["spawns"][child] = [call_id, ts.isoformat()]
                    if len(self.s["spawns"]) > SPAWNS_MAX:
                        oldest = min(self.s["spawns"], key=lambda c: self.s["spawns"][c][1])
                        del self.s["spawns"][oldest]
                    rows.append(
                        SubagentSpawnRow(
                            AGENT,
                            call_id,
                            self.key,
                            offset,
                            child_session_uid=child,
                            launch_status="async_launched",
                            background=True,
                        )
                    )
        if name in SHELL_TOOLS and outcome == "ok":
            rows.extend(self._git(call_id, step, output, ops, ts, pos, turn))
        return rows

    def _git(
        self,
        call_id: str,
        step: dict[str, Any],
        output: str,
        ops: list[str],
        ts: datetime,
        pos: LinePos,
        turn: str | None,
    ) -> list[Row]:
        """The same commit and push extraction as a Claude Bash call: output lines, then the command."""
        cwd = self._cwd()
        rows: list[Row] = []
        commits, pushes = git_from_output(output)
        for branch, sha in commits:
            rows.append(
                GitEventRow(
                    AGENT,
                    f"{call_id}:commit:{sha[:7]}",
                    self.key,
                    ts,
                    "commit",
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
                    self.key,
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
        for extra, n in git_event_extras(ops, len(commits), len(pushes)):
            rows.append(
                GitEventRow(
                    AGENT,
                    f"{call_id}:{'push' if extra == 'push' else 'commit'}:cmd{n}",
                    self.key,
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

    def _system(self, uid: str, step: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        rows: list[Row] = []
        parsed = parse_message(step.get("content"))
        if parsed:
            sender, body = parsed
            if sender == "system":
                idle = SUBAGENT_IDLE.match(body)
                if idle and idle.group(1) in self.s["spawns"]:
                    return self._report(uid, idle.group(1), idle.group(2), "idle", ts, pos)
            elif sender in self.s["spawns"]:
                return self._report(uid, sender, body, "send_message", ts, pos)
            elif sender == self.s["parent"]:
                first = uid.endswith(":0")
                turn = self._open_turn(rows, uid, "subagent_brief" if first else "peer", ts, pos)
                rows.append(
                    self._msg(
                        uid,
                        ts,
                        "user",
                        "subagent_brief" if first else "agent_message",
                        body,
                        pos,
                        "SYSTEM_MESSAGE",
                        turn=turn,
                        detail={"source": "subagent_task" if first else "parent_message"},
                    )
                )
                return rows
        # Harness text (timers, background tasks, reminders) in the turn it arrived in.
        turn = self._turn(rows, uid, ts, pos)
        detail: dict[str, Any] = {"source": "system_message"}
        if parsed:
            detail["sender"] = parsed[0][:96]
        rows.append(
            self._msg(
                uid,
                ts,
                "user",
                "system_reminder",
                text_of(step.get("content")),
                pos,
                "SYSTEM_MESSAGE",
                detail=detail,
                turn=turn,
            )
        )
        return rows

    def _report(
        self, uid: str, child: str, text: str, how: str, ts: datetime, pos: LinePos
    ) -> list[Row]:
        rows: list[Row] = []
        turn = self._open_turn(rows, uid, "task_notification", ts, pos)
        spawn = self.s["spawns"][child][0]
        rows.append(
            SubagentSpawnRow(
                AGENT,
                spawn,
                self.key,
                pos.byte_offset,
                completion_status="completed",
                completed_at=ts,
            )
        )
        rows.append(
            self._msg(
                uid,
                ts,
                "user",
                "subagent_report",
                text.strip(),
                pos,
                "SYSTEM_MESSAGE",
                turn=turn,
                detail={"source": how, "child": child},
            )
        )
        return rows

    def _checkpoint(self, uid: str, step: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        turn = self.s["turn"]
        inp = step.get("input_tokens")
        inp = inp if type(inp) is int and inp >= 0 else None
        cache_read = step.get("cache_read_tokens")
        cache_read = cache_read if type(cache_read) is int and cache_read >= 0 else None
        out_tokens = step.get("output_tokens")
        out_tokens = out_tokens if type(out_tokens) is int and out_tokens >= 0 else None
        pre_tokens = (
            (inp or 0) + (cache_read or 0) if (inp is not None or cache_read is not None) else None
        )
        rows: list[Row] = [
            CompactionRow(AGENT, uid, self.key, ts, pos.byte_offset, turn, pre_tokens=pre_tokens),
            SessionEventRow(AGENT, uid, self.key, ts, "compaction", pos.byte_offset, turn),
        ]
        if inp is not None or cache_read is not None or out_tokens is not None:
            model = as_str(step.get("model")) or self.s["model"]
            status = as_str(step.get("status"))
            rows.append(
                LlmCallRow(
                    AGENT,
                    f"{uid}:compaction",
                    self.key,
                    ts,
                    pos.byte_offset,
                    turn_key=turn,
                    model=model,
                    stop_reason="compaction",
                    raw_stop_reason=status,
                    input_uncached=inp,
                    cache_read=cache_read,
                    output=out_tokens,
                    is_api_error=status == "ERROR",
                    is_sidechain=self.s["parent"] is not None,
                    line_count=1,
                )
            )
        summary = text_of(step.get("content"))
        if summary:
            rows.append(
                self._msg(
                    uid,
                    ts,
                    "user",
                    "compaction_summary",
                    summary,
                    pos,
                    "CHECKPOINT",
                    detail={"source": "checkpoint"},
                )
            )
        return rows

    def _error(self, uid: str, step: dict[str, Any], ts: datetime, pos: LinePos) -> list[Row]:
        turn = self.s["turn"]
        rows: list[Row] = [
            SessionEventRow(
                AGENT, uid, self.key, ts, "error", pos.byte_offset, turn, as_str(step.get("status"))
            )
        ]
        text = text_of(step.get("content"))
        if text:
            rows.append(
                self._msg(
                    uid,
                    ts,
                    "system",
                    "system_reminder",
                    text,
                    pos,
                    "ERROR_MESSAGE",
                    detail={"source": "error_message"},
                )
            )
        return rows

    def _media(
        self, uid: str, kind: str | None, media: list[Any], ts: datetime, pos: LinePos
    ) -> list[Row]:
        rows: list[Row] = []
        for n, item in enumerate(media):
            if not isinstance(item, dict):
                continue
            mime = as_str(item.get("mime_type"))
            uri = as_str(item.get("uri"))
            rows.append(
                AttachmentRow(
                    AGENT,
                    f"{uid}:att:{n}",
                    self.key,
                    ts,
                    pos.byte_offset,
                    _attachment_kind(mime),
                    "prompt" if kind == "USER_INPUT" else "attachment_record",
                    event_uid=uid,
                    turn_key=self.s["turn"],
                    mime=mime,
                    file_name=_file_name(uri) if uri else None,
                    detail={"uri": uri} if uri else None,
                )
            )
        return rows

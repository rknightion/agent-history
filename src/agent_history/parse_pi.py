"""pi session parser for the agent-history catalogue (namespace pi-<profile>).

Pure: turns decoded pi v3 session JSONL records (docs/session-format.md in pi-coding-agent 0.87.1)
into model.py rows and keeps a small JSON-serialisable state. Rules, validated against live gpt-6
sessions and faux-provider sessions (synthetic shapes in tests/fixtures/pi):

Files (load.file_role)
  sessions/<cwd-slug>/<ts>_<session id>.jsonl                   main (a root or a standalone run)
  sessions/<cwd-slug>/<root base>/<run dir>/run-<i>/<x>.jsonl   subagent (pi-subagents child); a
      nested child adds `session/<run dir>/run-<j>/` per level below its parent's run dir.
      A run directory without run-<i> is also supported, including mixed nested layouts.
  sessions/<cwd-slug>/subagent-artifacts/*_transcript.jsonl       structural run evidence only.
      PiArtifactParser reads runId, resolved agent-file name and responseId from the version-1
      copy. It emits no message or LLM rows, so child calls remain counted once.

Session identity
  SessionKey('pi', <header id>, ''). The header (`type: session`) is the first line; records before
  it are ignored with one `missing_session_header` issue. A child's direct parent_session_uid
  prefers the UUID suffix of the header parentSession basename, without opening that path.
  When the basename carries no uid (a lane's own `run-0/session.jsonl`), the path is kept in the
  parser state as `parent_file` and the loader resolves parent_session_uid from the session whose
  indexed file path equals it.
  An unusable header falls back to the directory root for a first-level child (nested parents
  resolve in SQL through agent_path). Directory evidence supplies root_session_uid and spawn_depth
  only without a usable header, or when a first-level header agrees with that root. Otherwise
  root and depth remain unknown until the loader resolves the recorded parent's ancestry.
  agent_path = "<path root uid>/<run dir>/run-<i>[/<run dir>/run-<j>...]" preserves path evidence,
  not an independently asserted family; spawn_kind 'pi_subagent'. A display name is never
  evidence of agent type; an exactly linked
  parent spawn supplies the child type in the loader post-pass.
  The run dir is NOT the child's pi-subagents runId (5cfcc8f2... ran in 35c8deaf... in the fixture).
  An archived artifact transcript pairs the runId with the child's API responseId. Free-text
  notifications do not establish a run/path pair; neither display names nor timing infer type.

Turns (pi has no turn records)
  A turn is keyed by the entry id that started it. The agent is busy after an assistant message with
  stopReason toolUse, idle after stop/length/error/aborted. A user message while idle opens a turn
  (origin 'human' in a main session; 'subagent_brief' for a child's first, 'peer' later); while busy
  it is a queued_prompt inside the current turn. A custom_message while idle is a pending trigger
  that opens a turn at the next assistant message, with origin by customType: loop-watch ->
  loop_watch, loop-wake -> loop_wake, loop-continuation -> loop_continuation, subagent-notify and
  subagent-incremental-child-notify -> task_notification, else unknown. An assistant message while
  idle with no pending trigger continues the current turn (pi's automatic retry after an error).
  The exact pi-subagents parent wake user text (PARENT_WAKE_TEXTS, any retained version) following a
  pending task notification is a task_notification_summary, not a human prompt; it preserves that
  notification's pending turn.

Messages (event_uid "<session uid>:<entry id>[:suffix]")
  system messages -> system_prompt (sections joined), user -> human_prompt | queued_prompt (main) or
  agent_message (child), assistant text -> assistant_text, non-empty thinking -> reasoning, a child's
  assistant text on a `stop` -> also subagent_report (":report"), subagent `task`/`tasks[].task`
  arguments -> subagent_brief in the parent, compaction and branch_summary -> compaction_summary,
  custom_message -> hook_output (loop-*), task_notification_summary (subagent-*), else
  context_injection; detail {"source": customType}.

LLM calls
  One row per assistant message: response_id = message.responseId, else "pi:<uid>:<entry id>";
  input_uncached = usage.input (pi reports it without cache reads), cache_read = cacheRead,
  cache_write_5m = cacheWrite (pi has no TTL split; 0 stays 0 and cache_write_1h = 0, so loop
  aggregates and priced cost stay known), output (includes reasoning), reasoning; effort =
  message.thinkingLevel, falling back to session state. Nullable call telemetry comes only from
  recorded assistant metadata, usage.cost (total; totalFromProvider as cost_from_provider; the sum of
  the four catalogue component costs as cost_estimate_usd) and loopPiTiming; duration is request to entry,
  never the parser's inherited timestamp. stopReason 'error' -> is_api_error, error_kind from
  errorMessage ("upstream_request_timeout: ..." -> upstream_request_timeout; "(400)" -> status 400).
  `usage` entries and compaction/branch_summary `usage` -> rows "pi:<uid>:<entry id>" with
  stop_reason "usage:<kind>" / "compaction" / "branch_summary". A lane usage summary retains
  the exact attempt and step from its canonical note. This is not proof of indexed child coverage.

Subagents
  The `subagent` tool call's meta carries its action, async flag and (from the result) mode and
  run_id (the workflow/async run id). A spawn row per child is keyed by the child's runId, taken from
  the completion texts (subagent-notify "Child runs: key=<runId> (status)" and
  subagent-incremental-child-notify "Child run: <runId>"), with workflow_id = the run id, which
  also names the spawning call (ToolCallRow.meta.run_id), and child_task_name = "<run dir>/run-<i>"
  when a child session path appears after that runId in the notify text (it can be truncated).
  Foreground results (details.results[].sessionFile) give spawn rows "<call id>:<index>".
  A single async run completes with "Background task completed|failed: **<agent>**" (opening the
  text) and a trailing "Retention-managed async directory: .../async-subagent-runs/<runId>" line;
  the run id selects the launching call and its spawn row (spawn_uid = call id) gains
  completion_status and completed_at. The "Session file:" line is not used (no run/path pairing).

Speed evidence
  llm_call.service_tier comes from loopPiTiming.requestedServiceTier (priority or ultrafast),
  then the service-tier response header. A loop-pi-speed custom entry records a speed_change
  session event with the root's selected speed as value and the lanes' speed in detail.

Known gaps: a pi `/fork` copy re-keys copied entries under the new session (entry ids are only
unique within a file).
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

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
    split_prompt_injections,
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
    PiRunResponseRow,
    RecordTypeRow,
    RequestIncidentRow,
    RequestProgressRow,
    RequestRecoveryRow,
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

AGENT = "pi"
# Additive progress/recovery rows do not change existing v10 content or parser state. Ingest
# new/changed JSONL and independent checkpoints without invalidating indexed sessions. Unchanged
# historical sources remain without telemetry; no backfill or rebuild is implied. Lineage remains
# independently repairable by the existing metadata-only post-pass.
# Version 11 reclassifies the current pi-subagents parent wake text as a task notification.
# Version 12 records the tools a codemode script ran (`nestedCalls`) as their own tool_call and tool_io rows.
# Version 13 replays tool results to distinguish unknown outcomes and recover retained bash exit codes.
# Version 14 indexes custom loop-root-context-budget entries as context_budget session events.
PARSER_VERSION = "14"
# The exact user-role wake texts pi-subagents sends after a pending subagent notice, oldest first.
PARENT_WAKE_TEXTS = frozenset({
    "Subagent updates above.",
    (
        "Inspect subagent updates above. Answer pending supervisor requests within your authority. "
        "For completed work, read saved results and resume the already-authorized parent task, or report completion. "
        "If approval is required, explicitly ask the user. Do not silently yield, rerun completed work, "
        "or infer new authorization."
    ),
})
# Artifact metadata replay is independent of the session parser version.
ARTIFACT_PARSER_VERSION = "6-links1"
# Resolved agent-file names are evidence, including custom agents and route suffixes such as -low.
PI_AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
NATIVE_COMPACTION_KIND = "loop-pi-native-compaction"
NATIVE_CHECKPOINT_MARKER = re.compile(r"\[loop-pi native checkpoint ([^\] ]+)\]")
# loop-pi's async completion ledger emits `run ${runId} step ${index}`.
LANE_USAGE_NOTE = re.compile(r"run ([A-Za-z0-9][A-Za-z0-9_.-]*) step (0|[1-9][0-9]{0,15})")
KNOWN_TYPES = {"session", "message", "model_change", "thinking_level_change", "usage", "compaction",
               "branch_summary", "custom", "custom_message", "label", "session_info", "context_edit"}
TERMINAL = {"stop", "length", "error", "aborted"}
TURN_STATUS = {"stop": "completed", "length": "completed", "error": "error", "aborted": "aborted"}
ORIGINS = {"loop-watch": "loop_watch", "loop-wake": "loop_wake", "loop-continuation": "loop_continuation",
           "subagent-notify": "task_notification", "subagent-incremental-child-notify": "task_notification"}
BUILTIN = {"read", "bash", "edit", "write", "grep", "find", "ls"}
BASH_EXIT_STATUS = re.compile(r"\n\nCommand exited with code (-?[1-9][0-9]{0,9})\Z")
TOUCH = {"read": "read", "write": "create", "edit": "edit"}
ARTIFACT_ACTION = {"read": "read", "write": "written", "edit": "edited"}
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
WORKFLOW_RUN_RE = re.compile(rf"^Workflow run: ({UUID})\s*$", re.MULTILINE)
CHILD_RUNS_RE = re.compile(r"^Child runs: (.+)$", re.MULTILINE)
CHILD_RUN_ITEM_RE = re.compile(rf"(?:([\w.-]+)=)?({UUID})(?: \(([\w-]+)\))?")
CHILD_RUN_RE = re.compile(rf"^Child run: ({UUID})\s*$", re.MULTILINE)
CHILD_DONE_RE = re.compile(r"^Workflow child (\w+): \*\*([^*]+)\*\*", re.MULTILINE)
# a single async run's notify: "Background task completed|failed: **<agent>**", then the run's
# "Retention-managed async directory: .../async-subagent-runs/<runId>" line
ASYNC_DONE_RE = re.compile(r"Background task (completed|failed): \*\*([^*]+)\*\*")
ASYNC_DIR_RE = re.compile(rf"^Retention-managed async directory: .*/async-subagent-runs/({UUID})[ \t]*$", re.MULTILINE)
# Longest header parentSession path kept in parser state for loader-side matching.
PARENT_FILE_MAX = 1024
# a child session path inside a notify: .../<root base>/<run dir>/run-<i>/<file>.jsonl
SESSION_PATH_RE = re.compile(rf"/({UUID})/(?:(run-\d+)/)?[^/\"\s]+\.jsonl")
ERROR_KIND_RE = re.compile(r"^([a-z][a-z0-9_]{2,63}):")
ERROR_STATUS_RE = re.compile(r"\((\d{3})\)")
ERROR_FAMILY_RE = re.compile(r"\b(cyber_policy|server_is_overloaded|stream_incomplete|upstream_request_timeout)\b")
SPAWN_BUDGET_KEYS = ("runFanoutBudget", "spawnBudget", "activeAsyncCapacity")
PROGRESS_PARSER_VERSION = "1"
PROGRESS_SESSION = re.compile(r"[A-Za-z0-9._-]{1,128}")
PROGRESS_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
RECOVERY_CODES = {"stream_incomplete", "previous_response_owner_unavailable", "bridge_previous_response_not_found",
                  "continuity_recovery_required", "native_websocket_backpressure", "invalid_api_key",
                  "insufficient_quota", "context_length_exceeded", "unrecognized"}
RECOVERY_REASONS = {"episode-expired", "protected-request", "tool-execution-observed", "hosted-or-unknown-output",
                    "partial-output-not-replayable", "non-retryable-upstream", "unclassified-failure",
                    "interrupted-local-response", "unstarted-request", "native-compaction", "bounded-empty-output"}


def _progress_count(value: Any) -> int | None:
    # Node numbers cannot represent integers above this bound exactly. Never coerce or truncate.
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _progress_identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and PROGRESS_IDENTIFIER.fullmatch(value) else None


def _enum(value: Any, allowed: set[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _uuid(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(UUID, value) else None


def progress_row(data: Any, session: SessionKey, pos: LinePos, *, response_id: str | None = None,
                 effort: str | None = None) -> RequestProgressRow | None:
    """Consume only the named v1 scalar fields, never retain arbitrary JSON or stream content.

    Used for both live replacements and the final assistant envelope. No neighbour timestamp,
    ordinal correlation, encrypted byte count, token estimate or attempt inference is allowed.
    """
    if not isinstance(data, dict) or type(data.get("v")) is not int or data["v"] != 1:
        return None
    if data.get("session") != session.session_uid or not PROGRESS_SESSION.fullmatch(session.session_uid):
        return None
    request = _uuid(data.get("request"))
    start = _recorded_epoch_ms(_progress_count(data.get("startedAt")))
    written = _recorded_epoch_ms(_progress_count(data.get("writtenAt")))
    state = _enum(data.get("state"), {"active", "ended", "abandoned"})
    if not request or start is None or written is None or written < start or state is None:
        return None
    def endpoint(value: Any) -> datetime | None:
        timestamp = _recorded_epoch_ms(_progress_count(value))
        return timestamp if timestamp is not None and start <= timestamp <= written else None
    end = endpoint(data.get("endedAt"))
    if (state == "active" and data.get("endedAt") is not None) or (state != "active" and end is None):
        return None
    def activity(value: Any) -> datetime | None:
        timestamp = endpoint(value)
        return timestamp if timestamp is not None and timestamp <= (end or written) else None
    fields: dict[str, Any] = {}
    for source, target in (("reasoning", "reasoning"), ("text", "text"), ("toolCalls", "tool_calls")):
        group = data.get(source)
        if not isinstance(group, dict):
            group = {}
        for name in ("started", "deltas", "completed"):
            fields[f"{target}_{name}"] = _progress_count(group.get(name))
        first, last = activity(group.get("firstAt")), activity(group.get("lastAt"))
        if first is not None and last is not None and first > last:
            first = last = None
        fields[f"{target}_first_at"], fields[f"{target}_last_at"] = first, last
    for source, target in (("firstResponseAt", "first_response_at"), ("firstModelEventAt", "first_model_event_at"),
                           ("lastModelEventAt", "last_model_event_at"), ("lastProviderEventAt", "last_provider_event_at"),
                           ("lastKeepaliveAt", "last_keepalive_at")):
        fields[target] = activity(data.get(source))
    first, last = fields["first_model_event_at"], fields["last_model_event_at"]
    if first is not None and last is not None and first > last:
        fields["first_model_event_at"] = fields["last_model_event_at"] = None
    api = _progress_identifier(data.get("api"))
    recognised_keepalive = api in {"openai-responses", "azure-openai-responses", "openai-codex-responses",
                                   "anthropic-messages"}
    if not recognised_keepalive:
        fields["last_keepalive_at"] = None
    age = _progress_count(data.get("ageMs"))
    expected_age = ((end or written) - start) // timedelta(milliseconds=1)
    return RequestProgressRow(session, request, pos.byte_offset, start, written, state,
                              ended_at=end, response_id=response_id,
                              turn_ordinal=_recorded_int(data.get("turn")), pid=_recorded_int(data.get("pid")),
                              provider=_progress_identifier(data.get("provider")), model=_progress_identifier(data.get("model")),
                              api=api, effort=_enum(effort, {"off", "minimal", "low", "medium", "high", "xhigh", "max"}),
                              stop_reason=_enum(data.get("stopReason"), {"stop", "toolUse", "length", "error", "aborted"}),
                              age_ms=age if age == expected_age else None,
                              provider_responses=_progress_count(data.get("providerResponses")),
                              provider_request_id=_progress_identifier(data.get("providerRequestId")),
                              model_events=_progress_count(data.get("modelEvents")),
                              provider_events=_progress_count(data.get("providerEvents")),
                              keepalives=_progress_count(data.get("keepalives")) if recognised_keepalive else None, **fields)


def recovery_row(data: Any, session: SessionKey, response_id: str, observed: datetime | None,
                 pos: LinePos) -> RequestRecoveryRow | None:
    if not isinstance(data, dict) or observed is None:
        return None
    # The landed recovery shape is unversioned. An explicitly versioned future shape is unsupported.
    if "v" in data:
        return None
    reason = _enum(data.get("reason"), RECOVERY_REASONS)
    status = _recorded_int(data.get("status"))

    def flag(key: str) -> bool | None:
        value = data.get(key)
        return value if type(value) is bool else None

    return RequestRecoveryRow(session, response_id, observed, pos.byte_offset,
                              attempt_uid=_uuid(data.get("attemptId")), code=_enum(data.get("code"), RECOVERY_CODES),
                              status=status if status is not None and 100 <= status <= 599 else None,
                              disposition=_enum(data.get("disposition"), {"stop", "retry", "unchanged"}), reason=reason,
                              timeout_source="recovery-episode" if reason == "episode-expired" else None,
                              output_observed=flag("outputObserved"), request_portable=flag("requestPortable"),
                              tools_executed=flag("toolsExecuted"))



def _recorded_int(value: Any, *, signed: bool = False, bits: int = 32) -> int | None:
    """Nullable telemetry integers are recorded JSON integers, not coerced strings or booleans."""
    lower = -(2 ** (bits - 1)) if signed else 0
    return value if type(value) is int and lower <= value < 2 ** (bits - 1) else None


def _recorded_epoch_ms(value: Any, *, nonnegative: bool = True) -> datetime | None:
    if type(value) not in (int, float) or (nonnegative and value < 0):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, UTC) if math.isfinite(value) else None
    except (OverflowError, OSError, ValueError):
        return None


def _recorded_iso(value: Any) -> datetime | None:
    """Telemetry endpoints require their own explicit timezone, without parser-time fallback."""
    if not isinstance(value, str):
        return None
    try:
        # Keep the historical normalisation: fromisoformat also accepts Z as a date/time separator.
        normalized = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        return dt.astimezone(UTC) if dt.tzinfo is not None else None
    except (OverflowError, ValueError):
        return None


def _recorded_deadline(value: Any) -> datetime | None:
    # Numeric deadlines are explicitly epoch milliseconds, not seconds or relative timeouts.
    return _recorded_iso(value) if isinstance(value, str) else _recorded_epoch_ms(value, nonnegative=False)


def _recorded_limit(value: Any) -> int | None:
    # The recorded ceiling is authoritative; used/remaining never supply a missing limit.
    return _recorded_int(value.get("limit") if isinstance(value, dict) else value)


def _interval_ms(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None or end < start:
        return None
    return _recorded_int((end - start) // timedelta(milliseconds=1))


def _usd(value: Any) -> Decimal | None:
    if type(value) not in (int, float):
        return None
    amount = Decimal(str(value))
    return amount if amount.is_finite() and amount >= 0 else None


def _cost_block(usage: Any) -> dict[str, Any]:
    cost = usage.get("cost") if isinstance(usage, dict) else None
    return cost if isinstance(cost, dict) else {}


def _recorded_cost(usage: Any) -> Decimal | None:
    return _usd(_cost_block(usage).get("total"))


COST_PARTS = ("input", "output", "cacheRead", "cacheWrite")


def _recorded_cost_source(usage: Any) -> tuple[bool | None, Decimal | None]:
    """pi-ai 1.5.0 cost provenance: (totalFromProvider, catalogue estimate).

    `total` is the provider's billed cost when totalFromProvider is true, otherwise pi's catalogue
    estimate. The four component costs are always catalogue-derived, so their sum keeps the estimate
    when the provider's figure replaces the total. Only a JSON boolean is a recorded flag; absent
    stays NULL (pi before 1.5.0 never wrote it). The estimate needs every component.
    """
    cost = _cost_block(usage)
    flag = cost.get("totalFromProvider")
    parts = [_usd(cost.get(name)) for name in COST_PARTS]
    estimate = None if None in parts else sum((part for part in parts if part is not None), Decimal(0))
    return (flag if isinstance(flag, bool) else None), estimate


def _spawn_telemetry(details: dict[str, Any]) -> dict[str, Any]:
    return {"timeout_ms": _recorded_int(details.get("timeoutMs"), bits=64),
            "deadline_at": _recorded_deadline(details.get("deadlineAt")),
            "run_fanout_budget": _recorded_limit(details.get("runFanoutBudget")),
            "spawn_budget": _recorded_limit(details.get("spawnBudget")),
            "active_async_capacity": _recorded_limit(details.get("activeAsyncCapacity")),
            "lifecycle_status": as_str(details.get("lifecycleStatus"))}


def source_output_truncated(tool_name: str, text: str | None, details: Any) -> bool | None:
    """Source completeness evidence, shared with retained-row loop projection.

    pi read records details.truncation for default line/byte limits, but only a continuation
    notice for a user-limited read. Preserve every byte; these notices veto completeness, never
    remove content. Malformed or contradictory explicit truncation metadata fails closed.
    """
    truncated = None
    if isinstance(details, dict) and "truncation" in details:
        info = details["truncation"]
        if not isinstance(info, dict) or type(info.get("truncated")) is not bool:
            return True
        truncated = info["truncated"]
        if truncated or info.get("firstLineExceedsLimit"):
            return True
        for output, total in (("outputLines", "totalLines"), ("outputBytes", "totalBytes")):
            if type(info.get(output)) is int and type(info.get(total)) is int and info[output] < info[total]:
                return True
    if tool_name.lower() == "read":
        if re.search(
            r"(?:^|\n)\[(?:Showing lines \d+-\d+ of \d+[^\n]*Use offset=\d+ to continue\."
            r"|\d+ more lines in file\. Use offset=\d+ to continue\."
            r"|Line \d+ is [^\n]*exceeds [^\n]*limit\. Use bash: [^\n]*)\][ \t\r\n]*$",
            text or "",
        ):
            return True
        return False if truncated is None else truncated
    return truncated


def _epoch(dt: datetime | None) -> float | None:
    return dt.timestamp() if dt is not None else None


def _dumps(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _text(content: Any) -> str:
    """Text of a pi content value: a string, or text blocks joined."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text"
             and isinstance(b.get("text"), str) and b["text"].strip()]
    return "\n\n".join(p.strip() for p in parts)


def _images(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, list):
        return []
    out = []
    for index, block in enumerate(content):
        if isinstance(block, dict) and block.get("type") == "image":
            data = block.get("data")
            size = (len(data) * 3) // 4 if isinstance(data, str) else None
            out.append({"index": index, "type": "image", "mime": as_str(block.get("mimeType")), "bytes": size})
    return out


def lineage(rel_path: str) -> dict[str, Any]:
    """Root uid, depth, agent_path and run-dir tail of a session file from its path under sessions/."""
    parts = rel_path.split("/")
    try:
        start = parts.index("sessions")
    except ValueError:
        return {}
    rest = parts[start + 1 :]
    if len(rest) < 2:
        return {}
    if len(rest) == 2:  # sessions/<slug>/<file>
        stem = rest[1].removesuffix(".jsonl")
        return {"root": stem.rsplit("_", 1)[-1], "depth": 0}
    base = rest[1]
    root = base.rsplit("_", 1)[-1]
    if not re.fullmatch(UUID, root):
        return {}
    segs, runs = [], []
    tail = rest[2:-1]
    index = 0
    while index < len(tail):
        if tail[index] == "session" and runs:
            index += 1
        if index >= len(tail) or not re.fullmatch(UUID, tail[index]):
            return {}
        run = [tail[index]]
        index += 1
        if index < len(tail) and re.fullmatch(r"run-\d+", tail[index]):
            run.append(tail[index])
            index += 1
        runs.append("/".join(run))
        segs.extend(run)
    if not runs:
        return {}
    return {"root": root, "depth": len(runs), "path": "/".join([root, *segs]), "task": runs[-1]}


def _compaction_method(record: dict[str, Any]) -> dict[str, Any]:
    """How a pi compaction was made. Only loop-pi's native compaction writes the exact details kind;
    any other, missing or malformed details is a summary. Sizes are kept, never the encrypted
    checkpoint or the retained messages themselves."""
    details = record.get("details")
    if not isinstance(details, dict) or details.get("kind") != NATIVE_COMPACTION_KIND:
        return {"method": "summary"}
    item = details.get("item")
    item = item if isinstance(item, dict) else {}
    encrypted, retained = item.get("encrypted_content"), details.get("retained")
    marker = NATIVE_CHECKPOINT_MARKER.match(record["summary"]) if isinstance(record.get("summary"), str) else None
    return {"method": "native", "checkpoint_id": as_str(item.get("id")) or (marker[1] if marker else None),
            "checkpoint_model": as_str(details.get("model")),
            "checkpoint_chars": len(encrypted) if isinstance(encrypted, str) else None,
            "retained_messages": len(retained) if isinstance(retained, list) else None}


class PiParser:
    def __init__(self, ctx: FileContext, state: dict[str, Any]) -> None:
        self.ctx = ctx
        self.s: dict[str, Any] = {
            "sid": None, "cwd": None, "pre": False, "model": None, "provider": None, "effort": None,
            "cur": None, "cs": None, "busy": False, "pend": None, "users": 0, "last_iso": None,
            "calls": {}, "wf": {},
        }
        self.s.update(state or {})
        self.s.pop("tiers", None)  # Legacy runtime metadata is not per-call evidence.
        self.sub = ctx.file_role != "main"
        self.lin = lineage(ctx.rel_path)
        self._types: dict[tuple[str, str], tuple[int, str, datetime | None]] = {}
        self._unknown: dict[str, int] = {}
        self._first: datetime | None = None
        self._last: datetime | None = None
        self._first_human: datetime | None = None
        self._last_human: datetime | None = None
        self._touched = False

    # --- protocol -----------------------------------------------------------------------------

    def state(self) -> dict[str, Any]:
        return self.s

    def line(self, record: dict[str, Any], pos: LinePos) -> Iterable[Row]:
        rows: list[Row] = []
        kind = record.get("type")
        rtype = kind if isinstance(kind, str) else "?"
        raw_message = record.get("message")
        message = raw_message if isinstance(raw_message, dict) else {}
        sub = (as_str(message.get("role")) if rtype == "message" else
               as_str(record.get("customType")) or as_str(record.get("kind")) or "")
        self._count(rtype, sub or "", message if rtype == "message" else record, pos)
        ts = parse_ts(record.get("timestamp"))
        if ts is not None:
            self.s["last_iso"] = ts.isoformat()
        else:
            ts = parse_ts(self.s.get("last_iso"))
        if self.s["sid"] is None:
            if rtype != "session" or not as_str(record.get("id")):
                if not self.s["pre"]:
                    self.s["pre"] = True
                    rows.append(ParseIssueRow(pos.byte_offset, "missing_session_header", pos.line_number,
                                              f"type={rtype}"))
                return rows
            return self._header(record, ts, pos)
        if rtype == "session":
            rows.append(ParseIssueRow(pos.byte_offset, "late_session_header", pos.line_number))
            return rows
        if ts is None:
            return rows
        self._seen(ts)
        eid = as_str(record.get("id")) or f"o{pos.byte_offset}"
        uid = f"{self.s['sid']}:{eid}"
        if rtype == "message":
            role = message.get("role")
            if role == "assistant":
                rows.extend(self._assistant(message, eid, uid, ts, pos, _recorded_iso(record.get("timestamp"))))
            elif role == "user":
                rows.extend(self._user(message, eid, uid, ts, pos))
            elif role == "toolResult":
                rows.extend(self._tool_result(message, uid, ts, pos))
            elif role == "system":
                rows.extend(self._system(message, uid, ts, pos))
            elif role in {"custom", "bashExecution"}:
                rows.extend(self._custom_message(record | {"customType": message.get("customType") or role,
                                                           "content": message.get("content")}, eid, uid, ts, pos))
        elif rtype == "custom_message":
            rows.extend(self._custom_message(record, eid, uid, ts, pos))
        elif rtype == "model_change":
            rows.extend(self._model_change(record, uid, ts, pos))
        elif rtype == "thinking_level_change":
            rows.extend(self._thinking(record, uid, ts, pos))
        elif rtype == "usage":
            rows.extend(self._usage_row(record.get("usage"), f"pi:{uid}", as_str(record.get("model")),
                                        f"usage:{as_str(record.get('kind')) or 'unknown'}", ts, pos,
                                        usage_entry=record))
        elif rtype in {"compaction", "branch_summary"}:
            rows.extend(self._compaction(rtype, record, uid, ts, pos))
        elif rtype == "custom" and record.get("customType") == "loop-pi-speed":
            data = record.get("data")
            if isinstance(data, dict):
                root, lanes = as_str(data.get("root")), as_str(data.get("lanes"))
                speeds = {"standard", "fast", "ultrafast"}
                if root in speeds and lanes in speeds:
                    rows.append(SessionEventRow(AGENT, uid, self._key(), ts, "speed_change", pos.byte_offset,
                                                self.s["cur"], root, {"lanes": lanes}))
        elif rtype == "custom" and record.get("customType") == "loop-root-context-budget":
            data = record.get("data")
            if isinstance(data, dict):
                latched = data.get("latched") if type(data.get("latched")) is bool else None
                detail: dict[str, Any] = {}
                attempts = _recorded_int(data.get("attempts"))
                if attempts is not None:
                    detail["attempts"] = attempts
                if latched is not None:
                    detail["latched"] = latched
                binding = as_str(data.get("binding"))
                if binding:
                    detail["binding"] = binding[:120]
                ver = _recorded_int(data.get("v"))
                if ver is not None:
                    detail["v"] = ver
                rows.append(SessionEventRow(AGENT, uid, self._key(), ts, "context_budget", pos.byte_offset,
                                            self.s["cur"], "latched" if latched else "active",
                                            detail or None))
        elif rtype == "session_info":
            name = as_str(record.get("name"))
            if name:
                rows.append(SessionRow(session=self._key(), custom_title=name, title=name))
        elif rtype == "context_edit":
            rows.append(SessionEventRow(AGENT, uid, self._key(), ts, "context_edit", pos.byte_offset, self.s["cur"],
                                        "omit" if record.get("replacement") is None else "replace",
                                        {"target": as_str(record.get("targetId"))}))
        elif rtype == "label":
            rows.append(SessionEventRow(AGENT, uid, self._key(), ts, "label", pos.byte_offset, self.s["cur"],
                                        (as_str(record.get("label")) or "")[:120] or None,
                                        {"target": as_str(record.get("targetId"))}))
        return rows

    def flush(self) -> Iterable[Row]:
        rows: list[Row] = []
        fallback = parse_ts(self.s.get("last_iso"))
        for (rtype, sub), (count, keys, ts) in self._types.items():
            observed = ts or fallback
            if observed is not None:
                rows.append(RecordTypeRow(AGENT, rtype, sub, observed, count, keys, None))
        for detail, offset in self._unknown.items():
            rows.append(ParseIssueRow(offset, "unknown_type", None, detail))
        self._types, self._unknown = {}, {}
        key = self._key()
        if key is not None and self._touched:
            rows.append(SessionRow(session=key, first_event_at=self._first, last_event_at=self._last,
                                   first_human_at=self._first_human, last_human_at=self._last_human))
        self._first = self._last = self._first_human = self._last_human = None
        self._touched = False
        rows.extend(self._prune())
        return rows

    # --- helpers ------------------------------------------------------------------------------

    def _key(self) -> SessionKey:
        return SessionKey(AGENT, self.s["sid"], "")

    def _count(self, rtype: str, sub: str, record: dict[str, Any], pos: LinePos) -> None:
        ts = parse_ts(record.get("timestamp")) if isinstance(record.get("timestamp"), str) else None
        entry = self._types.get((rtype, sub))
        if entry is None:
            self._types[(rtype, sub)] = (1, ",".join(sorted(record.keys())), ts)
        else:
            count, keys, last = entry
            self._types[(rtype, sub)] = (count + 1, keys, ts if ts is not None else last)
        if rtype not in KNOWN_TYPES:
            self._unknown.setdefault(rtype, pos.byte_offset)

    def _seen(self, ts: datetime) -> None:
        self._touched = True
        if self._first is None or ts < self._first:
            self._first = ts
        if self._last is None or ts > self._last:
            self._last = ts

    def _human(self, ts: datetime) -> None:
        if self._first_human is None or ts < self._first_human:
            self._first_human = ts
        if self._last_human is None or ts > self._last_human:
            self._last_human = ts

    def _prune(self) -> list[Row]:
        rows: list[Row] = []
        now = _epoch(parse_ts(self.s.get("last_iso")))
        if now is None or self.s["sid"] is None:
            return rows
        horizon = now - BOUNDED_STATE_SECONDS
        for call_id, call in list(self.s["calls"].items()):
            if call["e"] < horizon:
                del self.s["calls"][call_id]
                rows.append(ToolCallRow(AGENT, call_id, self._key(), call["n"], call["bo"], outcome="no_result"))
        for name in ("wf",):
            for k, v in list(self.s[name].items()):
                if v.get("e", now) < horizon:
                    del self.s[name][k]
        return rows

    def _msg(self, uid: str, ts: datetime, role: str, cls: str, text: str, pos: LinePos, turn: str | None,
             model: str | None = None, origin: str | None = None, detail: dict[str, Any] | None = None) -> MessageRow:
        return MessageRow(AGENT, uid, self._key(), ts, role, cls, text, pos.byte_offset, pos.byte_length,
                          pos.line_number, turn, model, self.sub, origin, detail)

    # --- header, settings ---------------------------------------------------------------------

    def _header(self, record: dict[str, Any], ts: datetime | None, pos: LinePos) -> list[Row]:
        s = self.s
        s["sid"] = record["id"]
        s["cwd"] = as_str(record.get("cwd"))
        key = self._key()
        lin = self.lin if self.sub else {}
        depth = lin.get("depth")
        parent_file = as_str(record.get("parentSession"))
        parent_uid = parent_file.rsplit("/", 1)[-1].removesuffix(".jsonl").rsplit("_", 1)[-1] if parent_file else None
        # Child parentSession is an untrusted path, not a file to read. Fixed basenames and
        # malformed values must not suppress the existing directory/SQL parent fallback.
        # Main-session fork extraction intentionally retains its existing semantics.
        if self.sub and (parent_uid is None or not re.fullmatch(UUID, parent_uid)):
            parent_uid = None
            # A lane's own session file is `<run dir>/run-0/session.jsonl`, whose basename names no
            # session. Keep the recorded path (never opened) so the loader can match it to the
            # session whose indexed file it is; an over-long value is dropped, not truncated.
            if parent_file and len(parent_file) <= PARENT_FILE_MAX:
                s["parent_file"] = parent_file
        # A usable direct parent does not establish that parent's root or depth. The directory
        # can agree for a first-level child; every other header family waits for catalogue rows.
        path_family = parent_uid is None or (depth == 1 and parent_uid == lin.get("root"))
        if ts is not None:
            self._seen(ts)
        rows: list[Row] = [SessionRow(
            session=key, byte_offset=pos.byte_offset, is_subagent=self.sub,
            root_session_uid=lin.get("root") if self.sub and path_family else None,
            parent_session_uid=(parent_uid or (lin.get("root") if depth == 1 else None)) if self.sub else None,
            spawn_kind="pi_subagent" if self.sub else None, spawn_depth=depth if self.sub and path_family else None,
            agent_path=lin.get("path"), forked_from_uid=parent_uid if not self.sub else None,
            cwd=s["cwd"], entrypoint="pi",
            first_event_at=ts, last_event_at=ts)]
        if parent_uid and not self.sub and ts is not None:
            rows.append(ContinuationRow(AGENT, s["sid"], parent_uid, "fork", key, ts, pos.byte_offset,
                                        "parentSession"))
        return rows

    def _model_change(self, record: dict[str, Any], uid: str, ts: datetime, pos: LinePos) -> list[Row]:
        model, provider = as_str(record.get("modelId")), as_str(record.get("provider"))
        rows: list[Row] = []
        if model and self.s["model"] and model != self.s["model"]:
            rows.append(SessionEventRow(AGENT, uid, self._key(), ts, "model_switch", pos.byte_offset, self.s["cur"],
                                        model, {"from": self.s["model"], "provider": provider}))
        self.s["model"] = model or self.s["model"]
        self.s["provider"] = provider or self.s["provider"]
        if provider:
            rows.append(SessionRow(session=self._key(), model_provider=provider))
        return rows

    def _thinking(self, record: dict[str, Any], uid: str, ts: datetime, pos: LinePos) -> list[Row]:
        level = as_str(record.get("thinkingLevel"))
        rows: list[Row] = []
        if level and self.s["effort"] and level != self.s["effort"]:
            rows.append(SessionEventRow(AGENT, uid, self._key(), ts, "effort_change", pos.byte_offset, self.s["cur"],
                                        level, {"from": self.s["effort"]}))
        self.s["effort"] = level or self.s["effort"]
        return rows

    # --- turns --------------------------------------------------------------------------------

    def _open_turn(self, key: str, origin: str, ts: datetime, pos: LinePos, model: str | None = None) -> TurnRow:
        self.s["cur"], self.s["cs"], self.s["busy"] = key, ts.isoformat(), True
        return TurnRow(self._key(), key, pos.byte_offset, origin=origin, started_at=ts, status="open",
                       model=model or self.s["model"], effort=self.s["effort"])

    # --- messages -----------------------------------------------------------------------------

    def _system(self, m: dict[str, Any], uid: str, ts: datetime, pos: LinePos) -> list[Row]:
        raw_sections = m.get("sections")
        sections = raw_sections if isinstance(raw_sections, dict) else {}
        body = [m["content"]] if isinstance(m.get("content"), str) and m["content"].strip() else []
        body += [v for v in sections.values() if isinstance(v, str) and v.strip()]

        def names(key: str) -> list[Any]:
            return [t.get("name") for t in m.get(key) or [] if isinstance(t, dict)]

        detail = {"source": "pi_system", "sections": sorted(sections), "tools_added": names("toolsAdded"),
                  "tools_removed": names("toolsRemoved")}
        return [self._msg(uid, ts, "system", "system_prompt", "\n\n".join(body), pos, self.s["cur"],
                          detail={k: v for k, v in detail.items() if v})]

    def _user(self, m: dict[str, Any], eid: str, uid: str, ts: datetime, pos: LinePos) -> list[Row]:
        rows: list[Row] = []
        text = _text(m.get("content"))
        pending = self.s["pend"]
        # pi-subagents 0.76.1 appends a notice, then sends this user-role wake so pi runs prompt
        # setup. The extension source is not persisted. Require the pending notice as provenance;
        # literal mentions, mixed human text and image prompts must remain genuine user input.
        if (not self.sub and text in PARENT_WAKE_TEXTS and not _images(m.get("content"))
                and pending is not None and pending["o"] == "task_notification"):
            return self._custom_message({"customType": "subagent-parent-wake", "content": m.get("content")},
                                        eid, uid, ts, pos)
        self.s["users"] += 1
        human, injections = split_prompt_injections(text) if not self.sub else (text, [])
        idle = self.s["cur"] is None or not self.s["busy"]
        if idle:
            origin = (
                ("human" if human or not injections else "unknown")
                if not self.sub
                else ("subagent_brief" if self.s["users"] == 1 else "peer")
            )
            self.s["pend"] = None
            rows.append(self._open_turn(eid, origin, ts, pos))
        turn = self.s["cur"]
        if self.sub:
            rows.append(
                self._msg(
                    uid,
                    ts,
                    "user",
                    "agent_message",
                    text,
                    pos,
                    turn,
                    detail={"source": "subagent_task" if self.s["users"] == 1 else "parent_message"},
                )
            )
        else:
            if human or not injections:
                if prompt_origin(human) != "automation":
                    self._human(ts)
                rows.append(
                    self._msg(
                        uid,
                        ts,
                        "user",
                        "human_prompt" if idle else "queued_prompt",
                        human,
                        pos,
                        turn,
                        origin=prompt_origin(human),
                    )
                )
            for n, (cls, tag, body, start, stop) in enumerate(injections):
                event_uid = uid if not human and n == 0 else f"{uid}:injection:{n}"
                rows.append(
                    self._msg(
                        event_uid,
                        ts,
                        "user",
                        cls,
                        body,
                        pos,
                        turn,
                        detail={"source": tag, "text_start": start, "text_end": stop},
                    )
                )
        for img in _images(m.get("content")):
            rows.append(
                AttachmentRow(
                    AGENT,
                    f"{uid}:att:{img['index']}",
                    self._key(),
                    ts,
                    pos.byte_offset,
                    "image",
                    "prompt",
                    event_uid=uid,
                    turn_key=turn,
                    mime=img["mime"],
                    size_bytes=img["bytes"],
                )
            )
        return rows

    def _custom_message(self, record: dict[str, Any], eid: str, uid: str, ts: datetime, pos: LinePos) -> list[Row]:
        ctype = as_str(record.get("customType")) or "custom"
        rows: list[Row] = []
        if self.s["cur"] is None or not self.s["busy"]:
            if self.s["pend"] is None:
                self.s["pend"] = {"k": eid, "o": ORIGINS.get(ctype, "unknown"), "ts": ts.isoformat()}
            turn = self.s["pend"]["k"]
        else:
            turn = self.s["cur"]
        text = _text(record.get("content"))
        cls = ("hook_output" if ctype.startswith("loop-") else
               "task_notification_summary" if ctype.startswith("subagent-") else "context_injection")
        detail: dict[str, Any] = {"source": ctype}
        if isinstance(record.get("details"), dict) and len(json.dumps(record["details"], default=str)) < 2000:
            detail["details"] = record["details"]
        if text:
            rows.append(self._msg(uid, ts, "user", cls, text, pos, turn, detail=detail))
        recorded_at = _recorded_iso(record.get("timestamp"))
        raw_details = record.get("details")
        details = raw_details if isinstance(raw_details, dict) else {}
        if ctype == "loop-request-incident" and recorded_at is not None:
            kind = _enum(details.get("kind"), {"wall-clock", "empty-length"})
            if kind is not None:
                rows.append(RequestIncidentRow(self._key(), uid, recorded_at, pos.byte_offset, kind,
                                               "loop-request-incident.details",
                                               timeout_source="request-wall-clock-ceiling" if kind == "wall-clock" else None,
                                               follow_up_count=_recorded_int(details.get("attempt")),
                                               exhausted=details.get("exhausted") if type(details.get("exhausted")) is bool else None,
                                               elapsed_ms=_progress_count(details.get("elapsedMs"))))
        elif ctype == "loop-recovery-exhausted" and recorded_at is not None:
            rows.append(RequestIncidentRow(self._key(), uid, recorded_at, pos.byte_offset, "episode-exhausted",
                                           "loop-recovery-exhausted.details", timeout_source="recovery-episode",
                                           exhausted=True, episode_limit_ms=_recorded_int(details.get("episodeMs"))))
        if ctype.startswith("subagent-") and text:
            rows.extend(self._notify(ctype, text, turn, ts, pos))
        return rows

    def _assistant(self, m: dict[str, Any], eid: str, uid: str, ts: datetime, pos: LinePos,
                   entry_ts: datetime | None) -> list[Row]:
        rows: list[Row] = []
        model = as_str(m.get("model")) or self.s["model"]
        pend = self.s["pend"]
        if self.s["cur"] is None or (not self.s["busy"] and pend is not None):
            if pend is not None:
                rows.append(self._open_turn(pend["k"], pend["o"], parse_ts(pend["ts"]) or ts, pos, model))
            else:
                rows.append(self._open_turn(eid, "unknown", ts, pos, model))
            self.s["pend"] = None
        turn = self.s["cur"]
        stop = as_str(m.get("stopReason"))
        self.s["busy"] = stop not in TERMINAL
        response_id = as_str(m.get("responseId")) or f"pi:{uid}"
        progressed = progress_row(m.get("loopPiProgress"), self._key(), pos, response_id=response_id,
                                  effort=as_str(m.get("thinkingLevel")) or self.s["effort"])
        recovered = recovery_row(m.get("loopPiRecovery"), self._key(), response_id, entry_ts, pos)
        rows.extend(row for row in (progressed, recovered) if row is not None)
        rows.extend(self._usage_row(m.get("usage"), response_id, model, stop, ts, pos, turn,
                                    error=as_str(m.get("errorMessage")) if stop == "error" else None,
                                    message=m, entry_ts=entry_ts))
        if stop == "error":
            rows.append(SessionEventRow(AGENT, uid, self._key(), ts, "api_error", pos.byte_offset, turn,
                                        self._error_kind(as_str(m.get("errorMessage")))[0]))
        elif stop == "aborted":
            rows.append(SessionEventRow(AGENT, uid, self._key(), ts, "interrupt", pos.byte_offset, turn, "aborted"))
        if stop in TERMINAL:
            started = parse_ts(self.s.get("cs"))
            rows.append(TurnRow(self._key(), turn, pos.byte_offset, completed_at=ts, status=TURN_STATUS[stop],
                                duration_ms=int((ts - started).total_seconds() * 1000) if started else None,
                                abort_reason="aborted" if stop == "aborted" else None))
        raw_content = m.get("content")
        content = raw_content if isinstance(raw_content, list) else []
        text = _text(content)
        if text:
            rows.append(self._msg(uid, ts, "assistant", "assistant_text", text, pos, turn, model))
            for path in linked_paths(text):
                rows.append(ArtifactRow(AGENT, uid, self._key(), ts, artifact_kind(path), "linked", path,
                                        "assistant_link", pos.byte_offset, turn,
                                        display_name=path.rsplit("/", 1)[-1] or None))
            if self.sub and stop == "stop":
                rows.append(self._msg(f"{uid}:report", ts, "assistant", "subagent_report", text, pos, turn, model))
        for index, block in enumerate(content):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "thinking" and isinstance(block.get("thinking"), str) and block["thinking"].strip():
                rows.append(self._msg(f"{uid}:think:{index}", ts, "assistant", "reasoning", block["thinking"].strip(),
                                      pos, turn, model))
            elif block.get("type") == "toolCall":
                rows.extend(self._tool_call(block, uid, response_id, ts, pos, turn, model,
                                            recorded_start=entry_ts is not None))
        return rows

    @staticmethod
    def _error_kind(message: str | None) -> tuple[str, int | None]:
        if not message:
            return "error", None
        status = ERROR_STATUS_RE.search(message[:200])
        match = ERROR_KIND_RE.match(message)
        # Preserve an explicit leading family; later quoted/body tokens must not replace it.
        family = ERROR_FAMILY_RE.search(message[:200])
        kind = match.group(1) if match else (family.group(1) if family else ("http_error" if status else "error"))
        return kind, int(status.group(1)) if status else None

    def _usage_row(self, usage: Any, response_id: str, model: str | None, stop: str | None, ts: datetime,
                   pos: LinePos, turn: str | None = None, error: str | None = None,
                   message: dict[str, Any] | None = None, entry_ts: datetime | None = None, *,
                   usage_entry: dict[str, Any] | None = None) -> list[Row]:
        if not isinstance(usage, dict):
            return []
        m = message or {}
        run_id, step = None, None
        if usage_entry is not None and stop == "usage:subagent":
            note = as_str(usage_entry.get("note"))
            if note is not None and (match := LANE_USAGE_NOTE.fullmatch(note)):
                index = _progress_count(int(match[2]))
                if index is not None:
                    run_id, step = match[1], index
        raw_timing = m.get("loopPiTiming")
        timing = raw_timing if isinstance(raw_timing, dict) else {}
        raw_headers = timing.get("headers")
        headers = raw_headers if isinstance(raw_headers, dict) else {}
        requested_tier = as_str(timing.get("requestedServiceTier"))
        tier = requested_tier if requested_tier in {"priority", "ultrafast"} else as_str(headers.get("service-tier"))
        start = _recorded_epoch_ms(m.get("timestamp"))
        duration = _interval_ms(start, entry_ts)
        kind, status = self._error_kind(error) if error is not None or stop == "error" else (None, None)
        model = model or self.s["model"]
        provider_cost, estimate = _recorded_cost_source(usage)
        write = as_int(usage.get("cacheWrite"))   # pi has no TTL split: all of it prices as the 5m write
        return [LlmCallRow(AGENT, response_id, self._key(), ts, pos.byte_offset,
                           turn_key=turn if turn is not None else self.s["cur"], model=model,
                           stop_reason=stop, input_uncached=as_int(usage.get("input")),
                           cache_read=as_int(usage.get("cacheRead")),
                           cache_write_5m=write, cache_write_1h=None if write is None else 0,
                           output=as_int(usage.get("output")),
                           service_tier=tier,
                           request_id=as_str(headers.get("x-request-id")),
                           reasoning=as_int(usage.get("reasoning")), effort=as_str(m.get("thinkingLevel")) or self.s["effort"],
                           duration_ms=duration, latency_basis="pi_request_to_entry" if duration is not None else None,
                           cost_usd=_recorded_cost(usage), cost_from_provider=provider_cost,
                           cost_estimate_usd=estimate, raw_stop_reason=as_str(m.get("rawStopReason")),
                           api=as_str(m.get("api")),
                           provider=as_str((usage_entry if usage_entry is not None else m).get("provider")),
                           pi_lane_run_id=run_id, pi_lane_step=step,
                           ttft_ms=_interval_ms(start, _recorded_epoch_ms(timing.get("firstTokenAt"))),
                           attempts=_recorded_int(timing.get("attempts")),
                           processing_ms=_recorded_int(timing.get("processingMs")),
                           is_api_error=stop == "error", error_kind=kind, api_error_status=status,
                           is_sidechain=self.sub, line_count=1).unknown_if_zero()]

    def _compaction(self, rtype: str, record: dict[str, Any], uid: str, ts: datetime, pos: LinePos) -> list[Row]:
        turn = self.s["cur"]
        rows: list[Row] = []
        if rtype == "compaction":
            rows.append(CompactionRow(AGENT, uid, self._key(), ts, pos.byte_offset, turn,
                                      trigger="extension" if record.get("fromHook") else None,
                                      pre_tokens=as_int(record.get("tokensBefore")),
                                      **_compaction_method(record)))
            before = record.get("tokensBefore")
            before = before if type(before) is int and before >= 0 else None
            # pi records no authoritative post-context count. Summary-generation usage and later
            # assistant input describe different prompts, not the context at this boundary.
            rows.append(SessionEventRow(AGENT, uid, self._key(), ts, "compaction", pos.byte_offset, turn,
                                        detail={"before_tokens": before,
                                                "before_tokens_source": "compaction.tokensBefore" if before is not None else None,
                                                "after_tokens": None, "after_tokens_source": None}))
        summary = record.get("summary")
        if isinstance(summary, str) and summary.strip():
            rows.append(self._msg(uid, ts, "user", "compaction_summary", summary.strip(), pos, turn,
                                  detail={"source": rtype}))
        rows.extend(self._usage_row(record.get("usage"), f"pi:{uid}", self.s["model"], rtype, ts, pos, turn))
        return rows

    # --- tools --------------------------------------------------------------------------------

    def _tool_call(self, block: dict[str, Any], uid: str, response_id: str, ts: datetime, pos: LinePos,
                   turn: str | None, model: str | None, *, recorded_start: bool = False) -> list[Row]:
        call_id = as_str(block.get("id"))
        name = as_str(block.get("name")) or "?"
        if not call_id:
            return [ParseIssueRow(pos.byte_offset, "missing_call_id", pos.line_number)]
        raw_args = block.get("arguments")
        args = raw_args if isinstance(raw_args, dict) else {}
        key = self._key()
        meta: dict[str, Any] = {}
        background = None
        if name == "bash":
            verb = cmd_verb(args.get("command"))
            if verb:
                meta["cmd_verb"] = verb
            remote = ssh_target(args.get("command"))
            if remote:
                meta["target_host"] = remote[0]
                if remote[1]:
                    meta["remote_verb"] = remote[1]
        elif name == "subagent":
            meta = {k: args[k] for k in ("action", "agent", "async") if isinstance(args.get(k), (str, bool))}
            if "workflowScript" in args:
                meta["workflow"] = True
            background = args.get("async") is True or ("workflowScript" in args and args.get("async") is not False)
        elif name in {"watch_start", "wake_at"}:
            background = True
        self.s["calls"][call_id] = {"n": name, "e": ts.timestamp(), "bo": pos.byte_offset, "t": turn, "m": meta,
                                    "recorded_start": recorded_start, "async_omitted": "async" not in args,
                                    "single_launch": "action" not in args and bool(as_str(args.get("task"))
                                                                                and args["task"].strip()),
                                    "a": {k: args.get(k) for k in ("path", "command") if isinstance(args.get(k), str)}}
        family = "subagent" if name == "subagent" else ("builtin" if name in BUILTIN else "extension")
        rows: list[Row] = [
            ToolCallRow(AGENT, call_id, key, name, pos.byte_offset, turn_key=turn, response_id=response_id,
                        tool_family=family, started_at=ts, input_bytes=json_size(args), background=background,
                        meta=meta or None),
            ToolIoRow(AGENT, call_id, key, ts, pos.byte_offset, "call", tool_name=name, call_uid=call_id,
                      turn_key=turn, input_text=_dumps(block.get("arguments"))),
        ]
        rows.extend(self._touch(name, args, call_id, ts, pos, turn))
        if name == "subagent":
            briefs = [args["task"]] if isinstance(args.get("task"), str) else []
            briefs += [t["task"] for t in args.get("tasks") or [] if isinstance(t, dict) and isinstance(t.get("task"), str)]
            for n, brief in enumerate(b for b in briefs if b.strip()):
                rows.append(self._msg(f"{uid}:brief:{call_id}:{n}", ts, "assistant", "subagent_brief", brief.strip(),
                                      pos, turn, model))
            requested = as_str(args.get("agent"))
            if requested and args.get("async") is True and isinstance(args.get("task"), str):
                rows.append(SubagentSpawnRow(
                    AGENT, call_id, key, pos.byte_offset, turn_key=turn, spawned_at=ts,
                    requested_type=requested, requested_type_source="explicit",
                    background=background, name=requested))
        return rows

    def _touch(self, name: str, args: dict[str, Any], call_id: str, ts: datetime, pos: LinePos,
               turn: str | None) -> list[Row]:
        op = TOUCH.get(name)
        path = as_str(args.get("path"))
        if op is None or not path:
            return []
        if not path.startswith("/") and self.s["cwd"]:
            path = os.path.normpath(os.path.join(self.s["cwd"], path))
        added = removed = None
        if name == "write":
            added = _nlines(args.get("content"))
        elif name == "edit" and isinstance(args.get("edits"), list):
            added = removed = 0
            for edit in args["edits"]:
                if isinstance(edit, dict):
                    x, y = _diff_counts(edit.get("oldText"), edit.get("newText"))
                    added += x or 0
                    removed += y or 0
        rows: list[Row] = [FileTouchRow(AGENT, f"{call_id}:0", self._key(), ts, pos.byte_offset, path, op, name,
                                        call_uid=call_id, turn_key=turn, lines_added=added, lines_removed=removed)]
        if path.startswith("/"):
            rows.append(ArtifactRow(AGENT, call_id, self._key(), ts, artifact_kind(path), ARTIFACT_ACTION[name], path,
                                    "tool_input", pos.byte_offset, turn, call_id, path.rsplit("/", 1)[-1] or None))
        return rows

    def _tool_result(self, m: dict[str, Any], uid: str, ts: datetime, pos: LinePos) -> list[Row]:
        call_id = as_str(m.get("toolCallId"))
        call = self.s["calls"].pop(call_id, None) if call_id else None
        if call_id is None or call is None:
            return [ParseIssueRow(pos.byte_offset, "orphan_output", pos.line_number, as_str(m.get("toolName")))]
        key = self._key()
        content = m.get("content")
        text = _text(content) if isinstance(content, list) else (content if isinstance(content, str) else None)
        details = m.get("details") if isinstance(m.get("details"), dict) else None
        flag = m.get("isError")
        is_error = flag if type(flag) is bool else None
        exit_code = _recorded_int((details or {}).get("exit_code"), signed=True)
        if call["n"] == "bash":
            # Native pi persists the human-readable trailer and isError, but not the bash tool's
            # structuredContent. Never treat ordinary successful output or other tools as a status.
            if (exit_code is None and is_error is True and m.get("toolName") == "bash"
                    and isinstance(content, list) and len(content) == 1):
                block = content[0]
                if (isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
                        and (match := BASH_EXIT_STATUS.search(block["text"])) is not None):
                    exit_code = _recorded_int(int(match[1]), signed=True)
            if exit_code is not None and is_error is not True:
                is_error = exit_code != 0
        outcome = None if is_error is None else ("error" if is_error else "ok")
        meta = dict(call.get("m") or {})
        rows: list[Row] = []
        default_async_launch = False
        if call["n"] == "subagent" and details:
            run_id = as_str(details.get("runId")) or as_str(details.get("asyncId"))
            # A successful native single launch explicitly records both matching async/run ids.
            # Request omission alone is not evidence of a launch or of background execution.
            async_id = as_str(details.get("asyncId"))
            default_async_launch = (
                call.get("async_omitted") is True and call.get("recorded_start") is True
                and call.get("single_launch") is True and m.get("isError") is False and details.get("mode") == "single"
                and async_id is not None and re.fullmatch(UUID, async_id) is not None
                and details.get("runId") == async_id and details.get("results", []) == [])
            if as_str(details.get("mode")):
                meta["mode"] = details["mode"]
            if run_id:
                meta["run_id"] = run_id
                self.s["wf"][run_id] = {"c": call_id, "e": call["e"], "t": call.get("t"),
                                        "a": meta.get("agent"), "bo": call["bo"]}
                # Cache validated, JSONB-safe telemetry only; raw evidence stays in ToolIO.
                telemetry = _spawn_telemetry(details)
                deadline = telemetry["deadline_at"]
                self.s["wf"][run_id]["telemetry"] = {
                    "timeoutMs": telemetry["timeout_ms"],
                    "deadlineAt": deadline.isoformat() if deadline is not None else None,
                    "lifecycleStatus": telemetry["lifecycle_status"],
                    "runFanoutBudget": telemetry["run_fanout_budget"],
                    "spawnBudget": telemetry["spawn_budget"],
                    "activeAsyncCapacity": telemetry["active_async_capacity"]}
                if meta.get("agent") and (meta.get("async") is True or meta.get("mode") == "async"
                                          or default_async_launch) and is_error is False:
                    rows.append(SubagentSpawnRow(
                        AGENT, call_id, key, call["bo"], turn_key=call.get("t"),
                        spawned_at=datetime.fromtimestamp(call["e"], ts.tzinfo),
                        requested_type=meta["agent"], requested_type_source="explicit",
                        background=True, launch_status="launched", workflow_id=run_id, **_spawn_telemetry(details)))
            rows.extend(self._foreground(details, call_id, call, ts, pos))
        duration = int((ts.timestamp() - call["e"]) * 1000)
        parts = _images(content)
        rows.append(ToolCallRow(AGENT, call_id, key, call["n"], call["bo"], turn_key=call.get("t"), ended_at=ts,
                                duration_ms=duration if duration >= 0 else None, output_bytes=json_size(content),
                                outcome=outcome, is_error=is_error, meta=meta or None,
                                background=True if default_async_launch else None, exit_code=exit_code,
                                deadline_hit=(details or {}).get("deadline_hit")
                                if type((details or {}).get("deadline_hit")) is bool else None))
        rows.append(ToolIoRow(AGENT, call_id, key, ts, pos.byte_offset, "call", tool_name=call["n"], call_uid=call_id,
                              turn_key=call.get("t"), output_text=text or None, result_json=_dumps(details),
                              output_parts=parts or None, output_at=ts, output_byte_offset=pos.byte_offset,
                              output_truncated=source_output_truncated(call["n"], text, details)))
        for img in parts:
            rows.append(AttachmentRow(AGENT, f"{call_id}:att:{img['index']}", key, ts, pos.byte_offset, "image",
                                      "tool_result", call_uid=call_id, turn_key=call.get("t"), mime=img["mime"],
                                      size_bytes=img["bytes"]))
        if call["n"] == "codemode":
            rows.extend(self._nested_calls(m.get("nestedCalls"), call_id, call, ts, pos))
        if call["n"] == "bash" and text and is_error is False:
            commits, pushes = git_from_output(text)
            commit_op = "cherry_pick" if "cherry-pick" in (call.get("a") or {}).get("command", "") else "commit"
            for branch, sha in commits:
                rows.append(GitEventRow(AGENT, f"{call_id}:commit:{sha}", key, ts, commit_op, "output_regex",
                                        pos.byte_offset, call.get("t"), call_id, self.s["cwd"], branch, sha[:12]))
            for _old, new, _src, dst in pushes:
                rows.append(GitEventRow(AGENT, f"{call_id}:push:{new}", key, ts, "push", "output_regex",
                                        pos.byte_offset, call.get("t"), call_id, self.s["cwd"], dst[:200], new[:12]))
        if call["n"] == "bash" and is_error is False:
            commits, pushes = git_from_output(text or "")
            ops = git_ops_from_command((call.get("a") or {}).get("command"))
            for op, n in git_event_extras(ops, len(commits), len(pushes)):
                rows.append(GitEventRow(AGENT, f"{call_id}:{'push' if op == 'push' else 'commit'}:cmd{n}", key, ts, op,
                                        "command", pos.byte_offset, call.get("t"), call_id, self.s["cwd"]))
        return rows

    def _nested_calls(self, nested: Any, parent_id: str, call: dict[str, Any], ts: datetime,
                      pos: LinePos) -> list[Row]:
        """One tool_call and tool_io row for each tool a codemode script ran (`nestedCalls.calls`).

        The script's own tool_io input is JavaScript, so a path it writes or reads appears only in the
        nested call's recorded arguments. The id is the source's own (`<parent id>/<n>`), the call
        runs inside the parent's window and the parent's turn, and `meta.nested_in` names the parent.
        Arguments the source left out for size are not invented: the input stays empty and marked
        truncated.
        """
        calls = nested.get("calls") if isinstance(nested, dict) else None
        if not isinstance(calls, list):
            return []
        key = self._key()
        started = datetime.fromtimestamp(call["e"], ts.tzinfo)
        rows: list[Row] = []
        for item in calls:
            nid = as_str(item.get("id")) if isinstance(item, dict) else None
            name = as_str(item.get("name")) if isinstance(item, dict) else None
            if not nid or not name:
                continue
            args = item.get("arguments")
            failed = as_str(item.get("status")) != "ok"
            rows.append(ToolCallRow(
                AGENT, nid, key, name, pos.byte_offset, turn_key=call.get("t"),
                tool_family="builtin" if name in BUILTIN else "extension", started_at=started, ended_at=ts,
                duration_ms=_recorded_int(item.get("durationMs")),
                input_bytes=json_size(args) if isinstance(args, dict) else None,
                outcome="error" if failed else "ok", is_error=failed, meta={"nested_in": parent_id}))
            rows.append(ToolIoRow(
                AGENT, nid, key, started, pos.byte_offset, "call", tool_name=name, call_uid=nid,
                turn_key=call.get("t"), input_text=_dumps(args) if isinstance(args, dict) else None,
                input_truncated=True if "argumentsBytes" in item and not isinstance(args, dict) else None,
                output_text=as_str(item.get("error")), output_at=ts, output_byte_offset=pos.byte_offset))
        return rows

    # --- subagents ----------------------------------------------------------------------------

    def _foreground(self, details: dict[str, Any], call_id: str, call: dict[str, Any], ts: datetime,
                    pos: LinePos) -> list[Row]:
        rows: list[Row] = []
        for n, result in enumerate(details.get("results") or []):
            if not isinstance(result, dict) or not as_str(result.get("agent")):
                continue
            index = as_int(result.get("index"))
            path = SESSION_PATH_RE.search(as_str(result.get("sessionFile")) or "")
            usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
            tokens = sum(as_int(usage.get(k)) or 0 for k in ("input", "output", "cacheRead", "cacheWrite")) or None
            exit_code = as_int(result.get("exitCode"))
            rows.append(SubagentSpawnRow(
                AGENT, f"{call_id}:{index if index is not None else n}", self._key(), call["bo"],
                turn_key=call.get("t"), child_task_name="/".join(p for p in path.groups() if p) if path else None,
                spawned_at=datetime.fromtimestamp(call["e"], ts.tzinfo), requested_type=result["agent"],
                requested_type_source="explicit",
                requested_model=as_str(result.get("requestedModel")), resolved_model=as_str(result.get("model")),
                reasoning_effort=as_str(result.get("thinking")), background=False,
                name=as_str(result.get("workflowKey")) or result["agent"], launch_status="launched",
                completion_status=None if exit_code is None else ("completed" if exit_code == 0 else "failed"),
                completed_at=ts, reported_tokens=tokens, workflow_id=as_str(details.get("runId")),
                **_spawn_telemetry(details | result)))
        return rows

    def _notify(self, ctype: str, text: str, turn: str | None, ts: datetime, pos: LinePos) -> list[Row]:
        wf = WORKFLOW_RUN_RE.search(text)
        wf_id = wf.group(1) if wf else None
        children: dict[str, dict[str, Any]] = {}
        if ctype == "subagent-incremental-child-notify":
            run = CHILD_RUN_RE.search(text)
            done = CHILD_DONE_RE.search(text)
            if run:
                children[run.group(1)] = {"agent": done.group(2).strip() if done else None,
                                          "status": done.group(1) if done else None}
        else:
            line = CHILD_RUNS_RE.search(text)
            for item in CHILD_RUN_ITEM_RE.finditer(line.group(1) if line else ""):
                children[item.group(2)] = {"agent": item.group(1), "status": item.group(3)}
        rows: list[Row] = []
        # the header opens the text and the directory line is the trailer; the middle is agent-authored
        done, dirs = ASYNC_DONE_RE.match(text), list(ASYNC_DIR_RE.finditer(text))
        if done and dirs and (launch := self.s["wf"].get(dirs[-1].group(1))):
            # the launching call's spawn row (spawn_uid = call id) gains its completion
            rows.append(SubagentSpawnRow(AGENT, launch["c"], self._key(), launch["bo"],
                                         completion_status=done.group(1), completed_at=ts))
        spawn = self.s["wf"].get(wf_id or "")
        for run_id, child in children.items():
            rows.append(SubagentSpawnRow(
                AGENT, run_id, self._key(), pos.byte_offset, turn_key=spawn.get("t") if spawn else turn,
                child_task_name=None,
                spawned_at=datetime.fromtimestamp(spawn["e"], ts.tzinfo) if spawn else None,
                requested_type=None,
                requested_type_source=None,
                name=child.get("agent"), background=True,
                launch_status="launched", completion_status=child.get("status"), completed_at=ts,
                workflow_id=wf_id, **_spawn_telemetry(spawn.get("telemetry", {}) if spawn else {})))
        return rows


class PiArtifactParser:
    """Index only exact run/response evidence from a pi-subagents transcript copy."""

    def __init__(self, ctx: FileContext, state: dict[str, Any]) -> None:
        self.ctx = ctx

    def state(self) -> dict[str, Any]:
        return {}

    def line(self, record: dict[str, Any], pos: LinePos) -> Iterable[Row]:
        if record.get("version") != 1:
            return []
        run_id = as_str(record.get("runId"))
        agent_name = as_str(record.get("agent"))
        raw_message = record.get("message")
        message = raw_message if isinstance(raw_message, dict) else {}
        response_id = as_str(message.get("responseId"))
        if not run_id or not response_id:
            return []
        return [
            PiRunResponseRow(
                run_id,
                response_id,
                pos.byte_offset,
                agent_name if agent_name and PI_AGENT_NAME.fullmatch(agent_name) else None,
            )
        ]

    def flush(self) -> Iterable[Row]:
        return []

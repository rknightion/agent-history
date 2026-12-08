"""Project allowlisted [guard:<id>] codes from verified harness guard-denial envelopes."""

from __future__ import annotations

import json
import re
from typing import Any

# Closed public-safe allowlist for the canonical `[guard:<id>] <reason>` token contract.
GUARD_CODES = frozenset(
    [
        "staging",
        "backlog",
        "pr-body",
        "gh-leak",
        "bash-validator",
        "agy-lane",
        "agy-unattended",
        "opencode-lane",
        "loop-lane",
        "loop-root",
        "loop-hook",
        "loop-rule",
    ]
)

# Denial kinds that belong to user rejection, interruption, or auto-mode classifier decisions,
# never to a local `[guard:<id>]` pre-tool guard.
_NON_GUARD_DENIAL_KINDS = frozenset(
    [
        "user-rejected",
        "interrupted",
        "automode-blocked",
        "automode-unchecked",
        "automode-unavailable",
    ]
)

# Canonical token anchored at the start of the guard's denial reason.
_GUARD_TOKEN = re.compile(r"\[guard:([a-z][a-z0-9-]{0,48})\][ \t]+\S")

# Claude Code PreToolUse hook envelopes.
_CLAUDE_HOOK_PREFIX = re.compile(
    r"^(?:Permission denied for [^:\r\n]+: )?"
    r"PreToolUse:[^:\r\n]+ hook error: (?:\[[^\r\n\]]+\]: )?"
)
_CLAUDE_DENIED_PREFIX = re.compile(
    r"^(?:Permission denied for [^:\r\n]+: )?"
    r"(?:PreToolUse:[^:\r\n]+ hook error: (?:\[[^\r\n\]]+\]: )?)?"
)

# Codex PreToolUse hook envelopes (direct tool calls and code-mode `exec`).
_CODEX_DIRECT_PREFIX = re.compile(r"^(?:Command|Tool|Tool call) blocked by PreToolUse hook: ")
_CODEX_EXEC_HEADER = re.compile(
    r"^Script failed\r?\nWall time [0-9]+(?:\.[0-9]+)? seconds\r?\nOutput:\r?\n"
)
_CODEX_SCRIPT_ERROR = re.compile(
    r"^Script error:\r?\n(?:Command|Tool|Tool call) blocked by PreToolUse hook: "
)
_CODEX_DIRECT_OK_TOOLS = frozenset(
    [
        "exec_command",
        "shell_command",
        "shell",
        "Bash",
        "apply_patch",
        "edit_file",
        "write_file",
        "request_user_input",
        "ask_question",
    ]
)

# Antigravity raw pre-tool hook envelopes.
_AGY_HOOK_PREFIX = re.compile(r"^tool call denied by pre-tool hook: ")
_AGY_OUT_PREFIX = re.compile(
    r"^(?:Created At: [^\r\n]*\r?\n)?"
    r"(?:Completed At: [^\r\n]*\r?\n)?"
    r"(?:Encountered error in step execution: )?"
    r"tool call denied by pre-tool hook: "
)

# pi executed-command trailers/frames that prove the command ran rather than being blocked pre-exec.
_PI_EXEC_MARKER = re.compile(
    r"(?:\r?\n\r?\nCommand (?:exited with code -?\d+|timed out|aborted)\b"
    r"|\Aexit_code=-?\d+ deadline_hit=)"
)

MAX_RESULT_JSON = 16384


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate structured result key")
    return obj


def _json_object(raw: str | None) -> dict[str, Any] | None:
    if not raw or len(raw) > MAX_RESULT_JSON:
        return None
    try:
        obj = json.loads(raw, object_pairs_hook=_unique)
    except ValueError, RecursionError:
        return None
    return obj if isinstance(obj, dict) else None


def _parse_result(raw: str | None) -> tuple[bool, Any]:
    """Return `(ok, parsed)` for structured `result_json`; oversized or malformed fails closed."""
    if not raw:
        return True, None
    if len(raw) > MAX_RESULT_JSON:
        return False, None
    try:
        parsed = json.loads(raw, object_pairs_hook=_unique)
    except ValueError, RecursionError:
        return False, None
    return True, parsed


def _extract_token(reason: str) -> str | None:
    """Return the allowlisted guard id anchored at the start of `reason`, else None."""
    match = _GUARD_TOKEN.match(reason)
    if not match:
        return None
    code = match[1]
    return code if code in GUARD_CODES else None


def _codex_exec_reason(output: str) -> str | None:
    """Return the hook denial reason from a Codex `exec` script failure, else None."""
    header = _CODEX_EXEC_HEADER.match(output)
    if not header:
        return None
    body = output[header.end() :]
    if match := _CODEX_SCRIPT_ERROR.match(body):
        rest = body[match.end() :]
        return None if "\nScript error:\n" in rest or "\r\nScript error:\r\n" in rest else rest
    # Multi-step `exec` scripts may emit completed chunk JSON lines before the blocked step.
    lines = body.splitlines(keepends=True)
    idx = 0
    while idx < len(lines):
        stripped = lines[idx].strip()
        if stripped == "Script error:":
            break
        chunk = _json_object(stripped)
        if chunk is None or "chunk_id" not in chunk:
            return None
        idx += 1
    else:
        return None
    tail = "".join(lines[idx:])
    match = _CODEX_SCRIPT_ERROR.match(tail)
    if not match:
        return None
    rest = tail[match.end() :]
    return None if "\nScript error:\n" in rest or "\r\nScript error:\r\n" in rest else rest


def _claude_code(
    outcome: str | None,
    denial_kind: str | None,
    is_error: bool | None,
    output: str,
) -> str | None:
    denied = outcome == "denied" or denial_kind is not None
    if denied:
        reason = _CLAUDE_DENIED_PREFIX.sub("", output, count=1)
        return _extract_token(reason)
    if (outcome == "error" or is_error is True) and (match := _CLAUDE_HOOK_PREFIX.match(output)):
        return _extract_token(output[match.end() :])
    return None


def _codex_code(
    tool: str,
    outcome: str | None,
    denial_kind: str | None,
    is_error: bool | None,
    output: str,
    details: dict[str, Any] | None,
) -> str | None:
    if details is not None:
        if type(details.get("exit_code")) is int:
            return None
        metadata = details.get("metadata")
        if isinstance(metadata, dict) and type(metadata.get("exit_code")) is int:
            return None
    denied = outcome == "denied" or denial_kind is not None
    if denied:
        reason = _CODEX_DIRECT_PREFIX.sub("", output, count=1)
        return _extract_token(reason)
    if tool == "exec":
        if outcome == "error" or is_error is True:
            reason = _codex_exec_reason(output)
            return _extract_token(reason) if reason is not None else None
        return None
    errored = outcome == "error" or is_error is True
    if (errored or (outcome == "ok" and tool in _CODEX_DIRECT_OK_TOOLS)) and (
        match := _CODEX_DIRECT_PREFIX.match(output)
    ):
        return _extract_token(output[match.end() :])
    return None


def _pi_code(
    outcome: str | None,
    denial_kind: str | None,
    is_error: bool | None,
    output: str,
    output_tail: str,
    details: dict[str, Any] | None,
    raw_result: str | None,
) -> str | None:
    denied = outcome == "denied" or denial_kind is not None
    if not (denied or outcome == "error" or is_error is True):
        return None
    if _PI_EXEC_MARKER.search(output) or (output_tail and _PI_EXEC_MARKER.search(output_tail)):
        return None
    # A pi extension `tool_call` block produces empty details `{}`; non-empty details prove
    # the tool itself executed.
    if not denied and raw_result and (details is None or len(details) > 0):
        return None
    return _extract_token(output)


def _opencode_code(
    outcome: str | None,
    denial_kind: str | None,
    is_error: bool | None,
    output: str,
    details: dict[str, Any] | None,
) -> str | None:
    denied = outcome == "denied" or denial_kind is not None
    if not (denied or outcome == "error" or is_error is True):
        return None
    err_msg: str | None = None
    if details is not None:
        metadata = details.get("metadata")
        if isinstance(metadata, dict) and (
            type(metadata.get("exit")) is int
            or metadata.get("status") == "completed"
            or metadata.get("interrupted") is True
            or metadata.get("timeout") is True
        ):
            return None
        err = details.get("error")
        if isinstance(err, dict):
            if err.get("type") in ("aborted", "timeout"):
                return None
            msg = err.get("message")
            if isinstance(msg, str):
                err_msg = msg
    if not denied and err_msg is None:
        return None
    candidates: list[str] = []
    if err_msg is not None:
        code = _extract_token(err_msg)
        if code is None:
            return None
        candidates.append(code)
    if output:
        code = _extract_token(output)
        if code is None:
            return None
        candidates.append(code)
    if not candidates or len(set(candidates)) != 1:
        return None
    return candidates[0]


def _antigravity_code(
    outcome: str | None,
    denial_kind: str | None,
    is_error: bool | None,
    output: str,
    details: dict[str, Any] | None,
) -> str | None:
    denied = outcome == "denied" or denial_kind is not None
    if not (denied or outcome == "error" or is_error is True):
        return None
    candidates: list[str] = []
    if details is not None:
        if details.get("status") == "DONE":
            return None
        err = details.get("error")
        if isinstance(err, str):
            match = _AGY_HOOK_PREFIX.match(err)
            if not match:
                if not denied:
                    return None
            else:
                code = _extract_token(err[match.end() :])
                if code is None:
                    return None
                candidates.append(code)
    if output:
        if match := _AGY_OUT_PREFIX.match(output):
            code = _extract_token(output[match.end() :])
            if code is None:
                return None
            candidates.append(code)
        elif denied:
            reason = _CLAUDE_DENIED_PREFIX.sub("", output, count=1)
            code = _extract_token(reason)
            if code is None:
                return None
            candidates.append(code)
        elif match := _CLAUDE_HOOK_PREFIX.match(output):
            code = _extract_token(output[match.end() :])
            if code is None:
                return None
            candidates.append(code)
    if not candidates or len(set(candidates)) != 1:
        return None
    return candidates[0]


def guard_code(
    agent: str,
    tool: str,
    *,
    outcome: str | None,
    denial_kind: str | None,
    is_error: bool | None,
    exit_code: int | None,
    output: str | None,
    stdout: str | None,
    stderr: str | None,
    result: str | None,
    output_tail: str | None = None,
    tool_family: str | None = None,
    timed_out: bool | None = None,
    interrupted: bool | None = None,
    deadline_hit: bool | None = None,
    output_truncated: bool | None = None,
) -> str | None:
    """Return the allowlisted guard id for a verified pre-tool guard denial, else None."""
    if (
        tool_family == "mcp"
        or exit_code is not None
        or timed_out is True
        or interrupted is True
        or deadline_hit is True
        or output_truncated is True
        or outcome in ("interrupted", "timeout")
        or (denial_kind is not None and denial_kind in _NON_GUARD_DENIAL_KINDS)
        or bool(stdout)
        or bool(stderr)
    ):
        return None
    out = output or ""
    tail = output_tail or ""
    if not out and not result:
        return None
    ok, parsed = _parse_result(result)
    if not ok:
        return None
    details: dict[str, Any] | None = None
    if parsed is not None:
        if isinstance(parsed, dict):
            details = parsed
        elif isinstance(parsed, str) and (
            agent == "claude"
            or (agent == "antigravity" and (outcome == "denied" or denial_kind is not None))
        ):
            details = None
        else:
            return None
    if agent == "claude":
        return _claude_code(outcome, denial_kind, is_error, out)
    if agent == "codex":
        return _codex_code(tool, outcome, denial_kind, is_error, out, details)
    if agent == "pi":
        return _pi_code(outcome, denial_kind, is_error, out, tail, details, result)
    if agent == "opencode":
        return _opencode_code(outcome, denial_kind, is_error, out, details)
    if agent == "antigravity":
        return _antigravity_code(outcome, denial_kind, is_error, out, details)
    return None


# Pending tool_call rows in the current post-pass transaction (dirty_now + error_classification_pending).
# Previously coded rows are always re-evaluated so I/O replacements or deletions clear stale codes.
PENDING_SQL = """
    SELECT c.id, c.guard_code, c.agent, c.tool_name, c.outcome, c.denial_kind, c.is_error,
           c.exit_code, c.tool_family, c.timed_out, c.interrupted, c.deadline_hit,
           i.output_truncated, s.usable,
           left(i.output_text, 4096),
           CASE WHEN length(i.output_text) > 4096 THEN right(i.output_text, 128) ELSE '' END,
           left(i.stdout_text, 64), left(i.stderr_text, 64), left(i.result_json, 16385)
    FROM ah.error_classification_pending q
    JOIN dirty_now d ON d.session_id = q.session_id
    JOIN ah.tool_call c ON q.row_type = 1 AND c.id = q.row_id
    LEFT JOIN ah.tool_io i
      ON i.agent = c.agent AND i.io_uid = c.call_uid AND i.session_id = c.session_id AND i.kind = 'call'
    CROSS JOIN LATERAL (
        SELECT i.id IS NOT NULL
           AND c.tool_family IS DISTINCT FROM 'mcp'
           AND c.exit_code IS NULL
           AND c.timed_out IS NOT TRUE
           AND c.interrupted IS NOT TRUE
           AND c.deadline_hit IS NOT TRUE
           AND c.outcome IS DISTINCT FROM 'interrupted'
           AND c.outcome IS DISTINCT FROM 'timeout'
           AND i.output_truncated IS NOT TRUE AS usable
    ) s
    WHERE c.guard_code IS NOT NULL OR (s.usable AND (
        strpos(left(i.output_text, 4096), '[guard:') > 0
        OR strpos(left(i.result_json, 16384), '[guard:') > 0
    ))
"""


def project_pending(conn: Any) -> None:
    """Project `ah.tool_call.guard_code` for pending calls in `dirty_now`."""
    changed: list[tuple[str | None, int]] = []
    for (
        row_id,
        old,
        agent,
        tool,
        outcome,
        denial_kind,
        is_error,
        exit_code,
        tool_family,
        timed_out,
        interrupted,
        deadline_hit,
        output_truncated,
        usable,
        output,
        output_tail,
        stdout,
        stderr,
        result,
    ) in conn.execute(PENDING_SQL):
        value = (
            guard_code(
                agent,
                tool,
                outcome=outcome,
                denial_kind=denial_kind,
                is_error=is_error,
                exit_code=exit_code,
                output=output,
                stdout=stdout,
                stderr=stderr,
                result=result,
                output_tail=output_tail,
                tool_family=tool_family,
                timed_out=timed_out,
                interrupted=interrupted,
                deadline_hit=deadline_hit,
                output_truncated=output_truncated,
            )
            if usable
            else None
        )
        if value != old:
            changed.append((value, row_id))
    if changed:
        with conn.cursor() as cursor:
            cursor.executemany("UPDATE ah.tool_call SET guard_code=%s WHERE id=%s", changed)

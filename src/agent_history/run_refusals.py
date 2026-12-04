"""Project finite run-tool codes from bounded, attributable shell result prefixes."""

from __future__ import annotations

import json
import re

# Tool-specific producer help is the authority. A new producer code is unknown until admitted here.
CODES = {
    "run-check": frozenset(
        [
            "usage",
            "tool-error",
            "pr-not-open",
            "head-mismatch",
            "base-mismatch",
            "checks-not-ready",
            "needs-signed-off",
            "local-gate-unverified",
            "diff-too-large",
            "folder-findings",
            "close-blocked",
            "retention-invalid",
            "claim-label-write",
        ]
    ),
    "run-drive": frozenset(
        [
            "usage",
            "missing-run",
            "invalid-state",
            "lock-held",
            "unknown-lane",
            "invalid-branch",
            "lane-conflict",
            "head-mismatch",
            "not-owner",
            "not-ready",
            "invalid-input",
            "tool-error",
            "python-floor",
        ]
    ),
    "run-coordinator": frozenset(
        [
            "closed",
            "stopped",
            "lease-held",
            "no-lease",
            "not-attached",
            "same-run",
            "no-peer",
            "not-peer",
            "not-owner",
            "decision-missing",
            "decision-replaced",
            "decision-limit",
            "lock-held",
        ]
    ),
}

# A deliberately literal single-command grammar. No shell evaluation, wrappers, pipelines, or
# substitutions. A final merge of stderr into stdout does not introduce another command.
_EXEC = r"(?:[A-Za-z0-9_./-]*/)?run-(?:check|drive|coordinator)"
_ARG = r"(?:[A-Za-z0-9_./@%+=,:-]+|'[^'\r\n]*'|\"[^\"\\$`\r\n]*\")"
COMMAND = re.compile(
    rf"[ \t]*(?P<exe>{_EXEC}|'{_EXEC}'|\"{_EXEC}\")(?:[ \t]+{_ARG})*(?:[ \t]+2>&1)?[ \t]*"
)
REFUSAL = re.compile(r"refused: ([a-z][a-z0-9-]{0,48}): \S")
CODEX_FRAME = re.compile(
    r"Chunk ID: [A-Za-z0-9]+\r?\nWall time: [0-9]+(?:\.[0-9]+)? seconds\r?\n"
    r"Process exited with code (-?[0-9]{1,9})\r?\n"
    r"(?:Original token count: [0-9]+\r?\nOutput:|Final output:)\r?\n"
)
CLAUDE_FRAME = re.compile(r"(?:Error: )?Exit code -?[0-9]{1,9}\r?\n(?:\r?\n)?")
WATCH_FRAME = re.compile(r"exit_code=([0-9]{1,9}) deadline_hit=false signal=none\n--- tail ---\n")
MAX_INPUT = 16384
MAX_OUTPUT = 1024


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate structured result or argument key")
    return obj


def _object(raw):
    if not raw or len(raw) > MAX_INPUT:
        return None
    try:
        obj = json.loads(raw, object_pairs_hook=_unique)
    except ValueError, RecursionError:
        return None
    return obj if isinstance(obj, dict) else None


def _tool(agent, args):
    field = "cmd" if agent == "codex" else "command"
    other = "command" if field == "cmd" else "cmd"
    if not args or other in args:
        return None
    command = args.get(field)
    if not isinstance(command, str) or not (match := COMMAND.fullmatch(command)):
        return None
    return match["exe"].strip("\"'").rsplit("/", 1)[-1]


def _line(text):
    return (text or "").partition("\n")[0].removesuffix("\r")


def refusal_code(agent, tool, exit_code, failed, raw_args, combined, stdout, stderr, result):
    args = _object(raw_args)
    program = _tool(agent, args)
    if program is None:
        return None
    combined = combined or ""
    extra_output = None
    statuses = {exit_code} if exit_code is not None else set()
    if agent == "codex":
        # Codex's function result outcome can be 'ok' even when the recorded process exited 1.
        # A framed process status or the matched native end event supplies the actual status.
        details = _object(result) or {}
        if type(details.get("exit_code")) is int:
            statuses.add(details["exit_code"])
            extra_output = details.get("aggregated_output")
            extra_output = extra_output if isinstance(extra_output, str) else None
        if match := CODEX_FRAME.match(combined):
            statuses.add(int(match[1]))
            combined = combined[match.end() :]
    elif tool == "watch_process":
        # At the limit a tail could have discarded older lines. Only a provably complete tail
        # starts at the command's first line. The structured summary is not command output.
        details = _object(result) or {}
        tail = details.get("tail")
        limit = args.get("tail_lines")
        match = WATCH_FRAME.match(combined)
        if not (
            match
            and details.get("deadline_hit") is False
            and "signal" in details
            and details["signal"] is None
            and type(details.get("exit_code")) is int
            and details["exit_code"] == int(match[1])
            and type(limit) is int
            and isinstance(tail, list)
            and 0 < len(tail) < limit
            and isinstance(tail[0], str)
            and _line(combined[match.end() :]) == tail[0]
        ):
            return None
        statuses.add(int(match[1]))
        combined = combined[match.end() :]
    elif agent in {"claude", "antigravity", "opencode"} and tool == "Bash" and exit_code:
        combined = CLAUDE_FRAME.sub("", combined, count=1)
    if statuses:
        if len(statuses) != 1 or min(statuses) <= 0:
            return None
    elif not failed or agent == "codex":
        return None

    # Independent captured streams can have their own first line. Do not prefer a convenient
    # stream when another first line contains an unknown, malformed or contradictory refusal.
    found = set()
    for text in (stderr, stdout, combined, extra_output):
        first = _line(text)
        if first.startswith("refused:"):
            match = REFUSAL.match(first)
            if not match or match[1] not in CODES[program]:
                return None
            found.add(match[1])
    return next(iter(found)) if len(found) == 1 else None


# error_now is the transaction's generation-checked pending snapshot. Include previously set
# codes even if the evidence no longer matches, so replacements and deletions can clear them.
PENDING_SQL = """
    SELECT c.id,c.refusal_code,c.agent,c.tool_name,c.exit_code,(c.is_error IS TRUE OR c.outcome='error'),
           s.usable,left(i.input_text,16385),left(i.output_text,1024),left(i.stdout_text,1024),
           left(i.stderr_text,1024),left(i.result_json,16385)
    FROM error_now q JOIN ah.tool_call c ON q.row_type=1 AND c.id=q.row_id
    LEFT JOIN ah.tool_io i ON i.agent=c.agent AND i.io_uid=c.call_uid AND i.session_id=c.session_id AND i.kind='call'
    CROSS JOIN LATERAL (SELECT i.id IS NOT NULL AND ah.in_run_refusal_scope(c.agent,c.tool_name,c.started_at)
        AND c.tool_family IS DISTINCT FROM 'mcp' AND c.denial_kind IS NULL
        AND c.outcome IS DISTINCT FROM 'denied' AND c.outcome IS DISTINCT FROM 'interrupted'
        AND c.outcome IS DISTINCT FROM 'timeout' AND c.timed_out IS NOT TRUE AND c.interrupted IS NOT TRUE
        AND c.deadline_hit IS NOT TRUE AND i.input_truncated IS NOT TRUE AND i.output_truncated IS NOT TRUE AS usable) s
    WHERE c.refusal_code IS NOT NULL OR (s.usable AND (
        strpos(left(i.stderr_text,1024),'refused:') > 0 OR strpos(left(i.stdout_text,1024),'refused:') > 0 OR
        strpos(left(i.output_text,1024),'refused:') > 0 OR
        (c.agent='codex' AND strpos(left(i.result_json,16384),'refused:') > 0)))
"""


def project_pending(conn) -> None:
    changed = []
    for row_id, old, agent, tool, status, failed, usable, *payload in conn.execute(PENDING_SQL):
        value = refusal_code(agent, tool, status, failed, *payload) if usable else None
        if value != old:
            changed.append((value, row_id))
    if changed:
        with conn.cursor() as cursor:
            cursor.executemany("UPDATE ah.tool_call SET refusal_code=%s WHERE id=%s", changed)

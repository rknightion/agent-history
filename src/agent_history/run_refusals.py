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
            "return-invalid",
            "invalid-loop-md",
            "invalid-state",
            "recipe-refused",
            "rate-limited",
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
            "privacy-finding",
            "rate-limited",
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
            "no-runnable",
            "at-ceiling",
        ]
    ),
}

# A deliberately literal single-command grammar. No shell evaluation, wrappers, pipelines, or
# substitutions. A final merge of stderr into stdout does not introduce another command.
# Command sequences are a second, separate path: see _sequence.
_EXEC = r"(?:[A-Za-z0-9_./-]*/)?run-(?:check|drive|coordinator)"
_ARG = r"(?:[A-Za-z0-9_./@%+=,:-]+|'[^'\r\n]*'|\"[^\"\\$`\r\n]*\")"
COMMAND = re.compile(
    rf"[ \t]*(?P<exe>{_EXEC}|'{_EXEC}'|\"{_EXEC}\")(?:[ \t]+{_ARG})*(?:[ \t]+2>&1)?[ \t]*"
)
# A run tool named anywhere in a command, as a word. A sequence is only read when this is exactly one.
RUN_WORD = re.compile(r"(?<![\w-])run-(?:check|drive|coordinator)(?![\w-])")
# The tool as a command word: any path prefix, a leading ~ or $HOME, optionally quoted. Nothing is expanded.
_EXE_WORD = re.compile(
    r"""['"]?(?:(?:~|\$HOME|\$\{HOME\}|[A-Za-z0-9_./-])*/)?(run-(?:check|drive|coordinator))['"]?"""
)
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_WORD = re.compile(r"""(?:[^\s'"]|'[^']*'|"(?:[^"\\]|\\.)*")+""")
_HEREDOC = re.compile(r"""<<-?\s*(?:'(\w+)'|"(\w+)"|(\w+))""")
# Commands that print nothing a refusal line could be mistaken for. A command that writes its standard
# output to a file is silent too. Standard error is not covered: a redirect of it hides nothing the
# harness would not also have captured.
_SILENT = frozenset(
    [
        "cd",
        "set",
        "export",
        "umask",
        "test",
        "[",
        ":",
        "true",
        "mkdir",
        "cp",
        "mv",
        "rm",
        "touch",
        "unset",
        "shopt",
    ]
)
_STDOUT_TO_FILE = re.compile(r"(?:^|\s)(?:1|&)?>>?\s*[^\s&>]")
# Commands that may follow the tool: they print a fixed or computed value, never a stored line.
# echo and printf could print a refusal line, so a sequence that mentions `refused:` is not attributed.
_HARMLESS = frozenset(["date", "wc", "pwd", "true", ":", "sleep", "echo", "printf"])
# Quotes and substitutions nest only this deep. Beyond it the line is not understood.
_MAX_NEST = 8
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


def _command(agent, args):
    if agent == "antigravity" and args and "CommandLine" in args:
        # run_command (raw capture) names its command `CommandLine`; a legacy Bash call says `command`.
        if "command" in args or "cmd" in args:
            return None
        command = args["CommandLine"]
        return command if isinstance(command, str) else None
    field = "cmd" if agent == "codex" else "command"
    other = "command" if field == "cmd" else "cmd"
    if not args or other in args:
        return None
    command = args.get(field)
    return command if isinstance(command, str) else None


def _tool(command):
    if not (match := COMMAND.fullmatch(command)):
        return None
    return match["exe"].strip("\"'").rsplit("/", 1)[-1]


def _skip_quote(text, i, depth):
    """The index after the quote that opens at i, or -1. Double quotes may hold a substitution."""
    quote, i = text[i], i + 1
    while i < len(text):
        if text[i] == quote:
            return i + 1
        if quote == '"' and text[i] == "\\":
            i += 2
        elif quote == '"' and text.startswith("$(", i):
            if (i := _skip_paren(text, i + 2, depth + 1)) < 0:
                return -1
        else:
            i += 1
    return -1


def _skip_paren(text, i, depth):
    """The index after the parenthesis that closes a substitution already opened, or -1."""
    if depth > _MAX_NEST:
        return -1
    level = 1
    while i < len(text):
        if text[i] in "'\"":
            if (i := _skip_quote(text, i, depth)) < 0:
                return -1
            continue
        level += (text[i] == "(") - (text[i] == ")")
        i += 1
        if not level:
            return i
    return -1


def _split(command):
    """Top-level commands as (separator before it, text), split on ; && || | and newlines.

    Quotes, substitutions, comments and heredoc bodies are skipped over. None when the shape is not
    understood: a background job, a subshell or group, a backtick, or an unterminated quote.
    """
    parts, current, separator, tags, i = [], [], "", [], 0

    def close(next_separator):
        nonlocal current, separator
        parts.append((separator, "".join(current)))
        current, separator = [], next_separator

    while i < len(command):
        char = command[i]
        if char == "\\":
            current.append(command[i : i + 2])
            i += 2
        elif char in "'\"":
            if (end := _skip_quote(command, i, 0)) < 0:
                return None
            current.append(command[i:end])
            i = end
        elif command.startswith("$(", i):
            if (end := _skip_paren(command, i + 2, 0)) < 0:
                return None
            current.append(command[i:end])
            i = end
        elif char == "`":
            return None
        elif char == "#" and (not current or current[-1][-1:].isspace()):
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
        elif (heredoc := _HEREDOC.match(command, i)) and command[i : i + 3] != "<<<":
            tags.append(next(group for group in heredoc.groups() if group))
            current.append(heredoc[0])
            i = heredoc.end()
        elif char == "\n":
            i += 1
            for tag in tags:
                while i < len(command):
                    end = command.find("\n", i)
                    end = len(command) if end < 0 else end
                    line, i = command[i:end], end + 1
                    if line.strip() == tag:
                        break
            tags = []
            close("\n")
        elif char == ";":
            close(";")
            i += 1
        elif command.startswith(("&&", "||"), i):
            close(command[i : i + 2])
            i += 2
        elif char == "|":
            close("|")
            i += 1
        elif char in "()" or (
            char == "&"
            and command[i + 1 : i + 2] != ">"
            and not "".join(current).endswith((">", "<"))
        ):
            return None
        else:
            current.append(char)
            i += 1
    close("")
    return [(separator, text) for separator, text in parts if text.strip()]


def _head(words):
    """The command word after assignments and one timeout, env, time or command wrapper."""
    k = 0
    while k < len(words) and _ASSIGNMENT.match(words[k]):
        k += 1
    if words[k : k + 1] == ["timeout"]:
        k += 1
        while k < len(words) and words[k].startswith("-"):
            k += 1
        k += 1
    elif words[k : k + 1] in (["env"], ["time"], ["command"]):
        k += 1
        while k < len(words) and _ASSIGNMENT.match(words[k]):
            k += 1
    return words[k] if k < len(words) else ""


def _unquoted(text):
    """The text with quoted strings, substitutions and escaped characters blanked out."""
    out, i = [], 0
    while i < len(text):
        end = -1
        if text[i] in "'\"":
            end = _skip_quote(text, i, 0)
        elif text.startswith("$(", i):
            end = _skip_paren(text, i + 2, 0)
        elif text[i] == "\\":
            end = i + 2
        if end > 0:
            out.append("_")
            i = end
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _substitutes(text):
    """Whether a command runs another: a `$(`, backtick or process substitution outside single quotes.

    A command substitution still runs inside double quotes. Single-quoted text is literal.
    """
    quote, i = "", 0
    while i < len(text):
        char = text[i]
        if char == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if char == quote:
                quote = ""
            elif quote == '"' and (char == "`" or text.startswith("$(", i)):
                return True
        elif char in "'\"":
            quote = char
        elif char == "`" or text.startswith(("$(", "<(", ">("), i):
            return True
        i += 1
    return False


def _silent(text):
    if _substitutes(text):
        return False
    words = _WORD.findall(text)
    head = _head(words)
    only_assignments = all(_ASSIGNMENT.match(word) for word in words)
    # A > inside quotes is text the command may print, so only a real redirection makes it silent.
    return only_assignments or head in _SILENT or bool(_STDOUT_TO_FILE.search(_unquoted(text)))


def _stdin_filter(text):
    """Whether a command is a `head` that only trims what is piped into it, with no file operand."""
    words = _WORD.findall(text)
    return _head(words) == "head" and all(
        re.fullmatch(r"-\w+|\d+", word) for word in words[words.index("head") + 1 :]
    )


def _quiet_after(text):
    """Whether a command that runs after the tool cannot print an older line that looks like its output."""
    return _silent(text) or (not _substitutes(text) and _head(_WORD.findall(text)) in _HARMLESS)


def _quiet_tail(parts):
    """Whether every command after the tool is quiet; `head` may trim the tool's own pipe."""
    piped = True
    for separator, text in parts:
        piped = piped and separator == "|"
        if not (piped and not _substitutes(text) and _stdin_filter(text) or _quiet_after(text)):
            return False
    return True


def _sequence(command):
    """(program, owns_status) for a line that invokes exactly one run tool after only silent commands.

    The tool owns the call's status only as the last command, so a refusal there still needs a failure.
    Anywhere else the status is another command's, and the producer's own first output line is the
    evidence. A tool that is a pipeline sink, runs inside a loop, group or substitution, or follows a
    command that could have printed output is not attributed.

    A tool that is not last must also have run: every separator up to it is `;` or a newline, so no
    `||` or `&&` can have skipped it. Otherwise a later command's refusal-shaped line would be read as
    the tool's. The same applies if any other command mentions `refused:`, which a tool that printed
    nothing could leave as the first line. Every later command must also be silent or one of a few
    that cannot print a stored line (`date`, `wc`, `pwd`, `sleep`, `echo`, `printf`, `true`, `:`), and
    none may run a substitution, so a tool that printed nothing cannot have an older refusal from
    `cat`, `tail` or a script read as its own. A tool that is last owns the status, which a skipped tool
    cannot have failed with output of its own.
    """
    if len(RUN_WORD.findall(command)) != 1 or not (parts := _split(command)):
        return None
    for index, (separator, text) in enumerate(parts):
        if not (match := _EXE_WORD.fullmatch(_head(_WORD.findall(text)))):
            continue
        last = index == len(parts) - 1
        if (
            separator == "|"
            or "$(" in text
            or not all(_silent(before) for _, before in parts[:index])
        ):
            return None
        if not last and (
            any(sep in ("&&", "||") for sep, _ in parts[: index + 1])
            or any("refused:" in other for i, (_, other) in enumerate(parts) if i != index)
            or not _quiet_tail(parts[index + 1 :])
        ):
            return None
        return match[1], last
    return None


def _invocation(agent, args):
    """(program, owns_status) for a directly attributable run-tool command, else None."""
    if (command := _command(agent, args)) is None:
        return None
    if program := _tool(command):
        return program, True
    return _sequence(command)


def _line(text):
    return (text or "").partition("\n")[0].removesuffix("\r")


def refusal_code(agent, tool, exit_code, failed, raw_args, combined, stdout, stderr, result):
    args = _object(raw_args)
    if (invocation := _invocation(agent, args)) is None:
        return None
    program, owns_status = invocation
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
    if len(statuses) > 1:
        return None
    if owns_status:
        if statuses:
            if min(statuses) <= 0:
                return None
        elif not failed or agent == "codex":
            return None
    elif not statuses and agent == "codex":
        # Another command ended the line, so only a recorded process status shows this is a command result.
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

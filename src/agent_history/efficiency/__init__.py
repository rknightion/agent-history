"""Efficiency trigger rules shared by transcript parsing and SQL verification.

A result changes the trigger of the *next* model call. This module does not yet
perform ordering, session attribution or incremental parsing.
"""

from __future__ import annotations

import json
import re
from typing import Any

from agent_history.model import claude_family

_WAIT = re.compile(
    r'write_stdin\(\{[^}]*chars:\s*""|"chars":\s*""|tools\.wait\(|\bsleep\s+\d|tools\.sleep|setTimeout|wait_agent'
    r"|gh run watch|--watch\b|\buntil\b[^\n]{0,200}\bdo\b|while [^\n]{0,200}sleep|timeout \d+ .*(tail -f|wait)",
    re.DOTALL,
)
_API_PATH = r"actions/runs|check-runs|pulls"
_FILE_PATH = r"state-|report-|outcomes-|\.notified|\.claim|lane|loop\d|wave\d"
_STATUS = re.compile(
    rf"gh (run|pr) (view|list|checks|status)|gh api [^\n]*({_API_PATH})"
    r"|git (fetch|log|status|rev-parse|ls-remote|worktree list)|backlog task (list|view)|list_agents"
    rf"|\b(cat|tail|head|sed -n|wc)\b[^\n]{{0,160}}({_FILE_PATH})"
    r"|\bps\b|pgrep|curr_time",
    re.DOTALL,
)
_CLOCK = re.compile(r"\s*const r\s*=\s*await tools\.clock__curr_time\(\{\}\);\s*text\(r\)\s*")
_COMMAND = re.compile(r'"?cmd"?\s*:\s*"((?:[^"\\]|\\.)*)"')
_CODEX_TOOL = {
    "wait": "wait",
    "wait_agent": "wait",
    "sleep": "wait",
    "list_agents": "status",
    "get_goal": "status",
    "spawn_agent": "orchestrate",
    "send_message": "orchestrate",
    "followup_task": "orchestrate",
    "interrupt_agent": "orchestrate",
    "request_user_input": "human",
    "request_user_input_async": "human",
}
# OpenCode's native tool names, beside the Claude-shaped ones its older plugin recorded.
_OPENCODE_TOOL = {"subagent": "orchestrate", "question": "human"}
# Antigravity's raw tool names (parse_antigravity keeps agy's names). run_command, manage_task and
# manage_subagents depend on their arguments; read_file, write_file, edit_file, update_steps,
# search_web and call_mcp_tool are ordinary work.
_AGY_TOOL = {
    "invoke_subagent": "orchestrate",
    "send_message": "orchestrate",
    "ask_question": "human",
    "schedule": "wait",
}
_CLAUDE_TOOL = {
    "TaskOutput": "wait",
    "BashOutput": "wait",
    "Monitor": "wait",
    "ScheduleWakeup": "wait",
    "Sleep": "wait",
    "TaskList": "status",
    "TaskGet": "status",
    "ListAgents": "status",
    "Agent": "orchestrate",
    "Task": "orchestrate",
    "SendMessage": "orchestrate",
    "TaskStop": "orchestrate",
    "KillShell": "orchestrate",
    "Workflow": "orchestrate",
    "TeamCreate": "orchestrate",
    "AskUserQuestion": "human",
}


def _object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


# Match shell lists, not separators in arguments. Keep retry loops as one poll,
# but inspect commands after `done`. Never evaluate command text.
_SHELL_BODY = re.compile(
    r"""^\s*(?:tools\.)?(?:/bin/)?(?:bash|sh|zsh)\s+-\w*c\s+(['"])(.*)\1\s*$""", re.DOTALL
)
# Only a literal directory followed by another command is setup. Match before
# masking quotes so command substitutions and redirections remain work.
_CD_PREFIX = re.compile(
    r"""^(?:tools\.)?\s*cd[ \t]+(?:--[ \t]+)?(?:[\w./~+-]+|'[^']+'|"[^"$`\\]+")"""
    r"(?:[ \t]|\\\n)*(?:&&|;|\n)(?:\s|\\\n)*(?=\S)"
)
_SLEEP_POLL = re.compile(r"(?:^|;)(?:\s|\\\n)*sleep|until |while |" + _CD_PREFIX.pattern + "sleep")
# Only a hash starting a shell word introduces a comment. Match it alongside
# quoted and escaped text so quotes inside a comment cannot hide the next line.
# Drop unquoted line continuations with comments, not as argument placeholders.
_SHELL_MASK = re.compile(
    r"""((?:^tools\.|(?<![^\s;|&()]))#[^\n]*|\\\n)|'[^']*'|"(?:[^"\\]|\\.)*"|\\.#?""", re.DOTALL
)
_POLL_LOOP = re.compile(
    r"\b(?:until\b.{0,200}?\bdo\b|while\b.{0,200}?\bsleep\b).*?\bdone\b", re.DOTALL
)
# Only path markers are meaningful inside quoted arguments, not verbs or operators.
_QUOTED_PATH = re.compile(rf"({_API_PATH}|{_FILE_PATH})|.", re.DOTALL)
_LIST_SEPARATOR = re.compile(r"&&|\|\||[;\n]")
_OUTPUT_FILTER = re.compile(r"\s*(?:/(?:usr/)?bin/)?(?:head|tail|grep|rg|cut|tr|wc|cat)(?:\s|$)")


def _compound_trigger(text: str, commands: list[str]) -> str | None:
    if (
        len(commands) < 2
        and "#" not in text
        and "|" not in text
        and not _LIST_SEPARATOR.search(text)
    ):
        return None
    if (
        not commands
        and "tools." in text
        and (not text.startswith("tools.") or re.match(r"tools\.\w+\(", text))
    ):
        return None  # Code-mode statements, not a shell list.
    if not (_WAIT.search(text) or _STATUS.search(text)):
        return None
    normalised = False

    def mask(match: re.Match[str]) -> str:
        nonlocal normalised
        if match[1]:
            normalised = True
            return ""
        return _QUOTED_PATH.sub(r"\1_", match[0])

    parts = []
    for command in commands or [text]:
        if commands:
            command = command.replace(r"\"", '"')
        body = _SHELL_BODY.fullmatch(command)
        command, selected = _CD_PREFIX.subn("", body[2] if body else command)
        normalised = normalised or bool(selected)
        shell = _SHELL_MASK.sub(mask, command)
        shell = _POLL_LOOP.sub("sleep 1", shell)
        # A filter only inherits the producer's class after a pipe, never after ||.
        for pipeline in _LIST_SEPARATOR.split(shell):
            parts.extend(
                (part, index > 0) for index, part in enumerate(pipeline.split("|")) if part.strip()
            )
    # Do not fall back to matching discarded text if only one command remains.
    if not parts or (len(parts) == 1 and not normalised):
        return None
    waiting = False
    for part, piped in parts:
        if piped:
            if ">" in part or re.match(r"\s*(?:/(?:usr/)?bin/)?tee(?:\s|$)", part):
                return "work"
            if _OUTPUT_FILTER.match(part):
                continue
        if _WAIT.search(part):
            waiting = True
        elif not _STATUS.search(part):
            return "work"
    return "wait" if waiting else "status"


def classify_exec(text: str) -> str:
    """Classify shell/code-mode text by the private collector's trigger precedence."""
    if not text:
        return "noop"
    commands = _COMMAND.findall(text)
    if compound := _compound_trigger(text, commands):
        return compound
    if "tools." not in text and "$" not in text and len(text) < 80:
        return "noop"
    if _CLOCK.fullmatch(text):
        return "status"
    if _WAIT.search(text):
        return "wait"
    return "status" if all(_STATUS.search(command) for command in commands or [text]) else "work"


def classify_agy(name: str, args: dict[str, Any], output: dict[str, Any]) -> str | None:
    """agy's own tool names; None for a name the Claude rules should classify.

    The streaming collector reads the same rules with an empty output for the call's class.
    """
    if name in _AGY_TOOL:
        return _AGY_TOOL[name]
    if name in ("manage_task", "manage_subagents"):
        action = args.get("Action")
        if action in ("list", "status"):
            return "status"
        return "orchestrate" if name == "manage_subagents" or action == "kill" else "work"
    if name == "run_command":
        if output.get("status") == "RUNNING":
            return "work"  # agy moved it to the background: the next call follows a launch
        command = args.get("CommandLine")
        command = command if isinstance(command, str) else ""
        kind = classify_exec("tools." + command)
        if kind != "wait":
            return kind
        if _SLEEP_POLL.search(command.lower()):
            return "wait"
        return "wait" if output.get("status") == "CANCELED" else "event"
    return None


def classify_tool_result(agent: str, name: str, arguments: Any, result: Any) -> str:
    """Return the next-call trigger for a completed tool call, without event ordering."""
    args, output = _object(arguments), _object(result)
    if agent == "pi":
        if name == "bash":
            command = args.get("command")
            return classify_exec("tools." + (command if isinstance(command, str) else ""))
        if name == "subagent":
            action = args.get("action")
            if action in ("list", "status"):
                return "status"
            if action == "wait":
                return "event" if output.get("results") else "wait"
            if (
                args.get("workflowScript") is not None
                or action in ("run", "start", "spawn")
                or args.get("tasks")
            ):
                return "orchestrate"
        if name in ("watch_start", "wake_at"):
            return "orchestrate"
        return "work"
    if agent == "codex":
        tool = name.rsplit(".", 1)[-1]
        kind = _CODEX_TOOL.get(tool)
        if kind == "wait":
            if tool == "wait_agent":
                return (
                    "event"
                    if output.get("timed_out") is False
                    or re.search(r'"?timed_out"?\s*:\s*false', str(result))
                    else "wait"
                )
            return (
                "event"
                if re.search(
                    r'Process exited with code -?\d+|"?exit_code"?\s*:\s*-?\d+', str(result)
                )
                else "wait"
            )
        if kind:
            return kind
        if tool in ("exec", "exec_command", "js", "run", "shell", "write_stdin"):
            command = args.get("cmd") or args.get("command") or args.get("script") or ""
            if isinstance(arguments, str) and not args:
                command = arguments
            kind = classify_exec(str(command))
            if (
                kind == "wait"
                and "tools.sleep" not in str(command)
                and "setTimeout" not in str(command)
            ):
                return (
                    "event"
                    if re.search(
                        r'Process exited with code -?\d+|"?exit_code"?\s*:\s*-?\d+', str(result)
                    )
                    else "wait"
                )
            return kind
        return "work"
    if claude_family(agent):
        if agent == "antigravity":
            native = classify_agy(name, args, output)
            if native:
                return native
        if agent == "opencode" and name in _OPENCODE_TOOL:
            return _OPENCODE_TOOL[name]
        if agent == "opencode" and name == "shell":
            if args.get("background"):
                return "work"
            command = str(args.get("command") or "")
            kind = classify_exec("tools." + command)
            if kind != "wait":
                return kind
            if _SLEEP_POLL.search(command.lower()):
                return "wait"
            metadata = output.get("metadata")
            return "wait" if isinstance(metadata, dict) and metadata.get("timeout") else "event"
        kind = _CLAUDE_TOOL.get(name)
        if kind == "wait":
            if name == "TaskOutput":
                task = output.get("task")
                status = (task if isinstance(task, dict) else output).get("status")
                return "wait" if status in ("running", "pending") else "event"
            return (
                "wait"
                if output.get("interrupted")
                or output.get("timedOutAfterMs")
                or output.get("backgroundTaskId")
                else "event"
            )
        if kind:
            return kind
        if name == "Bash":
            if args.get("run_in_background"):
                return "work"
            kind = classify_exec("tools." + str(args.get("command") or ""))
            command = str(args.get("command") or "")
            if kind == "wait" and _SLEEP_POLL.search(command.lower()):
                return "wait"
            return (
                "event"
                if kind == "wait"
                and not any(
                    output.get(key)
                    for key in ("interrupted", "timedOutAfterMs", "backgroundTaskId")
                )
                else kind
            )
        return "work"
    raise ValueError("unsupported agent")

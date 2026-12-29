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
_STATUS = re.compile(
    r"gh (run|pr) (view|list|checks|status)|gh api [^\n]*(actions/runs|check-runs|pulls)"
    r"|git (fetch|log|status|rev-parse|ls-remote|worktree list)|backlog task (list|view)|list_agents"
    r"|\b(cat|tail|head|sed -n|wc)\b[^\n]{0,160}(state-|report-|outcomes-|\.notified|\.claim|lane|loop\d|wave\d)"
    r"|\bps\b|pgrep|curr_time",
    re.DOTALL,
)
# Match whole literal steps only. Unknown steps and shell syntax keep the unsplit rules.
# Keep these lists in sync with ah.eff_cls_exec.
_FOREGROUND = re.compile(r"&&|;|\n")
_WORK_STEP = re.compile(r"just (?:check|test)|pytest(?: -q)?|npm (?:test|run build)")
_POLL_STEP = re.compile(
    r"git (?:fetch|status(?: --short)?|rev-parse HEAD)|gh (?:pr|run) view(?: [0-9]+)?|sleep [0-9]+"
)
_CLOCK = re.compile(r"\s*const r\s*=\s*await tools\.clock__curr_time\(\{\}\);\s*text\(r\)\s*")
_COMMAND = re.compile(r'cmd:\s*"((?:[^"\\]|\\.)*)"')
ELAPSED_WAIT_COMMAND = re.compile(r"^\s*sleep|;\s*sleep|until |while ")
# Skip quoted text and comments. Match a double-quoted cmd after any scalar options.
# Keep this static grammar in sync with ah.eff_result.
_JS_CELL_STRING = r"""(?:"(?:[^"\\]|\\[\s\S])*"|'(?:[^'\\]|\\[\s\S])*'|`(?:[^`\\]|\\[\s\S])*`)"""
_CODEX_CELL_COMMAND = re.compile(
    r"\btools\.exec_command\(\s*\{\s*"
    rf"(?:(?:{_JS_CELL_STRING}|[a-zA-Z0-9_$]+)\s*:\s*"
    rf"(?:{_JS_CELL_STRING}|[a-zA-Z0-9_$.+-]+)\s*,\s*)*?"
    r"""(?:cmd|"cmd"|'cmd')\s*:\s*"((?:[^"\\]|\\[\s\S])*)"(?=\s*[,}])"""
    rf"|{_JS_CELL_STRING}|//[^\n]*|/\*[\s\S]*?\*/"
)
CODEX_STDIN_CALL = re.compile(r"write_stdin\(\s*\{([^}]*)\}?")
CODEX_EMPTY_CHARS = re.compile(r'"?chars"?\s*:\s*""')
CODEX_PROCESS_EXIT = re.compile(r'Process exited with code -?\d+|"?exit_code"?\s*:\s*-?\d+')
CODEX_WAIT_FINISHED = re.compile(r'"?timed_out"?\s*:\s*false')
CODEX_EXEC_TOOLS = frozenset({"exec", "exec_command", "js", "run", "shell", "write_stdin"})
CODEX_SHELL_TOOLS = frozenset({"exec_command", "shell"})
CODEX_TOOL_CLASSES = {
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
CLAUDE_TOOL_CLASSES = {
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


def _codex_process_exited(output: dict[str, Any], result: Any) -> bool:
    code = output.get("exit_code")
    if isinstance(code, int) and not isinstance(code, bool):
        return True
    return bool(CODEX_PROCESS_EXIT.search(str(result)))


def codex_exec_command(arguments: Any) -> str:
    """Extract the shell or code-mode command text from Codex tool arguments."""
    if isinstance(arguments, str):
        try:
            decoded = json.loads(arguments)
        except ValueError:
            return arguments
        args = decoded if isinstance(decoded, dict) else {}
    elif isinstance(arguments, dict):
        args = arguments
    else:
        return ""
    for key in ("cmd", "command", "script"):
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
        if key == "command" and isinstance(value, list) and value:
            if (
                len(value) >= 3
                and isinstance(value[0], str)
                and value[0].rsplit("/", 1)[-1] in ("bash", "sh", "zsh")
                and value[1] in ("-c", "-lc")
                and isinstance(value[2], str)
            ):
                return value[2]
            return " ".join(word for word in value if isinstance(word, str))
    return ""


def codex_cell_elapsed_wait(text: str) -> bool:
    """Recognise a code cell's literal elapsed shell wait, respecting explicit poll routes."""
    stdin = CODEX_STDIN_CALL.search(text)
    if (
        "wait_agent" in text
        or "tools.wait(" in text
        or (stdin and CODEX_EMPTY_CHARS.search(stdin.group(1)))
    ):
        return False
    return any(
        ELAPSED_WAIT_COMMAND.search(cmd.lower()) for cmd in _CODEX_CELL_COMMAND.findall(text)
    )


def classify_exec(text: str) -> str:
    """Classify execution text before result and timing attribution."""
    if not text or "tools." not in text and "$" not in text and len(text) < 80:
        return "noop"
    if _CLOCK.fullmatch(text):
        return "status"
    if text.startswith("tools.") and _FOREGROUND.search(text):
        steps = [step.strip(" \t") for step in _FOREGROUND.split(text.removeprefix("tools."))]
        if any(_WORK_STEP.fullmatch(step) for step in steps) and all(
            _WORK_STEP.fullmatch(step) or _POLL_STEP.fullmatch(step) for step in steps
        ):
            return "work"
    if _WAIT.search(text):
        return "wait"
    commands = _COMMAND.findall(text) or [text]
    return "status" if all(_STATUS.search(command) for command in commands) else "work"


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
        if ELAPSED_WAIT_COMMAND.search(command.lower()):
            return "wait"
        return "wait" if output.get("status") == "CANCELED" else "event"
    return None


def pi_watch_trigger(details: dict[str, Any]) -> str:
    """A watcher delivers an event only when its native result proves process exit."""
    exit_code = details.get("exit_code")
    completed = (
        details.get("deadline_hit") is False
        and isinstance(exit_code, int)
        and not isinstance(exit_code, bool)
    )
    return "event" if completed else "wait"


def classify_tool_result(agent: str, name: str, arguments: Any, result: Any) -> str:
    """Return the next-call trigger for a completed tool call, without event ordering."""
    args, output = _object(arguments), _object(result)
    if agent == "pi":
        if name == "bash":
            command = args.get("command")
            return classify_exec("tools." + (command if isinstance(command, str) else ""))
        if name == "watch_process":
            return pi_watch_trigger(output)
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
        kind = CODEX_TOOL_CLASSES.get(tool)
        if kind == "wait":
            if tool == "wait_agent":
                return (
                    "event"
                    if output.get("timed_out") is False or CODEX_WAIT_FINISHED.search(str(result))
                    else "wait"
                )
            return "event" if _codex_process_exited(output, result) else "wait"
        if kind:
            return kind
        if tool == "write_stdin" and args.get("chars") == "":
            return "event" if _codex_process_exited(output, result) else "wait"
        if tool in CODEX_EXEC_TOOLS:
            command = codex_exec_command(arguments)
            is_shell = tool in CODEX_SHELL_TOOLS
            kind = classify_exec("tools." + command if is_shell else command)
            if (
                kind == "wait"
                and not (is_shell and ELAPSED_WAIT_COMMAND.search(command.lower()))
                and not (tool in ("exec", "js", "run") and codex_cell_elapsed_wait(command))
                and "tools.sleep" not in command
                and "setTimeout" not in command
            ):
                return "event" if _codex_process_exited(output, result) else "wait"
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
            if ELAPSED_WAIT_COMMAND.search(command.lower()):
                return "wait"
            metadata = output.get("metadata")
            return "wait" if isinstance(metadata, dict) and metadata.get("timeout") else "event"
        kind = CLAUDE_TOOL_CLASSES.get(name)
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
            if kind == "wait" and ELAPSED_WAIT_COMMAND.search(command.lower()):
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

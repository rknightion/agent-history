"""A tool result is the next model call's trigger, not the tool invocation."""

import pytest

from agent_history.efficiency import classify_exec, classify_tool_result

SHELL_CASES = [
    ("git status && just check", "work"),
    ("just test; git status", "work"),
    ("sleep 2; just test", "work"),
    ("just check; sleep 2", "work"),
    ("git rev-parse HEAD && pytest -q", "work"),
    ("gh pr view 7\nnpm run build", "work"),
    ("git fetch && git status; just check", "work"),
    ("git status && true", "status"),
    ("git status || true", "status"),
    ("cd repo && git status; :", "status"),
    ("sleep 2; true", "wait"),
    ("git status | head", "status"),
    ("git status; echo just check", "status"),
    ("git status; unknown", "status"),
    ("git status; just check-only", "status"),
    ("git status; env just check", "status"),
    ("git status && just check &", "status"),
    ("git status | head; just check", "status"),
    ("git status # ignore; just check", "status"),
    ("git status; echo 'x; just check'", "status"),
    (r"git status \; just check", "status"),
    ("git status && \\\njust check", "status"),
    ("git status; just check $args", "status"),
    ("while git status; do just check; sleep 2; done", "wait"),
    ('tools.exec({cmd:"git status; just check"})', "status"),
]


@pytest.mark.parametrize("command,expected", SHELL_CASES)
def test_shell_list_trigger(command, expected):
    for agent, name, args in [
        ("pi", "bash", {"command": command}),
        ("claude", "Bash", {"command": command}),
        ("opencode", "shell", {"command": command}),
        ("antigravity", "run_command", {"CommandLine": command}),
        ("codex", "exec_command", {"cmd": command}),
        ("codex", "shell", {"command": command}),
        ("codex", "shell", {"command": ["bash", "-lc", command]}),
    ]:
        assert classify_tool_result(agent, name, args, {}) == expected, (agent, name)


def test_exec_trigger_rules():
    assert classify_exec("") == "noop"
    assert classify_exec("const r = await tools.clock__curr_time({}); text(r)") == "status"
    assert classify_exec('const r = await tools.exec({cmd:"git status"}); text(r)') == "status"
    assert (
        classify_exec(
            'const r = await tools.exec({cmd:"git status"}); await tools.exec({cmd:"pytest"})'
        )
        == "work"
    )
    assert classify_exec("tools.gh run watch 10 --exit-status") == "wait"
    assert classify_exec("tools.git commit -- file") == "work"


def test_tool_result_across_harnesses():
    assert classify_tool_result("pi", "bash", {"command": "git status"}, {}) == "status"
    assert classify_tool_result("pi", "subagent", {"action": "wait"}, {"results": []}) == "wait"
    assert classify_tool_result("pi", "subagent", {"action": "wait"}, {"results": [1]}) == "event"
    assert (
        classify_tool_result("pi", "subagent", {"workflowScript": "return 1"}, {}) == "orchestrate"
    )
    assert classify_tool_result("codex", "wait_agent", {}, {"timed_out": True}) == "wait"
    assert classify_tool_result("codex", "wait_agent", {}, {"timed_out": False}) == "event"
    assert classify_tool_result("codex", "spawn_agent", {}, {}) == "orchestrate"
    assert classify_tool_result("codex", "exec_command", {"cmd": "just check"}, {}) == "work"
    assert classify_tool_result("codex", "exec_command", {"cmd": "git status"}, {}) == "status"
    assert (
        classify_tool_result("codex", "exec_command", {"cmd": "sleep 60"}, {"exit_code": 0})
        == "wait"
    )
    assert (
        classify_tool_result("codex", "exec_command", {"cmd": "gh run watch 7"}, {"exit_code": 0})
        == "event"
    )
    assert classify_tool_result("codex", "exec", "1 + 1", {}) == "noop"
    assert classify_tool_result("codex", "js", "1 + 1", {}) == "noop"
    assert (
        classify_tool_result("codex", "exec", 'tools.exec({cmd:"git status; just check"})', {})
        == "status"
    )
    assert (
        classify_tool_result("claude", "TaskOutput", {}, {"task": {"status": "running"}}) == "wait"
    )
    assert (
        classify_tool_result("claude", "TaskOutput", {}, {"task": {"status": "completed"}})
        == "event"
    )
    assert classify_tool_result("claude", "Agent", {}, {}) == "orchestrate"


AGY_CASES = [
    # (tool, args, result, expected): agy's own names, as parse_antigravity stores them.
    ("run_command", {"CommandLine": "sleep 10"}, {"status": "DONE"}, "wait"),
    ("run_command", {"CommandLine": "git status"}, {"status": "DONE"}, "status"),
    ("run_command", {"CommandLine": "pytest -q tests/test_x.py"}, {"status": "DONE"}, "work"),
    ("run_command", {"CommandLine": "gh run watch 7"}, {"status": "DONE"}, "event"),
    ("run_command", {"CommandLine": "gh run watch 7"}, {"status": "CANCELED"}, "wait"),
    ("run_command", {"CommandLine": "sleep 600"}, {"status": "RUNNING"}, "work"),
    ("run_command", {"CommandLine": 7}, {"status": "DONE"}, "work"),
    ("invoke_subagent", {"TypeName": "worker", "Prompt": "x"}, {"status": "DONE"}, "orchestrate"),
    ("send_message", {"Recipient": "lane", "Message": "x"}, {"status": "DONE"}, "orchestrate"),
    ("manage_subagents", {"Action": "list"}, {"status": "DONE"}, "status"),
    ("manage_subagents", {"Action": "delete"}, {"status": "DONE"}, "orchestrate"),
    ("manage_task", {"Action": "status", "TaskId": "c/task-1"}, {"status": "DONE"}, "status"),
    ("manage_task", {"Action": "list"}, {"status": "DONE"}, "status"),
    ("manage_task", {"Action": "kill", "TaskId": "c/task-1"}, {"status": "DONE"}, "orchestrate"),
    ("manage_task", {"Action": "send_input", "Input": "y"}, {"status": "DONE"}, "work"),
    ("schedule", {"DurationSeconds": 600, "Prompt": "check"}, {"status": "DONE"}, "wait"),
    ("ask_question", {"Question": "which?"}, {"status": "DONE"}, "human"),
    ("update_steps", {"steps": []}, {"status": "DONE"}, "work"),
    ("read_file", {"Path": "/tmp/a"}, {"status": "DONE"}, "work"),
    ("write_file", {"Path": "/tmp/a", "Content": "x"}, {"status": "DONE"}, "work"),
    ("edit_file", {"Path": "/tmp/a"}, {"status": "DONE"}, "work"),
    ("search_web", {"Query": "x"}, {"status": "DONE"}, "work"),
    ("call_mcp_tool", {"ServerName": "x"}, {"status": "DONE"}, "work"),
    # Legacy Claude-shaped names from the retired converter still classify as before.
    ("Bash", {"command": "git status"}, {}, "status"),
    ("Agent", {"subagent_type": "worker"}, {}, "orchestrate"),
]


def test_antigravity_native_tool_names():
    for tool, args, result, expected in AGY_CASES:
        assert classify_tool_result("antigravity", tool, args, result) == expected, (tool, args)


def test_markerless_process_poll_output_counts_as_timed_out():
    from agent_history.efficiency.parser import efficiency_codex_result

    assert (
        efficiency_codex_result("process", "Script completed\nOutput: building...") == "timed_out"
    )
    assert efficiency_codex_result("process", "Process exited with code 0") == "event"

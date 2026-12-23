"""A tool result is the next model call's trigger, not the tool invocation."""

import pytest

from agent_history.efficiency import classify_exec, classify_tool_result

COMMENT_CASES = [
    ("sleep 2; # poll again\ngit status", "wait"),
    ("git status; # show current branch\ngit log -1", "status"),
    ("# don't execute; just check\ngit log -1 && # next\ngit status", "status"),
    ("git status # sleep 2; just check", "status"),
    ("git status;# check later\njust check", "work"),
    ("just check # git status\nsleep 2", "work"),
    ('git status "# branch"; just check', "work"),
    (r"git status \#tag; just check", "work"),
    ("git status -- path#fragment; just check", "work"),
    ("git status -- ${path#prefix}; just check", "work"),
    ("git status -- ${#path}; just check", "work"),
]

PIPELINE_CASES = [
    ("git status | head -20", "status"),
    ("ps aux | grep worker", "status"),
    ("sleep 2; git status | head -20", "wait"),
    ('cat "state-result" | grep "sleep 2" | head -1 # poll', "status"),
    ("git status | grep 'sleep 2'", "status"),
    ("git status || head -20", "work"),
    ("git status; grep worker", "work"),
    ("git status | tee snapshot | head -1", "work"),
    ("git status | head -20 > snapshot", "work"),
    ("just check | head -20; git status", "work"),
    ("git status | head -20 && just check", "work"),
]

DIRECTORY_CASES = [
    ("cd /tmp && git status", "status"),
    ('cd "path with spaces" && git status | head -20', "status"),
    ("cd -- 'path; with spaces'; git log -1", "status"),
    ("cd /tmp && sleep 2", "wait"),
    ("cd /tmp; sleep 2; git status", "wait"),
    ("cd /tmp && git status && just check", "work"),
    ("cd /tmp && just check", "work"),
    ("cd /tmp", "work"),
    ("git status && cd /tmp", "work"),
    ('cd "$(just check)" && git status', "work"),
    ("cd `just check` && git status", "work"),
    ("cd /tmp > snapshot && git status", "work"),
]

CONTINUATION_CASES = [
    ("sleep 2 && \\\nsleep 2", "wait"),
    ("git status && \\\ngit log -1", "status"),
    ("git status | \\\n  head -20", "status"),
    ('cd "path with spaces" && \\\nsleep 2', "wait"),
    ("cd /tmp \\\n&& git status", "status"),
    ('cat "state-result" | \\\ngrep "sleep 2"', "status"),
    ("git status && \\\njust check", "work"),
    ("git status # poll \\\njust check", "work"),
    ("git status \\\\\njust check", "work"),
    ("git status; echo 'sleep \\\n2'", "work"),
]

COMPOUND_CASES = [
    *(
        ("tools." + command, expected)
        for command, expected in COMMENT_CASES
        + PIPELINE_CASES
        + DIRECTORY_CASES
        + CONTINUATION_CASES
    ),
    ("git status && just check", "work"),
    ('{"cmd": "sleep 2; just check"}', "work"),
    ("tools.wait({}); text(r)", "wait"),
    (r'tools.exec({cmd: "git log --format=\"a; b\" && git status"})', "status"),
    ("tools.git status && just check", "work"),
    ("tools.just check || git log", "work"),
    ("tools.sleep 2; just check", "work"),
    ("tools.git status\njust check", "work"),
    ("tools.git log | just check", "work"),
    ("tools.git status && git log; ps", "status"),
    ("tools.git log --format='a; b && c'", "status"),
    (r'tools.git log --format="a; b || c" && git status', "status"),
    (r"tools.git status -- a\;b", "status"),
    ('tools.cat "state-result"; sleep 2', "wait"),
    ("tools.tail 'path; with spaces/report-1' && git status", "status"),
    ('tools.gh api "repos/org/project/actions/runs" && gh api "repos/org/project/pulls"', "status"),
    ('tools.cat "state-result"; just check "sleep 2; git status"', "work"),
    ("tools.git status; echo 'sleep 2'", "work"),
    ("tools.sleep 2; git status", "wait"),
    ("tools.until [ -f done ]; do sleep 1; done", "wait"),
    ("tools.while true; do git status; sleep 2; done", "wait"),
    ("tools.until [ -f done ]; do sleep 1; done; just check", "work"),
    ("tools.bash -lc 'git status && just check'", "work"),
    ('tools.exec({cmd: "git status && just check"})', "work"),
    ('tools.exec({cmd: "sleep 1"}); tools.exec({cmd: "just check"})', "work"),
]


@pytest.mark.parametrize("command,expected", COMPOUND_CASES)
def test_compound_exec(command, expected):
    assert classify_exec(command) == expected


@pytest.mark.parametrize("command,expected", COMMENT_CASES)
def test_bash_comments(command, expected):
    assert classify_tool_result("claude", "Bash", {"command": command}, {}) == expected


@pytest.mark.parametrize("command,expected", PIPELINE_CASES)
def test_bash_pipelines(command, expected):
    assert classify_tool_result("claude", "Bash", {"command": command}, {}) == expected


@pytest.mark.parametrize("command,expected", DIRECTORY_CASES)
def test_bash_directory_prefixes(command, expected):
    assert classify_tool_result("claude", "Bash", {"command": command}, {}) == expected


@pytest.mark.parametrize("command,expected", CONTINUATION_CASES)
def test_bash_continuations(command, expected):
    assert classify_tool_result("claude", "Bash", {"command": command}, {}) == expected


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

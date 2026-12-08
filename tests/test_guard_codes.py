"""Deterministic [guard:<id>] projection and false-positive prevention, without a database."""

import json

import pytest

from agent_history.guard_codes import GUARD_CODES, MAX_OUTPUT, MAX_RESULT_JSON, guard_code
from agent_history.run_refusals import refusal_code

EXPECTED_GUARD_CODES = frozenset(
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


def project(
    agent,
    tool,
    *,
    outcome="error",
    denial_kind=None,
    is_error=True,
    exit_code=None,
    output="",
    stdout="",
    stderr="",
    result=None,
    output_tail="",
    tool_family="builtin",
    timed_out=False,
    interrupted=False,
    deadline_hit=False,
    output_truncated=False,
):
    result_json = json.dumps(result) if isinstance(result, (dict, list)) else result
    return guard_code(
        agent,
        tool,
        outcome=outcome,
        denial_kind=denial_kind,
        is_error=is_error,
        exit_code=exit_code,
        output=output,
        stdout=stdout,
        stderr=stderr,
        result=result_json,
        output_tail=output_tail,
        tool_family=tool_family,
        timed_out=timed_out,
        interrupted=interrupted,
        deadline_hit=deadline_hit,
        output_truncated=output_truncated,
    )


def test_allowlist_matches_frozen_public_contract():
    assert GUARD_CODES == EXPECTED_GUARD_CODES


@pytest.mark.parametrize("code_id", sorted(EXPECTED_GUARD_CODES))
def test_every_allowlisted_guard_id_is_projected(code_id):
    assert (
        project(
            "claude",
            "Bash",
            outcome="denied",
            denial_kind="permission-rule",
            output=f"Permission denied for Bash: PreToolUse:Bash hook error: [/opt/hooks/guard.py]: [guard:{code_id}] blocked",
        )
        == code_id
    )


# --- Positive cases across all 5 harnesses and tool categories -----------------------------------


@pytest.mark.parametrize(
    ("tool", "output", "outcome", "denial_kind", "expected"),
    [
        (
            "Bash",
            "Permission denied for Bash: PreToolUse:Bash hook error: [/opt/hooks/staging.py]: [guard:staging] stage explicit paths",
            "denied",
            "permission-rule",
            "staging",
        ),
        (
            "Bash",
            "PreToolUse:Bash hook error: [guard:pr-body] missing evidence line",
            "denied",
            "permission-rule",
            "pr-body",
        ),
        (
            "Bash",
            "PreToolUse:Bash hook error: [/opt/hooks/gh.py]: [guard:gh-leak] private term found",
            "error",
            None,
            "gh-leak",
        ),
        (
            "Edit",
            "[guard:loop-hook] edits blocked outside allowed tree",
            "denied",
            "permission-rule",
            "loop-hook",
        ),
        (
            "Write",
            "Permission denied for Write: [guard:loop-rule] write blocked by rule",
            "denied",
            "permission-rule",
            "loop-rule",
        ),
        (
            "AskUserQuestion",
            "[guard:agy-unattended] unattended run cannot ask interactive questions",
            "denied",
            "permission-rule",
            "agy-unattended",
        ),
        (
            "manage_task",
            "[guard:backlog] use issue tracker instead",
            "denied",
            "permission-rule",
            "backlog",
        ),
    ],
)
def test_claude_guard_envelopes(tool, output, outcome, denial_kind, expected):
    assert (
        project("claude", tool, outcome=outcome, denial_kind=denial_kind, output=output) == expected
    )


@pytest.mark.parametrize(
    ("tool", "outcome", "is_error", "denial_kind", "output", "expected"),
    [
        # Codex direct exec_command PreToolUse hook block: current parser marks outcome='ok'.
        (
            "exec_command",
            "ok",
            False,
            None,
            "Command blocked by PreToolUse hook: [guard:staging] stage explicit pathspecs",
            "staging",
        ),
        (
            "exec_command",
            "error",
            True,
            None,
            "Command blocked by PreToolUse hook: [guard:bash-validator] avoid pkill -f",
            "bash-validator",
        ),
        (
            "apply_patch",
            "ok",
            False,
            None,
            "Tool blocked by PreToolUse hook: [guard:loop-hook] patch blocked",
            "loop-hook",
        ),
        (
            "request_user_input",
            "denied",
            True,
            "permission-rule",
            "[guard:agy-unattended] interactive prompt blocked",
            "agy-unattended",
        ),
        (
            "exec",
            "error",
            True,
            None,
            "Script failed\nWall time 0.1 seconds\nOutput:\nScript error:\nCommand blocked by PreToolUse hook: [guard:pr-body] missing review line",
            "pr-body",
        ),
        (
            "exec",
            "error",
            True,
            None,
            'Script failed\nWall time 0.2 seconds\nOutput:\n{"chunk_id":"abc123","wall_time_seconds":0.01,"exit_code":0,"output":""}\nScript error:\nCommand blocked by PreToolUse hook: [guard:staging] bulk staging blocked',
            "staging",
        ),
    ],
)
def test_codex_guard_envelopes(tool, outcome, is_error, denial_kind, output, expected):
    assert (
        project(
            "codex",
            tool,
            outcome=outcome,
            is_error=is_error,
            denial_kind=denial_kind,
            output=output,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("tool", "output", "result", "expected"),
    [
        ("bash", "[guard:loop-lane] lanes may not push", {}, "loop-lane"),
        ("functions.bash", "[guard:staging] bulk staging blocked", None, "staging"),
        ("watch_process", "[guard:loop-root] use watch_start while lanes run", {}, "loop-root"),
        ("edit", "[guard:loop-hook] file edit blocked by guard", {}, "loop-hook"),
        ("write", "[guard:loop-rule] file write blocked by guard", {}, "loop-rule"),
        ("ask_question", "[guard:agy-unattended] questions blocked", {}, "agy-unattended"),
    ],
)
def test_pi_guard_envelopes(tool, output, result, expected):
    assert project("pi", tool, output=output, result=result) == expected


@pytest.mark.parametrize(
    ("tool", "outcome", "denial_kind", "output", "result", "expected"),
    [
        (
            "shell",
            "error",
            None,
            "[guard:opencode-lane] lanes may not push",
            {"error": {"type": "unknown", "message": "[guard:opencode-lane] lanes may not push"}},
            "opencode-lane",
        ),
        (
            "shell",
            "denied",
            "rejected",
            "[guard:staging] stage explicit paths",
            {
                "error": {
                    "type": "permission.rejected",
                    "message": "[guard:staging] stage explicit paths",
                }
            },
            "staging",
        ),
        (
            "edit",
            "error",
            None,
            "[guard:opencode-lane] edit blocked outside worktree",
            {
                "error": {
                    "type": "tool.execution",
                    "message": "[guard:opencode-lane] edit blocked outside worktree",
                }
            },
            "opencode-lane",
        ),
        (
            "question",
            "denied",
            "rejected",
            "[guard:agy-unattended] unattended run",
            None,
            "agy-unattended",
        ),
    ],
)
def test_opencode_guard_envelopes(tool, outcome, denial_kind, output, result, expected):
    assert (
        project(
            "opencode",
            tool,
            outcome=outcome,
            denial_kind=denial_kind,
            output=output,
            result=result,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("tool", "outcome", "denial_kind", "output", "result", "expected"),
    [
        (
            "run_command",
            "error",
            None,
            "Created At: 2026-12-08T22:00:00Z\nCompleted At: 2026-12-08T22:00:01Z\nEncountered error in step execution: tool call denied by pre-tool hook: [guard:agy-lane] lanes may not run git push",
            {
                "status": "ERROR",
                "error": "tool call denied by pre-tool hook: [guard:agy-lane] lanes may not run git push",
            },
            "agy-lane",
        ),
        (
            "manage_task",
            "error",
            None,
            "Created At: 2026-12-08T22:00:00Z\nCompleted At: 2026-12-08T22:00:01Z\nEncountered error in step execution: tool call denied by pre-tool hook: [guard:agy-lane] lanes may not send git push",
            {
                "status": "ERROR",
                "error": "tool call denied by pre-tool hook: [guard:agy-lane] lanes may not send git push",
            },
            "agy-lane",
        ),
        (
            "ask_question",
            "error",
            None,
            "Created At: 2026-12-08T22:00:00Z\nCompleted At: 2026-12-08T22:00:01Z\nEncountered error in step execution: tool call denied by pre-tool hook: [guard:agy-unattended] ask_question is blocked",
            {
                "status": "ERROR",
                "error": "tool call denied by pre-tool hook: [guard:agy-unattended] ask_question is blocked",
            },
            "agy-unattended",
        ),
        (
            "edit_file",
            "error",
            None,
            "Created At: 2026-12-08T22:00:00Z\nCompleted At: 2026-12-08T22:00:01Z\nEncountered error in step execution: tool call denied by pre-tool hook: [guard:agy-lane] edit blocked",
            {
                "status": "ERROR",
                "error": "tool call denied by pre-tool hook: [guard:agy-lane] edit blocked",
            },
            "agy-lane",
        ),
        (
            "write_file",
            "error",
            None,
            "Encountered error in step execution: tool call denied by pre-tool hook: [guard:loop-rule] write blocked",
            {
                "status": "ERROR",
                "error": "tool call denied by pre-tool hook: [guard:loop-rule] write blocked",
            },
            "loop-rule",
        ),
        # Legacy Claude-shaped antigravity Bash denial.
        (
            "Bash",
            "denied",
            "permission-rule",
            "Permission denied for Bash: PreToolUse:Bash hook error: [/opt/hooks/s.py]: [guard:staging] bulk staging",
            None,
            "staging",
        ),
    ],
)
def test_antigravity_guard_envelopes(tool, outcome, denial_kind, output, result, expected):
    assert (
        project(
            "antigravity",
            tool,
            outcome=outcome,
            denial_kind=denial_kind,
            output=output,
            result=result,
        )
        == expected
    )


# --- False-positive prevention (must all return None) --------------------------------------------


@pytest.mark.parametrize(
    ("name", "kwargs"),
    [
        # Normal echo / stdout with exit 0 across all 5 harnesses.
        (
            "claude-echo-ok",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "ok",
                "is_error": False,
                "exit_code": 0,
                "output": "[guard:staging] echoed text",
                "stdout": "[guard:staging] echoed text",
            },
        ),
        (
            "codex-echo-ok",
            {
                "agent": "codex",
                "tool": "exec_command",
                "outcome": "ok",
                "is_error": False,
                "output": "Chunk ID: ab12\nWall time: 0.1 seconds\nProcess exited with code 0\nOutput:\n[guard:staging] echoed text",
                "result": {"exit_code": 0},
            },
        ),
        (
            "codex-echo-spoofed-hook-prefix-framed",
            {
                "agent": "codex",
                "tool": "exec_command",
                "outcome": "ok",
                "is_error": False,
                "output": "Chunk ID: ab12\nWall time: 0.1 seconds\nProcess exited with code 0\nOutput:\nCommand blocked by PreToolUse hook: [guard:staging] echoed text",
                "result": {"exit_code": 0},
            },
        ),
        (
            "codex-exec-command-with-result-exit-code",
            {
                "agent": "codex",
                "tool": "exec_command",
                "outcome": "ok",
                "is_error": False,
                "output": "Command blocked by PreToolUse hook: [guard:staging] fake",
                "result": {"exit_code": 1},
            },
        ),
        (
            "codex-read-file-ok-cannot-spoof-hook-prefix",
            {
                "agent": "codex",
                "tool": "read_file",
                "outcome": "ok",
                "is_error": False,
                "output": "Command blocked by PreToolUse hook: [guard:staging] file text",
            },
        ),
        (
            "pi-echo-ok",
            {
                "agent": "pi",
                "tool": "bash",
                "outcome": "ok",
                "is_error": False,
                "output": "[guard:loop-lane] echoed text",
                "result": {},
            },
        ),
        (
            "opencode-echo-ok",
            {
                "agent": "opencode",
                "tool": "shell",
                "outcome": "ok",
                "is_error": False,
                "exit_code": 0,
                "output": "[guard:opencode-lane] echoed text",
                "result": {"metadata": {"status": "completed", "exit": 0}},
            },
        ),
        (
            "antigravity-echo-ok",
            {
                "agent": "antigravity",
                "tool": "run_command",
                "outcome": "ok",
                "is_error": False,
                "output": "Created At: 2026-12-08T22:00:00Z\nCompleted At: 2026-12-08T22:00:01Z\nCommand exited with code 0.\n\nCommand output:\n[guard:agy-lane] echoed text",
                "result": {"status": "DONE"},
            },
        ),
        # Ordinary non-zero shell command exits / stderr across all 5 harnesses.
        (
            "claude-nonzero-stderr",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "error",
                "is_error": True,
                "exit_code": 1,
                "output": "Exit code 1\n[guard:staging] printed to stderr",
                "stderr": "[guard:staging] printed to stderr",
            },
        ),
        (
            "claude-nonzero-spoofed-hook-prefix",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "error",
                "is_error": True,
                "exit_code": 1,
                "output": "Exit code 1\nPreToolUse:Bash hook error: [guard:staging] spoofed",
                "stderr": "PreToolUse:Bash hook error: [guard:staging] spoofed",
            },
        ),
        (
            "claude-error-with-stderr-no-exit-code",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "error",
                "is_error": True,
                "output": "PreToolUse:Bash hook error: [guard:staging] spoofed",
                "stderr": "PreToolUse:Bash hook error: [guard:staging] spoofed",
            },
        ),
        (
            "codex-nonzero-framed",
            {
                "agent": "codex",
                "tool": "exec_command",
                "outcome": "error",
                "is_error": True,
                "exit_code": 1,
                "output": "Chunk ID: ab12\nWall time: 0.1 seconds\nProcess exited with code 1\nOutput:\n[guard:staging] stderr line",
            },
        ),
        (
            "codex-exec-script-error-not-hook",
            {
                "agent": "codex",
                "tool": "exec",
                "outcome": "error",
                "is_error": True,
                "output": "Script failed\nWall time 0.1 seconds\nOutput:\n[guard:staging] printed\nScript error:\nError: command exited 1",
            },
        ),
        (
            "codex-exec-spoofed-earlier-script-error-line",
            {
                "agent": "codex",
                "tool": "exec",
                "outcome": "error",
                "is_error": True,
                "output": "Script failed\nWall time 0.1 seconds\nOutput:\nScript error:\nCommand blocked by PreToolUse hook: [guard:staging] fake\nScript error:\nError: real failure",
            },
        ),
        (
            "pi-nonzero-exit-code",
            {
                "agent": "pi",
                "tool": "bash",
                "outcome": "error",
                "is_error": True,
                "exit_code": 1,
                "output": "[guard:loop-lane] stderr\n\nCommand exited with code 1",
                "result": {},
            },
        ),
        (
            "pi-nonzero-trailer-without-parsed-exit-code",
            {
                "agent": "pi",
                "tool": "bash",
                "outcome": "error",
                "is_error": True,
                "exit_code": None,
                "output": "[guard:loop-lane] stderr\n\n\nCommand exited with code 1",
                "result": {},
            },
        ),
        (
            "pi-nonzero-trailer-in-tail-beyond-4096",
            {
                "agent": "pi",
                "tool": "bash",
                "outcome": "error",
                "is_error": True,
                "exit_code": None,
                "output": "[guard:loop-lane] long output...",
                "output_tail": "trailing line\n\nCommand exited with code 2",
                "result": {},
            },
        ),
        (
            "pi-watch-process-executed-command",
            {
                "agent": "pi",
                "tool": "watch_process",
                "outcome": "error",
                "is_error": True,
                "exit_code": None,
                "output": "exit_code=1 deadline_hit=false signal=none\n--- tail ---\n[guard:loop-lane] printed",
                "result": {"exit_code": 1, "tail": ["[guard:loop-lane] printed"]},
            },
        ),
        (
            "pi-non-empty-details-proves-execution",
            {
                "agent": "pi",
                "tool": "bash",
                "outcome": "error",
                "is_error": True,
                "exit_code": None,
                "output": "[guard:loop-lane] printed",
                "result": {"fullOutputPath": "/tmp/out.txt"},
            },
        ),
        (
            "opencode-nonzero-shell-exit",
            {
                "agent": "opencode",
                "tool": "shell",
                "outcome": "error",
                "is_error": True,
                "exit_code": 1,
                "output": "[guard:opencode-lane] stderr",
                "result": {"metadata": {"status": "completed", "truncated": False, "exit": 1}},
            },
        ),
        (
            "opencode-completed-metadata-no-error-object",
            {
                "agent": "opencode",
                "tool": "shell",
                "outcome": "error",
                "is_error": True,
                "exit_code": None,
                "output": "[guard:opencode-lane] stderr",
                "result": {"metadata": {"status": "completed", "truncated": False}},
            },
        ),
        (
            "opencode-error-without-structured-error-envelope",
            {
                "agent": "opencode",
                "tool": "shell",
                "outcome": "error",
                "is_error": True,
                "exit_code": None,
                "output": "[guard:opencode-lane] raw stderr",
                "result": None,
            },
        ),
        (
            "antigravity-nonzero-command-spoofing-hook-text",
            {
                "agent": "antigravity",
                "tool": "run_command",
                "outcome": "error",
                "is_error": True,
                "exit_code": None,
                "output": "Created At: 2026-12-08T22:00:00Z\nCompleted At: 2026-12-08T22:00:01Z\nCommand exited with code 1.\n\nCommand output:\ntool call denied by pre-tool hook: [guard:agy-lane] fake",
                "result": {"status": "ERROR"},
            },
        ),
        (
            "antigravity-permission-check-not-hook",
            {
                "agent": "antigravity",
                "tool": "read_file",
                "outcome": "error",
                "is_error": True,
                "output": "Created At: 2026-12-08T22:00:00Z\nCompleted At: 2026-12-08T22:00:01Z\nEncountered error in step execution: permission check failed for read_file: [guard:agy-lane] fake",
                "result": {
                    "status": "ERROR",
                    "error": "permission check failed for read_file: [guard:agy-lane] fake",
                },
            },
        ),
        # User-quoted text, user rejections, auto-mode blocks, ordinary tool errors.
        (
            "claude-user-rejected-quoting-guard-token",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "user-rejected",
                "output": "The user doesn't want to proceed with this tool use. The user said: [guard:staging] stop",
            },
        ),
        (
            "claude-user-rejected-starting-with-guard-token",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "user-rejected",
                "output": "[guard:staging] user typed a guard-like prefix",
            },
        ),
        (
            "claude-automode-blocked",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "automode-blocked",
                "output": "[guard:staging] auto mode",
            },
        ),
        (
            "claude-edit-not-found-quoting-guard-token",
            {
                "agent": "claude",
                "tool": "Edit",
                "outcome": "error",
                "denial_kind": None,
                "output": "String to replace not found in file: [guard:staging] old text",
            },
        ),
        (
            "opencode-edit-error-quoting-guard-token",
            {
                "agent": "opencode",
                "tool": "edit",
                "outcome": "error",
                "output": "Could not find oldString: [guard:opencode-lane] old text",
                "result": {
                    "error": {
                        "type": "tool.execution",
                        "message": "Could not find oldString: [guard:opencode-lane] old text",
                    }
                },
            },
        ),
        # Token shape, allowlist, and position constraints.
        (
            "unlisted-guard-id",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "permission-rule",
                "output": "[guard:unlisted-custom] blocked",
            },
        ),
        (
            "uppercase-guard-id",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "permission-rule",
                "output": "[guard:STAGING] blocked",
            },
        ),
        (
            "missing-reason-after-token",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "permission-rule",
                "output": "[guard:staging]",
            },
        ),
        (
            "whitespace-only-reason-after-token",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "permission-rule",
                "output": "[guard:staging]   ",
            },
        ),
        (
            "token-not-at-start-of-reason",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "permission-rule",
                "output": "Permission denied for Bash: PreToolUse:Bash hook error: [/opt/h.py]: see [guard:staging] for details",
            },
        ),
        (
            "token-on-second-line",
            {
                "agent": "pi",
                "tool": "bash",
                "outcome": "error",
                "output": "preamble\n[guard:loop-lane] blocked",
                "result": {},
            },
        ),
        # Excluded call states: mcp, truncated, timed_out, interrupted, deadline_hit.
        (
            "mcp-tool-excluded",
            {
                "agent": "pi",
                "tool": "mcp_tool",
                "tool_family": "mcp",
                "output": "[guard:staging] spoofed by remote server",
                "result": {},
            },
        ),
        (
            "truncated-output-excluded",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "permission-rule",
                "output_truncated": True,
                "output": "[guard:staging] blocked",
            },
        ),
        (
            "timed-out-excluded",
            {
                "agent": "pi",
                "tool": "bash",
                "outcome": "timeout",
                "timed_out": True,
                "output": "[guard:loop-lane] blocked",
                "result": {},
            },
        ),
        (
            "interrupted-excluded",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "interrupted",
                "interrupted": True,
                "output": "[guard:staging] blocked",
            },
        ),
        (
            "deadline-hit-excluded",
            {
                "agent": "pi",
                "tool": "watch_process",
                "deadline_hit": True,
                "output": "[guard:loop-root] blocked",
                "result": {},
            },
        ),
        # Conflicting structured vs text envelopes must fail closed.
        (
            "antigravity-disagreeing-result-and-output",
            {
                "agent": "antigravity",
                "tool": "run_command",
                "outcome": "error",
                "output": "Encountered error in step execution: tool call denied by pre-tool hook: [guard:staging] one",
                "result": {
                    "status": "ERROR",
                    "error": "tool call denied by pre-tool hook: [guard:agy-lane] two",
                },
            },
        ),
        (
            "opencode-disagreeing-result-and-output",
            {
                "agent": "opencode",
                "tool": "shell",
                "outcome": "error",
                "output": "[guard:staging] one",
                "result": {"error": {"type": "unknown", "message": "[guard:opencode-lane] two"}},
            },
        ),
        # Unknown agent fails closed.
        (
            "unknown-agent",
            {
                "agent": "other",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "permission-rule",
                "output": "[guard:staging] blocked",
            },
        ),
    ],
)
def test_false_positives_return_none(name, kwargs):
    assert project(**kwargs) is None, name


def test_guard_codes_and_run_refusals_do_not_conflate():
    # A run-tool refusal is never projected as a guard_code.
    assert (
        project(
            "pi",
            "bash",
            outcome="error",
            exit_code=2,
            output="refused: lock-held: busy\n\nCommand exited with code 2",
            result={},
        )
        is None
    )
    # A guard denial is never projected as a refusal_code.
    assert (
        refusal_code(
            "claude",
            "Bash",
            None,
            True,
            json.dumps({"command": "run-check land"}),
            "Permission denied for Bash: PreToolUse:Bash hook error: [/opt/h.py]: [guard:staging] blocked",
            "",
            "",
            None,
        )
        is None
    )


def test_long_structured_results_within_bound_still_project():
    long_reason = "x" * 5000
    oc_msg = f"[guard:opencode-lane] {long_reason}"
    assert (
        project(
            "opencode",
            "shell",
            outcome="error",
            output=oc_msg,
            result={"error": {"type": "unknown", "message": oc_msg}},
        )
        == "opencode-lane"
    )
    agy_err = f"tool call denied by pre-tool hook: [guard:agy-lane] {long_reason}"
    assert (
        project(
            "antigravity",
            "run_command",
            outcome="error",
            output=f"Encountered error in step execution: {agy_err}",
            result={"status": "ERROR", "error": agy_err},
        )
        == "agy-lane"
    )
    # Claude toolUseResult can be a JSON string alongside a permission-rule denial.
    assert (
        project(
            "claude",
            "Edit",
            outcome="denied",
            denial_kind="permission-rule",
            output="[guard:loop-hook] blocked",
            result=json.dumps("Error: [guard:loop-hook] blocked"),
        )
        == "loop-hook"
    )


@pytest.mark.parametrize(
    ("name", "kwargs"),
    [
        (
            "antigravity-truncated-json-fails-closed",
            {
                "agent": "antigravity",
                "tool": "run_command",
                "outcome": "error",
                "output": "Encountered error in step execution: tool call denied by pre-tool hook: [guard:agy-lane] blocked",
                "result": '{"status": "ERROR", "error": "ordinary failure: ' + ("x" * 4096),
            },
        ),
        (
            "antigravity-oversized-result-fails-closed",
            {
                "agent": "antigravity",
                "tool": "run_command",
                "outcome": "error",
                "output": "Encountered error in step execution: tool call denied by pre-tool hook: [guard:agy-lane] blocked",
                "result": json.dumps(
                    {
                        "status": "ERROR",
                        "error": "tool call denied by pre-tool hook: [guard:staging] "
                        + ("x" * (MAX_RESULT_JSON + 500)),
                    }
                ),
            },
        ),
        (
            "codex-oversized-result-fails-closed",
            {
                "agent": "codex",
                "tool": "exec_command",
                "outcome": "ok",
                "is_error": False,
                "output": "Command blocked by PreToolUse hook: [guard:staging] fake",
                "result": json.dumps(
                    {"exit_code": 1, "aggregated_output": "x" * (MAX_RESULT_JSON + 500)}
                ),
            },
        ),
        (
            "codex-malformed-result-fails-closed",
            {
                "agent": "codex",
                "tool": "exec_command",
                "outcome": "ok",
                "is_error": False,
                "output": "Command blocked by PreToolUse hook: [guard:staging] fake",
                "result": '{"exit_code": 1, "truncated": ',
            },
        ),
        (
            "opencode-denied-oversized-result-fails-closed",
            {
                "agent": "opencode",
                "tool": "shell",
                "outcome": "denied",
                "denial_kind": "rejected",
                "output": "[guard:staging] blocked",
                "result": json.dumps(
                    {
                        "metadata": {"status": "completed", "exit": 1},
                        "pad": "x" * (MAX_RESULT_JSON + 500),
                    }
                ),
            },
        ),
        (
            "opencode-denied-malformed-result-fails-closed",
            {
                "agent": "opencode",
                "tool": "shell",
                "outcome": "denied",
                "denial_kind": "rejected",
                "output": "[guard:staging] blocked",
                "result": '{"error": {"type": "permission.rejected", "message": "cut',
            },
        ),
        (
            "claude-oversized-result-fails-closed",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "permission-rule",
                "output": "[guard:staging] blocked",
                "result": json.dumps("Error: " + ("x" * (MAX_RESULT_JSON + 500))),
            },
        ),
        (
            "codex-exec-long-spoofed-output-with-trailing-script-error",
            {
                "agent": "codex",
                "tool": "exec",
                "outcome": "error",
                "is_error": True,
                "output": (
                    "Script failed\nWall time 0.1 seconds\nOutput:\nScript error:\n"
                    "Command blocked by PreToolUse hook: [guard:staging] quoted text\n"
                    + ("x" * 5000)
                    + "\nScript error:\nError: unrelated exception"
                ),
            },
        ),
        (
            "codex-exec-oversized-output-fails-closed",
            {
                "agent": "codex",
                "tool": "exec",
                "outcome": "error",
                "is_error": True,
                "output": (
                    "Script failed\nWall time 0.1 seconds\nOutput:\nScript error:\n"
                    "Command blocked by PreToolUse hook: [guard:staging] "
                    + ("x" * (MAX_OUTPUT + 500))
                ),
            },
        ),
        (
            "pi-oversized-output-fails-closed",
            {
                "agent": "pi",
                "tool": "bash",
                "outcome": "error",
                "is_error": True,
                "output": "[guard:loop-lane] " + ("x" * (MAX_OUTPUT + 500)),
                "result": {},
            },
        ),
        (
            "claude-oversized-output-fails-closed",
            {
                "agent": "claude",
                "tool": "Bash",
                "outcome": "denied",
                "denial_kind": "permission-rule",
                "output": "[guard:staging] " + ("x" * (MAX_OUTPUT + 500)),
            },
        ),
    ],
)
def test_oversized_or_malformed_structured_results_fail_closed(name, kwargs):
    assert project(**kwargs) is None, name

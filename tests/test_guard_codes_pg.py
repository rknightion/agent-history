"""End-to-end guard_code projection and migration 073 backfill against a disposable catalogue."""

import json
from datetime import UTC, datetime, timedelta
from importlib import resources

import antigravity_raw as ag
import opencode_native as oc
import pytest
from efficiency_transcripts import (
    claude_result,
    claude_tool,
    codex,
    codex_meta,
    exec_fn,
    exited,
    fn_out,
)
from test_loop_identity_pg import TEST_DB, clean, conn  # noqa: F401 - disposable catalogue fixtures
from test_loop_links_pg import ROOT, header, write
from test_loop_run_dialect_pg import stamp
from test_run_refusal_pg import CLAUDE_ROOT, CODEX_ROOT, index, pi_pair

from agent_history import load

pytestmark = pytest.mark.skipif(
    TEST_DB != "agent_history_test", reason="exact disposable catalogue required"
)

T0 = datetime(2026, 12, 2, 17, 13, 57, tzinfo=UTC)


def guard_codes(db):
    return dict(db.execute("SELECT call_uid, guard_code FROM ah.tool_call"))


def refusal_codes(db):
    return dict(db.execute("SELECT call_uid, refusal_code FROM ah.tool_call"))


def test_claude_denied_guard_and_false_positive_isolation(clean, tmp_path):  # noqa: F811
    ts = T0.timestamp()
    lines = [
        # Denied Bash PreToolUse hook with permission-rule denial_kind -> projected.
        claude_tool(ts, "m1", "hook-bash", "Bash", {"command": "git add -A"}),
        claude_result(
            ts + 1,
            "hook-bash",
            "Permission denied for Bash: PreToolUse:Bash hook error: [/opt/hooks/staging.py]: [guard:staging] stage explicit paths",
            is_error=True,
            toolDenialKind="permission-rule",
        ),
        # Denied Edit PreToolUse JSON decision -> projected.
        claude_tool(ts + 2, "m2", "hook-edit", "Edit", {"file_path": "/tmp/a.py"}),
        claude_result(
            ts + 3,
            "hook-edit",
            "[guard:loop-hook] edit blocked outside allowed worktree",
            is_error=True,
            toolDenialKind="permission-rule",
        ),
        # Denied AskUserQuestion -> projected.
        claude_tool(ts + 4, "m3", "hook-ask", "AskUserQuestion", {"question": "Proceed?"}),
        claude_result(
            ts + 5,
            "hook-ask",
            "[guard:agy-unattended] unattended run cannot ask interactive questions",
            is_error=True,
            toolDenialKind="permission-rule",
        ),
        # Ordinary non-zero Bash printing [guard:staging] -> must stay NULL.
        claude_tool(
            ts + 6, "m4", "stderr-fake", "Bash", {"command": "echo '[guard:staging] x' >&2; exit 1"}
        ),
        claude_result(
            ts + 7,
            "stderr-fake",
            "Exit code 1\n[guard:staging] x",
            is_error=True,
            toolUseResult={"stdout": "", "stderr": "[guard:staging] x", "interrupted": False},
        ),
        # User rejection quoting [guard:staging] -> must stay NULL.
        claude_tool(ts + 8, "m5", "user-reject", "Bash", {"command": "git status"}),
        claude_result(
            ts + 9,
            "user-reject",
            "The user doesn't want to proceed with this tool use. Reason: [guard:staging] stop",
            is_error=True,
            toolDenialKind="user-rejected",
            toolUseResult="User rejected tool use",
        ),
    ]
    folder = tmp_path / "projects" / "synthetic"
    folder.mkdir(parents=True)
    (folder / f"{CLAUDE_ROOT}.jsonl").write_text(
        "".join(
            json.dumps(json.loads(line) | {"sessionId": CLAUDE_ROOT, "uuid": f"claude-g-{n}"})
            + "\n"
            for n, line in enumerate(lines)
        )
    )
    index(clean, **{"claude-native": tmp_path})
    assert guard_codes(clean) == {
        "hook-bash": "staging",
        "hook-edit": "loop-hook",
        "hook-ask": "agy-unattended",
        "stderr-fake": None,
        "user-reject": None,
    }
    # Guard denials never bleed into refusal_code.
    assert refusal_codes(clean) == dict.fromkeys(
        ["hook-bash", "hook-edit", "hook-ask", "stderr-fake", "user-reject"]
    )

    # Trigger invalidation: updating output_text or deleting tool_io clears guard_code.
    clean.execute("UPDATE ah.tool_io SET output_text='unrelated error' WHERE io_uid='hook-bash'")
    load.post_passes(clean)
    assert guard_codes(clean)["hook-bash"] is None
    clean.execute("DELETE FROM ah.tool_io WHERE io_uid='hook-edit'")
    load.post_passes(clean)
    assert guard_codes(clean)["hook-edit"] is None


def test_codex_pi_opencode_antigravity_end_to_end(clean, tmp_path):  # noqa: F811
    ts = T0.timestamp()
    # 1. Codex: direct exec_command PreToolUse block vs framed echo.
    codex_dir = tmp_path / "codex"
    (codex_dir / "sessions").mkdir(parents=True)
    (codex_dir / "sessions" / f"rollout-{CODEX_ROOT}.jsonl").write_text(
        codex_meta(ts, CODEX_ROOT)
        + exec_fn(ts, "codex-guard", "git add -A")
        + fn_out(
            ts + 1,
            "codex-guard",
            "Command blocked by PreToolUse hook: [guard:staging] stage explicit paths",
        )
        + exec_fn(ts + 2, "codex-echo", "echo '[guard:staging] fake'")
        + fn_out(ts + 3, "codex-echo", exited(0, "[guard:staging] fake"))
        + exec_fn(ts + 4, "codex-fail", "echo '[guard:staging] fake' >&2; exit 1")
        + fn_out(ts + 5, "codex-fail", exited(1, "[guard:staging] fake"))
    )

    # 2. pi: extension block vs executed bash non-zero.
    pi_dir = tmp_path / "pi"
    pi_records = [stamp(header(ROOT), T0 - timedelta(minutes=1))]
    pi_records.extend(
        pi_pair(
            "pi-guard",
            "bash",
            {"command": "git push"},
            "[guard:loop-lane] lanes may not push",
            error=True,
            details={},
        )
    )
    pi_records.extend(
        pi_pair(
            "pi-exec-fail",
            "bash",
            {"command": "echo '[guard:loop-lane] fake' >&2; exit 1"},
            "[guard:loop-lane] fake\n\nCommand exited with code 1",
            error=True,
            details={},
        )
    )
    write(pi_dir / "sessions" / "synthetic" / "root.jsonl", pi_records)

    # 3. OpenCode: plugin error & permission.rejected vs executed shell exit 1.
    oc_dir = tmp_path / "opencode"
    oc_ts = int(T0.timestamp() * 1000)
    parts = [
        oc.tool(
            0,
            "oc-plugin",
            "shell",
            oc_ts,
            status="error",
            input={"command": "git push"},
            text=None,
            error={"type": "unknown", "message": "[guard:opencode-lane] lanes may not push"},
        ),
        oc.tool(
            1,
            "oc-denied",
            "edit",
            oc_ts + 1000,
            status="error",
            input={"filePath": "/tmp/a.py"},
            text=None,
            error={
                "type": "permission.rejected",
                "message": "[guard:loop-rule] edit rejected by guard",
            },
        ),
        oc.tool(
            2,
            "oc-exec-fail",
            "shell",
            oc_ts + 2000,
            status="completed",
            input={"command": "echo '[guard:opencode-lane] fake' >&2; exit 1"},
            text="[guard:opencode-lane] fake",
            metadata={"status": "completed", "exit": 1},
        ),
    ]
    write(
        oc_dir / "projects" / oc.PROJECT / f"{oc.ROOT}.v2.jsonl",
        [oc.session(oc.ROOT, oc_ts), oc.assistant(oc.ROOT, "oc-msg", oc_ts, parts)],
    )

    # 4. Antigravity: run_command, manage_task, ask_question, edit_file pre-tool hook denials
    # vs executed run_command printing the hook string.
    agy_dir = tmp_path / "antigravity"
    agy_step_ts = T0.isoformat().replace("+00:00", "Z")
    ag.write(
        agy_dir,
        ag.ROOT,
        [
            ag.step(
                ag.ROOT, 0, "USER_INPUT", "USER_EXPLICIT", content="go", created_at=agy_step_ts
            ),
            ag.planner(
                ag.ROOT,
                1,
                [{"name": "run_command", "args": {"CommandLine": "git push", "Cwd": ag.CWD}}],
                created_at=agy_step_ts,
            ),
            ag.result(
                ag.ROOT,
                2,
                "Created At: 2026-12-02T17:13:57Z\nCompleted At: 2026-12-02T17:13:58Z\nEncountered error in step execution: tool call denied by pre-tool hook: [guard:agy-lane] lanes may not push",
                status="ERROR",
                error="tool call denied by pre-tool hook: [guard:agy-lane] lanes may not push",
                created_at=agy_step_ts,
            ),
            ag.planner(
                ag.ROOT,
                3,
                [{"name": "manage_task", "args": {"Action": "send_input", "Input": "git push"}}],
                created_at=agy_step_ts,
            ),
            ag.result(
                ag.ROOT,
                4,
                "Encountered error in step execution: tool call denied by pre-tool hook: [guard:agy-lane] manage_task blocked",
                status="ERROR",
                error="tool call denied by pre-tool hook: [guard:agy-lane] manage_task blocked",
                created_at=agy_step_ts,
            ),
            ag.planner(
                ag.ROOT,
                5,
                [{"name": "ask_question", "args": {"question": "Continue?"}}],
                created_at=agy_step_ts,
            ),
            ag.result(
                ag.ROOT,
                6,
                "Encountered error in step execution: tool call denied by pre-tool hook: [guard:agy-unattended] unattended run",
                status="ERROR",
                error="tool call denied by pre-tool hook: [guard:agy-unattended] unattended run",
                created_at=agy_step_ts,
            ),
            ag.planner(
                ag.ROOT,
                7,
                [{"name": "run_command", "args": {"CommandLine": "echo fake", "Cwd": ag.CWD}}],
                created_at=agy_step_ts,
            ),
            ag.result(
                ag.ROOT,
                8,
                "Created At: 2026-12-02T17:13:57Z\nCompleted At: 2026-12-02T17:13:58Z\nCommand exited with code 0.\n\nCommand output:\ntool call denied by pre-tool hook: [guard:agy-lane] fake",
                status="DONE",
                created_at=agy_step_ts,
            ),
        ],
    )

    index(
        clean,
        **{
            "codex-native": codex_dir,
            "pi-native": pi_dir,
            "opencode-native": oc_dir,
            ag.NAMESPACE: agy_dir / ag.NAMESPACE,
        },
    )

    assert guard_codes(clean) == {
        "codex-guard": "staging",
        "codex-echo": None,
        "codex-fail": None,
        "pi-guard": "loop-lane",
        "pi-exec-fail": None,
        "oc-plugin": "opencode-lane",
        "oc-denied": "loop-rule",
        "oc-exec-fail": None,
        f"{ag.ROOT}:1:0": "agy-lane",
        f"{ag.ROOT}:3:0": "agy-lane",
        f"{ag.ROOT}:5:0": "agy-unattended",
        f"{ag.ROOT}:7:0": None,
    }

    # Updating result_json on an Antigravity call triggers guard_code recomputation.
    clean.execute(
        "UPDATE ah.tool_io SET result_json = %s, output_text = %s WHERE io_uid = %s",
        (
            json.dumps({"status": "ERROR", "error": "ordinary failure"}),
            "Encountered error in step execution: ordinary failure",
            f"{ag.ROOT}:5:0",
        ),
    )
    load.post_passes(clean)
    assert guard_codes(clean)[f"{ag.ROOT}:5:0"] is None


def test_migration_073_backfills_new_refusal_codes_and_guard_codes(clean, tmp_path):  # noqa: F811
    pi_dir = tmp_path / "pi"
    codex_dir = tmp_path / "codex"
    records = [stamp(header(ROOT), T0 - timedelta(minutes=1))]
    records.extend(
        pi_pair(
            "new-refusal",
            "bash",
            {"command": "run-check return --run /x"},
            "refused: return-invalid: missing fields\n\nCommand exited with code 1",
            error=True,
        )
    )
    records.extend(
        pi_pair(
            "new-coord-refusal",
            "bash",
            {"command": "run-coordinator claim --run /x"},
            "refused: at-ceiling: 4 lanes active\n\nCommand exited with code 1",
            error=True,
        )
    )
    records.extend(
        pi_pair(
            "pi-guard-backfill",
            "bash",
            {"command": "git push"},
            "[guard:loop-lane] lanes may not push",
            error=True,
            details={},
        )
    )
    write(pi_dir / "sessions" / "synthetic" / "root.jsonl", records)

    ts = T0.timestamp()
    (codex_dir / "sessions").mkdir(parents=True)
    (codex_dir / "sessions" / f"rollout-{CODEX_ROOT}.jsonl").write_text(
        codex_meta(ts, CODEX_ROOT)
        + exec_fn(ts, "codex-guard-backfill", "git add -A")
        + fn_out(
            ts + 1,
            "codex-guard-backfill",
            "Command blocked by PreToolUse hook: [guard:staging] stage explicit paths",
        )
    )

    index(clean, **{"pi-native": pi_dir, "codex-native": codex_dir})
    assert refusal_codes(clean)["new-refusal"] == "return-invalid"
    assert refusal_codes(clean)["new-coord-refusal"] == "at-ceiling"
    assert guard_codes(clean)["pi-guard-backfill"] == "loop-lane"
    assert guard_codes(clean)["codex-guard-backfill"] == "staging"

    # Simulate rows indexed before migration 073 ran: NULL projected columns and empty queue.
    clean.execute("UPDATE ah.tool_call SET refusal_code = NULL, guard_code = NULL")
    clean.execute("DELETE FROM ah.error_classification_pending")

    migration = (
        resources.files("agent_history")
        .joinpath("sql/migrations/073_run_refusal_and_guard_code.sql")
        .read_text()
    )
    # Run the three backfill INSERT statements from migration 073 directly (DDL is already applied).
    backfill_sql = migration[migration.index("-- Requeue still-uncoded") :]
    clean.execute(backfill_sql)

    queued = {
        uid
        for (uid,) in clean.execute(
            "SELECT c.call_uid FROM ah.error_classification_pending q"
            " JOIN ah.tool_call c ON q.row_type = 1 AND c.id = q.row_id"
        )
    }
    assert queued == {
        "new-refusal",
        "new-coord-refusal",
        "pi-guard-backfill",
        "codex-guard-backfill",
    }

    load.post_passes(clean)
    assert refusal_codes(clean)["new-refusal"] == "return-invalid"
    assert refusal_codes(clean)["new-coord-refusal"] == "at-ceiling"
    assert guard_codes(clean)["pi-guard-backfill"] == "loop-lane"
    assert guard_codes(clean)["codex-guard-backfill"] == "staging"


def test_long_and_oversized_structured_results_through_sql_projection(clean, tmp_path):  # noqa: F811
    oc_dir = tmp_path / "opencode"
    oc_ts = int(T0.timestamp() * 1000)
    long_reason = "x" * 5000
    oc_long_msg = f"[guard:opencode-lane] {long_reason}"
    oc_parts = [
        oc.tool(
            0,
            "oc-long-error",
            "shell",
            oc_ts,
            status="error",
            input={"command": "git push"},
            text=None,
            error={"type": "unknown", "message": oc_long_msg},
        ),
    ]
    write(
        oc_dir / "projects" / oc.PROJECT / f"{oc.ROOT}.v2.jsonl",
        [oc.session(oc.ROOT, oc_ts), oc.assistant(oc.ROOT, "oc-long-msg", oc_ts, oc_parts)],
    )

    agy_dir = tmp_path / "antigravity"
    agy_step_ts = T0.isoformat().replace("+00:00", "Z")
    agy_long_match = f"tool call denied by pre-tool hook: [guard:agy-lane] {long_reason}"
    ag.write(
        agy_dir,
        ag.ROOT,
        [
            ag.step(
                ag.ROOT, 0, "USER_INPUT", "USER_EXPLICIT", content="go", created_at=agy_step_ts
            ),
            # Long (>4096, <=16384) conflicting structured result must NOT fail open.
            ag.planner(
                ag.ROOT,
                1,
                [{"name": "run_command", "args": {"CommandLine": "git push", "Cwd": ag.CWD}}],
                created_at=agy_step_ts,
            ),
            ag.result(
                ag.ROOT,
                2,
                "Encountered error in step execution: tool call denied by pre-tool hook: [guard:agy-lane] blocked",
                status="ERROR",
                error=f"ordinary failure: {long_reason}",
                created_at=agy_step_ts,
            ),
            # Oversized (>16384) conflicting structured result must fail closed.
            ag.planner(
                ag.ROOT,
                3,
                [{"name": "run_command", "args": {"CommandLine": "git push", "Cwd": ag.CWD}}],
                created_at=agy_step_ts,
            ),
            ag.result(
                ag.ROOT,
                4,
                "Encountered error in step execution: tool call denied by pre-tool hook: [guard:agy-lane] blocked",
                status="ERROR",
                error="tool call denied by pre-tool hook: [guard:staging] " + ("y" * 20000),
                created_at=agy_step_ts,
            ),
            # Long (>4096, <=16384) matching structured result must still project.
            ag.planner(
                ag.ROOT,
                5,
                [{"name": "run_command", "args": {"CommandLine": "git push", "Cwd": ag.CWD}}],
                created_at=agy_step_ts,
            ),
            ag.result(
                ag.ROOT,
                6,
                f"Encountered error in step execution: {agy_long_match}",
                status="ERROR",
                error=agy_long_match,
                created_at=agy_step_ts,
            ),
        ],
    )

    index(clean, **{"opencode-native": oc_dir, ag.NAMESPACE: agy_dir / ag.NAMESPACE})
    assert guard_codes(clean) == {
        "oc-long-error": "opencode-lane",
        f"{ag.ROOT}:1:0": None,
        f"{ag.ROOT}:3:0": None,
        f"{ag.ROOT}:5:0": "agy-lane",
    }


def _codex_exec_call(ts: float, call_id: str, script: str) -> str:
    return codex(
        ts,
        "response_item",
        {
            "type": "custom_tool_call",
            "name": "exec",
            "call_id": call_id,
            "input": script,
        },
    )


def _codex_exec_out(ts: float, call_id: str, output: str) -> str:
    return codex(
        ts,
        "response_item",
        {
            "type": "custom_tool_call_output",
            "call_id": call_id,
            "output": output,
        },
    )


def test_codex_exec_long_and_oversized_output_fail_closed_through_sql_projection(
    clean,  # noqa: F811
    tmp_path,
):
    ts = T0.timestamp()
    codex_dir = tmp_path / "codex"
    (codex_dir / "sessions").mkdir(parents=True)
    long_spoof = (
        "Script failed\nWall time 0.1 seconds\nOutput:\nScript error:\n"
        "Command blocked by PreToolUse hook: [guard:staging] quoted text\n"
        + ("x" * 5000)
        + "\nScript error:\nError: unrelated exception"
    )
    oversized_spoof = (
        "Script failed\nWall time 0.1 seconds\nOutput:\nScript error:\n"
        "Command blocked by PreToolUse hook: [guard:staging] quoted text\n"
        + ("y" * 20000)
        + "\nScript error:\nError: unrelated exception"
    )
    valid_hook = (
        "Script failed\nWall time 0.1 seconds\nOutput:\nScript error:\n"
        "Command blocked by PreToolUse hook: [guard:pr-body] missing review line"
    )
    (codex_dir / "sessions" / f"rollout-{CODEX_ROOT}.jsonl").write_text(
        codex_meta(ts, CODEX_ROOT)
        + _codex_exec_call(ts, "codex-exec-long-spoof", "throw new Error('boom')")
        + _codex_exec_out(ts + 1, "codex-exec-long-spoof", long_spoof)
        + _codex_exec_call(ts + 2, "codex-exec-oversized-spoof", "throw new Error('boom')")
        + _codex_exec_out(ts + 3, "codex-exec-oversized-spoof", oversized_spoof)
        + _codex_exec_call(ts + 4, "codex-exec-valid", "tools.exec_command({cmd: 'gh pr create'})")
        + _codex_exec_out(ts + 5, "codex-exec-valid", valid_hook)
    )
    index(clean, **{"codex-native": codex_dir})
    assert guard_codes(clean) == {
        "codex-exec-long-spoof": None,
        "codex-exec-oversized-spoof": None,
        "codex-exec-valid": "pr-body",
    }

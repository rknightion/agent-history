"""Stable run-tool refusals through real transcript indexing and a disposable catalogue."""

import json
from datetime import UTC, datetime, timedelta
from importlib import resources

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
from test_loop_links_pg import ROOT, assistant, header, message, write
from test_loop_run_dialect_pg import stamp

from agent_history import load

pytestmark = pytest.mark.skipif(
    TEST_DB != "agent_history_test", reason="exact disposable catalogue required"
)

T0 = datetime(2026, 12, 2, 17, 13, 57, tzinfo=UTC)
CLAUDE_ROOT = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
CODEX_ROOT = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
REASON = "synthetic reason with /tmp/example and --sample"
BUSY = f"refused: lock-held: {REASON}"
NO_LEASE = f"refused: no-lease: {REASON}"
NEED_SIGNOFF = f"refused: needs-signed-off: {REASON}"


def index(db, **sources):
    stats = load.refresh(db, sources=sources, textfile=None, log=lambda *_: None)
    assert stats.errors == 0
    db.commit()
    return stats


def codes(db):
    # The test-only slice can run before the column exists, failing on the missing projected values.
    return dict(db.execute("SELECT call_uid, to_jsonb(c)->>'refusal_code' FROM ah.tool_call c"))


def pi_pair(uid, tool, args, out, *, at=T0, error=True, details=None):
    call = {"type": "toolCall", "id": uid, "name": tool, "arguments": args}
    result = {"toolCallId": uid, "toolName": tool, "isError": error}
    if details is not None:
        result["details"] = details
    return [
        stamp(assistant(f"{uid}-call", [call], stopReason="toolUse"), at),
        stamp(
            message(f"{uid}-out", "toolResult", [{"type": "text", "text": out}], **result),
            at + timedelta(seconds=1),
        ),
    ]


def test_pi_combined_first_line_and_null_boundaries(clean, tmp_path):  # noqa: F811
    command = '"/opt/tools/run-drive" status --run "codex/sample checkout" 2>&1'
    cases = {
        "first-combined": ("bash", command, BUSY + "\r\n\nCommand exited with code 2", True, T0),
        "zero": ("bash", command, BUSY, False, T0),
        "legacy-prose": ("bash", command, "refused: another process holds the lock", True, T0),
        "future-code": ("bash", command, "refused: future-code: no mapping", True, T0),
        "other-tool-code": ("bash", command, NO_LEASE, True, T0),
        "later-line": ("bash", command, "diagnostic\n" + BUSY, True, T0),
        "compound": ("bash", "run-drive status; printf something", BUSY, True, T0),
        # pi records no error when a later command succeeds: the first line is the evidence.
        "compound-masked": ("bash", "run-drive status; printf something", BUSY, False, T0),
        "compound-later-line": ("bash", "printf something; run-drive status", BUSY, False, T0),
        "substitution": ("bash", 'run-drive status "$(printf something)"', BUSY, True, T0),
        "unrelated-command": ("bash", "printf run-drive", BUSY, True, T0),
        "unrelated-tool": ("read", command, BUSY, True, T0),
        "pre-rollout": ("bash", command, BUSY, True, T0 - timedelta(milliseconds=1)),
    }
    records = [stamp(header(ROOT), T0 - timedelta(minutes=1))]
    for uid, (tool, cmd, output, error, at) in cases.items():
        records.extend(pi_pair(uid, tool, {"command": cmd}, output, error=error, at=at))
    write(tmp_path / "sessions" / "synthetic" / "root.jsonl", records)
    index(clean, **{"pi-native": tmp_path})
    assert codes(clean) == dict.fromkeys(cases) | {
        "first-combined": "lock-held",
        "compound": "lock-held",
        "compound-masked": "lock-held",
    }
    stored_args, stored_output = clean.execute(
        "SELECT input_text,output_text FROM ah.tool_io WHERE io_uid='first-combined'"
    ).fetchone()
    assert json.loads(stored_args) == {"command": command}
    assert stored_output == cases["first-combined"][2]

    # Argument-only correction and I/O deletion both invalidate the derived code.
    clean.execute(
        "UPDATE ah.tool_io SET input_text=%s WHERE io_uid='first-combined'",
        (json.dumps({"command": "true"}),),
    )
    load.post_passes(clean)
    assert codes(clean)["first-combined"] is None
    clean.execute(
        "UPDATE ah.tool_io SET input_text=%s WHERE io_uid='first-combined'", (stored_args,)
    )
    load.post_passes(clean)
    assert codes(clean)["first-combined"] == "lock-held"
    clean.execute("DELETE FROM ah.tool_io WHERE io_uid='first-combined'")
    load.post_passes(clean)
    assert codes(clean)["first-combined"] is None


def test_pi_watch_process_requires_complete_tail(clean, tmp_path):  # noqa: F811
    records = [stamp(header(ROOT), T0)]
    args = {"command": "run-drive status", "deadline_s": 5, "tail_lines": 2}
    for uid, lines in (("complete-tail", [BUSY]), ("possibly-clipped", [BUSY, "next line"])):
        records.extend(
            pi_pair(
                uid,
                "watch_process",
                args,
                "exit_code=2 deadline_hit=false signal=none\n--- tail ---\n" + "\n".join(lines),
                error=False,
                details={"exit_code": 2, "deadline_hit": False, "signal": None, "tail": lines},
            )
        )
    write(tmp_path / "sessions" / "synthetic" / "root.jsonl", records)
    index(clean, **{"pi-native": tmp_path})
    assert codes(clean) == {"complete-tail": "lock-held", "possibly-clipped": None}


def test_claude_stderr_and_conflicting_streams(clean, tmp_path):  # noqa: F811
    timestamp = T0.timestamp()
    lines = []
    for uid, stdout, stderr, combined in (
        ("stderr-only", "wrapper diagnostic", NEED_SIGNOFF, "Exit code 3\nwrapper diagnostic"),
        ("combined", "", "", "Exit code 3\n" + NEED_SIGNOFF),
        ("disagreement", "refused: head-mismatch: moved", NEED_SIGNOFF, "Exit code 3"),
        ("unknown-stderr", NEED_SIGNOFF, "refused: new-code: unrecognised", "Exit code 3"),
    ):
        lines.extend(
            (
                claude_tool(
                    timestamp, f"msg-{uid}", uid, "Bash", {"command": "./bin/run-check land"}
                ),
                claude_result(
                    timestamp + 1,
                    uid,
                    combined,
                    is_error=True,
                    toolUseResult={"stdout": stdout, "stderr": stderr, "interrupted": False},
                ),
            )
        )
    folder = tmp_path / "projects" / "synthetic"
    folder.mkdir(parents=True)
    (folder / f"{CLAUDE_ROOT}.jsonl").write_text(
        "".join(
            json.dumps(json.loads(line) | {"sessionId": CLAUDE_ROOT, "uuid": f"claude-{n}"}) + "\n"
            for n, line in enumerate(lines)
        )
    )
    index(clean, **{"claude-native": tmp_path})
    assert codes(clean) == {
        "stderr-only": "needs-signed-off",
        "combined": "needs-signed-off",
        "disagreement": None,
        "unknown-stderr": None,
    }


def test_codex_exec_wrap_and_late_stderr(clean, tmp_path):  # noqa: F811
    timestamp = T0.timestamp()
    folder = tmp_path / "sessions"
    folder.mkdir()
    path = folder / f"rollout-{CODEX_ROOT}.jsonl"
    command = "run-coordinator renew"
    path.write_text(
        codex_meta(timestamp, CODEX_ROOT)
        + exec_fn(timestamp, "wrapped", command)
        + fn_out(timestamp + 1, "wrapped", exited(1, NO_LEASE))
        + exec_fn(timestamp, "final-output", command)
        + fn_out(
            timestamp + 1,
            "final-output",
            exited(1, NO_LEASE).replace("Original token count: 1\nOutput:", "Final output:"),
        )
        + exec_fn(timestamp, "successful", command)
        + fn_out(timestamp + 1, "successful", exited(0, NO_LEASE))
        + exec_fn(timestamp, "unframed", command)
        + fn_out(timestamp + 1, "unframed", NO_LEASE)
        + exec_fn(timestamp, "late-stderr", command)
        + fn_out(timestamp + 1, "late-stderr", "result without stderr"),
    )
    index(clean, **{"codex-native": tmp_path})
    expected = {
        "wrapped": "no-lease",
        "final-output": "no-lease",
        "successful": None,
        "unframed": None,
        "late-stderr": None,
    }
    assert codes(clean) == expected
    with path.open("a") as handle:
        handle.write(
            codex(
                timestamp + 2,
                "event_msg",
                {
                    "type": "exec_command_end",
                    "call_id": "late-stderr",
                    "exit_code": 1,
                    "stderr": NO_LEASE,
                    "stdout": "",
                    "aggregated_output": NO_LEASE,
                },
            )
        )
    index(clean, **{"codex-native": tmp_path})
    assert codes(clean) == expected | {"late-stderr": "no-lease"}


def test_opencode_shell_native_failure(clean, tmp_path):  # noqa: F811
    ts = int(T0.timestamp() * 1000)
    part = oc.tool(
        0,
        "native-shell",
        "shell",
        ts,
        status="error",
        input={"command": "run-drive status"},
        text=BUSY,
        metadata={"exit": 2},
    )
    write(
        tmp_path / "projects" / oc.PROJECT / f"{oc.ROOT}.v2.jsonl",
        [
            oc.session(oc.ROOT, ts),
            oc.assistant(oc.ROOT, "synthetic-message", ts, [part]),
        ],
    )
    index(clean, **{"opencode-native": tmp_path})
    assert codes(clean) == {"native-shell": "lock-held"}


def test_antigravity_run_command_is_in_scope(clean):  # noqa: F811
    scope = "SELECT ah.in_run_refusal_scope(%s, %s, %s)"
    assert clean.execute(scope, ("antigravity", "run_command", T0)).fetchone()[0] is True
    # The legacy Claude-shaped file's tool and the time boundary are unchanged.
    assert clean.execute(scope, ("antigravity", "Bash", T0)).fetchone()[0] is True
    assert (
        clean.execute(scope, ("antigravity", "run_command", T0 - timedelta(seconds=1))).fetchone()[
            0
        ]
        is False
    )
    assert clean.execute(scope, ("claude", "run_command", T0)).fetchone()[0] is False


def test_migration_requeues_uncoded_refusal_candidates(clean, tmp_path):  # noqa: F811
    command = "run-drive status; printf something"
    records = [stamp(header(ROOT), T0 - timedelta(minutes=1))]
    for uid, output in (("uncoded", BUSY), ("coded", BUSY), ("no-refusal", "all clear")):
        records.extend(pi_pair(uid, "bash", {"command": command}, output, error=False))
    write(tmp_path / "sessions" / "synthetic" / "root.jsonl", records)
    index(clean, **{"pi-native": tmp_path})
    assert codes(clean) == {"uncoded": "lock-held", "coded": "lock-held", "no-refusal": None}

    # Rows indexed before sequences were attributed have a NULL code and an empty queue.
    clean.execute("UPDATE ah.tool_call SET refusal_code=NULL WHERE call_uid='uncoded'")
    clean.execute("DELETE FROM ah.error_classification_pending")
    migration = resources.files("agent_history").joinpath(
        "sql/migrations/067_run_refusal_sequences.sql"
    )
    clean.execute(migration.read_text())
    queued = {
        uid
        for (uid,) in clean.execute(
            "SELECT c.call_uid FROM ah.error_classification_pending q"
            " JOIN ah.tool_call c ON q.row_type=1 AND c.id=q.row_id"
        )
    }
    assert queued == {"uncoded"}
    load.post_passes(clean)
    assert codes(clean) == {"uncoded": "lock-held", "coded": "lock-held", "no-refusal": None}


def test_workflow_refusal_codes_on_ingest_and_upgrade(clean, tmp_path):  # noqa: F811
    admitted = {
        "check-recipe": ("run-check recipe", "recipe-refused"),
        "check-limit": ("run-check land", "rate-limited"),
        "drive-privacy": ("run-drive status", "privacy-finding"),
        "drive-limit": ("run-drive status", "rate-limited"),
    }
    other_tools = {
        "drive-recipe": ("run-drive status", "recipe-refused"),
        "coordinator-recipe": ("run-coordinator renew", "recipe-refused"),
        "check-privacy": ("run-check land", "privacy-finding"),
        "coordinator-privacy": ("run-coordinator renew", "privacy-finding"),
        "coordinator-limit": ("run-coordinator renew", "rate-limited"),
    }
    records = [stamp(header(ROOT), T0 - timedelta(minutes=1))]
    for uid, (command, code) in (admitted | other_tools).items():
        records.extend(pi_pair(uid, "bash", {"command": command}, f"refused: {code}: {REASON}"))
    records.extend(pi_pair("known-code", "bash", {"command": "run-drive status"}, BUSY))
    records.extend(
        pi_pair(
            "pre-rollout",
            "bash",
            {"command": "run-drive status"},
            f"refused: rate-limited: {REASON}",
            at=T0 - timedelta(seconds=1),
        )
    )
    write(tmp_path / "sessions" / "synthetic" / "root.jsonl", records)
    index(clean, **{"pi-native": tmp_path})
    expected = (
        {uid: code for uid, (_, code) in admitted.items()}
        | dict.fromkeys(other_tools)
        | {"known-code": "lock-held", "pre-rollout": None}
    )
    assert codes(clean) == expected

    # Model an upgrade with stored I/O, no new transcript input and no pending classifications.
    clean.execute(
        "UPDATE ah.tool_call SET refusal_code=NULL WHERE call_uid = ANY(%s)", (list(admitted),)
    )
    clean.execute("DELETE FROM ah.error_classification_pending")
    clean.execute("DELETE FROM ah.meta WHERE key='migration:091_workflow_refusal_codes.sql'")
    assert load.apply_schema(clean, force=True)
    queued = {
        uid
        for (uid,) in clean.execute(
            "SELECT c.call_uid FROM ah.error_classification_pending q"
            " JOIN ah.tool_call c ON q.row_type=1 AND c.id=q.row_id"
        )
    }
    assert queued == admitted.keys() | other_tools.keys()
    load.post_passes(clean)
    assert codes(clean) == expected

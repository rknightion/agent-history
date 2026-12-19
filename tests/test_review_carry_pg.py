"""Read carry attestations from synthetic, indexed shell calls in a disposable catalogue."""

import json
import shlex
from datetime import UTC, datetime, timedelta

import antigravity_raw as ag
import pytest
from efficiency_transcripts import claude_result, claude_tool, codex_meta, exec_fn, exited, fn_out
from efficiency_transcripts import codex as codex_event
from test_loop_identity_pg import TEST_DB, clean, conn  # noqa: F401 - disposable catalogue fixtures
from test_loop_links_pg import ROOT, header, write
from test_loop_run_dialect_pg import stamp
from test_run_refusal_pg import CODEX_ROOT, index, pi_pair

pytestmark = pytest.mark.skipif(
    TEST_DB != "agent_history_test", reason="exact disposable catalogue required"
)

AT = datetime(2026, 1, 1, tzinfo=UTC)
OLD, NEW = "a" * 40, "b" * 40
REASON = 'Only "tests" changed in café\\docs 😀'
CLAUDE = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


def audit(pr, reason=REASON):
    return (
        f"review-carry repo=example/sample pr={pr} old={OLD} new={NEW} reason={json.dumps(reason)}"
    )


def command(*, json_mode=False):
    args = f"--run sample --lane sample --from {OLD} --head {NEW} --kind fix --reason {shlex.quote(REASON)}"
    return f'"/opt/tools/run-drive" carry-review {args}' + (" --json" if json_mode else "")


def read_view(db):
    # SELECT * also pins the public column boundary: no arguments, raw output or surrogate ids.
    return db.execute("SELECT * FROM ah.v_review_carry ORDER BY pr").fetchall()


def test_review_carry_reads_retained_shell_calls(clean, tmp_path):  # noqa: F811
    ts = AT.timestamp()
    pi = tmp_path / "pi"
    claude = tmp_path / "claude"
    codex = tmp_path / "codex"
    records = [stamp(header(ROOT), AT)]
    records.extend(
        pi_pair("ordinary", "bash", {"command": command()}, audit(1) + "\r\n", error=False, at=AT)
    )
    for uid, pr, tail_lines in (("complete-watch", 2, 2), ("possibly-clipped-watch", 99, 1)):
        records.extend(
            pi_pair(
                uid,
                "watch_process",
                {"command": command(), "deadline_s": 5, "tail_lines": tail_lines},
                "exit_code=0 deadline_hit=false signal=none\n--- tail ---\n" + audit(pr),
                error=False,
                at=AT,
                details={
                    "exit_code": 0,
                    "deadline_hit": False,
                    "signal": None,
                    "tail": [audit(pr)],
                },
            )
        )
    write(pi / "sessions" / "synthetic" / "root.jsonl", records)
    stdout = '{"action":"recorded attested review carry"}'
    # The combined channel may contain the same audit as stderr. It is still one call.
    lines = [
        claude_tool(ts, "carry-call", "carry-tool", "Bash", {"command": command(json_mode=True)}),
        claude_result(
            ts + 1,
            "carry-tool",
            stdout + "\n" + audit(3),
            toolUseResult={"stdout": stdout, "stderr": audit(3)},
        ),
        claude_tool(ts, "stderr-call", "stderr-tool", "Bash", {"command": command(json_mode=True)}),
        claude_result(
            ts + 1, "stderr-tool", stdout, toolUseResult={"stdout": stdout, "stderr": audit(4)}
        ),
        claude_tool(ts, "stdout-call", "stdout-tool", "Bash", {"command": command()}),
        claude_result(ts + 1, "stdout-tool", "", toolUseResult={"stdout": audit(5)}),
    ]
    write(
        claude / "projects" / "synthetic" / f"{CLAUDE}.jsonl",
        [
            json.loads(line) | {"sessionId": CLAUDE, "uuid": f"synthetic-{n}"}
            for n, line in enumerate(lines)
        ],
    )
    path = codex / "sessions" / f"rollout-{CODEX_ROOT}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        codex_meta(ts, CODEX_ROOT)
        + exec_fn(ts, "carry-codex", command(json_mode=True))
        + fn_out(ts + 1, "carry-codex", exited(0, stdout + "\n" + audit(6)))
        + exec_fn(ts, "failed-codex", command())
        + fn_out(ts + 1, "failed-codex", exited(2, audit(99)))
        + exec_fn(ts, "codex-native-stderr", command(json_mode=True))
        + fn_out(ts + 1, "codex-native-stderr", stdout)
        + codex_event(
            ts + 1,
            "event_msg",
            {
                "type": "exec_command_end",
                "call_id": "codex-native-stderr",
                "exit_code": 0,
                "stderr": audit(7),
            },
        )
    )
    index(clean, **{"pi-test": pi, "claude-test": claude, "codex-test": codex})

    assert clean.execute("SELECT to_regclass('ah.v_review_carry')").fetchone()[0] is not None
    ended = AT + timedelta(seconds=1)
    assert read_view(clean) == [
        ("example/sample", n, OLD, NEW, REASON, agent, uid, "", ended)
        for n, agent, uid in (
            (1, "pi", ROOT),
            (2, "pi", ROOT),
            (3, "claude", CLAUDE),
            (4, "claude", CLAUDE),
            (5, "claude", CLAUDE),
            (6, "codex", CODEX_ROOT),
            (7, "codex", CODEX_ROOT),
        )
    ]


def test_review_carry_rejects_unattributable_or_malformed_lines(clean, tmp_path):  # noqa: F811
    valid = audit(1)
    cmd = command()
    cases = [
        ("bash", 'printf "%s" ' + shlex.quote(valid), valid, False),
        ("bash", "run-drive status --run sample", valid, False),
        ("bash", cmd + "; printf extra", valid, False),
        ("bash", cmd + ' "$(printf extra)"', valid, False),
        ("read", cmd, valid, False),
        ("bash", cmd, valid, True),
        ("bash", cmd, "message quoted " + valid, False),
        ("bash", cmd, valid + "\n" + audit(2), False),
        ("bash", cmd, valid.replace("example/sample", "example/sample/extra"), False),
        ("bash", cmd, valid.replace("pr=1", "pr=0"), False),
        ("bash", cmd, valid.replace("pr=1", "pr=" + "9" * 30), False),
        ("bash", cmd, valid.replace(OLD, OLD.upper()), False),
        ("bash", cmd, valid.replace(NEW, OLD), False),
        ("bash", cmd, valid + " trailing text", False),
        ("bash", cmd, valid.split("reason=")[0] + 'reason={"x": 1}', False),
        ("bash", cmd, valid.split("reason=")[0] + r'reason="\ud800"', False),
        ("bash", cmd, audit(1, "   "), False),
        ("bash", cmd, audit(1, "not\nprintable"), False),
        ("bash", cmd, audit(1, "not\u200bprintable"), False),
        ("bash", cmd, audit(1, "not\ue000printable"), False),
    ]
    records = [stamp(header(ROOT), AT)]
    for n, (tool, args, output, error) in enumerate(cases):
        records.extend(
            pi_pair(f"negative-{n}", tool, {"command": args}, output, error=error, at=AT)
        )
    write(tmp_path / "sessions" / "synthetic" / "root.jsonl", records)
    index(clean, **{"pi-test": tmp_path})
    assert read_view(clean) == []


def test_review_carry_reads_antigravity_run_command(clean, tmp_path):  # noqa: F811
    # Raw capture keeps agy's shell tool, run_command, with its command in CommandLine.
    stdout = '{"action":"recorded attested review carry"}'
    shell = {"name": "run_command", "args": {"CommandLine": command(), "Cwd": ag.CWD}}
    # Ambiguous arguments (a CommandLine and a command) are not a single literal command.
    both = {"name": "run_command", "args": {"CommandLine": command(), "command": command()}}
    ag.write(
        tmp_path,
        ag.ROOT,
        [
            ag.step(ag.ROOT, 0, "USER_INPUT", "USER_EXPLICIT", content="go"),
            ag.planner(ag.ROOT, 1, [shell]),
            ag.result(ag.ROOT, 2, ag.run_output(stdout + "\n" + audit(8), 0)),
            # Structured exit_code=0 also proves process success.
            ag.planner(ag.ROOT, 3, [shell]),
            ag.result(ag.ROOT, 4, stdout + "\n" + audit(9), exit_code=0),
            # agy moved it to the background: its exit is not known, so it attests nothing.
            ag.planner(ag.ROOT, 5, [shell]),
            ag.result(ag.ROOT, 6, audit(10), "RUNNING"),
            ag.planner(ag.ROOT, 7, [both]),
            ag.result(ag.ROOT, 8, ag.run_output(audit(11), 0)),
            # agy marks non-zero run_command exits DONE: excluded from carry and never a guard denial.
            ag.planner(ag.ROOT, 9, [shell]),
            ag.result(
                ag.ROOT,
                10,
                ag.run_output(
                    "tool call denied by pre-tool hook: [guard:agy-lane] fake\n" + audit(12), 1
                ),
            ),
            # Structured non-zero exit on DONE is also excluded.
            ag.planner(ag.ROOT, 11, [shell]),
            ag.result(ag.ROOT, 12, stdout + "\n" + audit(13), exit_code=2),
            # DONE without structured exit_code or anchored framing is unproved and excluded.
            ag.planner(ag.ROOT, 13, [shell]),
            ag.result(ag.ROOT, 14, "Command exited with code 0.\n" + audit(14)),
        ],
    )
    index(clean, **{ag.NAMESPACE: tmp_path / ag.NAMESPACE})
    rows = clean.execute(
        "SELECT pr, agent, session_uid, old_sha, new_sha, reason FROM ah.v_review_carry ORDER BY pr"
    )
    assert rows.fetchall() == [
        (8, "antigravity", ag.ROOT, OLD, NEW, REASON),
        (9, "antigravity", ag.ROOT, OLD, NEW, REASON),
    ]
    failed = clean.execute(
        "SELECT outcome, is_error, exit_code, guard_code FROM ah.tool_call WHERE call_uid IN (%s, %s) ORDER BY call_uid",
        (f"{ag.ROOT}:11:0", f"{ag.ROOT}:9:0"),
    ).fetchall()
    assert failed == [("error", True, 2, None), ("error", True, 1, None)]
    # Replacing the view kept its description.
    comment = clean.execute("SELECT obj_description('ah.v_review_carry'::regclass)").fetchone()[0]
    assert comment.startswith("Retained run-drive carry-review attestations")

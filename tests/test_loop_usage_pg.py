"""`loop <closeout path> --usage` through the real reader (psql, ah_reader) against synthetic rows."""

import os
import shutil
from datetime import UTC, datetime, timedelta

import pytest
from test_loop_identity_pg import conn  # noqa: F401 - real disposable catalogue fixture

from agent_history import load, reader

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
READER = os.environ.get("AGENT_HISTORY_TEST_READER_DSN", "")
pytestmark = pytest.mark.skipif(
    not (DSN and READER and "agent_history_test" in DSN and shutil.which(reader.PSQL)),
    reason="scratch database, reader DSN or psql not available",
)
AT = datetime(2026, 10, 4, 12, tzinfo=UTC)
CLOSEOUT = "/synthetic/project/codex/closeout-synthetic-loop14.md"
PRICED = "synthetic-usage-priced"


@pytest.fixture
def clean(conn):  # noqa: F811
    conn.execute(
        "TRUNCATE "
        + ", ".join(f"ah.{table}" for table in load.DATA_TABLES)
        + " RESTART IDENTITY CASCADE"
    )
    conn.execute("DELETE FROM ah.model_pricing WHERE model=%s", (PRICED,))
    conn.execute("DELETE FROM ah.ci_run WHERE context='synthetic-outcomes'")
    conn.commit()
    yield conn
    conn.rollback()
    conn.execute("DELETE FROM ah.model_pricing WHERE model=%s", (PRICED,))
    conn.execute("DELETE FROM ah.ci_run WHERE context='synthetic-outcomes'")
    conn.commit()


def session(db, uid, *, loop_id=None, method=None, agent="claude"):
    return db.execute(
        "INSERT INTO ah.session (agent,session_uid,is_stub,loop_run_id,loop_link_method,first_event_at,last_event_at) "
        "VALUES (%s,%s,false,%s,%s,%s,%s) RETURNING id",
        (agent, uid, loop_id, method, AT, AT + timedelta(hours=3)),
    ).fetchone()[0]


def launch(db, uid, root, start, end):
    loop_id = db.execute(
        "INSERT INTO ah.loop_run (launch_uid,root_session_id,loop_number,mode,report_path,launch_ts,end_ts,end_evidence) "
        "VALUES (%s,%s,14,'v3',%s,%s,%s,'closeout') RETURNING id",
        (uid, root, CLOSEOUT, start, end),
    ).fetchone()[0]
    db.execute(
        "INSERT INTO ah.loops (launch_uid,status,launch_ts,end_ts,observed_at) VALUES (%s,'finished',%s,%s,now())",
        (uid, start, end),
    )
    return loop_id


def call(db, sid, uid, at, model=PRICED):
    db.execute(
        "INSERT INTO ah.llm_call (agent,response_id,session_id,ts,model,input_uncached,cache_read,"
        "cache_write_5m,cache_write_1h,output,source_id,byte_offset) "
        "VALUES ('claude',%s,%s,%s,%s,1000000,0,0,0,1000000,0,0)",
        (uid, sid, at, model),
    )


def test_usage_block_for_a_relaunched_closeout(clean, monkeypatch, capsys):
    db = clean
    db.execute(
        "INSERT INTO ah.model_pricing (model,effective_from,input_per_mtok,output_per_mtok) VALUES (%s,'2026-01-01',1,2)",
        (PRICED,),
    )
    root = session(db, "synthetic-usage-root")
    first = launch(db, "usage:first", root, AT, AT + timedelta(hours=1))
    second = launch(db, "usage:second", root, AT + timedelta(hours=1), AT + timedelta(hours=2))
    # Root calls inside each window count; one before the first launch does not.
    call(db, root, "root-before", AT - timedelta(minutes=5))
    call(db, root, "root-first", AT + timedelta(minutes=5))
    call(db, root, "root-second", AT + timedelta(hours=1, minutes=5))
    worker = session(db, "synthetic-usage-worker", loop_id=first, method="lineage")
    db.execute(
        "INSERT INTO ah.lane (loop_run_id,session_id,lane_name,role,link_method) VALUES (%s,%s,'secret-lane','worker','lineage')",
        (first, worker),
    )
    call(db, worker, "worker-priced", AT + timedelta(minutes=10))
    call(
        db, worker, "worker-unpriced", AT + timedelta(minutes=11), model="synthetic-usage-unpriced"
    )
    stray = session(db, "synthetic-usage-heuristic", loop_id=second, method="heuristic")
    call(db, stray, "stray", AT + timedelta(hours=1, minutes=30))
    db.commit()
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", READER)
    assert reader.main(["loop", CLOSEOUT, "--usage"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("Usage as of ") and lines[0].endswith(
        "Z (agent-history catalogue, list prices)"
    )
    assert lines[2:8] == [
        "- Wall time: 2h 0m",
        "- LLM calls: 5",
        "- List-price cost: $12.00",
        "- Launches: 2 share this closeout and are counted as one run",
        "- Unpriced calls: 1 (not in the cost total)",
        "- Heuristic-linked sessions: 1 (attributed by timing, not by an explicit link)",
    ]
    at = lines.index("| Role | Model | Calls | Cost |")
    assert lines[at - 1] == "" and lines[at : at + 6] == [
        "| Role | Model | Calls | Cost |",
        "| --- | --- | ---: | ---: |",
        f"| root | {PRICED} | 2 | $6.00 |",
        f"| unattributed | {PRICED} | 1 | $3.00 |",
        f"| worker | {PRICED} | 1 | $3.00 |",
        "| worker | synthetic-usage-unpriced | 1 | unpriced |",
    ]
    assert "secret-lane" not in "\n".join(lines)
    # The numeric form names one launch; an unknown path is one line and a non-zero exit.
    assert reader.main(["loop", str(first), "--usage"]) == 0
    assert "- LLM calls: 3" in capsys.readouterr().out.splitlines()
    # A running relaunch still counts its root's latest call at the recorded fallback end.
    db.execute("UPDATE ah.loops SET status='running',end_ts=NULL WHERE launch_uid='usage:second'")
    call(db, root, "root-latest", AT + timedelta(hours=2))
    db.commit()
    assert reader.main(["loop", CLOSEOUT, "--usage"]) == 0
    assert "- LLM calls: 6" in capsys.readouterr().out.splitlines()
    # Without --usage, a shared closeout shows every launch and says so.
    assert reader.main(["loop", CLOSEOUT]) == 0
    assert capsys.readouterr().out.startswith(
        "2 launches share this closeout; showing them together as one run."
    )
    with pytest.raises(SystemExit) as raised:
        reader.main(["loop", "/synthetic/project/codex/closeout-other-loop1.md", "--usage"])
    assert str(raised.value.code).startswith("agent-history: no loop run has closeout path ")


def test_usage_block_numbers_from_catalogue_rows(clean, monkeypatch, capsys):
    db = clean
    db.execute(
        "INSERT INTO ah.model_pricing (model,effective_from,input_per_mtok,output_per_mtok) VALUES (%s,'2026-01-01',1,2)",
        (PRICED,),
    )
    root = session(db, "synthetic-v4-root")
    db.execute("UPDATE ah.session SET cli_version_last='2.1.4' WHERE id=%s", (root,))
    run = launch(db, "usage:v4", root, AT, AT + timedelta(hours=2))
    db.execute("UPDATE ah.loops SET tasks_landed=3, parks_total=1 WHERE launch_uid='usage:v4'")
    # Root context: the larger call is 1,500 tokens; a call before the launch is not in the window.
    call(db, root, "root-early", AT - timedelta(minutes=5))
    call(db, root, "root-a", AT + timedelta(minutes=5))
    call(db, root, "root-b", AT + timedelta(minutes=6))
    db.execute(
        "UPDATE ah.llm_call SET input_uncached=1200, cache_read=300 WHERE response_id='root-b'"
    )
    db.execute("UPDATE ah.llm_call SET input_uncached=800 WHERE response_id='root-a'")
    db.execute("UPDATE ah.llm_call SET input_uncached=9000000 WHERE response_id='root-early'")
    for n, (offset, trigger) in enumerate(
        ((10, "manual"), (20, "auto"), (30, "auto"), (40, None), (-5, "manual"))
    ):
        db.execute(
            "INSERT INTO ah.compaction (agent,event_uid,session_id,ts,trigger,source_id,byte_offset) "
            "VALUES ('claude',%s,%s,%s,%s,0,%s)",
            (f"synthetic-compaction-{n}", root, AT + timedelta(minutes=offset), trigger, n),
        )
    worker = session(db, "synthetic-v4-worker", loop_id=run, method="lineage")
    reviewer = session(db, "synthetic-v4-reviewer", loop_id=run, method="lineage")
    other = session(db, "synthetic-v4-other", loop_id=run, method="lineage")
    for sid, name, role, status in (
        (worker, "lane-a", "worker", "complete"),
        (reviewer, "lane-b", "reviewer", "complete"),
        (other, "lane-c", "worker", "failed"),
    ):
        db.execute(
            "INSERT INTO ah.lane (loop_run_id,session_id,lane_name,role,link_method,return_status) "
            "VALUES (%s,%s,%s,%s,'lineage',%s)",
            (run, sid, name, role, status),
        )
    # Rows the Claude parser can produce: a timeout is a timed-out result, a denial carries its kind
    # and the outcome `denied`, and a question with no result yet has no end and `no_result`.
    # (session, tool, outcome, timed_out, denial, duration_ms, minutes after the launch)
    tools = [
        (root, "AskUserQuestion", "ok", None, None, 1_800_000, 15),
        (root, "AskUserQuestion", "ok", None, None, 3_600_000, 16),
        (root, "AskUserQuestion", "ok", None, None, 60_000, -30),
        (root, "AskUserQuestion", "no_result", None, None, None, 35),
        (root, "Bash", "timeout", True, None, 1000, 17),
        (worker, "Bash", "timeout", True, None, 1000, 18),
        (worker, "Bash", "timeout", True, None, 1000, 19),
        (worker, "Bash", "ok", False, None, 1000, 20),
        (other, "Bash", "timeout", True, None, 1000, 21),
        (other, "Read", "timeout", True, None, 1000, 22),
        (root, "Edit", "denied", None, "user-rejected", 10, 23),
        (worker, "Bash", "denied", None, "user-rejected", 10, 24),
        (worker, "Bash", "denied", None, "automode-blocked", 10, 25),
    ]
    for n, (sid, name, outcome, timed_out, denial, ms, offset) in enumerate(tools):
        db.execute(
            "INSERT INTO ah.tool_call (agent,call_uid,session_id,tool_name,started_at,ended_at,duration_ms,outcome,"
            "timed_out,denial_kind,source_id,byte_offset) VALUES ('claude',%s,%s,%s,%s,%s,%s,%s,%s,%s,0,%s)",
            (
                f"synthetic-tool-{n}",
                sid,
                name,
                AT + timedelta(minutes=offset),
                None if outcome == "no_result" else AT + timedelta(minutes=offset, seconds=1),
                ms,
                outcome,
                timed_out,
                denial,
                n,
            ),
        )
    db.commit()
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", READER)
    assert reader.main(["loop", CLOSEOUT, "--usage"]) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert "- Harness: claude 2.1.4" in lines
    assert (
        "- Landed: 3 tasks (from the closeout)" in lines
        and "- Parked: 1 task (from the closeout)" in lines
    )
    assert "- Root calls: 2" in lines
    assert "- Root calls per landed task: 0.7" in lines
    assert "- Peak root context: 1,500 tokens" in lines
    # Two automatic and one typed compaction inside the window, one with no trigger; the early one is out.
    assert "- Compactions: 4 (typed by the owner: unknown, 1 with no trigger recorded)" in lines
    assert "- Root question-tool calls: 3 (blocked 1.50 hours, 1 still open at closeout)" in lines
    # Lane shell timeouts only: not the root's, not a non-shell tool's. Claude records them.
    assert "- Lane Bash timeouts: 3" in lines
    at = lines.index("| Lane role | Lanes | Complete | Complete rate |")
    assert lines[at + 2 : at + 4] == ["| reviewer | 1 | 1 | 100% |", "| worker | 2 | 1 | 50% |"]
    at = lines.index("| Denial class | Denials |")
    assert lines[at + 2 : at + 4] == ["| user-rejected | 2 |", "| automode-blocked | 1 |"]
    assert not any(line.startswith("- Denials by class") for line in lines)
    assert "| Role | Cost | Share of cost |" in lines
    assert "secret" not in out


def tool(db, agent, sid, name, n, *, minutes=10, ended=True, duration=None, outcome="ok"):
    db.execute(
        "INSERT INTO ah.tool_call (agent,call_uid,session_id,tool_name,started_at,ended_at,duration_ms,outcome,"
        "source_id,byte_offset) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,0,%s)",
        (
            agent,
            f"synthetic-{agent}-{n}",
            sid,
            name,
            AT + timedelta(minutes=minutes),
            AT + timedelta(minutes=minutes, seconds=2) if ended else None,
            duration,
            outcome if ended else "no_result",
            n,
        ),
    )


def usage_lines(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", READER)
    assert reader.main(["loop", CLOSEOUT, "--usage"]) == 0
    return capsys.readouterr().out.splitlines()


def test_codex_question_tools_count_and_unrecorded_numbers_are_unknown(clean, monkeypatch, capsys):
    db = clean
    root = session(db, "synthetic-codex-root", agent="codex")
    db.execute("UPDATE ah.session SET cli_version_last='0.9.1' WHERE id=%s", (root,))
    run = launch(db, "usage:codex", root, AT, AT + timedelta(hours=2))
    lane = session(db, "synthetic-codex-lane", loop_id=run, method="lineage", agent="codex")
    db.execute(
        "INSERT INTO ah.lane (loop_run_id,session_id,lane_name,role,link_method) VALUES (%s,%s,'lane-a','worker','lineage')",
        (run, lane),
    )
    tool(db, "codex", root, "request_user_input", 1, duration=600_000)
    tool(db, "codex", root, "request_user_input_async", 2, minutes=20, ended=False)
    tool(db, "codex", root, "exec_command", 3)
    tool(db, "codex", lane, "exec_command", 4, outcome="error")
    db.commit()
    lines = usage_lines(monkeypatch, capsys)
    assert "- Harness: codex 0.9.1" in lines
    assert "- Root question-tool calls: 2 (blocked 0.17 hours, 1 still open at closeout)" in lines
    assert "- Lane Bash timeouts: unknown (not recorded for codex lanes)" in lines
    assert "- Denials by class: not recorded for codex" in lines
    assert "| Denial class | Denials |" not in lines


def test_a_pi_root_has_no_question_tool_recorded(clean, monkeypatch, capsys):
    db = clean
    root = session(db, "synthetic-pi-root", agent="pi")
    launch(db, "usage:pi", root, AT, AT + timedelta(hours=2))
    tool(db, "pi", root, "bash", 1)
    db.commit()
    lines = usage_lines(monkeypatch, capsys)
    assert "- Root question-tool calls: unknown (no question tool recorded for pi)" in lines
    assert "- Lane Bash timeouts: 0" in lines  # no lane sessions: nothing to be unrecorded


def test_a_relaunch_across_harnesses_names_both_and_counts_each(clean, monkeypatch, capsys):
    db = clean
    first = session(db, "synthetic-mixed-claude", agent="claude")
    second = session(db, "synthetic-mixed-codex", agent="codex")
    db.execute("UPDATE ah.session SET cli_version_last='2.1.4' WHERE id=%s", (first,))
    db.execute("UPDATE ah.session SET cli_version_last='0.9.1' WHERE id=%s", (second,))
    launch(db, "usage:mixed-a", first, AT, AT + timedelta(hours=1))
    launch(db, "usage:mixed-b", second, AT + timedelta(hours=1), AT + timedelta(hours=2))
    tool(db, "claude", first, "AskUserQuestion", 1, duration=1000)
    tool(db, "codex", second, "request_user_input", 2, minutes=70, duration=1000)
    db.commit()
    lines = usage_lines(monkeypatch, capsys)
    assert "- Harness: claude 2.1.4, codex 0.9.1" in lines
    assert "- Root question-tool calls: 2 (blocked 0.00 hours)" in lines


def test_a_relaunch_session_on_another_harness_is_read_as_a_root(clean, monkeypatch, capsys):
    db = clean
    root = session(db, "synthetic-resume-claude", agent="claude")
    db.execute("UPDATE ah.session SET cli_version_last='2.1.4' WHERE id=%s", (root,))
    run = launch(db, "usage:resume", root, AT, AT + timedelta(hours=2))
    resumed = session(db, "synthetic-resume-pi", loop_id=run, method="relaunch", agent="pi")
    db.execute("UPDATE ah.session SET cli_version_last='1.5.0' WHERE id=%s", (resumed,))
    tool(db, "claude", root, "AskUserQuestion", 1, duration=1000)
    db.commit()
    lines = usage_lines(monkeypatch, capsys)
    assert "- Harness: claude 2.1.4, pi 1.5.0" in lines
    assert "- Root question-tool calls: 1 (blocked 0.00 hours, not recorded for pi)" in lines
    assert "- Denials by class: recorded for claude sessions only, not for pi" in lines


def test_outcomes_leave_unfinished_windows_open(clean, monkeypatch, capsys):
    import json

    db = clean
    root_id = session(db, "open-root")
    last = AT + timedelta(seconds=25)
    loop = launch(db, "run:open", root_id, AT, last)
    child = session(db, "active-lane", loop_id=loop, method="lineage")
    db.execute("UPDATE ah.session SET namespace='claude-test', profile='test'")
    db.execute(
        "INSERT INTO ah.lane (loop_run_id,session_id,role,link_method) VALUES (%s,%s,'worker','lineage')",
        (loop, child),
    )
    db.execute("UPDATE ah.loop_run SET end_evidence='root_last_event'")
    db.execute("UPDATE ah.loops SET status='running', end_ts=NULL")
    call(db, root_id, "root-last", last, "small")
    call(db, child, "active", last + timedelta(seconds=1), "large")
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", READER)

    def models():
        db.commit()
        assert reader.main(["--format", "json", "outcomes", str(loop), "--ns", "claude-test"]) == 0
        return [s["model"] for s in json.loads(capsys.readouterr().out)["sessions"]]

    assert models() == ["small", "large"]
    # A replacement launch starts exactly at the upper boundary.
    db.execute("UPDATE ah.loop_run SET end_evidence='next_launch'")
    db.execute("UPDATE ah.loops SET status='finished', end_ts=%s", (last,))
    assert models() == ["unknown", "unknown"]


def test_outcomes_use_original_return_and_exact_head_only(clean, monkeypatch, capsys):
    import json

    db = clean
    root_id = session(db, "run-root")
    loop = launch(db, "run:first", root_id, AT, AT + timedelta(hours=1))
    child = session(db, "worker", loop_id=loop, method="lineage")
    db.execute("UPDATE ah.session SET namespace='claude-test', profile='test'")
    patch = "1" * 64
    raw = {"v": 3, "lane": "worker", "task": "T-1", "status": "candidate", "patch_sha256": patch}
    db.execute(
        "INSERT INTO ah.lane (loop_run_id,session_id,role,link_method,lane_return,return_status) "
        "VALUES (%s,%s,'worker','lineage',%s,'complete')",
        (loop, child, json.dumps(raw)),
    )
    db.execute(
        "INSERT INTO ah.subagent_spawn (agent,spawn_uid,parent_session_id,child_session_id,"
        "spawned_at,requested_model,reasoning_effort,source_id,byte_offset) "
        "VALUES ('claude','s',%s,%s,%s,'small','medium',0,0)",
        (root_id, child, AT + timedelta(seconds=55)),
    )
    call(db, root_id, "out-of-window", AT - timedelta(seconds=1))
    call(db, child, "response-a", AT + timedelta(minutes=1), "small")
    call(db, child, "response-b", AT + timedelta(minutes=2), "large")
    db.execute("UPDATE ah.llm_call SET effort='high' WHERE session_id=%s", (child,))

    def command(uid, seconds, tool, result):
        db.execute(
            "INSERT INTO ah.tool_io (agent,io_uid,session_id,namespace,profile,kind,tool_name,ts,"
            "input_text,output_text,source_id,byte_offset) "
            "VALUES ('claude',%s,%s,'claude-test','test','call','Bash',%s,%s,%s,0,0)",
            (
                uid,
                root_id,
                AT + timedelta(seconds=seconds),
                json.dumps({"command": tool + " status --json"}),
                json.dumps(result),
            ),
        )

    command(
        "cap",
        15,
        "run-coordinator",
        {
            "at": (AT + timedelta(seconds=15)).isoformat(),
            "capacity": {
                "effective_ceiling": 3,
                "ceiling_source": "launch",
                "live": 1,
                "runnable": 2,
            },
        },
    )
    old, head = "a" * 40, "b" * 40
    origin = {
        "repo": "example/test",
        "pr": 7,
        "sha": old,
        "patch_sha256": patch,
        "review_head": old,
        "verdict": "clear",
        "checks": "pending",
        "repairs": 1,
    }
    command("first", 155, "run-drive", {"outcomes": [dict(origin, head=old)]})
    command("second", 230, "run-drive", {"outcomes": [dict(origin, head=head, merged=False)]})
    for i, (repo, sha) in enumerate(
        [("example/test", old), ("example/other", head), ("example/test", head)]
    ):
        db.execute(
            "INSERT INTO ah.ci_run (run_id,repo_slug,context,head_sha,workflow,conclusion) "
            "VALUES (%s,%s,'synthetic-outcomes',%s,'verify','success')",
            (i + 701, "github.com/" + repo, sha),
        )
    db.commit()
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", READER)

    def report(*extra):
        args = ["--format", "json", "outcomes", str(loop), "--ns", "claude-test", *extra]
        assert reader.main(args) == 0
        return json.loads(capsys.readouterr().out)

    result = report()
    root_row, lane = result["sessions"]
    assert root_row["calls"] == 0 and root_row["model"] == "unknown"
    assert lane["requested_model"] == "small" and lane["requested_effort"] == "medium"
    assert lane["model"] == "mixed" and lane["effort"] == "high"
    assert lane["status"] == "candidate" and lane["task"] == "T-1"
    assert lane["sha"] == old and lane["head"] == head and lane["patch_sha256"] == patch
    assert lane["review_changed"] and lane["verdict"] is None
    assert lane["ci_runs"] == 1 and lane["merged"] is False
    assert result["capacity"][0]["dispatch_delay_s"] == 40
    assert db.execute("SELECT return_status FROM ah.lane").fetchone() == ("complete",)
    db.execute("UPDATE ah.subagent_spawn SET requested_model=NULL")
    db.execute("UPDATE ah.llm_call SET requested_model='small' WHERE session_id=%s", (child,))
    db.execute("UPDATE ah.llm_call SET effort=NULL WHERE response_id='response-a'")
    db.commit()
    changed = report()["sessions"][1]
    assert changed["requested_model"] == "small" and changed["effort"] == "mixed"
    db.execute("UPDATE ah.session SET namespace='claude-other' WHERE id=%s", (child,))
    db.commit()
    restricted = report()
    assert len(restricted["sessions"]) == 1
    assert restricted["capacity"][0]["dispatch_delay_s"] is None

    # A linked continuation is a root even when there is no lane row for it.
    resumed = session(db, "continued", loop_id=loop, method="relaunch")
    db.execute(
        "UPDATE ah.session SET namespace='claude-other', profile='other' WHERE id=%s", (resumed,)
    )
    db.execute("UPDATE ah.subagent_spawn SET parent_session_id=%s", (resumed,))
    db.execute(
        "UPDATE ah.tool_io SET namespace='claude-other',profile='other',session_id=%s", (resumed,)
    )
    call(db, resumed, "resumed", AT + timedelta(minutes=1), "continued-model")
    db.commit()
    assert report()["capacity"] == []
    continuation = report("--ns", "claude-other")
    assert [s["role"] for s in continuation["sessions"]] == ["root", "root", "worker"]
    _, resumed_row, worker = continuation["sessions"]
    assert resumed_row["model"] == "continued-model"
    assert worker["requested_effort"] == "medium" and worker["head"] == head
    assert continuation["capacity"][0]["dispatch_delay_s"] == 40


def test_outcomes_capture_pi_run_drive_drain_across_watch_and_shell(clean, monkeypatch, capsys):
    import json

    db = clean
    root_id = session(db, "pi-drain-root", agent="pi")
    loop = launch(db, "run:pi-drain", root_id, AT, AT + timedelta(hours=1))
    lane_a = session(db, "pi-lane-a", loop_id=loop, method="lineage", agent="pi")
    lane_b = session(db, "pi-lane-b", loop_id=loop, method="lineage", agent="pi")
    lane_c = session(db, "pi-lane-c", loop_id=loop, method="lineage", agent="pi")
    db.execute("UPDATE ah.session SET namespace='pi-test', profile='test'")
    sha_a, head_a = "1" * 40, "a" * 40
    sha_b, head_b = "2" * 40, "b" * 40
    sha_c, head_c = "3" * 40, "c" * 40
    for sid, name, sha in (
        (lane_a, "lane-a", sha_a),
        (lane_b, "lane-b", sha_b),
        (lane_c, "lane-c", sha_c),
    ):
        raw = {"v": 3, "lane": name, "task": name, "status": "candidate", "sha": sha}
        db.execute(
            "INSERT INTO ah.lane (loop_run_id,session_id,role,link_method,lane_return,return_status) "
            "VALUES (%s,%s,'worker','lineage',%s,'candidate')",
            (loop, sid, json.dumps(raw)),
        )

    drain_cmd = (
        "~/tools/run-drive drain --run /synthetic/project/codex/run-20261219-1 --timeout 4h --json"
    )
    item_a = {
        "repo": "example/test",
        "pr": 21,
        "sha": sha_a,
        "head": head_a,
        "review_head": head_a,
        "verdict": "clear",
        "checks": "pass",
        "merged": True,
        "repairs": 0,
    }
    item_b = {
        "repo": "example/test",
        "pr": 22,
        "sha": sha_b,
        "head": head_b,
        "review_head": head_b,
        "verdict": "clear",
        "checks": "pass",
        "merged": True,
        "repairs": 1,
    }
    item_c = {
        "repo": "example/test",
        "pr": 23,
        "sha": sha_c,
        "head": head_c,
        "review_head": head_c,
        "verdict": "clear",
        "checks": "pending",
        "merged": False,
        "repairs": 0,
    }

    # 1. pi watch_start + loop-watch hook_output receipt carrying drain outcomes (lane_a).
    payload_a = json.dumps({"verb": "drain", "result": {"wake": "empty"}, "outcomes": [item_a]})
    db.execute(
        "INSERT INTO ah.message (agent,event_uid,session_id,namespace,profile,ts,role,"
        "message_class,text,detail,content_sha256,byte_length,source_id,byte_offset) "
        "VALUES ('pi','lw-1',%s,'pi-test','test',%s,'user','hook_output',"
        "'WATCH w-a (drain): phase=done exit_code=0 deadline_hit=false',%s,'x',1,0,0)",
        (
            root_id,
            AT + timedelta(minutes=5),
            json.dumps(
                {
                    "source": "loop-watch",
                    "details": {
                        "id": "w-a",
                        "receipt": {
                            "phase": "done",
                            "command": drain_cmd,
                            "result": {"exit_code": 0, "deadline_hit": False, "signal": None},
                            "tail": [payload_a],
                        },
                    },
                }
            ),
        ),
    )

    # 2. pi watch_start + matched read of receipts/<watch-id>.json (large receipt case, lane_b).
    payload_b = json.dumps({"verb": "drain", "result": {"wake": "deadline"}, "outcomes": [item_b]})
    db.execute(
        "INSERT INTO ah.tool_io (agent,io_uid,session_id,namespace,profile,kind,tool_name,ts,"
        "input_text,output_text,source_id,byte_offset) "
        "VALUES ('pi','ws-b',%s,'pi-test','test','call','watch_start',%s,%s,'watch-id=w-drain-b',0,0)",
        (
            root_id,
            AT + timedelta(minutes=10),
            json.dumps(
                {"command": drain_cmd, "deadline_s": 14700, "interval_s": 60, "label": "drain"}
            ),
        ),
    )
    receipt_b = {
        "phase": "failed",
        "command": drain_cmd,
        "result": {"exit_code": 124, "deadline_hit": False, "signal": None},
        "tail": [payload_b],
    }
    db.execute(
        "INSERT INTO ah.tool_io (agent,io_uid,session_id,namespace,profile,kind,tool_name,ts,"
        "input_text,output_text,source_id,byte_offset) "
        "VALUES ('pi','rd-b',%s,'pi-test','test','call','read',%s,%s,%s,0,0)",
        (
            root_id,
            AT + timedelta(minutes=15),
            json.dumps({"path": "/tmp/loop-wait/pi-drain-root/receipts/w-drain-b.json"}),
            json.dumps(receipt_b),
        ),
    )

    # 3. Direct watch_start / watch_process tool_io with watch-framed drain output (lane_c).
    payload_c = json.dumps({"verb": "drain", "result": {"wake": "empty"}, "outcomes": [item_c]})
    db.execute(
        "INSERT INTO ah.tool_io (agent,io_uid,session_id,namespace,profile,kind,tool_name,ts,"
        "input_text,output_text,source_id,byte_offset) "
        "VALUES ('pi','ws-c',%s,'pi-test','test','call','watch_start',%s,%s,%s,0,0)",
        (
            root_id,
            AT + timedelta(minutes=20),
            json.dumps({"command": drain_cmd, "deadline_s": 14700}),
            f"exit_code=0 deadline_hit=false signal=none\n--- tail ---\n{payload_c}",
        ),
    )

    # 4. Unrelated read of an arbitrary JSON file must never poison lane_a's head.
    poison = json.dumps({"verb": "drain", "outcomes": [dict(item_a, head="f" * 40)]})
    db.execute(
        "INSERT INTO ah.tool_io (agent,io_uid,session_id,namespace,profile,kind,tool_name,ts,"
        "input_text,output_text,source_id,byte_offset) "
        "VALUES ('pi','rd-other',%s,'pi-test','test','call','read',%s,%s,%s,0,0)",
        (
            root_id,
            AT + timedelta(minutes=25),
            json.dumps({"path": "/tmp/other.json"}),
            json.dumps(
                {
                    "phase": "done",
                    "command": drain_cmd,
                    "result": {"exit_code": 0, "deadline_hit": False, "signal": None},
                    "tail": [poison],
                }
            ),
        ),
    )

    # 5. A malformed loop-watch receipt with a non-array tail must never fail the SQL query.
    db.execute(
        "INSERT INTO ah.message (agent,event_uid,session_id,namespace,profile,ts,role,"
        "message_class,text,detail,content_sha256,byte_length,source_id,byte_offset) "
        "VALUES ('pi','lw-scalar',%s,'pi-test','test',%s,'user','hook_output',"
        "'WATCH w-bad (drain): phase=done',%s,'x',1,0,0)",
        (
            root_id,
            AT + timedelta(minutes=26),
            json.dumps(
                {
                    "source": "loop-watch",
                    "details": {
                        "id": "w-bad",
                        "receipt": {
                            "phase": "done",
                            "command": drain_cmd,
                            "result": {"exit_code": 0, "deadline_hit": False, "signal": None},
                            "tail": "not-an-array",
                        },
                    },
                }
            ),
        ),
    )
    db.commit()

    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", READER)
    assert reader.main(["--format", "json", "outcomes", str(loop), "--ns", "pi-test"]) == 0
    result = json.loads(capsys.readouterr().out)
    by_sid = {row["sid"]: row for row in result["sessions"]}
    assert by_sid[lane_a]["head"] == head_a and by_sid[lane_a]["merged"] is True
    assert by_sid[lane_b]["head"] == head_b and by_sid[lane_b]["repairs"] == 1
    assert by_sid[lane_c]["head"] == head_c and by_sid[lane_c]["checks"] == "pending"

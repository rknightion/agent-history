"""A run planned in one session and run by a pi root, and a pi root's codemode writes (protocol v5)."""

import json
import os
from datetime import timedelta

import pytest
from test_loop_identity_pg import conn  # noqa: F401 - real disposable catalogue fixture
from test_loop_links_pg import assistant, header, message, write
from test_loop_run_dialect_pg import (
    AUTHORITY,
    AUTHORITY_BODY,
    CWD,
    ROOT,
    RUN,
    T0,
    refresh,
    run_root,
    stamp,
    tool_write,
)
from test_loop_run_dialect_pg import (
    clean as _clean,
)

from agent_history import load, loops

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN, reason="scratch database not set"
)

clean = _clean

EXECUTOR = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"


def codemode(uid, at, nested, *, name="codemode"):
    """A pi codemode call and its result, whose `nestedCalls` record the tools the script ran."""
    calls = [
        {"id": f"{uid}/{n}", "name": tool, "status": "ok", "durationMs": 5, "arguments": arguments}
        for n, (tool, arguments) in enumerate(nested, 1)
    ]
    return [
        stamp(
            assistant(
                f"{uid}-call",
                [
                    {
                        "type": "toolCall",
                        "id": uid,
                        "name": name,
                        "arguments": {"code": "await tools.read(...)"},
                    }
                ],
                stopReason="toolUse",
            ),
            at,
        ),
        stamp(
            message(
                f"{uid}-result",
                "toolResult",
                [{"type": "text", "text": "Script completed"}],
                toolCallId=uid,
                toolName=name,
                isError=False,
                details={"calls": []},
                nestedCalls={"calls": calls, "complete": True},
            ),
            at + timedelta(seconds=1),
        ),
    ]


def lane_file(source, stem, run_id, uid, at):
    """A pi child transcript under its parent's folder, the layout the loader reads as a lane."""
    write(
        source / "sessions" / "synthetic" / stem / run_id / "session.jsonl",
        [
            stamp(header(uid), at),
            stamp(message("brief", "user", "Lane: synthetic"), at),
            stamp(
                assistant("done", [{"type": "text", "text": "Done."}], stopReason="stop"),
                at + timedelta(minutes=1),
            ),
        ],
    )


def executor(
    source, *, reads=AUTHORITY, at=T0 + timedelta(minutes=10), lanes=3, prompt="Run the plan."
):
    paths = [reads] if isinstance(reads, str) else list(reads)
    stem = f"2026-10-04T09-10-00Z_{EXECUTOR}"
    records = [stamp(header(EXECUTOR), at), stamp(message("ask", "user", prompt), at)]
    records += codemode("rd", at + timedelta(seconds=5), [("read", {"path": p}) for p in paths])
    records.append(
        stamp(
            assistant("idle", [{"type": "text", "text": "Waiting."}], stopReason="stop"),
            at + timedelta(hours=2),
        )
    )
    write(source / "sessions" / "synthetic" / (stem + ".jsonl"), records)
    for n in range(lanes):
        lane_file(
            source,
            stem,
            f"5f000000-0000-4000-8000-00000000000{n}",
            f"1a000000-0000-4000-8000-00000000000{n}",
            at + timedelta(minutes=10 + n),
        )


def session_id(db, uid):
    return db.execute("SELECT id FROM ah.session WHERE session_uid = %s", (uid,)).fetchone()[0]


def run_state(db):
    return db.execute(
        "SELECT l.id, l.root_session_id, l.launch_uid, l.protocol FROM ah.loop_run l WHERE l.mode = 'run'"
    ).fetchall()


def test_pi_root_that_runs_a_planned_run_takes_the_run_and_its_lanes(clean, tmp_path):
    run_root(tmp_path)  # the planning session writes AUTHORITY.md and dispatches nothing
    executor(tmp_path)
    refresh(clean, tmp_path)
    ((run_id, pi, launch_uid, protocol),) = run_state(clean)
    assert pi == session_id(clean, EXECUTOR) and protocol == "v5"
    planner = session_id(clean, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    methods = dict(
        clean.execute(
            "SELECT id, loop_link_method FROM ah.session WHERE loop_run_id = %s", (run_id,)
        )
    )
    lanes = [
        r[0]
        for r in clean.execute(
            "SELECT id FROM ah.session WHERE is_subagent AND root_session_id = %s", (pi,)
        )
    ]
    assert len(lanes) == 3
    assert methods[planner] == "plan" and methods[pi] == "launch"
    assert {methods[lane] for lane in lanes} == {"lineage"}
    assert sorted(
        r[0]
        for r in clean.execute("SELECT session_id FROM ah.lane WHERE loop_run_id = %s", (run_id,))
    ) == sorted(lanes)
    assert clean.execute("SELECT lanes_total FROM ah.loops").fetchone() == (3,)
    # a further pass, including one that revisits the planner, changes nothing
    clean.execute("INSERT INTO ah.dirty_session VALUES (%s) ON CONFLICT DO NOTHING", (planner,))
    refresh(clean)
    assert run_state(clean) == [(run_id, pi, launch_uid, "v5")]
    assert (
        dict(
            clean.execute(
                "SELECT id, loop_link_method FROM ah.session WHERE loop_run_id = %s", (run_id,)
            )
        )
        == methods
    )


def test_a_pi_session_that_never_read_the_authority_file_does_not_take_the_run(clean, tmp_path):
    run_root(tmp_path)
    executor(tmp_path, reads=f"{CWD}/codex/{RUN}/PLAN.md")
    refresh(clean, tmp_path)
    assert run_state(clean)[0][1] != session_id(clean, EXECUTOR)


def test_a_planner_that_dispatched_lanes_keeps_its_run(clean, tmp_path):
    run_root(tmp_path)
    stem = "2026-10-04T09-00-00Z_aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    (tmp_path / "sessions" / "synthetic" / "run-root.jsonl").rename(
        tmp_path / "sessions" / "synthetic" / (stem + ".jsonl")
    )
    lane_file(
        tmp_path,
        stem,
        "5f000000-0000-4000-8000-0000000000aa",
        "1a000000-0000-4000-8000-0000000000aa",
        T0 + timedelta(minutes=2),
    )
    executor(tmp_path)
    refresh(clean, tmp_path)
    planner = session_id(clean, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    assert (
        clean.execute(
            "SELECT count(*) FROM ah.session WHERE is_subagent AND root_session_id = %s", (planner,)
        ).fetchone()[0]
        == 1
    )
    assert run_state(clean)[0][1] == planner


def planner_with_subagent(tmp_path, at):
    run_root(tmp_path)
    stem = "2026-10-04T09-00-00Z_aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    (tmp_path / "sessions" / "synthetic" / "run-root.jsonl").rename(
        tmp_path / "sessions" / "synthetic" / (stem + ".jsonl")
    )
    lane_file(
        tmp_path,
        stem,
        "5f000000-0000-4000-8000-0000000000cc",
        "1a000000-0000-4000-8000-0000000000cc",
        at,
    )


def test_a_planner_that_only_scouted_after_the_executor_finished_hands_over_its_run(
    clean, tmp_path
):
    # the executor's last event is T0 + 2h10m; the planner dispatches a scout at T0 + 5h
    planner_with_subagent(tmp_path, T0 + timedelta(hours=5))
    executor(tmp_path)
    refresh(clean, tmp_path)
    ((run_id, pi, _, _),) = run_state(clean)
    assert pi == session_id(clean, EXECUTOR)
    scout = session_id(clean, "1a000000-0000-4000-8000-0000000000cc")
    lanes = sorted(
        r[0]
        for r in clean.execute(
            "SELECT id FROM ah.session WHERE is_subagent AND root_session_id = %s", (pi,)
        )
    )
    assert len(lanes) == 3
    # the planner's scout is not the run's lane, however many passes run
    refresh(clean)
    clean.execute("INSERT INTO ah.dirty_session VALUES (%s) ON CONFLICT DO NOTHING", (scout,))
    refresh(clean)
    assert clean.execute(
        "SELECT loop_run_id FROM ah.session WHERE id = %s", (scout,)
    ).fetchone() == (None,)
    assert (
        sorted(
            r[0]
            for r in clean.execute(
                "SELECT session_id FROM ah.lane WHERE loop_run_id = %s", (run_id,)
            )
        )
        == lanes
    )
    assert clean.execute("SELECT lanes_total FROM ah.loops").fetchone() == (3,)
    members = {
        r[0] for r in clean.execute("SELECT id FROM ah.session WHERE loop_run_id = %s", (run_id,))
    }
    assert scout not in members


def test_a_planner_that_dispatched_a_lane_while_the_executor_ran_keeps_its_run(clean, tmp_path):
    planner_with_subagent(tmp_path, T0 + timedelta(minutes=30))
    executor(tmp_path)
    refresh(clean, tmp_path)
    assert run_state(clean)[0][1] == session_id(clean, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")


def test_a_pi_root_that_writes_the_authority_file_in_codemode_starts_the_run(clean, tmp_path):
    records = [stamp(header(EXECUTOR), T0), stamp(message("ask", "user", "Plan and run."), T0)]
    records += codemode(
        "wr",
        T0 + timedelta(seconds=10),
        [
            ("write", {"path": AUTHORITY, "content": AUTHORITY_BODY}),
            ("write", {"path": AUTHORITY + ".bak", "content": "x"}),
        ],
    )
    write(tmp_path / "sessions" / "synthetic" / "executor.jsonl", records)
    refresh(clean, tmp_path)
    pi = session_id(clean, EXECUTOR)
    rows = clean.execute(
        "SELECT root_session_id, protocol, goal_path, launch_ts FROM ah.loop_run"
    ).fetchall()
    assert rows == [(pi, "v5", AUTHORITY, T0 + timedelta(seconds=10))]
    assert (
        clean.execute(
            "SELECT loop_run_id, loop_link_method FROM ah.session WHERE id = %s", (pi,)
        ).fetchone()[1]
        == "launch"
    )


def test_lanes_that_arrive_after_the_handover_join_the_run(clean, tmp_path):
    run_root(tmp_path)
    executor(tmp_path, lanes=1)
    refresh(clean, tmp_path)
    ((run_id, pi, _, _),) = run_state(clean)
    assert pi == session_id(clean, EXECUTOR)
    stem = f"2026-10-04T09-10-00Z_{EXECUTOR}"
    lane_file(
        tmp_path,
        stem,
        "5f000000-0000-4000-8000-0000000000bb",
        "1a000000-0000-4000-8000-0000000000bb",
        T0 + timedelta(minutes=40),
    )
    refresh(clean, tmp_path)
    lanes = [
        r[0]
        for r in clean.execute(
            "SELECT id FROM ah.session WHERE is_subagent AND root_session_id = %s", (pi,)
        )
    ]
    assert len(lanes) == 2
    assert sorted(
        r[0]
        for r in clean.execute("SELECT session_id FROM ah.lane WHERE loop_run_id = %s", (run_id,))
    ) == sorted(lanes)
    assert {
        r[0]
        for r in clean.execute("SELECT loop_run_id FROM ah.session WHERE id = ANY(%s)", (lanes,))
    } == {run_id}


def test_one_executor_of_two_runs_splits_its_lanes_by_launch(clean, tmp_path):
    other = "run-20261123-2"
    second = AUTHORITY.replace(RUN, other)
    run_root(
        tmp_path,
        tool_write(
            "authority-two", T0 + timedelta(minutes=1), second, AUTHORITY_BODY.replace(RUN, other)
        ),
    )
    executor(
        tmp_path, reads=[AUTHORITY, second], lanes=3
    )  # every lane starts after the second launch
    refresh(clean, tmp_path)
    pi = session_id(clean, EXECUTOR)
    owners = dict(
        clean.execute("SELECT goal_path, root_session_id FROM ah.loop_run WHERE mode = 'run'")
    )
    assert owners == {AUTHORITY: pi, second: pi}
    first_id = clean.execute(
        "SELECT id FROM ah.loop_run WHERE goal_path = %s", (AUTHORITY,)
    ).fetchone()[0]
    lanes = [
        r[0]
        for r in clean.execute(
            "SELECT id FROM ah.session WHERE is_subagent AND root_session_id = %s", (pi,)
        )
    ]
    assert len(lanes) == 3
    tagged = {
        r[0]
        for r in clean.execute("SELECT loop_run_id FROM ah.session WHERE id = ANY(%s)", (lanes,))
    }
    assert tagged and first_id not in tagged


def test_a_handed_over_run_does_not_keep_the_planners_next_run_as_its_end(clean, tmp_path):
    other = "run-20261123-2"
    run_root(
        tmp_path,
        tool_write(
            "authority-two",
            T0 + timedelta(minutes=1),
            AUTHORITY.replace(RUN, other),
            AUTHORITY_BODY.replace(RUN, other),
        ),
    )
    executor(tmp_path)
    refresh(clean, tmp_path)
    first = clean.execute(
        "SELECT root_session_id, end_evidence, end_ts FROM ah.loop_run WHERE goal_path = %s",
        (AUTHORITY,),
    ).fetchone()
    assert first[0] == session_id(clean, EXECUTOR)
    assert first[1] == "root_last_event"
    assert first[2] > T0 + timedelta(minutes=1)
    status = clean.execute(
        "SELECT l.status FROM ah.loops l JOIN ah.loop_run r USING (launch_uid) WHERE r.goal_path = %s",
        (AUTHORITY,),
    ).fetchone()
    assert status[0] != "finished"


LAUNCH = f"Run protocol v5: read run.md and run-pi.md, then clear the queue in codex/{RUN}/."


def collected(db, *, line1=f"# Authority: project {RUN}", protocol="v5", machine="machine-a"):
    db.execute(
        "INSERT INTO ah.loop_run_metadata(machine,path,kind,sha256,line1,file_mtime,repo_origin,protocol) "
        "VALUES (%s,%s,'authority',%s,%s,%s,'example/project',%s)",
        (machine, AUTHORITY, "a" * 64, line1, T0, protocol),
    )
    db.commit()


def test_a_root_launched_on_a_folder_no_write_created_starts_the_run(clean, tmp_path):
    collected(clean)
    executor(tmp_path, prompt=LAUNCH)
    refresh(clean, tmp_path)
    ((run_id, root, launch_uid, protocol),) = run_state(clean)
    assert root == session_id(clean, EXECUTOR) and protocol == "v5"
    assert clean.execute(
        "SELECT l.goal_path, l.end_evidence, r.repo, r.loop, r.lanes_total "
        "FROM ah.loop_run l JOIN ah.loops r USING (launch_uid)"
    ).fetchall() == [(AUTHORITY, "root_last_event", "example/project", RUN, 3)]
    # a further pass keeps the same row
    clean.execute("INSERT INTO ah.dirty_session VALUES (%s) ON CONFLICT DO NOTHING", (root,))
    refresh(clean)
    assert run_state(clean) == [(run_id, root, launch_uid, "v5")]


@pytest.mark.parametrize(
    "prompt",
    [
        "Run the plan.",
        f"Coordinate the run in codex/{RUN}/.",
        LAUNCH + " Follow run-coordinator.md.",
        LAUNCH + " Carry on from codex/run-20261122-1/.",
        LAUNCH.replace(RUN, RUN + "2"),
        LAUNCH.replace("v5:", "v5.5:"),
    ],
)
def test_a_reader_whose_prompt_does_not_launch_the_folder_starts_no_run(clean, tmp_path, prompt):
    collected(clean)
    executor(tmp_path, prompt=prompt)
    refresh(clean, tmp_path)
    assert run_state(clean) == []


@pytest.mark.parametrize("lanes,copies", [(0, [{}]), (3, []), (3, [{"line1": None}])])
def test_a_prepared_run_needs_lanes_and_a_qualified_collected_copy(clean, tmp_path, lanes, copies):
    for copy in copies:
        collected(clean, **copy)
    executor(tmp_path, prompt=LAUNCH, lanes=lanes)
    refresh(clean, tmp_path)
    assert run_state(clean) == []


def test_a_copy_collected_after_the_transcript_still_starts_the_run(clean, tmp_path):
    executor(tmp_path, prompt=LAUNCH)
    refresh(clean, tmp_path)
    assert run_state(clean) == []
    clean.execute("UPDATE ah.session SET last_event_at = now() WHERE session_uid = %s", (EXECUTOR,))
    collected(clean)
    refresh(clean)  # no session changed since the last pass
    ((_, root, _, _),) = run_state(clean)
    assert root == session_id(clean, EXECUTOR)
    # unchanged headers queue nothing further
    assert load.post_passes(clean)["dirty_sessions"] == 0
    clean.commit()


def test_the_roots_own_late_write_keeps_its_root_and_lanes(clean, tmp_path):
    collected(clean)
    executor(tmp_path, prompt=LAUNCH)
    path = next((tmp_path / "sessions" / "synthetic").glob(f"*_{EXECUTOR}.jsonl"))
    records = path.read_text().splitlines()
    own = tool_write("own", T0 + timedelta(minutes=10, seconds=2), AUTHORITY, AUTHORITY_BODY)
    path.write_text("\n".join(records[:2] + [json.dumps(r) for r in own] + records[2:]) + "\n")

    def write_outcome(outcome):
        clean.execute("UPDATE ah.tool_call SET outcome = %s WHERE tool_name = 'write'", (outcome,))
        clean.execute(
            "INSERT INTO ah.dirty_session SELECT id FROM ah.session WHERE session_uid = %s "
            "ON CONFLICT DO NOTHING",
            (EXECUTOR,),
        )
        refresh(clean)

    refresh(clean, tmp_path)
    clean.execute("UPDATE ah.session SET loop_run_id = NULL, loop_link_method = NULL")
    clean.execute("DELETE FROM ah.loop_run")
    write_outcome("error")  # the write is not evidence yet, so the read starts the run
    ((_, root, read_uid, _),) = run_state(clean)
    write_outcome("ok")
    ((run_id, same_root, write_uid, _),) = run_state(clean)
    assert same_root == root == session_id(clean, EXECUTOR) and write_uid != read_uid
    assert clean.execute(
        "SELECT count(*) FILTER (WHERE id = %s), count(*) FROM ah.session WHERE loop_run_id = %s",
        (root, run_id),
    ).fetchone() == (1, 4)


@pytest.mark.parametrize("copy", [{"protocol": "v5.5"}, {"line1": None}])
def test_a_later_contradicting_copy_withdraws_the_run(clean, tmp_path, copy):
    collected(clean)
    executor(tmp_path, prompt=LAUNCH)
    refresh(clean, tmp_path)
    assert len(run_state(clean)) == 1
    collected(clean, machine="machine-b", **copy)
    refresh(clean)
    assert run_state(clean) == []
    assert clean.execute(
        "SELECT (SELECT count(*) FROM ah.session WHERE loop_run_id IS NOT NULL), "
        "(SELECT count(*) FROM ah.lane), (SELECT count(*) FROM ah.loops)"
    ).fetchone() == (0, 0, 0)


def test_a_lane_started_while_the_read_was_running_does_not_count(clean, tmp_path):
    collected(clean)
    # The read is called 5 seconds after the session starts and completes 1 second later.
    executor(tmp_path, prompt=LAUNCH, lanes=0)
    lane_file(
        tmp_path,
        f"2026-10-04T09-10-00Z_{EXECUTOR}",
        "5f000000-0000-4000-8000-0000000000bb",
        "1a000000-0000-4000-8000-0000000000bb",
        T0 + timedelta(minutes=10, seconds=5, milliseconds=500),
    )
    refresh(clean, tmp_path)
    assert run_state(clean) == []


def test_a_disagreeing_machine_copy_starts_no_run(clean, tmp_path):
    collected(clean)
    collected(clean, machine="machine-b", protocol="v5.5")
    executor(tmp_path, prompt=LAUNCH)
    refresh(clean, tmp_path)
    assert run_state(clean) == []


def test_the_recorded_write_takes_over_a_prepared_run_when_it_arrives_late(clean, tmp_path):
    collected(clean)
    executor(tmp_path, prompt=LAUNCH)
    refresh(clean, tmp_path)
    run_root(tmp_path)
    refresh(clean, tmp_path)
    ((run_id, root, launch_uid, _),) = run_state(clean)
    planner = session_id(clean, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    assert root == session_id(clean, EXECUTOR) and "aaaaaaaa-aaaa" in launch_uid
    links = dict(
        clean.execute(
            "SELECT id, loop_link_method FROM ah.session WHERE loop_run_id = %s", (run_id,)
        )
    )
    assert links.pop(planner) == "plan" and links.pop(root) == "launch"
    assert list(links.values()) == ["lineage"] * 3
    assert clean.execute("SELECT count(*), max(lanes_total) FROM ah.loops").fetchone() == (1, 3)


def test_executor_lookup_reads_a_transcript_once_not_once_per_run(clean, tmp_path):
    """Cost discriminator: twelve runs by one planner must not read a later root's tools twelve times."""
    others = [f"run-20261123-{n}" for n in range(2, 13)]
    run_root(
        tmp_path,
        *(
            tool_write(
                f"authority-{other}",
                T0 + timedelta(minutes=1, seconds=2 * n),
                AUTHORITY.replace(RUN, other),
                AUTHORITY_BODY.replace(RUN, other),
            )
            for n, other in enumerate(others)
        ),
    )
    executor(tmp_path)
    refresh(clean, tmp_path)
    pi, planner = session_id(clean, EXECUTOR), session_id(clean, ROOT)
    owners = dict(clean.execute("SELECT goal_path, root_session_id FROM ah.loop_run"))
    assert len(owners) == 12
    assert owners.pop(AUTHORITY) == pi and set(owners.values()) == {planner}
    # Both roots have long transcripts, among unrelated lanes that make up most of the catalogue.
    clean.execute(
        "INSERT INTO ah.session (agent,session_uid,is_stub,is_subagent,profile) "
        "SELECT 'pi','synthetic-filler-' || n,false,true,'test' FROM generate_series(1,400) n"
    )
    clean.execute(
        "CREATE TEMP TABLE busy AS SELECT s.id, 'busy-' || s.id || '-' || n AS uid "
        "FROM ah.session s, generate_series(1,CASE WHEN s.id IN (%s,%s) THEN 400 ELSE 20 END) n",
        (pi, planner),
    )
    clean.execute(
        "INSERT INTO ah.tool_call (agent,call_uid,session_id,tool_name,started_at,ended_at,outcome,"
        "source_id,byte_offset) SELECT 'pi',uid,id,'read',%s,%s,'ok',0,0 FROM busy",
        (T0 + timedelta(hours=1), T0 + timedelta(hours=1)),
    )
    clean.execute(
        "INSERT INTO ah.tool_io (agent,io_uid,session_id,namespace,profile,kind,tool_name,call_uid,ts,"
        "input_text,source_id,byte_offset) SELECT 'pi',uid,id,'pi-test','test','call','read',uid,%s,"
        '\'{"path": "/synthetic/other.md"}\',0,0 FROM busy',
        (T0 + timedelta(hours=1),),
    )
    clean.execute("DROP TABLE busy")
    clean.commit()
    for table in ("tool_call", "tool_io", "session", "loop_run"):
        clean.execute(f"ANALYZE ah.{table}")
    clean.commit()

    def reads():
        return clean.execute(
            "SELECT sum(seq_tup_read + idx_tup_fetch) FROM pg_stat_xact_user_tables "
            "WHERE relid IN ('ah.tool_io'::regclass, 'ah.tool_call'::regclass)"
        ).fetchone()[0]

    before = reads()
    loops._bind_run_executors(clean, [planner])
    read = reads() - before
    stored = clean.execute(
        "SELECT (SELECT count(*) FROM ah.tool_io WHERE session_id = ANY(%(roots)s)) "
        "+ (SELECT count(*) FROM ah.tool_call WHERE session_id = ANY(%(roots)s))",
        {"roots": [pi, planner]},
    ).fetchone()[0]
    assert read <= 2 * stored, f"read {read} tool rows to match one transcript of {stored}"
    clean.rollback()

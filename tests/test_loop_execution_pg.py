"""Execution, handover, and dispatch evidence in a disposable catalogue."""

import hashlib
import json
import os
from datetime import timedelta

import pytest
from test_loop_identity_pg import conn  # noqa: F401 - disposable catalogue fixture
from test_loop_run_dialect_pg import (
    AUTHORITY,
    AUTHORITY_BODY,
    CLOSEOUT,
    CLOSEOUT_HEADER,
    CWD,
    RUN,
    T0,
    claude_lane,
    collect,
    refresh,
    run_root,
)
from test_loop_run_dialect_pg import clean as _clean

from agent_history import load, loops

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN, reason="scratch database not set"
)
clean = _clean
AT = T0 + timedelta(minutes=5)
END = T0 + timedelta(hours=2)
BATCH = "batch-20261004-2"


def session(db, name, *, agent="codex", at=AT, branch=None):
    return db.execute(
        "INSERT INTO ah.session(agent,session_uid,namespace,profile,is_stub,cwd,git_branch,"
        "first_event_at,last_event_at) VALUES (%s,%s,'project-test','test',false,%s,%s,%s,%s) RETURNING id",
        (agent, name, CWD, branch, at, END + timedelta(hours=1)),
    ).fetchone()[0]


def call(db, sid, uid, name, arguments, *, at=AT, output="ok"):
    db.execute(
        "INSERT INTO ah.tool_call(agent,call_uid,session_id,tool_name,started_at,ended_at,outcome,"
        "source_id,byte_offset) SELECT agent,%s,id,%s,%s,%s,'ok',0,0 FROM ah.session WHERE id=%s",
        (uid, name, at, at + timedelta(seconds=1), sid),
    )
    db.execute(
        "INSERT INTO ah.tool_io(agent,io_uid,session_id,namespace,profile,kind,tool_name,call_uid,"
        "ts,input_text,output_text,source_id,byte_offset) "
        "SELECT agent,%s,id,namespace,profile,'call',%s,%s,%s,%s,%s,0,0 FROM ah.session WHERE id=%s",
        (uid, name, uid, at, json.dumps(arguments), output, sid),
    )


def message(db, sid, kind, text):
    db.execute(
        "INSERT INTO ah.message(agent,event_uid,session_id,namespace,profile,ts,role,message_class,"
        "text,content_sha256,source_id,byte_offset,byte_length) "
        "SELECT agent,'event-'||id,id,'test','test',first_event_at,'user',%s,%s,'x',0,0,1 "
        "FROM ah.session WHERE id=%s",
        (kind, text, sid),
    )


def dirty(db, sid):
    db.execute("INSERT INTO ah.dirty_session VALUES (%s) ON CONFLICT DO NOTHING", (sid,))
    refresh(db)


def test_declared_root_owns_only_its_execution_window_and_reports_merges(clean, tmp_path):
    run_root(tmp_path, authority=AUTHORITY_BODY + "Root: Claude Code\n")
    refresh(clean, tmp_path)
    loop, planner, launch = clean.execute(
        "SELECT id,root_session_id,launch_uid FROM ah.loop_run"
    ).fetchone()
    clean.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (planner,))
    claude_lane(clean, planner, "scout", AT)
    executor = session(clean, "exec", agent="claude")
    call(clean, executor, "read", "Read", {"file_path": AUTHORITY})
    for n in range(3):
        claude_lane(clean, executor, f"worker-{n}", AT + timedelta(minutes=n))
    late = claude_lane(clean, executor, "late", END)
    body = CLOSEOUT_HEADER + "\nprotocol: v5\n\n## Landed\n\n- 2 project pull requests merged.\n"
    call(clean, executor, "write", "Write", {"file_path": CLOSEOUT, "content": body}, at=END)
    collect(clean, body=body, when=END, counts=(0, 0))
    dirty(clean, planner)
    assert clean.execute("SELECT id,root_session_id,launch_uid FROM ah.loop_run").fetchall() == [
        (loop, executor, launch)
    ]
    assert clean.execute(
        "SELECT loop_link_method FROM ah.session WHERE id=%s", (planner,)
    ).fetchone() == ("plan",)
    assert clean.execute("SELECT loop_run_id FROM ah.session WHERE id=%s", (late,)).fetchone() == (
        None,
    )
    assert clean.execute(
        "SELECT root_agent,lanes,merged_prs,lanes_per_merge FROM ah.loop_compare(ARRAY[%s]::bigint[])",
        (loop,),
    ).fetchone() == ("claude", 3, 2, 1.5)
    dirty(clean, executor)
    assert clean.execute("SELECT lanes_total FROM ah.loops").fetchone() == (3,)
    clean.execute("UPDATE ah.loop_run_metadata SET sha256=repeat('a',64)")
    dirty(clean, executor)
    assert clean.execute("SELECT merged_prs,lanes_per_merge FROM ah.v_loop_summary").fetchone() == (
        None,
        None,
    )


def test_a_different_harness_cannot_take_a_declared_run(clean, tmp_path):
    from test_loop_run_pi_executor_pg import executor

    run_root(tmp_path, authority=AUTHORITY_BODY + "Root: Claude Code\n")
    executor(tmp_path)
    refresh(clean, tmp_path)
    assert clean.execute(
        "SELECT count(*) FROM ah.session WHERE loop_link_method='plan'"
    ).fetchone() == (0,)


def test_orca_lanes_need_the_worker_brief_and_dispatch_evidence(clean, tmp_path):
    run_root(tmp_path)
    refresh(clean, tmp_path)
    loop, root = clean.execute("SELECT id,root_session_id FROM ah.loop_run").fetchone()
    clean.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (root,))
    coordinator = session(clean, "coordinator")
    call(clean, root, "dispatched", "status", {}, output="task_00000002 task_00000004a")
    workers = []
    for n in range(6):
        task = f"task_{n:08x}"
        sid = session(clean, task, branch=f"{RUN}/worker" if n != 5 else "main")
        workers.append(sid)
        clean.execute("INSERT INTO ah.dirty_session VALUES (%s) ON CONFLICT DO NOTHING", (sid,))
        folder = RUN if n != 3 else RUN + "0"
        message(clean, sid, "human_prompt", f"Your task ID is: {task}\nWork on {folder}/worker.")
        if n in (0, 1, 3, 5):
            clean.execute(
                "INSERT INTO ah.orca_task_run VALUES (%s,'run_deadbeef',%s)",
                (task, root if n in (0, 3) else coordinator),
            )
    collect(clean)
    refresh(clean)
    refresh(clean)
    assert clean.execute(
        "SELECT session_id,link_method FROM ah.lane WHERE loop_run_id=%s ORDER BY session_id",
        (loop,),
    ).fetchall() == [(sid, "orca") for sid in workers[:3]]
    assert clean.execute("SELECT lanes_total FROM ah.loops").fetchone() == (3,)
    clean.execute("UPDATE ah.loop_run_metadata SET file_mtime=%s", (AT,))
    refresh(clean)
    assert clean.execute("SELECT lanes FROM ah.v_loop_summary").fetchone() == (0,)
    # The comparison displays zero, while a live projection without indexed lanes stays NULL.
    assert clean.execute("SELECT lanes_total FROM ah.loops").fetchone() == (None,)
    assert clean.execute(
        "SELECT count(*) FROM ah.session WHERE id=ANY(%s) AND loop_run_id IS NOT NULL", (workers,)
    ).fetchone() == (0,)


def rows_read(db, table):
    """Rows this transaction has fetched from one table, by index or by sequential scan."""
    return db.execute(
        "SELECT seq_tup_read+COALESCE(idx_tup_fetch,0) FROM pg_stat_xact_user_tables "
        "WHERE schemaname='ah' AND relname=%s",
        (table,),
    ).fetchone()[0]


def test_orca_lanes_search_the_root_output_only_for_workers_that_name_the_run(clean, tmp_path):
    """Workers of other projects start inside the window too. They must not cost a transcript read each."""
    run_root(tmp_path)
    refresh(clean, tmp_path)
    loop, root = clean.execute("SELECT id,root_session_id FROM ah.loop_run").fetchone()
    clean.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (root,))
    for n in range(50):
        call(clean, root, f"noise-{n}", "status", {}, output="nothing dispatched")
    call(clean, root, "dispatched", "status", {}, output="task_0000000a", at=AT)
    for n in range(20):
        task = f"task_{n:08x}"
        sid = session(clean, task)
        clean.execute("UPDATE ah.session SET orca_task_id=%s WHERE id=%s", (task, sid))
        folder = RUN if n == 10 else "run-20261004-99"
        message(clean, sid, "human_prompt", f"Your task ID is: {task}\nWork on {folder}/worker.")
    clean.commit()
    clean.execute("CREATE TEMP TABLE IF NOT EXISTS dirty_now (session_id bigint PRIMARY KEY)")
    # Row estimates move the join order between passes. Pin the written order so that the bound
    # rests on the query, not on what the planner guessed this time.
    clean.execute("SET LOCAL join_collapse_limit=1")
    transcript = clean.execute("SELECT count(*) FROM ah.tool_io").fetchone()[0]
    before = rows_read(clean, "tool_io")
    loops.refresh_orca_lanes(clean)
    read = rows_read(clean, "tool_io") - before
    assert clean.execute(
        "SELECT s.orca_task_id,n.link_method FROM ah.lane n JOIN ah.session s ON s.id=n.session_id "
        "WHERE n.loop_run_id=%s",
        (loop,),
    ).fetchall() == [("task_0000000a", "orca")]
    assert read <= transcript, f"one worker names the run but {read} of {transcript} rows were read"


def unlinked_orca_workers(db, tmp_path):
    """A settled catalogue: one worker names the run without dispatch evidence, the others name another run."""
    run_root(tmp_path)
    refresh(db, tmp_path)
    loop, root = db.execute("SELECT id,root_session_id FROM ah.loop_run").fetchone()
    db.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (root,))
    call(db, root, "noise", "status", {}, output="nothing dispatched")
    workers = []
    for n in range(5):
        task = f"task_{n:08x}"
        workers.append(session(db, task))
        folder = RUN if n == 0 else "run-20261004-99"
        message(
            db, workers[-1], "human_prompt", f"Your task ID is: {task}\nWork on {folder}/worker."
        )
        db.execute(
            "INSERT INTO ah.dirty_session VALUES (%s) ON CONFLICT DO NOTHING", (workers[-1],)
        )
    refresh(db)
    assert db.execute("SELECT count(*) FROM ah.lane").fetchone() == (0,)
    assert db.execute(
        "SELECT count(*) FROM ah.session WHERE orca_task_id IS NOT NULL"
    ).fetchone() == (5,)
    return loop, root, workers


@pytest.mark.parametrize("busy", [False, True], ids=["quiet", "unrelated-session"])
def test_unlinked_orca_workers_are_not_searched_again_when_nothing_relevant_changed(
    clean, tmp_path, busy
):
    unlinked_orca_workers(clean, tmp_path)
    other = session(clean, "unrelated")
    message(clean, other, "human_prompt", "Work on something else.")
    clean.commit()
    clean.execute("CREATE TEMP TABLE IF NOT EXISTS dirty_now (session_id bigint PRIMARY KEY)")
    if busy:
        clean.execute("INSERT INTO dirty_now VALUES (%s)", (other,))
    before = {table: rows_read(clean, table) for table in ("message", "tool_io")}
    loops.refresh_orca_lanes(clean)
    read = {table: rows_read(clean, table) - count for table, count in before.items()}
    assert read == {"message": 0, "tool_io": 0}, f"transcript rows read again: {read}"


@pytest.mark.parametrize("change", ["root-output", "task-mapping", "worker-prompt", "run-window"])
def test_an_unlinked_orca_worker_still_links_when_its_evidence_arrives(clean, tmp_path, change):
    loop, root, workers = unlinked_orca_workers(clean, tmp_path)
    worker, task = workers[0], "task_00000000"
    if change == "root-output":
        call(clean, root, "late", "status", {}, output=task, at=AT + timedelta(minutes=1))
        dirty(clean, root)
    elif change == "task-mapping":
        clean.execute("INSERT INTO ah.orca_task_run VALUES (%s,'run_deadbeef',%s)", (task, root))
        refresh(clean)
    elif change == "worker-prompt":
        worker, task = workers[1], "task_00000001"
        call(clean, root, "late", "status", {}, output=task, at=AT + timedelta(minutes=1))
        dirty(clean, root)
        assert clean.execute("SELECT count(*) FROM ah.lane").fetchone() == (0,)
        clean.execute(
            "UPDATE ah.message SET text=%s WHERE session_id=%s",
            (f"Your task ID is: {task}\nWork on {RUN}/worker.", worker),
        )
        dirty(clean, worker)
    else:
        # The evidence was there, but the run had ended before this worker started.
        collect(clean, when=AT)
        call(clean, root, "late", "status", {}, output=task, at=AT)
        dirty(clean, root)
        assert clean.execute("SELECT end_evidence FROM ah.loop_run").fetchone() == ("closeout",)
        assert clean.execute("SELECT count(*) FROM ah.lane").fetchone() == (0,)
        clean.execute("UPDATE ah.loop_run_metadata SET file_mtime=%s", (END,))
        clean.commit()
        assert load.post_passes(clean)["dirty_sessions"] == 0
    assert clean.execute("SELECT loop_run_id,session_id,link_method FROM ah.lane").fetchall() == [
        (loop, worker, "orca")
    ]


@pytest.mark.parametrize("mapped", [False, True], ids=["root-output", "task-mapping"])
def test_orca_worker_links_after_the_roots_last_event(clean, tmp_path, mapped):
    run_root(tmp_path)
    refresh(clean, tmp_path)
    loop, root, last = clean.execute(
        "SELECT id,root_session_id,end_ts FROM ah.loop_run WHERE end_evidence='root_last_event'"
    ).fetchone()
    clean.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (root,))
    task = "task_cafefeed"
    worker = session(clean, "worker", at=last + timedelta(minutes=1))
    message(clean, worker, "human_prompt", f"Your task ID is: {task}\nWork on {RUN}/worker.")
    if mapped:
        clean.execute("INSERT INTO ah.orca_task_run VALUES (%s,'run_deadbeef',%s)", (task, root))
    else:
        call(clean, root, "dispatched", "status", {}, at=last, output=task)
    dirty(clean, worker)
    assert clean.execute("SELECT loop_run_id,session_id,link_method FROM ah.lane").fetchall() == [
        (loop, worker, "orca")
    ]
    assert clean.execute("SELECT status,lanes_total FROM ah.loops").fetchone() == ("stale", 1)


def test_collected_closeout_admits_an_existing_orca_worker_without_dirty_sessions(clean, tmp_path):
    run_root(tmp_path)
    refresh(clean, tmp_path)
    loop, root, last = clean.execute(
        "SELECT id,root_session_id,end_ts FROM ah.loop_run WHERE end_evidence='root_last_event'"
    ).fetchone()
    clean.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (root,))
    started = last + timedelta(minutes=1)
    worker = session(clean, "late-worker", at=started)
    clean.execute("UPDATE ah.session SET last_event_at=%s WHERE id=%s", (started, worker))
    message(clean, worker, "human_prompt", f"Your task ID is: task_cafefeed\nWork on {RUN}/late.")
    clean.execute(
        "INSERT INTO ah.orca_task_run VALUES ('task_cafefeed','run_deadbeef',%s)", (root,)
    )
    clean.execute(
        "INSERT INTO ah.llm_call(agent,response_id,session_id,ts,model,output,source_id,byte_offset) "
        "VALUES ('codex','worker-response',%s,%s,'synthetic-worker',15,0,0)",
        (worker, started),
    )
    collect(clean, when=started)
    dirty(clean, worker)
    assert clean.execute(
        "SELECT orca_task_id,loop_run_id FROM ah.session WHERE id=%s", (worker,)
    ).fetchone() == ("task_cafefeed", None)

    clean.execute(
        "UPDATE ah.loop_run_metadata SET file_mtime=%s", (started + timedelta(minutes=1),)
    )
    clean.commit()
    assert load.post_passes(clean)["dirty_sessions"] == 0
    assert clean.execute(
        "SELECT end_evidence,lanes,codex_output FROM ah.v_loop_summary WHERE loop_run_id=%s",
        (loop,),
    ).fetchone() == ("closeout", 1, 15)
    assert clean.execute("SELECT lanes_total FROM ah.loops").fetchone() == (1,)
    assert clean.execute("SELECT session_id,link_method FROM ah.lane").fetchall() == [
        (worker, "orca")
    ]


@pytest.mark.parametrize("same_root", [False, True], ids=["across-roots", "same-root"])
def test_replacement_ends_the_previous_run_and_unlinks_late_workers(clean, tmp_path, same_root):
    run_root(tmp_path)
    refresh(clean, tmp_path)
    loop, root, last = clean.execute("SELECT id,root_session_id,end_ts FROM ah.loop_run").fetchone()
    clean.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (root,))
    cutoff = last + timedelta(minutes=1)
    task = "task_cafefeed"
    worker = session(clean, "late-worker", at=cutoff)
    clean.execute("UPDATE ah.session SET last_event_at=%s WHERE id=%s", (cutoff, worker))
    message(clean, worker, "human_prompt", f"Your task ID is: {task}\nWork on {RUN}/worker.")
    clean.execute("INSERT INTO ah.orca_task_run VALUES (%s,'run_deadbeef',%s)", (task, root))
    dirty(clean, worker)
    assert clean.execute(
        "SELECT session_id FROM ah.lane WHERE loop_run_id=%s", (loop,)
    ).fetchall() == [(worker,)]

    successor = root if same_root else session(clean, "successor", agent="pi", at=cutoff)
    folder = RUN.replace("-1", "-2") if same_root else RUN
    if not same_root:
        # Independent profile: this authority write is not a rewrite by the first root's coordinator.
        clean.execute("UPDATE ah.session SET profile='other' WHERE id=%s", (successor,))
    call(
        clean,
        successor,
        "next-authority",
        "write",
        {"path": AUTHORITY.replace(RUN, folder), "content": AUTHORITY_BODY.replace(RUN, folder)},
        at=cutoff,
    )
    clean.execute("UPDATE ah.session SET last_event_at=%s WHERE id=%s", (cutoff, successor))
    dirty(clean, successor)
    assert clean.execute(
        "SELECT r.root_session_id,r.end_evidence,r.end_ts,l.status "
        "FROM ah.loop_run r JOIN ah.loops l USING (launch_uid) ORDER BY r.launch_ts"
    ).fetchall() == [
        (root, "next_launch", cutoff, "finished"),
        (successor, "root_last_event", cutoff, "stale"),
    ]
    assert (
        clean.execute("SELECT session_id FROM ah.lane WHERE loop_run_id=%s", (loop,)).fetchall()
        == []
    )
    assert clean.execute(
        "SELECT loop_run_id,loop_link_method FROM ah.session WHERE id=%s", (worker,)
    ).fetchone() == (
        None,
        None,
    )

    if not same_root:
        # An older catalogue can already have indexed both runs without settling the first one's end.
        clean.execute("UPDATE ah.loop_run SET end_evidence=NULL,end_ts=NULL WHERE id=%s", (loop,))
        clean.execute(
            "UPDATE ah.loops SET status='stale' WHERE end_ts=%s AND status='finished'", (cutoff,)
        )
        clean.execute(
            "UPDATE ah.meta SET value=(value::jsonb - 'successor_ends')::text "
            "WHERE key='loops_run_projection_v1'"
        )
        assert load.post_passes(clean)["dirty_sessions"] == 0
        assert clean.execute(
            "SELECT end_evidence,end_ts FROM ah.loop_run WHERE id=%s", (loop,)
        ).fetchone() == ("next_launch", cutoff)


def test_unversioned_batch_needs_a_plan_link_and_a_spawned_report(clean):
    root = session(clean, "batch")
    clean.execute(
        "INSERT INTO ah.artifact(agent,event_uid,session_id,ts,kind,action,path,evidence_type,source_id,byte_offset) "
        "VALUES ('codex','plan',%s,%s,'document','linked',%s,'assistant_link',0,0)",
        (root, END, f"{CWD}/codex/{BATCH}/PLAN.md"),
    )
    dirty(clean, root)
    assert clean.execute("SELECT count(*) FROM ah.loop_run").fetchone() == (0,)
    for n in range(3):
        child = claude_lane(clean, root, f"child-{n}", AT + timedelta(minutes=n))
        clean.execute(
            "INSERT INTO ah.subagent_spawn(agent,spawn_uid,parent_session_id,child_session_id,spawned_at,"
            "source_id,byte_offset) VALUES ('codex',%s,%s,%s,%s,0,0)",
            (f"spawn-{n}", root, child, AT + timedelta(minutes=n)),
        )
        message(clean, child, "subagent_report", f"Returned {BATCH}/worker-{n}.")
    dirty(clean, root)
    dirty(clean, root)
    assert clean.execute(
        "SELECT mode,protocol,root_agent,lanes,subagents FROM ah.v_loop_summary"
    ).fetchall() == [("batch", None, "codex", 3, 3)]
    assert clean.execute("SELECT loop,lanes_total FROM ah.loops").fetchone() == (BATCH, 3)


def test_coordinator_authority_rewrite_does_not_split_run_or_detach_lanes(clean, tmp_path):
    """A coordinator rewriting AUTHORITY.md mid-run never creates a second run or detaches lanes."""
    v55_authority = AUTHORITY_BODY.replace("protocol: v5", "protocol: v5.5") + "Root: pi\n"
    run_root(tmp_path, authority=v55_authority)
    refresh(clean, tmp_path)
    loop, planner, launch = clean.execute(
        "SELECT id,root_session_id,launch_uid FROM ah.loop_run"
    ).fetchone()
    clean.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (planner,))

    executor = session(clean, "pi-exec", agent="pi", at=T0 + timedelta(minutes=1))
    call(clean, executor, "read-auth", "read", {"path": AUTHORITY}, at=T0 + timedelta(minutes=2))
    pre_lanes = [
        claude_lane(clean, executor, f"pre-{n}", T0 + timedelta(minutes=5 + n)) for n in range(2)
    ]
    post_lanes = [
        claude_lane(clean, executor, f"post-{n}", T0 + timedelta(minutes=45 + n)) for n in range(2)
    ]
    closeout_body = (
        f"{CLOSEOUT_HEADER}\nprotocol: v5.5\n\n## Landed\n- #1 First\n\n"
        "## Measures\n\n"
        "| Metric | Target | Whole run | Busiest three hours |\n"
        "| --- | --- | --- | --- |\n"
        "| Merges | - | 14 (4.667/h) | 8 (2.667/h) |\n"
    )
    call(
        clean,
        executor,
        "write-closeout",
        "write",
        {"path": CLOSEOUT, "content": closeout_body},
        at=END,
    )
    collect(clean, body=closeout_body, protocol="v5.5", when=END, counts=(14, 1))

    # Attached coordinator reads AUTHORITY.md and rewrites it mid-run with an owner ruling.
    coordinator = session(clean, "coord-claude", agent="claude", at=T0 + timedelta(minutes=25))
    call(
        clean,
        coordinator,
        "coord-read",
        "Read",
        {"file_path": AUTHORITY},
        at=T0 + timedelta(minutes=29),
    )
    call(
        clean,
        coordinator,
        "coord-write",
        "Write",
        {"file_path": AUTHORITY, "content": v55_authority + "\n### Coordinator decisions\n- D1\n"},
        at=T0 + timedelta(minutes=30),
    )
    dirty(clean, planner)
    dirty(clean, coordinator)

    assert clean.execute(
        "SELECT id,root_session_id,launch_uid,end_evidence,merged_prs FROM ah.loop_run"
    ).fetchall() == [(loop, executor, launch, "closeout", 14)]
    assert clean.execute(
        "SELECT loop_run_id FROM ah.session WHERE id=%s", (coordinator,)
    ).fetchone() == (None,)
    assert sorted(
        r[0] for r in clean.execute("SELECT session_id FROM ah.lane WHERE loop_run_id=%s", (loop,))
    ) == sorted(pre_lanes + post_lanes)
    assert clean.execute(
        "SELECT lanes_total,tasks_landed,parks_total,status FROM ah.loops"
    ).fetchone() == (4, 14, 1, "finished")


@pytest.mark.parametrize("coord_agent", ["claude", "pi"])
def test_coordinator_rewrite_without_prior_read_still_preserves_active_run(
    clean, tmp_path, coord_agent
):
    """Even without a structured Read, a secondary rewrite during an active run never splits it."""
    v55_authority = AUTHORITY_BODY.replace("protocol: v5", "protocol: v5.5") + "Root: pi\n"
    run_root(tmp_path, authority=v55_authority)
    refresh(clean, tmp_path)
    loop, planner, launch = clean.execute(
        "SELECT id,root_session_id,launch_uid FROM ah.loop_run"
    ).fetchone()
    clean.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (planner,))

    executor = session(clean, f"pi-exec-{coord_agent}", agent="pi", at=T0 + timedelta(minutes=1))
    call(clean, executor, "read-auth", "read", {"path": AUTHORITY}, at=T0 + timedelta(minutes=2))
    lanes = [
        claude_lane(clean, executor, f"w-pre-{coord_agent}", T0 + timedelta(minutes=5)),
        claude_lane(clean, executor, f"w-post-{coord_agent}", T0 + timedelta(minutes=45)),
    ]
    dirty(clean, planner)

    coordinator = session(
        clean, f"coord-noread-{coord_agent}", agent=coord_agent, at=T0 + timedelta(minutes=25)
    )
    write_tool = "Write" if coord_agent == "claude" else "write"
    write_key = "file_path" if coord_agent == "claude" else "path"
    call(
        clean,
        coordinator,
        f"coord-write-{coord_agent}",
        write_tool,
        {write_key: AUTHORITY, "content": v55_authority + "\n### Coordinator decisions\n- D2\n"},
        at=T0 + timedelta(minutes=30),
    )
    dirty(clean, coordinator)

    assert clean.execute(
        "SELECT id,root_session_id,launch_uid,end_evidence FROM ah.loop_run"
    ).fetchall() == [(loop, executor, launch, "root_last_event")]
    assert sorted(
        r[0] for r in clean.execute("SELECT session_id FROM ah.lane WHERE loop_run_id=%s", (loop,))
    ) == sorted(lanes)


@pytest.mark.parametrize("closed", [True, False])
def test_stale_duplicate_coordinator_run_is_reconciled_without_dirty_sessions(
    clean, tmp_path, closed
):
    """A pre-existing bogus coordinator loop_run row is retracted and post-split lanes restored."""
    v55_authority = AUTHORITY_BODY.replace("protocol: v5", "protocol: v5.5") + "Root: pi\n"
    run_root(tmp_path, authority=v55_authority)
    refresh(clean, tmp_path)
    loop, planner, launch = clean.execute(
        "SELECT id,root_session_id,launch_uid FROM ah.loop_run"
    ).fetchone()
    clean.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (planner,))

    executor = session(clean, "pi-exec-stale", agent="pi", at=T0 + timedelta(minutes=1))
    call(clean, executor, "read-auth", "read", {"path": AUTHORITY}, at=T0 + timedelta(minutes=2))
    pre_lane = claude_lane(clean, executor, "pre", T0 + timedelta(minutes=5))
    post_lane = claude_lane(clean, executor, "post", T0 + timedelta(minutes=45))
    split_at = T0 + timedelta(minutes=30)
    closeout_body = (
        f"{CLOSEOUT_HEADER}\nprotocol: v5.5\n\n## Landed\n- #1 First\n\n"
        "## Measures\n\n"
        "| Metric | Target | Whole run | Busiest three hours |\n"
        "| --- | --- | --- | --- |\n"
        "| Merges | - | 12 (6/h) | 9 (3/h) |\n"
    )
    if closed:
        call(
            clean,
            executor,
            "write-closeout",
            "write",
            {"path": CLOSEOUT, "content": closeout_body},
            at=END,
        )
    dirty(clean, planner)

    # Seed the pre-fix corrupted catalogue state directly: coordinator row splits the run at split_at
    # and detaches post_lane.
    coordinator = session(clean, "coord-stale", agent="claude", at=T0 + timedelta(minutes=25))
    call(
        clean,
        coordinator,
        "coord-read-stale",
        "Read",
        {"file_path": AUTHORITY},
        at=T0 + timedelta(minutes=29),
    )
    call(
        clean,
        coordinator,
        "coord-write-stale",
        "Write",
        {"file_path": AUTHORITY, "content": v55_authority + "\n### Coordinator decisions\n- D1\n"},
        at=split_at,
    )
    bogus_uid = "claude/coord-stale/:coord-write-stale"
    bogus_id = clean.execute(
        "INSERT INTO ah.loop_run(launch_uid,root_session_id,status,repo_slug,naming,mode,"
        "report_path,goal_path,launch_ts,end_ts,end_evidence,protocol) "
        "VALUES (%s,%s,'resolved','synthetic-project','run','run',%s,%s,%s,%s,%s,'v5.5') "
        "RETURNING id",
        (
            bogus_uid,
            coordinator,
            CLOSEOUT,
            AUTHORITY,
            split_at,
            END if closed else END + timedelta(hours=1),
            "closeout" if closed else "root_last_event",
        ),
    ).fetchone()[0]
    clean.execute(
        "INSERT INTO ah.loops(launch_uid,status,launch_ts,end_ts,observed_at) "
        "VALUES (%s,%s,%s,%s,now())",
        (bogus_uid, "finished" if closed else "stale", split_at, END),
    )
    clean.execute(
        "UPDATE ah.session SET loop_run_id=%s, loop_link_method='launch' WHERE id=%s",
        (bogus_id, coordinator),
    )
    clean.execute(
        "UPDATE ah.loop_run SET end_ts=%s, end_evidence='next_launch', merged_prs=NULL WHERE id=%s",
        (split_at, loop),
    )
    clean.execute(
        "UPDATE ah.loops SET status='finished', end_ts=%s, lanes_total=1, "
        "tasks_landed=NULL, tasks_done=NULL, parks_total=NULL WHERE launch_uid=%s",
        (split_at, launch),
    )
    clean.execute(
        "UPDATE ah.session SET loop_run_id=NULL, loop_link_method=NULL WHERE id=%s", (post_lane,)
    )
    clean.execute("DELETE FROM ah.lane WHERE loop_run_id=%s AND session_id=%s", (loop, post_lane))
    if closed:
        collect(clean, body=closeout_body, protocol="v5.5", when=END, counts=(12, 2))
        clean.execute("UPDATE ah.loop_run_metadata SET seen_at = now() - interval '1 day'")
    clean.execute("DELETE FROM ah.dirty_session")
    clean.execute("DELETE FROM ah.error_classification_pending")
    clean.commit()

    # Reconcile on an idle post-pass (zero dirty sessions).
    assert load.post_passes(clean)["dirty_sessions"] == 0
    clean.commit()

    assert clean.execute(
        "SELECT id,root_session_id,launch_uid,end_evidence,merged_prs FROM ah.loop_run"
    ).fetchall() == [
        (
            loop,
            executor,
            launch,
            "closeout" if closed else "root_last_event",
            12 if closed else None,
        )
    ]
    assert clean.execute(
        "SELECT loop_run_id FROM ah.session WHERE id=%s", (coordinator,)
    ).fetchone() == (None,)
    assert sorted(
        r[0] for r in clean.execute("SELECT session_id FROM ah.lane WHERE loop_run_id=%s", (loop,))
    ) == sorted([pre_lane, post_lane])
    expected_loops = (2, 12, 2, "finished") if closed else (2, None, None, "stale")
    assert (
        clean.execute("SELECT lanes_total,tasks_landed,parks_total,status FROM ah.loops").fetchone()
        == expected_loops
    )


def test_migration_085_backfills_v55_measures_merges_without_transcript_change(clean, tmp_path):
    """Applying migration 085 queues retained run roots so Measures merge totals backfill."""
    v55_authority = AUTHORITY_BODY.replace("protocol: v5", "protocol: v5.5") + "Root: pi\n"
    run_root(tmp_path, authority=v55_authority)
    refresh(clean, tmp_path)
    loop, planner, launch = clean.execute(
        "SELECT id,root_session_id,launch_uid FROM ah.loop_run"
    ).fetchone()
    clean.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (planner,))
    executor = session(clean, "pi-exec-085", agent="pi", at=T0 + timedelta(minutes=1))
    call(clean, executor, "read-auth", "read", {"path": AUTHORITY}, at=T0 + timedelta(minutes=2))
    claude_lane(clean, executor, "w1", T0 + timedelta(minutes=5))
    closeout_body = (
        f"{CLOSEOUT_HEADER}\nprotocol: v5.5\n\n## Landed\n- #1 First\n\n"
        "## Measures\n\n"
        "| Metric | Target | Whole run | Busiest three hours |\n"
        "| --- | --- | --- | --- |\n"
        "| Merges | - | 85 (3.826/h) | 36 (12/h) |\n"
    )
    call(
        clean,
        executor,
        "write-closeout",
        "write",
        {"path": CLOSEOUT, "content": closeout_body},
        at=END,
    )
    collect(clean, body=closeout_body, protocol="v5.5", when=END, counts=(85, 0))
    dirty(clean, planner)
    assert clean.execute("SELECT merged_prs FROM ah.loop_run WHERE id=%s", (loop,)).fetchone() == (
        85,
    )

    # Simulate a pre-085 catalogue: finished run, old metadata, merged_prs NULL, no dirty rows.
    clean.execute("UPDATE ah.loop_run SET merged_prs=NULL WHERE id=%s", (loop,))
    clean.execute("UPDATE ah.loop_run_metadata SET seen_at = now() - interval '1 day'")
    clean.execute("DELETE FROM ah.dirty_session")
    clean.execute("DELETE FROM ah.meta WHERE key='migration:085_requeue_run_attribution.sql'")
    load.apply_schema(clean, force=True)
    refresh(clean)
    assert clean.execute(
        "SELECT merged_prs FROM ah.loop_run WHERE launch_uid=%s", (launch,)
    ).fetchone() == (85,)


def test_pi_children_stay_linked_across_days_and_coordinator_rewrite(clean, tmp_path):
    authority = AUTHORITY_BODY.replace("protocol: v5", "protocol: v5.5") + "Root: pi\n"
    run_root(tmp_path, authority=authority)
    refresh(clean, tmp_path)
    loop, planner = clean.execute("SELECT id,root_session_id FROM ah.loop_run").fetchone()
    clean.execute("UPDATE ah.session SET profile='test' WHERE id=%s", (planner,))
    executor = session(clean, "multi-day", agent="pi")
    clean.execute(
        "UPDATE ah.session SET last_event_at=%s WHERE id=%s", (AT + timedelta(days=3), executor)
    )
    call(clean, executor, "read-auth", "read", {"path": AUTHORITY})
    for n in range(3):
        at = AT + timedelta(days=n, minutes=10)
        clean.execute(
            "INSERT INTO ah.session (agent, session_uid, is_stub, is_subagent, root_session_id, "
            "parent_session_uid, parent_session_id, first_event_at, last_event_at, agent_type) "
            "VALUES ('pi', %s, false, true, %s, 'multi-day', %s, %s, %s, 'worker')",
            (f"child-{n}", executor, executor, at, at),
        )
    end = AT + timedelta(days=3)
    body = CLOSEOUT_HEADER + "\nprotocol: v5.5\n\n## Landed\n- #1 Synthetic\n"
    call(clean, executor, "close", "write", {"path": CLOSEOUT, "content": body}, at=end)
    collect(clean, body=body, protocol="v5.5", when=end, counts=(1, 0))
    coordinator = session(clean, "coordinator", agent="claude")
    call(
        clean,
        coordinator,
        "coord-write",
        "Write",
        {"file_path": AUTHORITY, "content": authority},
        at=AT + timedelta(hours=1),
    )
    dirty(clean, planner)
    dirty(clean, coordinator)
    assert clean.execute("SELECT id, root_session_id FROM ah.loop_run").fetchall() == [
        (loop, executor)
    ]
    assert clean.execute(
        "SELECT loop_run_id, count(*) FROM ah.session WHERE root_session_id=%s AND is_subagent GROUP BY 1",
        (executor,),
    ).fetchall() == [(loop, 3)]


# ---- a run whose AUTHORITY.md only a shell heredoc created -------------------------------------

HEREDOC_RUN = "run-20261004-3"
HEREDOC_PATH = f"{CWD}/codex/{HEREDOC_RUN}/AUTHORITY.md"
HEREDOC_LINE1 = f"# Authority: project {HEREDOC_RUN}"
WRITTEN = T0 + timedelta(minutes=20)


def body_of(root):
    return f"{HEREDOC_LINE1}\nprotocol: v5.5\n" + (f"Root: {root}\n" if root else "") + "\nScope.\n"


def heredoc_call(
    db, sid, *, root="Claude Code", uid="heredoc", at=WRITTEN, target="$R/AUTHORITY.md"
):
    command = (
        f"R=codex/{HEREDOC_RUN}; mkdir -p $R\ncat > {target} <<'EOF'\n{body_of(root)}EOF\necho ok"
    )
    call(db, sid, f"{uid}-{sid}", "Bash", {"command": command}, at=at)


def authority_copy(db, *, path=HEREDOC_PATH, machine="machine-a", protocol="v5.5", when=None):
    db.execute(
        "INSERT INTO ah.loop_run_metadata(machine,path,kind,sha256,line1,file_mtime,repo_origin,protocol) "
        "VALUES (%s,%s,'authority',%s,%s,%s,'example/project',%s)",
        (machine, path, "a" * 64, HEREDOC_LINE1, when or WRITTEN + timedelta(hours=1), protocol),
    )
    db.commit()


def runs(db):
    """Every run by its evidence rather than by ids that depend on the insertion order."""
    return db.execute(
        "SELECT l.goal_path,r.session_uid,split_part(l.launch_uid,'/',2),l.launch_ts,l.protocol "
        "FROM ah.loop_run l JOIN ah.session r ON r.id=l.root_session_id WHERE l.mode='run' "
        "ORDER BY l.goal_path,l.launch_ts"
    ).fetchall()


def links(db):
    return dict(
        db.execute(
            "SELECT s.session_uid,s.loop_link_method FROM ah.session s WHERE s.loop_run_id IS NOT NULL"
        ).fetchall()
    )


def after(minutes):
    return WRITTEN + timedelta(minutes=minutes)


def claude_root(db, *, root="Claude Code"):
    """An interactive root that writes the file itself, dispatches lanes and an Orca worker."""
    sid = session(db, "root", agent="claude", at=T0)
    claude_lane(db, sid, "earlier", after(-5))
    heredoc_call(db, sid, root=root)
    for n in range(3):
        claude_lane(db, sid, f"lane-{n}", after(1 + n))
    task = "task_0000000a"
    call(db, sid, "dispatch", "status", {}, output=task, at=after(5))
    worker = session(db, "orca-worker", at=after(6))
    db.execute("UPDATE ah.session SET orca_task_id=%s WHERE id=%s", (task, worker))
    message(
        db, worker, "human_prompt", f"Your task ID is: {task}\nRead codex/{HEREDOC_RUN}/LANE.md."
    )
    return [sid, worker]


CLAUDE_ROOT_LINKS = {
    "root": "launch",
    "lane-lane-0": "lineage",
    "lane-lane-1": "lineage",
    "lane-lane-2": "lineage",
    "orca-worker": "orca",
}


@pytest.mark.parametrize("copy_first", [True, False])
def test_a_root_that_wrote_its_authority_in_a_heredoc_owns_the_run(clean, copy_first):
    if copy_first:
        authority_copy(clean)
    sids = claude_root(clean)
    for sid in sids:
        dirty(clean, sid)
    if not copy_first:
        assert runs(clean) == []
        authority_copy(clean)
        refresh(clean)  # only the collected header is new
    expected = [(HEREDOC_PATH, "root", "root", WRITTEN, "v5.5")]
    assert runs(clean) == expected and links(clean) == CLAUDE_ROOT_LINKS
    before = clean.execute("SELECT * FROM ah.loop_run").fetchall()
    assert clean.execute("SELECT loop,repo,lanes_total FROM ah.loops").fetchall() == [
        (HEREDOC_RUN, "example/project", 4)
    ]
    assert load.post_passes(clean)["dirty_sessions"] == 0
    dirty(clean, sids[0])
    assert clean.execute("SELECT * FROM ah.loop_run").fetchall() == before
    assert links(clean) == CLAUDE_ROOT_LINKS


STALE_COPIES = {
    "saved-earlier": ("file_mtime=file_mtime - interval '1 day'", "file_mtime=%s"),
    "other-header": ("line1='# Authority: different-project " + HEREDOC_RUN + "'", "line1=%s"),
    "other-protocol": ("protocol='v5'", "protocol=%s"),
}


@pytest.mark.parametrize("case", STALE_COPIES)
def test_a_copy_that_becomes_valid_starts_the_run_without_new_transcripts(clean, case):
    stale, valid = STALE_COPIES[case]
    authority_copy(clean)
    clean.execute(f"UPDATE ah.loop_run_metadata SET {stale}")
    for sid in claude_root(clean):
        dirty(clean, sid)
    assert runs(clean) == []
    assert load.post_passes(clean)["dirty_sessions"] == 0
    value = {
        "saved-earlier": after(60),
        "other-header": HEREDOC_LINE1,
        "other-protocol": "v5.5",
    }[case]
    clean.execute(f"UPDATE ah.loop_run_metadata SET {valid}", (value,))
    refresh(clean)
    assert runs(clean) == [(HEREDOC_PATH, "root", "root", WRITTEN, "v5.5")]
    assert links(clean) == CLAUDE_ROOT_LINKS
    assert load.post_passes(clean)["dirty_sessions"] == 0


def test_a_heredoc_nobody_ran_does_not_keep_the_catalogue_busy(clean):
    authority_copy(clean)
    dirty(clean, planner(clean))
    assert runs(clean) == []
    refresh(clean)
    assert load.post_passes(clean)["dirty_sessions"] == 0


def planner(db, *, root="agy"):
    sid = session(db, "planner", agent="claude", at=T0)
    claude_lane(db, sid, "scout", after(-10))
    heredoc_call(db, sid, root=root)
    return sid


def agy_executor(db):
    sid = session(db, "agy-root", agent="antigravity", at=after(9))
    message(db, sid, "human_prompt", f"/loop Run {HEREDOC_RUN} as its only root.")
    call(db, sid, "agy-read", "read_file", {"Path": HEREDOC_PATH}, at=after(9))
    for n in range(3):
        db.execute(
            "INSERT INTO ah.session(agent,session_uid,agent_id,is_stub,is_subagent,root_session_id,"
            "parent_session_id,first_event_at,last_event_at) "
            "VALUES ('antigravity',%s,'',false,true,%s,%s,%s,%s)",
            (f"agy-lane-{n}", sid, sid, after(12 + n), after(13 + n)),
        )
    return sid


@pytest.mark.parametrize("order", ["planner", "executor", "copy-last"])
def test_a_heredoc_planner_hands_over_to_the_declared_harness(clean, order):
    if order != "copy-last":
        authority_copy(clean)
    for build in (agy_executor, planner) if order == "executor" else (planner, agy_executor):
        dirty(clean, build(clean))
        if order != "copy-last" and build is planner and order == "planner":
            assert runs(clean) == []  # a plan nobody runs is not a run
            assert links(clean) == {}
    if order == "copy-last":
        assert runs(clean) == []
        authority_copy(clean)
        refresh(clean)
    assert runs(clean) == [(HEREDOC_PATH, "agy-root", "planner", WRITTEN, "v5.5")]
    assert links(clean) == {
        "planner": "plan",
        "agy-root": "launch",
        **{f"agy-lane-{n}": "lineage" for n in range(3)},
    }
    assert clean.execute("SELECT lanes_total FROM ah.loops").fetchone() == (3,)
    before = clean.execute("SELECT * FROM ah.loop_run").fetchall()
    clean.execute("INSERT INTO ah.dirty_session SELECT id FROM ah.session ON CONFLICT DO NOTHING")
    refresh(clean)
    assert clean.execute("SELECT * FROM ah.loop_run").fetchall() == before


REFUSALS = {
    "unquoted": "UPDATE ah.tool_io SET input_text=replace(input_text,'''EOF''','EOF') WHERE tool_name='Bash'",
    "append": "UPDATE ah.tool_io SET input_text=replace(input_text,'cat >','cat >>') WHERE tool_name='Bash'",
    "scratch": "UPDATE ah.tool_io SET input_text=replace(input_text,'$R/A','/tmp/fixture/A') WHERE tool_name='Bash'",
    "failed": "UPDATE ah.tool_call SET outcome='error' WHERE tool_name='Bash'",
    "unfinished": "UPDATE ah.tool_call SET ended_at=NULL WHERE tool_name='Bash'",
    "nonzero-exit": "UPDATE ah.tool_call SET exit_code=1 WHERE tool_name='Bash'",
    "background": "UPDATE ah.tool_call SET background=true WHERE tool_name='Bash'",
    "timed-out": "UPDATE ah.tool_call SET timed_out=true WHERE tool_name='Bash'",
    "truncated-input": "UPDATE ah.tool_io SET input_truncated=true WHERE tool_name='Bash'",
    "truncated-output": "UPDATE ah.tool_io SET output_truncated=true WHERE tool_name='Bash'",
    "subagent": "UPDATE ah.session SET is_subagent=true WHERE session_uid='root'",
    "no-lanes": "DELETE FROM ah.session WHERE session_uid ~ '^lane-lane'",
    "other-root": "UPDATE ah.tool_io SET input_text=replace(input_text,'Claude Code','agy') WHERE tool_name='Bash'",
    "other-protocol": "UPDATE ah.loop_run_metadata SET protocol='v5'",
    "older-file": "UPDATE ah.loop_run_metadata SET file_mtime=file_mtime - interval '1 day'",
    "no-copy": "DELETE FROM ah.loop_run_metadata",
}


@pytest.mark.parametrize(
    "case", [*REFUSALS, "ambiguous", "disagreeing-copy", "other-header", "already-read"]
)
def test_a_heredoc_without_whole_evidence_starts_no_run(clean, case):
    authority_copy(clean)
    sid = claude_root(clean)[0]
    if case in REFUSALS:
        clean.execute(REFUSALS[case])
    elif case == "ambiguous":
        for name in ("one", "two"):
            authority_copy(clean, path=HEREDOC_PATH.replace(CWD, f"/tmp/{name}"))
        clean.execute("UPDATE ah.session SET cwd='/tmp/elsewhere' WHERE id=%s", (sid,))
    elif case == "disagreeing-copy":
        authority_copy(clean, machine="machine-b", protocol="v5")
    elif case == "other-header":
        authority_copy(clean, machine="machine-b")
        clean.execute(
            "UPDATE ah.loop_run_metadata SET line1=%s WHERE machine='machine-b'",
            (f"# Authority: different-project {HEREDOC_RUN}",),
        )
    else:
        call(clean, sid, "read-first", "Read", {"file_path": HEREDOC_PATH}, at=after(-1))
    dirty(clean, sid)
    assert runs(clean) == [] and links(clean) == {}


CODEX_FRAME = "Chunk ID: ab12\nWall time: 0.1 seconds\n{}Original token count: 3\nOutput:\nok\n"


@pytest.mark.parametrize(
    ("output", "counts"),
    [
        (CODEX_FRAME.format("Process exited with code 0\n"), True),
        (CODEX_FRAME.format("Process exited with code 1\n"), False),
        (CODEX_FRAME.format("Process running with session ID 7\n"), False),
        ("ok", False),
        (None, False),
    ],
)
def test_a_codex_heredoc_counts_only_with_a_recorded_zero_exit(clean, output, counts):
    authority_copy(clean)
    sid = claude_root(clean, root="Codex")[0]
    # The codex parser records a finished function call as ok whatever its process did.
    for table in ("session", "tool_io", "tool_call"):
        key = "id" if table == "session" else "session_id"
        clean.execute(f"UPDATE ah.{table} SET agent='codex' WHERE {key}=%s", (sid,))
    clean.execute(
        "UPDATE ah.tool_io SET tool_name='exec_command',output_text=%s,"
        "input_text=replace(input_text,'\"command\"','\"cmd\"') WHERE session_id=%s AND tool_name='Bash'",
        (output, sid),
    )
    dirty(clean, sid)
    assert bool(runs(clean)) is counts


def test_of_several_matching_copies_the_sessions_own_checkout_counts(clean):
    authority_copy(clean)
    authority_copy(clean, path=HEREDOC_PATH.replace(CWD, CWD + "-other"))
    sid = claude_root(clean)[0]
    clean.execute("UPDATE ah.session SET cwd=%s WHERE id=%s", (CWD + "/src", sid))
    dirty(clean, sid)
    assert [row[0] for row in runs(clean)] == [HEREDOC_PATH]


def test_a_contradicting_copy_or_a_later_quote_does_not_keep_or_take_the_run(clean):
    authority_copy(clean)
    dirty(clean, claude_root(clean)[0])
    first = runs(clean)
    # A reviewer that repeats the command later and has lanes of its own changes nothing.
    reviewer = session(clean, "reviewer", agent="claude", at=after(10))
    heredoc_call(clean, reviewer, at=after(20))
    claude_lane(clean, reviewer, "review", after(25))
    dirty(clean, reviewer)
    assert runs(clean) == first and len(first) == 1
    authority_copy(clean, machine="machine-b", protocol="v5")
    refresh(clean)
    assert runs(clean) == [] and links(clean) == {}


@pytest.mark.parametrize("better", ["write", "prepared"])
@pytest.mark.parametrize("heredoc_first", [True, False])
def test_a_better_source_takes_the_folder_in_either_order(clean, better, heredoc_first):
    """The same final state, whichever transcript is indexed first."""
    authority_copy(clean)

    def heredoc_source():
        dirty(clean, claude_root(clean)[0])

    def better_source():
        sid = session(clean, "better", agent="claude", at=after(30))
        if better == "write":
            arguments = {"file_path": HEREDOC_PATH, "content": body_of(None)}
            call(clean, sid, "better-call", "Write", arguments, at=after(31))
        else:
            message(
                clean, sid, "human_prompt", f"Run protocol v5.5: clear codex/{HEREDOC_RUN}/ now."
            )
            call(clean, sid, "better-call", "Read", {"file_path": HEREDOC_PATH}, at=after(31))
        for n in range(2):
            claude_lane(clean, sid, f"better-{n}", after(35 + n))
        dirty(clean, sid)

    steps = [heredoc_source, better_source]
    for step in steps if heredoc_first else reversed(steps):
        step()
    assert runs(clean) == [(HEREDOC_PATH, "better", "better", after(31), "v5.5")]
    assert links(clean) == {
        "better": "launch",
        "lane-better-0": "lineage",
        "lane-better-1": "lineage",
    }
    refresh(clean)
    clean.execute("INSERT INTO ah.dirty_session SELECT id FROM ah.session ON CONFLICT DO NOTHING")
    refresh(clean)
    assert [row[1] for row in runs(clean)] == ["better"]


@pytest.mark.parametrize("prepared_reader", [False, True])
def test_a_late_written_authority_takes_over_from_a_bound_heredoc_run(clean, prepared_reader):
    """The executor's lanes move with it when its run gets a better launch."""
    authority_copy(clean)
    dirty(clean, planner(clean))
    executor = agy_executor(clean)
    dirty(clean, executor)
    assert [row[1:3] for row in runs(clean)] == [("agy-root", "planner")]
    if prepared_reader:
        clean.execute(
            "UPDATE ah.message SET text=%s WHERE session_id=%s",
            (f"Run protocol v5.5: clear codex/{HEREDOC_RUN}/ now.", executor),
        )
        dirty(clean, executor)
        expected, launcher = {}, "agy-root"
    else:
        writer = session(clean, "writer", agent="claude", at=T0)
        arguments = {"file_path": HEREDOC_PATH, "content": body_of("agy")}
        call(clean, writer, "write", "Write", arguments, at=after(5))
        dirty(clean, writer)
        expected, launcher = {"writer": "plan"}, "writer"
    assert [row[1:3] for row in runs(clean)] == [("agy-root", launcher)]
    lanes = {f"agy-lane-{n}": "lineage" for n in range(3)}
    assert links(clean) == {**expected, "agy-root": "launch", **lanes}


def test_a_heredoc_run_shares_its_root_with_a_written_run(clean):
    """Each run of one root keeps the lanes of its own window, on every pass."""
    sid = claude_root(clean)[0]
    for name, at in (("run-20261004-1", after(-15)), ("run-20261004-4", after(2.5))):
        path = HEREDOC_PATH.replace(HEREDOC_RUN, name)
        body = body_of("Claude Code").replace(HEREDOC_RUN, name)
        call(clean, sid, name, "Write", {"file_path": path, "content": body}, at=at)
    dirty(clean, sid)
    assert len(runs(clean)) == 2
    authority_copy(clean)
    for _ in range(2):
        dirty(clean, sid)
        assert clean.execute(
            "SELECT s.session_uid,split_part(l.goal_path,'/',-2) FROM ah.lane n "
            "JOIN ah.session s ON s.id=n.session_id JOIN ah.loop_run l ON l.id=n.loop_run_id "
            "WHERE s.is_subagent ORDER BY s.first_event_at"
        ).fetchall() == [
            ("lane-earlier", "run-20261004-1"),
            ("lane-lane-0", HEREDOC_RUN),
            ("lane-lane-1", HEREDOC_RUN),
            ("lane-lane-2", "run-20261004-4"),
        ]


MIGRATION = "092_run_census_and_heredoc.sql"


def migration_requeue():
    from pathlib import Path

    text = (Path(load.__file__).parent / "sql" / "migrations" / MIGRATION).read_text()
    return text[text.index("INSERT INTO") : text.index(";\n") + 1]


def test_migration_092_finds_retained_heredoc_writers_by_session(clean):
    writer = claude_root(clean)[0]
    dirty(clean, writer)
    quiet = [
        session(clean, f"quiet-{n}", agent="claude", at=T0 + timedelta(days=n)) for n in range(40)
    ]
    clean.execute(
        "UPDATE ah.session SET last_event_at=first_event_at+interval '1 hour' WHERE id=ANY(%s)",
        (quiet,),
    )
    clean.execute(
        "INSERT INTO ah.tool_io(agent,io_uid,session_id,namespace,profile,kind,tool_name,call_uid,ts,"
        "input_text,source_id,byte_offset) SELECT 'claude','fill-'||s.id||'-'||n,s.id,'x','test','call',"
        "'Bash','fill-'||s.id||'-'||n,s.first_event_at,'{}',0,0 "
        "FROM ah.session s, generate_series(1,200) n WHERE s.id=ANY(%s)",
        (quiet,),
    )
    # A catalogue from before the migration: the copy is known, nothing is noted and nothing is dirty.
    authority_copy(clean)
    clean.execute("DELETE FROM ah.meta WHERE key=%s", (loops.HEREDOC_KEY,))
    refresh(clean)
    assert runs(clean) == []
    clean.execute("DELETE FROM ah.dirty_session")
    clean.execute("ANALYZE ah.session, ah.tool_io, ah.loop_run_metadata")
    plan = "\n".join(r[0] for r in clean.execute("EXPLAIN " + migration_requeue()))
    assert "tool_io_session_idx" in plan and "Seq Scan on tool_io" not in plan
    # Reading the noted calls again costs one index lookup each, whatever the transcripts hold.
    clean.execute(
        "INSERT INTO ah.meta VALUES (%s,jsonb_build_object('claude/root/:x','x')::text)",
        (loops.HEREDOC_KEY,),
    )
    plan = "\n".join(
        r[0] for r in clean.execute("EXPLAIN " + loops.HEREDOC_WRITES_SQL, (loops.HEREDOC_KEY,))
    )
    assert "Seq Scan on tool_io" not in plan and "io_uid" in plan
    clean.execute("DELETE FROM ah.meta WHERE key=%s", (loops.HEREDOC_KEY,))
    clean.execute("DELETE FROM ah.meta WHERE key=%s", (f"migration:{MIGRATION}",))
    load.apply_schema(clean, force=True)
    assert clean.execute("SELECT session_id FROM ah.dirty_session").fetchall() == [(writer,)]
    refresh(clean)
    assert [row[1] for row in runs(clean)] == ["root"] and links(clean) == CLAUDE_ROOT_LINKS


@pytest.mark.parametrize("line1", [CLOSEOUT_HEADER, None])
def test_a_census_collected_after_the_closeout_fills_a_retained_run(clean, tmp_path, line1):
    """The collector's own upsert, with the closeout unchanged and no session dirty."""
    from agent_history import collect_loop_metadata
    from agent_history.collect_git import upsert

    run_root(tmp_path)
    refresh(clean, tmp_path)
    collect(clean, line1=line1)
    refresh(clean)
    assert clean.execute("SELECT merged_prs FROM ah.loop_run").fetchone() == (None,)
    # The run was projected long ago, so only a new observation selects it again.
    clean.execute("UPDATE ah.loop_run_metadata SET seen_at=now()-interval '1 day'")
    clean.commit()
    names = [name for name, _ in collect_loop_metadata.COLS]

    def observe(merged):
        row = clean.execute(f"SELECT {','.join(names)} FROM ah.loop_run_metadata").fetchone()
        rows = [{**dict(zip(names, row, strict=True)), "merged_count": merged}]
        cols, key = collect_loop_metadata.COLS, collect_loop_metadata.KEY
        with clean.cursor() as cur:
            changed = upsert(cur, "loop_run_metadata", cols, key, rows)
        clean.commit()
        assert load.post_passes(clean)["dirty_sessions"] == 0
        clean.commit()
        return changed, clean.execute("SELECT merged_prs FROM ah.loop_run").fetchone()[0]

    assert observe(356) == ((0, 1), 356)
    assert observe(356) == ((0, 0), 356)
    assert observe(None) == ((0, 1), None)


def _pi_child(db, root_id, parent_uid, name, at):
    return db.execute(
        "INSERT INTO ah.session (agent, session_uid, is_stub, is_subagent, root_session_id, "
        "parent_session_uid, parent_session_id, first_event_at, last_event_at, agent_type) "
        "VALUES ('pi', %s, false, true, %s, %s, %s, %s, %s, 'worker') RETURNING id",
        (name, root_id, parent_uid, root_id, at, at + timedelta(minutes=1)),
    ).fetchone()[0]


def test_amended_root_handover_binds_pi_executor_and_restores_planners_prior_run_merges(clean):
    """A Claude planner that amends Root: Codex -> pi before handover yields the run to pi."""
    prior_run = "run-20261122-2"
    prior_auth = f"{CWD}/codex/{prior_run}/AUTHORITY.md"
    prior_close = f"{CWD}/codex/{prior_run}/CLOSEOUT.md"
    prior_auth_body = (
        f"# Authority: project {prior_run}\nprotocol: v5.5\nRoot: Claude Code\n\nFirst run.\n"
    )
    prior_close_body = f"# Closeout: project {prior_run}\nprotocol: v5.5\n\n## Landed\n\nSummary.\n"

    next_auth_body = (
        f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: Codex\n\n"
        "Prepared by Claude before handover.\n"
    )
    next_close_body = f"# Closeout: project {RUN}\nprotocol: v5.5\n\n## Landed\n\nDone.\n"

    planner = session(clean, "planner", agent="claude", at=T0)
    clean.execute(
        "UPDATE ah.session SET last_event_at=%s WHERE id=%s", (T0 + timedelta(hours=12), planner)
    )
    # Run 1: owned and executed by Claude, closed after Run 2 is prepared.
    t_run1 = T0 + timedelta(minutes=1)
    call(
        clean,
        planner,
        "write-auth-1",
        "Write",
        {"file_path": prior_auth, "content": prior_auth_body},
        at=t_run1,
    )
    claude_lane(clean, planner, "prior-lane", T0 + timedelta(minutes=10))
    call(
        clean,
        planner,
        "write-close-1",
        "Write",
        {"file_path": prior_close, "content": prior_close_body},
        at=T0 + timedelta(minutes=45),
    )
    # Final Claude edit stamped slightly after file_mtime (as with nested REPL edits).
    call(
        clean,
        planner,
        "edit-close-1",
        "Edit",
        {"file_path": prior_close, "old_string": "Summary.", "new_string": "Final summary."},
        at=T0 + timedelta(hours=3, seconds=10),
    )
    clean.execute(
        "INSERT INTO ah.loop_run_metadata(machine,path,kind,sha256,line1,file_mtime,repo_origin,"
        "protocol,merged_count) VALUES ('machine-a',%s,'run_closeout',%s,%s,%s,'example/project',"
        "'v5.5',214)",
        (prior_close, "1" * 64, f"# Closeout: project {prior_run}", T0 + timedelta(hours=3)),
    )

    # Run 2: prepared by the same Claude session, first with Root: Codex, then edited to Root: pi.
    t_run2 = T0 + timedelta(hours=1)
    call(
        clean,
        planner,
        "write-auth-2",
        "Write",
        {"file_path": AUTHORITY, "content": next_auth_body},
        at=t_run2,
    )
    call(
        clean,
        planner,
        "edit-auth-2",
        "Edit",
        {
            "file_path": AUTHORITY,
            "old_string": "Root: Codex\n",
            "new_string": "Root: pi\n",
            "replace_all": False,
        },
        at=T0 + timedelta(hours=1, minutes=30),
    )

    executor = session(clean, "pi-exec", agent="pi", at=T0 + timedelta(hours=1, minutes=45))
    clean.execute(
        "UPDATE ah.session SET last_event_at=%s WHERE id=%s", (T0 + timedelta(hours=6), executor)
    )
    call(
        clean,
        executor,
        "read-auth-2",
        "read",
        {"path": AUTHORITY},
        at=T0 + timedelta(hours=1, minutes=46),
    )
    pi_lanes = [
        _pi_child(
            clean, executor, "pi-exec", f"pi-child-{n}", T0 + timedelta(hours=1, minutes=50 + n)
        )
        for n in range(3)
    ]
    call(
        clean,
        executor,
        "write-close-2",
        "write",
        {"path": CLOSEOUT, "content": next_close_body},
        at=T0 + timedelta(hours=5),
    )
    clean.execute(
        "INSERT INTO ah.loop_run_metadata(machine,path,kind,sha256,line1,file_mtime,repo_origin,"
        "protocol,merged_count) VALUES ('machine-a',%s,'run_closeout',%s,%s,%s,'example/project',"
        "'v5.5',205)",
        (
            CLOSEOUT,
            hashlib.sha256(next_close_body.encode()).hexdigest(),
            CLOSEOUT_HEADER,
            T0 + timedelta(hours=5, seconds=1),
        ),
    )
    # Planner launches an unrelated child long after Run 2 closed out.
    unrelated = claude_lane(clean, planner, "next-day", T0 + timedelta(hours=10))
    clean.commit()

    dirty(clean, planner)
    dirty(clean, executor)

    rows = {
        row[0]: row[1:]
        for row in clean.execute(
            "SELECT goal_path, id, root_session_id, launch_uid, launch_ts, end_evidence, merged_prs "
            "FROM ah.loop_run WHERE mode='run'"
        )
    }
    assert set(rows) == {prior_auth, AUTHORITY}
    run1_id, run1_root, run1_uid, run1_ts, run1_end_ev, run1_merges = rows[prior_auth]
    run2_id, run2_root, run2_uid, run2_ts, run2_end_ev, run2_merges = rows[AUTHORITY]

    assert run2_root == executor
    assert run2_uid == "claude/planner/:write-auth-2"
    assert run2_ts == t_run2
    assert run2_end_ev == "closeout"
    assert run2_merges == 205
    assert sorted(
        r[0]
        for r in clean.execute("SELECT session_id FROM ah.lane WHERE loop_run_id=%s", (run2_id,))
    ) == sorted(pi_lanes)
    assert clean.execute(
        "SELECT loop_run_id FROM ah.session WHERE id=%s", (unrelated,)
    ).fetchone() == (run1_id,)

    assert run1_root == planner
    assert run1_uid == "claude/planner/:write-auth-1"
    assert run1_ts == t_run1
    assert run1_end_ev != "next_launch"
    assert run1_merges == 214

    # Revisiting the planner later keeps both runs and their attribution intact.
    dirty(clean, planner)
    after = {
        row[0]: row[1:]
        for row in clean.execute(
            "SELECT goal_path, root_session_id, launch_uid, launch_ts, end_evidence, merged_prs "
            "FROM ah.loop_run WHERE mode='run'"
        )
    }
    assert after[AUTHORITY] == (executor, "claude/planner/:write-auth-2", t_run2, "closeout", 205)
    assert after[prior_auth] == (planner, "claude/planner/:write-auth-1", t_run1, run1_end_ev, 214)


def test_amended_root_handover_preserves_mid_run_transfer_owner(clean):
    """A writer that declared itself Root and ran lanes keeps ownership after a mid-run edit."""
    initial_body = f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: pi\n\nActive run.\n"
    writer = session(clean, "pi-writer", agent="pi", at=T0)
    clean.execute(
        "UPDATE ah.session SET last_event_at=%s WHERE id=%s", (T0 + timedelta(hours=5), writer)
    )
    t_launch = T0 + timedelta(minutes=1)
    call(
        clean,
        writer,
        "write-auth",
        "write",
        {"path": AUTHORITY, "content": initial_body},
        at=t_launch,
    )
    own_lanes = [
        _pi_child(clean, writer, "pi-writer", f"own-{n}", T0 + timedelta(minutes=5 + n))
        for n in range(2)
    ]
    # Mid-run transfer edit hours later, after the writer already executed lanes.
    call(
        clean,
        writer,
        "edit-transfer",
        "edit",
        {"path": AUTHORITY, "edits": [{"oldText": "Root: pi", "newText": "Root: agy"}]},
        at=T0 + timedelta(hours=2),
    )
    reader = session(
        clean, "agy-reader", agent="antigravity", at=T0 + timedelta(hours=1, minutes=55)
    )
    clean.execute(
        "UPDATE ah.session SET last_event_at=%s WHERE id=%s", (T0 + timedelta(hours=4), reader)
    )
    call(
        clean,
        reader,
        "read-auth",
        "read_file",
        {"Path": AUTHORITY},
        at=T0 + timedelta(hours=2, minutes=1),
    )
    clean.execute(
        "INSERT INTO ah.session (agent, session_uid, is_stub, is_subagent, root_session_id, "
        "parent_session_id, first_event_at, last_event_at, agent_type) "
        "VALUES ('antigravity', 'agy-child', false, true, %s, %s, %s, %s, 'worker')",
        (reader, reader, T0 + timedelta(hours=2, minutes=5), T0 + timedelta(hours=2, minutes=10)),
    )
    clean.commit()

    dirty(clean, writer)
    dirty(clean, reader)

    ((loop_id, root_id, launch_uid, launch_ts),) = clean.execute(
        "SELECT id, root_session_id, launch_uid, launch_ts FROM ah.loop_run WHERE mode='run'"
    ).fetchall()
    assert root_id == writer
    assert launch_uid == "pi/pi-writer/:write-auth"
    assert launch_ts == t_launch
    assert sorted(
        r[0]
        for r in clean.execute("SELECT session_id FROM ah.lane WHERE loop_run_id=%s", (loop_id,))
    ) == sorted(own_lanes)


def test_amended_root_handover_requeues_retained_run_without_dirty_sessions(clean):
    """On upgrade, an already-indexed run with a planner edit hands over without dirty sessions."""
    initial_body = f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: Codex\n\nPrepared.\n"
    planner = session(clean, "planner-old", agent="claude", at=T0)
    t_launch = T0 + timedelta(minutes=1)
    call(
        clean,
        planner,
        "write-auth",
        "Write",
        {"file_path": AUTHORITY, "content": initial_body},
        at=t_launch,
    )
    call(
        clean,
        planner,
        "edit-auth",
        "Edit",
        {"file_path": AUTHORITY, "old_string": "Root: Codex\n", "new_string": "Root: pi\n"},
        at=T0 + timedelta(minutes=10),
    )
    executor = session(clean, "pi-old", agent="pi", at=T0 + timedelta(minutes=20))
    call(clean, executor, "read-auth", "read", {"path": AUTHORITY}, at=T0 + timedelta(minutes=21))
    child = _pi_child(clean, executor, "pi-old", "pi-child-0", T0 + timedelta(minutes=25))
    # Pre-upgrade catalogue state: run row stuck on planner, neither session dirty, no marker yet.
    loop_id = clean.execute(
        "INSERT INTO ah.loop_run (launch_uid, root_session_id, status, repo_slug, naming, mode, "
        "report_path, goal_path, launch_ts, end_ts, end_evidence, protocol) "
        "VALUES ('claude/planner-old/:write-auth', %s, 'resolved', 'project', 'run', 'run', "
        "%s, %s, %s, %s, 'root_last_event', 'v5.5') RETURNING id",
        (planner, CLOSEOUT, AUTHORITY, t_launch, END),
    ).fetchone()[0]
    clean.execute(
        "UPDATE ah.session SET loop_run_id=%s, loop_link_method='launch' WHERE id=%s",
        (loop_id, planner),
    )
    clean.execute("DELETE FROM ah.dirty_session")
    clean.execute("DELETE FROM ah.meta WHERE key=%s", (loops.AMENDED_HANDOVER_MARKER,))
    clean.commit()

    refresh(clean)

    assert clean.execute(
        "SELECT root_session_id, launch_uid, launch_ts FROM ah.loop_run WHERE id=%s", (loop_id,)
    ).fetchone() == (executor, "claude/planner-old/:write-auth", t_launch)
    assert clean.execute(
        "SELECT session_id FROM ah.lane WHERE loop_run_id=%s", (loop_id,)
    ).fetchall() == [(child,)]
    assert clean.execute(
        "SELECT value FROM ah.meta WHERE key=%s", (loops.AMENDED_HANDOVER_MARKER,)
    ).fetchone() == ("1",)


def _filechange_op(db, sid, item_uid, changes, *, at, call_uid=None):
    db.execute(
        "INSERT INTO ah.tool_op(agent,item_uid,call_uid,session_id,item_type,status,is_error,"
        "started_at,completed_at,source_id,byte_offset) "
        "SELECT agent,%s,%s,id,'FileChange','completed',false,%s,%s,0,0 FROM ah.session WHERE id=%s",
        (item_uid, call_uid, at, at + timedelta(seconds=1), sid),
    )
    db.execute(
        "INSERT INTO ah.tool_io(agent,io_uid,session_id,namespace,profile,kind,tool_name,call_uid,"
        "item_uid,ts,input_text,source_id,byte_offset) "
        "SELECT agent,%s,id,namespace,profile,'op','FileChange',%s,%s,%s,%s,0,0 "
        "FROM ah.session WHERE id=%s",
        (f"item:{item_uid}", call_uid, item_uid, at, json.dumps(changes), sid),
    )


def test_amended_root_handover_deduplicates_codex_apply_patch_and_filechange(clean):
    """Dual apply_patch + FileChange for one call ID replay once; standalone FileChange still runs."""
    initial_body = f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: Claude Code\n\nScope.\n"
    add_patch = (
        "*** Begin Patch\n"
        f"*** Add File: {AUTHORITY}\n"
        + "".join(f"+{line}\n" for line in initial_body.splitlines())
        + "*** End Patch\n"
    )
    update_patch = (
        "*** Begin Patch\n"
        f"*** Update File: {AUTHORITY}\n"
        "@@\n"
        " protocol: v5.5\n"
        "-Root: Claude Code\n"
        "+Root: agy\n"
        "*** End Patch\n"
    )
    planner = session(clean, "codex-planner", agent="codex", at=T0)
    t_launch = T0 + timedelta(minutes=1)
    call(clean, planner, "call-launch", "apply_patch", {"input": add_patch}, at=t_launch)
    _filechange_op(
        clean,
        planner,
        "call-launch",
        {AUTHORITY: {"type": "add", "content": initial_body}},
        at=t_launch,
        call_uid="call-launch",
    )
    # Same call ID recorded as both an apply_patch call and a completed FileChange op.
    t_edit1 = T0 + timedelta(minutes=5)
    call(clean, planner, "call-edit-1", "apply_patch", {"input": update_patch}, at=t_edit1)
    _filechange_op(
        clean,
        planner,
        "call-edit-1",
        {
            AUTHORITY: {
                "type": "update",
                "unified_diff": "@@ -2,3 +2,3 @@\n protocol: v5.5\n-Root: Claude Code\n+Root: agy\n",
            }
        },
        at=t_edit1,
        call_uid="call-edit-1",
    )
    # Followed by a standalone FileChange op with no paired apply_patch call.
    _filechange_op(
        clean,
        planner,
        "fc-only-2",
        {
            AUTHORITY: {
                "type": "update",
                "unified_diff": "@@ -2,3 +2,3 @@\n protocol: v5.5\n-Root: agy\n+Root: pi\n",
            }
        },
        at=T0 + timedelta(minutes=10),
        call_uid=None,
    )
    executor = session(clean, "pi-exec-codex", agent="pi", at=T0 + timedelta(minutes=15))
    call(clean, executor, "read-auth", "read", {"path": AUTHORITY}, at=T0 + timedelta(minutes=16))
    lanes = [
        _pi_child(clean, executor, "pi-exec-codex", f"lane-{n}", T0 + timedelta(minutes=20 + n))
        for n in range(2)
    ]
    clean.commit()

    dirty(clean, planner)
    dirty(clean, executor)

    ((loop_id, root_id),) = clean.execute(
        "SELECT id, root_session_id FROM ah.loop_run WHERE mode='run'"
    ).fetchall()
    assert root_id == executor
    assert sorted(
        r[0]
        for r in clean.execute("SELECT session_id FROM ah.lane WHERE loop_run_id=%s", (loop_id,))
    ) == sorted(lanes)


@pytest.mark.parametrize(
    ("target_name", "in_trunc", "out_trunc", "expect_handover"),
    [
        ("AUTHORITY.md", True, False, False),
        ("AUTHORITY.md", False, True, False),
        ("PLAN.md", True, False, True),
    ],
)
def test_amended_root_handover_fails_closed_on_truncated_relative_authority_edit(
    clean, target_name, in_trunc, out_trunc, expect_handover
):
    """Relative AUTHORITY.md edits in the run folder fail closed when input or output is truncated."""
    run_dir = f"{CWD}/codex/{RUN}"
    initial_body = f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: pi\n\nScope.\n"
    planner = session(clean, "rel-planner", agent="claude", at=T0)
    clean.execute("UPDATE ah.session SET cwd=%s WHERE id=%s", (run_dir, planner))
    t_launch = T0 + timedelta(minutes=1)
    call(
        clean,
        planner,
        "write-auth",
        "Write",
        {"file_path": "AUTHORITY.md", "content": initial_body},
        at=t_launch,
    )
    t_edit = T0 + timedelta(minutes=5)
    raw_edit = (
        f'{{"file_path": "{target_name}", "old_string": "See AUTHORITY.md", "new_string": "cut'
        if in_trunc
        else json.dumps(
            {
                "file_path": target_name,
                "old_string": "Root: pi\n",
                "new_string": "Root: Codex\n",
            }
        )
    )
    clean.execute(
        "INSERT INTO ah.tool_call(agent,call_uid,session_id,tool_name,started_at,ended_at,outcome,"
        "source_id,byte_offset) SELECT agent,'trunc-edit',id,'Edit',%s,%s,'ok',0,0 "
        "FROM ah.session WHERE id=%s",
        (t_edit, t_edit + timedelta(seconds=1), planner),
    )
    clean.execute(
        "INSERT INTO ah.tool_io(agent,io_uid,session_id,namespace,profile,kind,tool_name,call_uid,"
        "ts,input_text,output_text,input_truncated,output_truncated,source_id,byte_offset) "
        "SELECT agent,'trunc-edit',id,namespace,profile,'call','Edit','trunc-edit',%s,%s,'ok',"
        "%s,%s,0,0 FROM ah.session WHERE id=%s",
        (t_edit, raw_edit, in_trunc, out_trunc, planner),
    )
    executor = session(clean, "pi-rel", agent="pi", at=T0 + timedelta(minutes=10))
    call(clean, executor, "read-auth", "read", {"path": AUTHORITY}, at=T0 + timedelta(minutes=11))
    _pi_child(clean, executor, "pi-rel", "lane-0", T0 + timedelta(minutes=15))
    clean.commit()

    dirty(clean, planner)
    dirty(clean, executor)

    ((root_id,),) = clean.execute(
        "SELECT root_session_id FROM ah.loop_run WHERE mode='run'"
    ).fetchall()
    assert root_id == (executor if expect_handover else planner)


def test_amended_root_handover_ignores_edit_completed_after_read(clean):
    """An edit that starts before the executor's read but completes after it is not applied."""
    initial_body = f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: Codex\n\nScope.\n"
    planner = session(clean, "slow-planner", agent="claude", at=T0)
    call(
        clean,
        planner,
        "write-auth",
        "Write",
        {"file_path": AUTHORITY, "content": initial_body},
        at=T0 + timedelta(minutes=1),
    )
    # Edit starts at T0+5m (before pi reads at T0+6m) but finishes at T0+10m (after pi reads).
    edit_start = T0 + timedelta(minutes=5)
    edit_end = T0 + timedelta(minutes=10)
    edit_args = json.dumps(
        {"file_path": AUTHORITY, "old_string": "Root: Codex\n", "new_string": "Root: pi\n"}
    )
    clean.execute(
        "INSERT INTO ah.tool_call(agent,call_uid,session_id,tool_name,started_at,ended_at,outcome,"
        "source_id,byte_offset) SELECT agent,'slow-edit',id,'Edit',%s,%s,'ok',0,0 "
        "FROM ah.session WHERE id=%s",
        (edit_start, edit_end, planner),
    )
    clean.execute(
        "INSERT INTO ah.tool_io(agent,io_uid,session_id,namespace,profile,kind,tool_name,call_uid,"
        "ts,input_text,output_text,source_id,byte_offset) "
        "SELECT agent,'slow-edit',id,namespace,profile,'call','Edit','slow-edit',%s,%s,'ok',0,0 "
        "FROM ah.session WHERE id=%s",
        (edit_start, edit_args, planner),
    )
    # pi reads AUTHORITY.md at T0+6m while Root is still Codex; it must not take over on that read.
    pi_exec = session(clean, "pi-early", agent="pi", at=T0 + timedelta(minutes=5, seconds=30))
    call(clean, pi_exec, "read-early", "read", {"path": AUTHORITY}, at=T0 + timedelta(minutes=6))
    _pi_child(clean, pi_exec, "pi-early", "lane-early", T0 + timedelta(minutes=7))
    # Codex reads AUTHORITY.md at T0+7m while Root is still Codex and takes the run.
    codex_exec = session(
        clean, "codex-exec", agent="codex", at=T0 + timedelta(minutes=6, seconds=30)
    )
    call(clean, codex_exec, "read-codex", "read", {"path": AUTHORITY}, at=T0 + timedelta(minutes=7))
    clean.execute(
        "INSERT INTO ah.session (agent, session_uid, is_stub, is_subagent, root_session_id, "
        "parent_session_id, first_event_at, last_event_at, agent_type) "
        "VALUES ('codex', 'codex-lane', false, true, %s, %s, %s, %s, 'worker')",
        (codex_exec, codex_exec, T0 + timedelta(minutes=8), T0 + timedelta(minutes=9)),
    )
    clean.commit()

    dirty(clean, planner)
    dirty(clean, pi_exec)
    dirty(clean, codex_exec)

    ((root_id,),) = clean.execute(
        "SELECT root_session_id FROM ah.loop_run WHERE mode='run'"
    ).fetchall()
    assert root_id == codex_exec


def test_amended_root_handover_fails_closed_on_filechange_move_onto_authority(clean):
    """A FileChange moving another file onto AUTHORITY.md fails closed instead of using stale Root."""
    initial_body = f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: pi\n\nScope.\n"
    planner = session(clean, "move-planner", agent="codex", at=T0)
    call(
        clean,
        planner,
        "write-auth",
        "Write",
        {"file_path": AUTHORITY, "content": initial_body},
        at=T0 + timedelta(minutes=1),
    )
    _filechange_op(
        clean,
        planner,
        "move-onto-auth",
        {
            f"{CWD}/codex/{RUN}/DRAFT.md": {
                "type": "update",
                "move_path": AUTHORITY,
                "unified_diff": "@@ -1 +1 @@\n-old\n+new\n",
            }
        },
        at=T0 + timedelta(minutes=5),
    )
    executor = session(clean, "pi-after-move", agent="pi", at=T0 + timedelta(minutes=10))
    call(clean, executor, "read-auth", "read", {"path": AUTHORITY}, at=T0 + timedelta(minutes=11))
    _pi_child(clean, executor, "pi-after-move", "lane-0", T0 + timedelta(minutes=12))
    clean.commit()

    dirty(clean, planner)
    dirty(clean, executor)

    ((root_id,),) = clean.execute(
        "SELECT root_session_id FROM ah.loop_run WHERE mode='run'"
    ).fetchall()
    assert root_id == planner


def test_amended_root_handover_fails_closed_on_omitted_truncated_mutation_input(clean):
    """A completed mutation with omitted input (input_text=None, input_truncated=True) fails closed."""
    initial_body = f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: agy\n\nScope.\n"
    planner = session(clean, "pi-planner", agent="pi", at=T0)
    call(
        clean,
        planner,
        "write-auth",
        "write",
        {"path": AUTHORITY, "content": initial_body},
        at=T0 + timedelta(minutes=1),
    )
    t_edit = T0 + timedelta(minutes=5)
    clean.execute(
        "INSERT INTO ah.tool_call(agent,call_uid,session_id,tool_name,started_at,ended_at,outcome,"
        "source_id,byte_offset) SELECT agent,'omitted-edit',id,'edit',%s,%s,'ok',0,0 "
        "FROM ah.session WHERE id=%s",
        (t_edit, t_edit + timedelta(seconds=1), planner),
    )
    clean.execute(
        "INSERT INTO ah.tool_io(agent,io_uid,session_id,namespace,profile,kind,tool_name,call_uid,"
        "ts,input_text,output_text,input_truncated,output_truncated,source_id,byte_offset) "
        "SELECT agent,'omitted-edit',id,namespace,profile,'call','edit','omitted-edit',%s,NULL,"
        "'ok',true,false,0,0 FROM ah.session WHERE id=%s",
        (t_edit, planner),
    )
    executor = session(clean, "agy-exec", agent="antigravity", at=T0 + timedelta(minutes=10))
    call(
        clean,
        executor,
        "read-auth",
        "read_file",
        {"Path": AUTHORITY},
        at=T0 + timedelta(minutes=11),
    )
    clean.execute(
        "INSERT INTO ah.session (agent, session_uid, is_stub, is_subagent, root_session_id, "
        "parent_session_id, first_event_at, last_event_at, agent_type) "
        "VALUES ('antigravity', 'agy-child', false, true, %s, %s, %s, %s, 'worker')",
        (executor, executor, T0 + timedelta(minutes=12), T0 + timedelta(minutes=13)),
    )
    clean.commit()

    dirty(clean, planner)
    dirty(clean, executor)

    ((root_id,),) = clean.execute(
        "SELECT root_session_id FROM ah.loop_run WHERE mode='run'"
    ).fetchall()
    assert root_id == planner


def test_amended_root_handover_retags_planners_earlier_run_overlapping_lanes(clean):
    """Overlapping lanes of a planner's earlier run re-tag to it in the same handover pass."""
    prior_run = "run-20261122-2"
    prior_auth = f"{CWD}/codex/{prior_run}/AUTHORITY.md"
    prior_close = f"{CWD}/codex/{prior_run}/CLOSEOUT.md"
    prior_auth_body = (
        f"# Authority: project {prior_run}\nprotocol: v5.5\nRoot: Claude Code\n\nFirst run.\n"
    )
    prior_close_body = f"# Closeout: project {prior_run}\nprotocol: v5.5\n\n## Landed\n\nDone.\n"
    next_auth_body = f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: Codex\n\nSecond run.\n"

    planner = session(clean, "overlap-planner", agent="claude", at=T0)
    clean.execute(
        "UPDATE ah.session SET last_event_at=%s WHERE id=%s", (T0 + timedelta(hours=12), planner)
    )
    call(
        clean,
        planner,
        "write-auth-1",
        "Write",
        {"file_path": prior_auth, "content": prior_auth_body},
        at=T0 + timedelta(minutes=1),
    )
    early_lane = claude_lane(clean, planner, "early-lane", T0 + timedelta(minutes=15))
    # Planner prepares Run 2 at T0+1h, then amends Root: Codex -> pi at T0+1h15m.
    call(
        clean,
        planner,
        "write-auth-2",
        "Write",
        {"file_path": AUTHORITY, "content": next_auth_body},
        at=T0 + timedelta(hours=1),
    )
    call(
        clean,
        planner,
        "edit-auth-2",
        "Edit",
        {"file_path": AUTHORITY, "old_string": "Root: Codex\n", "new_string": "Root: pi\n"},
        at=T0 + timedelta(hours=1, minutes=15),
    )
    # Planner continues Run 1 with an overlapping lane at T0+2h, then closes Run 1 at T0+3h.
    overlap_lane = claude_lane(clean, planner, "overlap-lane", T0 + timedelta(hours=2))
    t_close1 = T0 + timedelta(hours=3)
    call(
        clean,
        planner,
        "write-close-1",
        "Write",
        {"file_path": prior_close, "content": prior_close_body},
        at=t_close1,
    )
    clean.execute(
        "INSERT INTO ah.loop_run_metadata(machine,path,kind,sha256,line1,file_mtime,repo_origin,"
        "protocol,merged_count) VALUES ('machine-a',%s,'run_closeout',%s,%s,%s,'example/project',"
        "'v5.5',12)",
        (
            prior_close,
            hashlib.sha256(prior_close_body.encode()).hexdigest(),
            f"# Closeout: project {prior_run}",
            t_close1 + timedelta(seconds=1),
        ),
    )
    # A child started after Run 1's verified closeout must stay outside Run 1.
    post_closeout = claude_lane(clean, planner, "post-closeout", T0 + timedelta(hours=5))
    clean.commit()

    # Pass 1: planner indexed before executor arrives; overlap_lane is initially attached to Run 2.
    dirty(clean, planner)
    run1_id, run2_id = (
        clean.execute("SELECT id FROM ah.loop_run WHERE goal_path=%s", (path,)).fetchone()[0]
        for path in (prior_auth, AUTHORITY)
    )
    assert clean.execute(
        "SELECT loop_run_id FROM ah.session WHERE id=%s", (overlap_lane,)
    ).fetchone() == (run2_id,)

    # Pass 2: executor arrives alone (planner is no longer dirty); handover must re-tag overlap_lane
    # back onto Run 1 in the exact same post_passes transaction.
    executor = session(clean, "pi-overlap", agent="pi", at=T0 + timedelta(hours=1, minutes=30))
    call(
        clean,
        executor,
        "read-auth-2",
        "read",
        {"path": AUTHORITY},
        at=T0 + timedelta(hours=1, minutes=31),
    )
    pi_lane = _pi_child(
        clean, executor, "pi-overlap", "pi-lane-0", T0 + timedelta(hours=1, minutes=40)
    )
    clean.commit()

    dirty(clean, executor)

    assert clean.execute(
        "SELECT root_session_id FROM ah.loop_run WHERE id=%s", (run2_id,)
    ).fetchone() == (executor,)
    assert clean.execute(
        "SELECT session_id FROM ah.lane WHERE loop_run_id=%s", (run2_id,)
    ).fetchall() == [(pi_lane,)]
    assert sorted(
        r[0]
        for r in clean.execute("SELECT session_id FROM ah.lane WHERE loop_run_id=%s", (run1_id,))
    ) == sorted([early_lane, overlap_lane])
    assert clean.execute(
        "SELECT loop_run_id FROM ah.session WHERE id=%s", (post_closeout,)
    ).fetchone() == (None,)
    assert clean.execute(
        "SELECT l.end_evidence, l.merged_prs, r.lanes_total "
        "FROM ah.loop_run l JOIN ah.loops r USING (launch_uid) WHERE l.id=%s",
        (run1_id,),
    ).fetchone() == ("closeout", 12, 2)


def test_census_receipt_totals_reach_v_loop_summary(clean, tmp_path):
    """A reconciled census.json receipt flows through collection into ah.v_loop_summary."""
    import hashlib
    import subprocess
    import time
    from decimal import Decimal

    from agent_history import collect_git, collect_receipts

    repo = tmp_path / "checkout"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "add",
            "origin",
            "https://example.org/sample/project.git",
        ],
        check=True,
    )
    resolved = repo.resolve()
    folder = resolved / "codex" / RUN
    folder.mkdir(parents=True)
    authority_path = str(folder / "AUTHORITY.md")
    authority_body = f"# Authority: sample/project {RUN}\nprotocol: v5.5\n\nScope.\n"
    closeout_body = (
        f"# Closeout: sample/project {RUN}\nprotocol: v5.5\n\n## Landed\n- #11 First\n\n"
        "## Parked\n\n## Decisions needed\n\n## Spend by role\n"
    )
    (folder / "AUTHORITY.md").write_text(authority_body, encoding="utf-8")
    closeout_file = folder / "CLOSEOUT.md"
    closeout_file.write_text(closeout_body, encoding="utf-8")
    os.utime(closeout_file, (END.timestamp(), END.timestamp()))

    def write_receipt(merges, *, reconciled=True):
        payload = {
            "version": 1,
            "run": {
                "name": RUN,
                "id": None,
                "prefix": RUN,
                "repositories": [{"repo_id": 42, "repo": "sample/project", "aliases": []}],
            },
            "times": {
                "launched_at": "2026-10-04T09:00:10Z",
                "delivery_end_at": "2026-10-04T10:30:00Z",
                "final_close_at": "2026-10-04T11:00:00Z",
                "elapsed_s": 7190,
                "delivery_elapsed_s": 5390,
            },
            "counts": {
                "merges": merges,
                "merges_per_hour": 2.503,
                "delivery_merges_per_hour": 3.34,
                "pr_opened_here_merged": merges,
                "pr_inherited_merged": 1,
                "pr_inherited_total": 1,
                "pr_unmatched_merged": 1,
                "pr_unmatched_total": 1,
                "pr_closed_unmerged": 0,
                "pr_comparison": 0,
                "pr_release": 0,
                "pr_open": 0,
                "issue_closed": 1,
                "issue_released": 0,
                "issue_open": 0,
            },
            "speed": {
                "whole": {
                    "start": "2026-10-04T09:00:10Z",
                    "end": "2026-10-04T11:00:00Z",
                    "delivery_end": "2026-10-04T10:30:00Z",
                    "elapsed_s": 7190,
                    "delivery_elapsed_s": 5390,
                    "merges": merges,
                    "merges_per_hour": 2.503,
                    "delivery_merges_per_hour": 3.34,
                    "return_samples": merges,
                    "return_to_pr_median_s": 30,
                    "return_to_pr_max_s": 60,
                    "open_to_merge_median_s": 600,
                    "root_gaps": [],
                    "root_gaps_status": "ok",
                    "root_gaps_unknown_intervals": 0,
                    "lanes": 2,
                    "lanes_total": 3,
                    "lanes_by_kind": {"build": 2, "scout": 1, "proof": 0, "resumed": 0, "other": 0},
                    "lanes_per_merge": 0.4,
                    "missed": [],
                },
                "busiest": {},
            },
            "inherited_prs": [{"repo": "sample/project", "number": 1}],
            "unmatched_rows": [{"repo": "sample/project", "number": 2}],
            "ci": {"summary": {"merged_prs": merges}, "entries": []},
            "coverage": {
                "sessions_source": "sessions.json",
                "sessions_complete": True,
                "refill_observations": 2,
                "activity_events": 10,
                "github_ci_queried": True,
                "repo_ids_complete": True,
                "reconciled": reconciled,
            },
            "findings": [] if reconciled else ["unreconciled"],
            "notes": [],
            "missed_causes": [],
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        digest = "sha256:" + hashlib.sha256(canonical).hexdigest()
        receipt = {**payload, "generated_at": "2026-10-04T11:01:00Z", "digest": digest}
        (folder / "census.json").write_text(
            json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    # Extended census.csv beside census.json includes inherited and unmatched rows.
    (folder / "census.csv").write_text(
        "repo,kind,number,lane,ledger,github,reason,returned_at,opened_at,merged_at,closed_at,"
        "repo_id,opening_owner,closing_owner,branch_prefix,in_state,classification,ci_original,ci_final\n"
        "sample/project,pr,1,,merged,merged,,,,,,42,sample,sample,other,false,inherited,pass,pass\n"
        "sample/project,pr,2,,merged,merged,,,,,,42,sample,sample,other,false,unmatched,pass,pass\n",
        encoding="utf-8",
    )
    write_receipt(5, reconciled=True)

    transcripts = tmp_path / "transcripts"
    run_root(transcripts, arguments={"path": authority_path, "content": authority_body})
    refresh(clean, transcripts)
    loop_id, root_id = clean.execute("SELECT id, root_session_id FROM ah.loop_run").fetchone()
    claude_lane(clean, root_id, "worker-1", AT)
    claude_lane(clean, root_id, "worker-2", AT + timedelta(minutes=1))
    dirty(clean, root_id)

    def sync_receipt():
        collector = collect_git.Collector(clean, False, time.monotonic() + 60)
        collect_receipts.collect(collector, [resolved], "machine-a")
        assert collector.errors == []
        clean.commit()
        refresh(clean)

    sync_receipt()
    assert clean.execute(
        "SELECT merged_prs, lanes_per_merge FROM ah.v_loop_summary WHERE loop_run_id=%s",
        (loop_id,),
    ).fetchone() == (5, Decimal("0.400"))
    assert clean.execute(
        "SELECT merged_prs, lanes_per_merge FROM ah.loop_compare(ARRAY[%s]::bigint[])",
        (loop_id,),
    ).fetchone() == (5, Decimal("0.400"))

    # An unreconciled receipt clears totals and must not fall back to a legacy census.csv beside it.
    (folder / "census.csv").write_text(
        "repo,kind,number,lane,ledger,github,reason,returned_at,opened_at,merged_at,closed_at\n"
        "sample/project,pr,7,lane-a,merged,merged,,,,,\n",
        encoding="utf-8",
    )
    write_receipt(5, reconciled=False)
    sync_receipt()
    assert clean.execute(
        "SELECT merged_prs, lanes_per_merge FROM ah.v_loop_summary WHERE loop_run_id=%s",
        (loop_id,),
    ).fetchone() == (None, None)

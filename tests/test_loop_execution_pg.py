"""Execution, handover, and dispatch evidence in a disposable catalogue."""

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

from agent_history import load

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
    from agent_history import loops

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

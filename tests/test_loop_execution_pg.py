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
    dirty(clean, worker)
    assert clean.execute(
        "SELECT orca_task_id,loop_run_id FROM ah.session WHERE id=%s", (worker,)
    ).fetchone() == ("task_cafefeed", None)

    collect(clean, when=started + timedelta(minutes=1))
    assert load.post_passes(clean)["dirty_sessions"] == 0
    assert clean.execute(
        "SELECT end_evidence,lanes,codex_output FROM ah.v_loop_summary WHERE loop_run_id=%s",
        (loop,),
    ).fetchone() == ("closeout", 1, 15)
    assert clean.execute("SELECT lanes_total FROM ah.loops").fetchone() == (1,)
    assert clean.execute("SELECT session_id,link_method FROM ah.lane").fetchall() == [
        (worker, "orca")
    ]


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

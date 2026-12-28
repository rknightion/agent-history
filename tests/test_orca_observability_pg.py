"""Database tests for Orca workspace repo roots, fanout roots and parent Orca run grouping."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
READER_DSN = os.environ.get("AGENT_HISTORY_TEST_READER_DSN", "")
pytestmark = [
    pytest.mark.pg,
    pytest.mark.skipif(
        not DSN or "agent_history_test" not in DSN,
        reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
    ),
]

psycopg = pytest.importorskip("psycopg")

from agent_history import load, structure  # noqa: E402
from agent_history.model import (  # noqa: E402
    FileContext,
    MessageRow,
    SessionKey,
    SessionRow,
    SubagentSpawnRow,
    ToolCallRow,
    ToolIoRow,
)

T0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
MIGRATION_074 = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "agent_history"
    / "sql"
    / "migrations"
    / "074_orca_workspace_repo_root_and_run_id.sql"
)


@pytest.fixture(scope="module")
def conn():
    connection = load.connect(DSN)
    load.apply_schema(connection, force=True)
    connection.commit()
    yield connection
    connection.close()


@pytest.fixture
def db(conn):
    conn.execute(
        "TRUNCATE "
        + ", ".join(f"ah.{t}" for t in load.DATA_TABLES)
        + ", ah.change_log, ah.refresh_log, ah.git_commit, ah.loop_run_metadata "
        + "RESTART IDENTITY CASCADE"
    )
    conn.commit()
    yield conn
    conn.rollback()


def _write(conn, rows, rel: str, agent: str = "antigravity"):
    ctx = FileContext(
        path="/tmp/" + rel,
        rel_path=f"{agent}-local/{rel}",
        namespace=f"{agent}-local",
        agent=agent,
        profile="local",
        machine="test-host",
        file_role="main",
    )
    sid = conn.execute(
        "INSERT INTO ah.source_file (rel_path, namespace, agent, profile, file_role, tier) "
        "VALUES (%s,%s,%s,'local','main','hot') ON CONFLICT (rel_path) DO UPDATE SET tier = 'hot' RETURNING id",
        (ctx.rel_path, ctx.namespace, agent),
    ).fetchone()[0]
    writer = load.Writer(conn)
    touched = writer.write(rows, sid, ctx)
    for session_id in touched:
        conn.execute(
            "INSERT INTO ah.dirty_session VALUES (%s) ON CONFLICT DO NOTHING", (session_id,)
        )
    conn.commit()


def _session(key: SessionKey, **kw) -> SessionRow:
    return SessionRow(session=key, first_event_at=T0, last_event_at=T0 + timedelta(minutes=5), **kw)


def _msg(
    key: SessionKey,
    uid: str,
    off: int,
    cls: str,
    text: str,
    role: str = "user",
    detail: dict | None = None,
) -> MessageRow:
    return MessageRow(
        agent=key.agent,
        event_uid=uid,
        session=key,
        ts=T0 + timedelta(seconds=off),
        role=role,
        message_class=cls,
        text=text,
        byte_offset=off * 100,
        byte_length=len(text),
        prompt_origin="typed" if cls in ("human_prompt", "queued_prompt") else None,
        detail=detail,
    )


def test_repo_root_and_repo_name_orca_workspaces_and_dot_agents(db):
    mac_home = "/" + "Users/alice"
    cases = [
        (
            "/home/alice/orca/workspaces/widget/feature-wt/src/a.py",
            "/home/alice/orca/workspaces/widget/feature-wt",
            "widget",
        ),
        (
            "/home/alice/orca/workspaces/.agents/wave5/bin/tool",
            "/home/alice/orca/workspaces/.agents/wave5",
            ".agents",
        ),
        (
            f"{mac_home}/orca/workspaces/widget/wt1/file.py",
            f"{mac_home}/orca/workspaces/widget/wt1",
            "widget",
        ),
        ("/home/alice/.agents", "/home/alice/.agents", ".agents"),
        ("/home/alice/.agents/policy/core.md", "/home/alice/.agents", ".agents"),
        (f"{mac_home}/.agents/README.md", f"{mac_home}/.agents", ".agents"),
        ("/home/alice/orca/workspaces/widget", None, None),
        ("/home/alice/.agents-other/file.txt", None, None),
        ("/home/alice/repos/widget/a.py", "/home/alice/repos/widget", "widget"),
        (
            "/home/alice/repos/widget/.claude/worktrees/w1/a.py",
            "/home/alice/repos/widget/.claude/worktrees/w1",
            "widget",
        ),
        (
            "/home/alice/.codex/worktrees/ab12/widget/a.py",
            "/home/alice/.codex/worktrees/ab12/widget",
            "widget",
        ),
        ("/home/alice/.claude/settings.json", "/home/alice/.claude", ".claude"),
    ]
    for path, expected_root, expected_name in cases:
        root, name = db.execute(
            "SELECT ah.repo_root(%s), ah.repo_name(ah.repo_root(%s))", (path, path)
        ).fetchone()
        assert (root, name) == (expected_root, expected_name), path


def test_migration_074_backfills_null_repo_ids_for_orca_workspaces_and_dot_agents(db):
    db.execute(
        "INSERT INTO ah.git_commit (repo_slug, sha, context, committed_at, author_is_owner, subject, parent_count) "
        "VALUES ('github.com/example-org/widget', '1111111111111111111111111111111111111111', 'default', %s, true, 'init', 0)",
        (T0,),
    )
    s1 = SessionKey("antigravity", "orca-ws-backfill")
    s2 = SessionKey("opencode", "dot-agents-backfill")
    _write(
        db,
        [_session(s1, cwd="/home/alice/orca/workspaces/widget/wt1")],
        rel="s1.jsonl",
        agent="antigravity",
    )
    _write(
        db,
        [
            _session(
                s2,
                cwd="/home/alice/.agents",
                git_remote_url="https://github.com/example-org/agents.git",
            )
        ],
        rel="s2.jsonl",
        agent="opencode",
    )
    # Simulate pre-074 state: NULL repo_id and empty ah.repo, with session_rollup rows present.
    load.post_passes(db, None)
    db.execute("UPDATE ah.session SET repo_id = NULL")
    db.execute("UPDATE ah.session_rollup SET repo_slug = NULL")
    db.execute("DELETE FROM ah.repo")
    db.commit()

    db.execute(MIGRATION_074.read_text())
    db.commit()

    got = dict(
        db.execute(
            "SELECT s.session_uid, r.local_root || ' -> ' || r.slug "
            "FROM ah.session s JOIN ah.repo r ON r.id = s.repo_id"
        ).fetchall()
    )
    assert got == {
        "orca-ws-backfill": "/home/alice/orca/workspaces/widget/wt1 -> github.com/example-org/widget",
        "dot-agents-backfill": "/home/alice/.agents -> github.com/example-org/agents",
    }
    rollups = dict(
        db.execute(
            "SELECT s.session_uid, sr.repo_slug "
            "FROM ah.session s JOIN ah.session_rollup sr ON sr.session_id = s.id"
        ).fetchall()
    )
    assert rollups == {
        "orca-ws-backfill": "github.com/example-org/widget",
        "dot-agents-backfill": "github.com/example-org/agents",
    }


def test_antigravity_and_opencode_unprefixed_fanout_roots_and_codex_negative(db):
    def add_tree(agent: str, root_uid: str, spawn_types: list[str]):
        root = SessionKey(agent, root_uid)
        rows = [_session(root), _msg(root, f"{root_uid}-h1", 1, "human_prompt", "Do the work")]
        for i, role in enumerate(spawn_types, start=1):
            child_uid = f"{root_uid}-c{i}"
            rows.append(
                SubagentSpawnRow(
                    agent=agent,
                    spawn_uid=f"{root_uid}-sp{i}",
                    session=root,
                    byte_offset=i * 10,
                    child_session_uid=child_uid,
                    requested_type=role,
                )
            )
            _write(
                db,
                [
                    _session(
                        SessionKey(agent, child_uid),
                        is_subagent=True,
                        root_session_uid=root_uid,
                        parent_session_uid=root_uid,
                        agent_type=role,
                    )
                ],
                rel=f"{child_uid}.jsonl",
                agent=agent,
            )
        _write(db, rows, rel=f"{root_uid}.jsonl", agent=agent)

    add_tree("antigravity", "agy-fanout", ["worker", "senior"])
    add_tree("antigravity", "agy-esc", ["senior-escalation"])
    add_tree("antigravity", "agy-plain", ["Explore", "networker"])
    add_tree("opencode", "oc-fanout", ["composer", "reviewer"])
    add_tree("opencode", "oc-scout", ["scout"])
    add_tree("codex", "codex-builtin", ["worker", "explorer", "worker"])

    load.post_passes(db, None)
    db.commit()

    got = {
        uid: (kind, ev)
        for uid, kind, ev in db.execute(
            "SELECT session_uid, orchestration_kind, orchestration_evidence FROM ah.v_session_orchestration"
        )
    }
    assert got["agy-fanout"] == ("fanout_root", "lane_agent_types")
    assert got["agy-fanout-c1"][0] == "lane"
    assert got["agy-fanout-c2"][0] == "lane"
    assert got["agy-esc"] == ("fanout_root", "lane_agent_types")
    assert got["agy-plain"] == ("none", None)
    assert got["agy-plain-c1"][0] == "subagent"
    assert got["oc-fanout"] == ("fanout_root", "lane_agent_types")
    assert got["oc-fanout-c1"][0] == "lane"
    assert got["oc-fanout-c2"][0] == "reviewer"
    assert got["oc-scout"] == ("fanout_root", "lane_agent_types")
    # CRITICAL NEGATIVE: ordinary Codex built-in worker/explorer spawns stay 'none'/'subagent'.
    assert got["codex-builtin"] == ("none", None)
    assert got["codex-builtin-c1"][0] == "subagent"
    assert got["codex-builtin-c2"][0] == "subagent"
    assert got["codex-builtin-c3"][0] == "subagent"


def test_orca_run_grouping_across_multi_umbrella_v5_runs_and_edit_closeout(db):
    run_id = "run_aabbccddeeff"
    task1 = "task_112233445566"
    task2 = "task_223344556677"

    cwd1 = "/home/alice/orca/workspaces/widget/wt1"
    auth1 = f"{cwd1}/codex/run-20261208-1/AUTHORITY.md"
    close1 = f"{cwd1}/codex/run-20261208-1/CLOSEOUT.md"
    auth1_body = "# Authority: widget run-20261208-1\nprotocol: v5\n\nScope.\n"
    close1_body = "# Closeout: widget run-20261208-1\nprotocol: v5\n\n## Landed\n- #1 A\n- #2 B\n\n## Parked\n- #3 C\n"

    root1 = SessionKey("antigravity", "umbrella-1")
    child1 = SessionKey("antigravity", "umbrella-1-lane")
    _write(
        db,
        [
            _session(root1, cwd=cwd1, git_remote_url="https://github.com/example-org/widget.git"),
            _msg(
                root1,
                "u1-h1",
                1,
                "human_prompt",
                f"You are an Orca worker.\nRun ID: {run_id}\nTask ID: {task1}\nExecute wave 1.",
            ),
            ToolCallRow(
                agent="antigravity",
                call_uid="u1-auth",
                session=root1,
                tool_name="write_file",
                started_at=T0 + timedelta(seconds=10),
                ended_at=T0 + timedelta(seconds=11),
                outcome="ok",
                byte_offset=200,
            ),
            ToolIoRow(
                agent="antigravity",
                io_uid="u1-auth",
                session=root1,
                ts=T0 + timedelta(seconds=10),
                byte_offset=200,
                kind="call",
                call_uid="u1-auth",
                tool_name="write_file",
                input_text=json.dumps({"Path": auth1, "Content": auth1_body}),
                output_text="ok",
            ),
            SubagentSpawnRow(
                agent="antigravity",
                spawn_uid="u1-sp1",
                session=root1,
                byte_offset=300,
                spawned_at=T0 + timedelta(seconds=20),
                child_session_uid=child1.session_uid,
                requested_type="worker",
            ),
            ToolCallRow(
                agent="antigravity",
                call_uid="u1-close",
                session=root1,
                tool_name="edit_file",
                started_at=T0 + timedelta(minutes=3),
                ended_at=T0 + timedelta(minutes=3, seconds=1),
                outcome="ok",
                byte_offset=400,
            ),
            ToolIoRow(
                agent="antigravity",
                io_uid="u1-close",
                session=root1,
                ts=T0 + timedelta(minutes=3),
                byte_offset=400,
                kind="call",
                call_uid="u1-close",
                tool_name="edit_file",
                input_text=json.dumps({"Path": close1, "Target": "a", "Replacement": "b"}),
                output_text="edited",
            ),
        ],
        rel="umbrella-1.jsonl",
        agent="antigravity",
    )
    _write(
        db,
        [
            _session(
                child1,
                cwd=cwd1,
                is_subagent=True,
                root_session_uid=root1.session_uid,
                parent_session_uid=root1.session_uid,
                agent_type="worker",
            ),
            _msg(child1, "u1-c1-b", 25, "subagent_brief", "Work on subtask without Orca IDs"),
        ],
        rel="umbrella-1-lane.jsonl",
        agent="antigravity",
    )

    cwd2 = "/home/alice/orca/workspaces/other/wt2"
    auth2 = f"{cwd2}/codex/run-20261208-2/AUTHORITY.md"
    auth2_body = "# Authority: other run-20261208-2\nprotocol: v5\n\nScope.\n"
    root2 = SessionKey("opencode", "umbrella-2")
    child2 = SessionKey("opencode", "umbrella-2-lane")
    _write(
        db,
        [
            _session(root2, cwd=cwd2, git_remote_url="https://github.com/example-org/other.git"),
            _msg(
                root2,
                "u2-h1",
                5,
                "human_prompt",
                f"When done run: orca orchestration worker-done --run {run_id} --task {task2}",
            ),
            ToolCallRow(
                agent="opencode",
                call_uid="u2-auth",
                session=root2,
                tool_name="write",
                started_at=T0 + timedelta(seconds=15),
                ended_at=T0 + timedelta(seconds=16),
                outcome="ok",
                byte_offset=200,
            ),
            ToolIoRow(
                agent="opencode",
                io_uid="u2-auth",
                session=root2,
                ts=T0 + timedelta(seconds=15),
                byte_offset=200,
                kind="call",
                call_uid="u2-auth",
                tool_name="write",
                input_text=json.dumps({"file_path": auth2, "content": auth2_body}),
                output_text="ok",
            ),
            SubagentSpawnRow(
                agent="opencode",
                spawn_uid="u2-sp1",
                session=root2,
                byte_offset=300,
                spawned_at=T0 + timedelta(seconds=30),
                child_session_uid=child2.session_uid,
                requested_type="senior",
            ),
        ],
        rel="umbrella-2.jsonl",
        agent="opencode",
    )
    _write(
        db,
        [
            _session(
                child2,
                cwd=cwd2,
                is_subagent=True,
                root_session_uid=root2.session_uid,
                parent_session_uid=root2.session_uid,
                agent_type="senior",
            ),
            _msg(child2, "u2-c1-b", 35, "subagent_brief", "Work on subtask 2"),
        ],
        rel="umbrella-2-lane.jsonl",
        agent="opencode",
    )

    # Collected run_closeout metadata for umbrella-1 (enabling Edit-based closeout & counts).
    db.execute(
        "INSERT INTO ah.loop_run_metadata (machine, path, kind, sha256, line1, file_mtime, repo_origin, landed_count, parked_count, protocol) "
        "VALUES ('test-host', %s, 'run_closeout', %s, %s, %s, 'example-org/widget', 2, 1, 'v5')",
        (
            close1,
            hashlib.sha256(close1_body.encode()).hexdigest(),
            "# Closeout: widget run-20261208-1",
            T0 + timedelta(minutes=3, seconds=2),
        ),
    )
    db.commit()

    load.post_passes(db, None)
    db.commit()

    # Sessions (roots + inherited children) carry orca_run_id and orca_task_id.
    sess_orca = {
        uid: (r, t)
        for uid, r, t in db.execute(
            "SELECT session_uid, orca_run_id, orca_task_id FROM ah.v_session_orchestration"
        )
    }
    assert sess_orca == {
        "umbrella-1": (run_id, task1),
        "umbrella-1-lane": (run_id, task1),
        "umbrella-2": (run_id, task2),
        "umbrella-2-lane": (run_id, task2),
    }

    # Loop runs carry orca_run_id and orca_task_id, and umbrella-1 finished via Edit + collected metadata.
    loops = db.execute(
        "SELECT orca_run_id, orca_task_id, end_evidence, tasks_landed, parks_total "
        "FROM ah.v_loop_summary ORDER BY launch_ts"
    ).fetchall()
    assert loops == [
        (run_id, task1, "closeout", 2, 1),
        (run_id, task2, "root_last_event", None, None),
    ]
    recent = db.execute(
        "SELECT orca_run_id, orca_task_id FROM ah.recent_loops(NULL, 10)"
    ).fetchall()
    assert {(r, t) for r, t in recent} == {(run_id, task1), (run_id, task2)}

    # ah.v_orca_run_summary groups both loop runs and all 4 sessions under one Orca run.
    summary = db.execute(
        "SELECT orca_run_id, tasks, loop_runs, finished_loops, sessions, root_sessions "
        "FROM ah.v_orca_run_summary WHERE orca_run_id = %s",
        (run_id,),
    ).fetchone()
    assert summary == (run_id, 2, 2, 1, 4, 2)

    if READER_DSN and "agent_history_test" in READER_DSN:
        with psycopg.connect(READER_DSN) as reader:
            row = reader.execute(
                "SELECT orca_run_id, loop_runs FROM ah.v_orca_run_summary WHERE orca_run_id = %s",
                (run_id,),
            ).fetchone()
            assert row == (run_id, 2)


def test_child_dispatch_brief_keeps_own_orca_task_id_without_misattributing_parent(db):
    run_id = "run_aabbccddeeff"
    root_task = "task_111111111111"
    child1_task = "task_222222222222"
    child2_task = "task_333333333333"
    grandchild_task = "task_444444444444"

    # Tree 1 (Antigravity): root has its own run+task, spawns child1 with parent-side spawn brief
    # (subagent_tool, :brief), and child1 receives its own child-side subagent_brief (subagent_task)
    # carrying child1_task.
    root1 = SessionKey("antigravity", "agy-root")
    child1 = SessionKey("antigravity", "agy-child")
    _write(
        db,
        [
            _session(root1),
            _msg(
                root1,
                "r1-h1",
                1,
                "human_prompt",
                f"Run ID: {run_id}\nTask ID: {root_task}\nCoordinate.",
            ),
            _msg(
                root1,
                "r1-call1:brief",
                2,
                "subagent_brief",
                f"Run ID: {run_id}\nTask ID: {child1_task}\nSpawn brief for child1.",
                detail={"source": "subagent_tool"},
            ),
            SubagentSpawnRow(
                agent="antigravity",
                spawn_uid="r1-call1",
                session=root1,
                byte_offset=200,
                child_session_uid=child1.session_uid,
                requested_type="worker",
            ),
        ],
        rel="agy-root.jsonl",
        agent="antigravity",
    )
    _write(
        db,
        [
            _session(
                child1,
                is_subagent=True,
                root_session_uid=root1.session_uid,
                parent_session_uid=root1.session_uid,
                agent_type="worker",
            ),
            _msg(
                child1,
                f"{child1.session_uid}:0",
                3,
                "subagent_brief",
                f"Task ID: {child1_task}\nExecute child1 task.",
                detail={"source": "subagent_task"},
            ),
        ],
        rel="agy-child.jsonl",
        agent="antigravity",
    )

    # Tree 2 (OpenCode): root has NO Orca IDs of its own, spawns child2 via parent-side spawn brief
    # naming run_id + child2_task. Child2 receives its own child-side subagent_brief carrying
    # run_id + child2_task, and also emits a parent-side spawn brief for a grandchild with
    # grandchild_task. Root must remain unattributed; child2 must keep child2_task (not grandchild).
    root2 = SessionKey("opencode", "oc-plain-root")
    child2 = SessionKey("opencode", "oc-child")
    _write(
        db,
        [
            _session(root2),
            _msg(root2, "r2-h1", 10, "human_prompt", "Ordinary interactive prompt."),
            _msg(
                root2,
                "r2-call1:brief",
                11,
                "subagent_brief",
                f"Run ID: {run_id}\nTask ID: {child2_task}\nParent spawn brief.",
                detail={"source": "subagent_tool"},
            ),
            SubagentSpawnRow(
                agent="opencode",
                spawn_uid="r2-call1",
                session=root2,
                byte_offset=1100,
                child_session_uid=child2.session_uid,
                requested_type="senior",
            ),
        ],
        rel="oc-plain-root.jsonl",
        agent="opencode",
    )
    _write(
        db,
        [
            _session(
                child2,
                is_subagent=True,
                root_session_uid=root2.session_uid,
                parent_session_uid=root2.session_uid,
                agent_type="senior",
            ),
            _msg(
                child2,
                "c2-call-grand:brief",
                12,
                "subagent_brief",
                f"Run ID: {run_id}\nTask ID: {grandchild_task}\nSpawn brief for grandchild.",
                detail={"source": "subagent_tool"},
            ),
            _msg(
                child2,
                "c2-msg-0",
                13,
                "subagent_brief",
                f"Run ID: {run_id}\nTask ID: {child2_task}\nExecute child2 task.",
                detail={"source": "subagent_task"},
            ),
        ],
        rel="oc-child.jsonl",
        agent="opencode",
    )

    load.post_passes(db, None)
    db.commit()

    got = {
        uid: (r, t)
        for uid, r, t in db.execute(
            "SELECT session_uid, orca_run_id, orca_task_id FROM ah.v_session_orchestration"
        )
    }
    assert got == {
        "agy-root": (run_id, root_task),
        "agy-child": (run_id, child1_task),
        "oc-plain-root": (None, None),
        "oc-child": (run_id, child2_task),
    }

    tasks, sessions = db.execute(
        "SELECT tasks, sessions FROM ah.v_orca_run_summary WHERE orca_run_id = %s", (run_id,)
    ).fetchone()
    assert (tasks, sessions) == (3, 3)


def test_orca_run_summary_unions_loop_and_session_repositories(db):
    run_id = "run_cafebabe1234"
    cwd_a = "/home/alice/orca/workspaces/repo-a/wt-a"
    cwd_b = "/home/alice/orca/workspaces/repo-b/wt-b"
    auth_a = f"{cwd_a}/codex/run-20261208-1/AUTHORITY.md"
    auth_a_body = "# Authority: repo-a run-20261208-1\nprotocol: v5\n\nScope.\n"

    loop_root = SessionKey("antigravity", "run-repo-a")
    non_loop = SessionKey("opencode", "run-repo-b")
    _write(
        db,
        [
            _session(
                loop_root, cwd=cwd_a, git_remote_url="https://github.com/example-org/repo-a.git"
            ),
            _msg(
                loop_root,
                "ra-h1",
                1,
                "human_prompt",
                f"Run ID: {run_id}\nTask ID: task_aaaa11112222\nRun loop in repo-a.",
            ),
            ToolCallRow(
                agent="antigravity",
                call_uid="ra-auth",
                session=loop_root,
                tool_name="write_file",
                started_at=T0 + timedelta(seconds=10),
                ended_at=T0 + timedelta(seconds=11),
                outcome="ok",
                byte_offset=200,
            ),
            ToolIoRow(
                agent="antigravity",
                io_uid="ra-auth",
                session=loop_root,
                ts=T0 + timedelta(seconds=10),
                byte_offset=200,
                kind="call",
                call_uid="ra-auth",
                tool_name="write_file",
                input_text=json.dumps({"Path": auth_a, "Content": auth_a_body}),
                output_text="ok",
            ),
        ],
        rel="run-repo-a.jsonl",
        agent="antigravity",
    )
    _write(
        db,
        [
            _session(
                non_loop, cwd=cwd_b, git_remote_url="https://github.com/example-org/repo-b.git"
            ),
            _msg(
                non_loop,
                "rb-h1",
                2,
                "human_prompt",
                f"Run ID: {run_id}\nTask ID: task_bbbb33334444\nWork in repo-b without a loop.",
            ),
        ],
        rel="run-repo-b.jsonl",
        agent="opencode",
    )

    load.post_passes(db, None)
    db.commit()

    loop_runs, sessions, repos = db.execute(
        "SELECT loop_runs, sessions, repos FROM ah.v_orca_run_summary WHERE orca_run_id = %s",
        (run_id,),
    ).fetchone()
    assert (loop_runs, sessions) == (1, 2)
    assert repos is not None
    assert "github.com/example-org/repo-a" in repos
    assert "github.com/example-org/repo-b" in repos
    assert repos == sorted(set(repos))


def test_remote_orca_worker_links_to_parent_run_in_either_arrival_order(db):
    """Remote paired workers receive `Your task ID is: task_...` with no run ID.

    Coordinator `worker-start` / `task-create` tool I/O links `orca_task_id -> orca_run_id` in
    `ah.orca_task_run` so remote workers and their subagent children resolve `orca_run_id` whether
    the coordinator or the remote worker is indexed first.
    """
    run_id = "run_f00dbabe1234"
    task_before = "task_1111aaaa2222"
    task_after = "task_3333bbbb4444"

    # Arrival order A: remote worker + subagent indexed BEFORE coordinator.
    remote_first = SessionKey("opencode", "oc-remote-first")
    remote_first_child = SessionKey("opencode", "oc-remote-first-child")
    _write(
        db,
        [
            _session(remote_first),
            _msg(
                remote_first,
                "rf-h1",
                1,
                "human_prompt",
                "You are working inside Orca, a multi-agent IDE. You are a dispatched worker.\n"
                "Your coordinator's address here is: peer:peerconv_112233445566\n"
                f"Your task ID is: {task_before}\n",
            ),
        ],
        rel="oc-remote-first.jsonl",
        agent="opencode",
    )
    _write(
        db,
        [
            _session(
                remote_first_child,
                is_subagent=True,
                root_session_uid=remote_first.session_uid,
                parent_session_uid=remote_first.session_uid,
                agent_type="worker",
            ),
            _msg(remote_first_child, "rfc-h1", 2, "human_prompt", "Subagent work."),
        ],
        rel="oc-remote-first-child.jsonl",
        agent="opencode",
    )
    load.post_passes(db, None)
    db.commit()

    got_before = {
        uid: (r, t)
        for uid, r, t in db.execute(
            "SELECT session_uid, orca_run_id, orca_task_id FROM ah.v_session_orchestration"
        )
    }
    assert got_before == {
        "oc-remote-first": (None, task_before),
        "oc-remote-first-child": (None, task_before),
    }

    # Coordinator arrives with worker-start for task_before and task-create for task_after.
    coord = SessionKey("claude", "coord-session")
    _write(
        db,
        [
            _session(coord),
            _msg(coord, "c-h1", 3, "human_prompt", "Coordinate remote workers."),
            ToolCallRow(
                agent="claude",
                call_uid="c-ws",
                session=coord,
                tool_name="Bash",
                started_at=T0 + timedelta(seconds=10),
                ended_at=T0 + timedelta(seconds=11),
                outcome="ok",
                byte_offset=300,
            ),
            ToolIoRow(
                agent="claude",
                io_uid="c-ws",
                session=coord,
                ts=T0 + timedelta(seconds=10),
                byte_offset=300,
                kind="call",
                call_uid="c-ws",
                tool_name="Bash",
                input_text=json.dumps(
                    {"command": f"orca orchestration worker-start --task {task_before} --json"}
                ),
                stdout_text=json.dumps(
                    {
                        "ok": True,
                        "result": {
                            "dispatchId": "ctx_aaaa11112222",
                            "taskId": task_before,
                            "runId": run_id,
                            "state": "ready",
                        },
                    }
                ),
            ),
            ToolCallRow(
                agent="claude",
                call_uid="c-tc",
                session=coord,
                tool_name="Bash",
                started_at=T0 + timedelta(seconds=20),
                ended_at=T0 + timedelta(seconds=21),
                outcome="ok",
                byte_offset=400,
            ),
            ToolIoRow(
                agent="claude",
                io_uid="c-tc",
                session=coord,
                ts=T0 + timedelta(seconds=20),
                byte_offset=400,
                kind="call",
                call_uid="c-tc",
                tool_name="Bash",
                input_text=json.dumps(
                    {"command": f"orca orchestration task-create --run {run_id} --json"}
                ),
                stdout_text=json.dumps(
                    {"ok": True, "result": {"taskId": task_after, "status": "ready"}}
                ),
            ),
        ],
        rel="coord-session.jsonl",
        agent="claude",
    )
    load.post_passes(db, None)
    db.commit()

    # Remote workers linked outside orch_tree/dirty_now must publish orchestration change_log rows.
    orch_events = {
        uid
        for (uid,) in db.execute(
            "SELECT session_uid FROM ah.change_log WHERE kind = 'orchestration'"
        )
    }
    assert {"oc-remote-first", "oc-remote-first-child"} <= orch_events

    # Arrival order B: second remote worker arrives AFTER coordinator populated ah.orca_task_run,
    # and spawns a child with its own unmapped task-only dispatch brief: the child must still
    # inherit the root's resolved run across refreshes.
    remote_after = SessionKey("opencode", "oc-remote-after")
    remote_after_child = SessionKey("opencode", "oc-remote-after-child")
    child_only_task = "task_5555cccc6666"
    _write(
        db,
        [
            _session(remote_after),
            _msg(
                remote_after,
                "ra-h1",
                4,
                "human_prompt",
                f"You are working inside Orca.\nYour task ID is: {task_after}\n",
            ),
        ],
        rel="oc-remote-after.jsonl",
        agent="opencode",
    )
    _write(
        db,
        [
            _session(
                remote_after_child,
                is_subagent=True,
                root_session_uid=remote_after.session_uid,
                parent_session_uid=remote_after.session_uid,
                agent_type="worker",
            ),
            _msg(
                remote_after_child,
                "rac-h1",
                5,
                "subagent_brief",
                f"Task ID: {child_only_task}\nChild task brief.",
                detail={"source": "subagent_task"},
            ),
        ],
        rel="oc-remote-after-child.jsonl",
        agent="opencode",
    )
    load.post_passes(db, None)
    db.commit()

    got = {
        uid: (r, t)
        for uid, r, t in db.execute(
            "SELECT session_uid, orca_run_id, orca_task_id FROM ah.v_session_orchestration"
        )
    }
    assert got == {
        "coord-session": (None, None),
        "oc-remote-first": (run_id, task_before),
        "oc-remote-first-child": (run_id, task_before),
        "oc-remote-after": (run_id, task_after),
        "oc-remote-after-child": (run_id, child_only_task),
    }

    tasks, sessions = db.execute(
        "SELECT tasks, sessions FROM ah.v_orca_run_summary WHERE orca_run_id = %s", (run_id,)
    ).fetchone()
    assert (tasks, sessions) == (3, 4)


def _tool_row(key: SessionKey, uid: str, off: int, stdout: dict) -> ToolIoRow:
    return ToolIoRow(
        agent=key.agent,
        io_uid=uid,
        session=key,
        ts=T0 + timedelta(seconds=off),
        byte_offset=off * 100,
        kind="call",
        call_uid=uid,
        tool_name="Bash",
        input_text=json.dumps({"command": "orca orchestration worker-list --json"}),
        stdout_text=json.dumps(stdout),
    )


def _member(key: SessionKey, root: SessionKey) -> SessionRow:
    return _session(
        key,
        is_subagent=True,
        root_session_uid=root.session_uid,
        parent_session_uid=root.session_uid,
        agent_type="worker",
    )


def _orca_state(db):
    """Every projected Orca value, keyed by names that survive a rebuild."""
    sessions = db.execute(
        "SELECT session_uid, orca_run_id, orca_task_id FROM ah.session ORDER BY session_uid"
    ).fetchall()
    links = db.execute(
        "SELECT r.orca_task_id, r.orca_run_id, s.session_uid FROM ah.orca_task_run r "
        "LEFT JOIN ah.session s ON s.id = r.source_session_id ORDER BY r.orca_task_id"
    ).fetchall()
    return sessions, links


def test_orca_refresh_reads_tool_output_of_changed_sessions_only(db):
    """One changed lane must not make the refresh read every other lane's stored tool output."""
    root = SessionKey("opencode", "scan-root")
    lanes = [SessionKey("opencode", f"scan-lane-{n}") for n in range(6)]
    _write(
        db,
        [_session(root), _msg(root, "sr-h1", 1, "human_prompt", "Go.")],
        "scan-root.jsonl",
        "opencode",
    )
    for n, lane in enumerate(lanes):
        rows = [
            _tool_row(lane, f"sl-{n}-{i}", 10 + i, {"taskId": f"task_{n:04x}{i:04x}"})
            for i in range(20)
        ]
        _write(db, [_member(lane, root), *rows], f"scan-lane-{n}.jsonl", "opencode")
    load.post_passes(db, None)
    db.commit()

    db.execute("SET LOCAL enable_seqscan = off")  # a small table would otherwise be read whole
    db.execute(
        "CREATE TEMP TABLE IF NOT EXISTS dirty_now (session_id bigint PRIMARY KEY) "
        "ON COMMIT DELETE ROWS"
    )
    db.execute("INSERT INTO dirty_now SELECT id FROM ah.session WHERE session_uid = 'scan-lane-0'")
    for statement in structure.ORCH_SQL:
        db.execute(statement)
    assert db.execute("SELECT count(*) FROM orch_tree").fetchone()[0] == 7
    read = (
        "SELECT seq_tup_read + coalesce(idx_tup_fetch, 0) FROM pg_stat_xact_user_tables "
        "WHERE schemaname = 'ah' AND relname = 'tool_io'"
    )
    before = db.execute(read).fetchone()[0]
    structure.refresh_orca_ids(db)
    assert db.execute(read).fetchone()[0] - before == 20


def test_incremental_orca_ids_match_a_full_scan_and_rebuild(db):
    """Unchanged tree members keep supplying their IDs and links when one other session changes."""
    run_id = "run_0dd0feed1234"
    root_task, own_task, linked_task, new_task = (
        "task_a0a0a0a0a0a0",
        "task_b1b1b1b1b1b1",
        "task_c2c2c2c2c2c2",
        "task_d3d3d3d3d3d3",
    )
    root = SessionKey("opencode", "inc-root")
    dispatcher = SessionKey("opencode", "inc-dispatcher")
    plain = SessionKey("opencode", "inc-plain")
    remote_early = SessionKey("opencode", "inc-remote-early")
    remote_late = SessionKey("opencode", "inc-remote-late")
    late_lane = SessionKey("opencode", "inc-late-lane")

    def check(expected):
        load.post_passes(db, None)
        db.commit()
        incremental = _orca_state(db)
        assert {uid: (run, task) for uid, run, task in incremental[0]} == expected
        # Every session changed: the refresh reads the whole of every tree.
        db.execute("INSERT INTO ah.dirty_session SELECT id FROM ah.session")
        load.post_passes(db, None)
        db.commit()
        assert _orca_state(db) == incremental
        # Rebuild: the derived values are gone and only the transcript rows are left.
        db.execute("DELETE FROM ah.orca_task_run")
        db.execute("UPDATE ah.session SET orca_run_id = NULL, orca_task_id = NULL")
        db.execute("INSERT INTO ah.dirty_session SELECT id FROM ah.session")
        load.post_passes(db, None)
        db.commit()
        assert _orca_state(db) == incremental

    def task_prompt(key, uid, off, task):
        return _msg(key, uid, off, "human_prompt", f"Your task ID is: {task}\n")

    # The root carries a task only; its run is known only from the dispatcher lane's tool output.
    _write(
        db, [_session(root), task_prompt(root, "ir-h1", 1, root_task)], "inc-root.jsonl", "opencode"
    )
    _write(db, [_member(plain, root)], "inc-plain.jsonl", "opencode")
    _write(
        db,
        [_session(remote_early), task_prompt(remote_early, "ie-h1", 2, linked_task)],
        "inc-remote-early.jsonl",
        "opencode",
    )
    expected = {
        "inc-root": (None, root_task),
        "inc-plain": (None, root_task),
        "inc-remote-early": (None, linked_task),
    }
    check(expected)

    # The links arrive after the workers that need them.
    dispatches = [{"taskId": t, "runId": run_id} for t in (root_task, linked_task, new_task)]
    _write(
        db,
        [
            _member(dispatcher, root),
            _tool_row(dispatcher, "id-t1", 10, {"dispatches": dispatches}),
        ],
        "inc-dispatcher.jsonl",
        "opencode",
    )
    expected |= {
        "inc-root": (run_id, root_task),
        "inc-plain": (run_id, root_task),
        "inc-dispatcher": (run_id, root_task),
        "inc-remote-early": (run_id, linked_task),
    }
    check(expected)

    # Only new sessions change: one in the unchanged tree, one remote whose link came first.
    _write(
        db,
        [_member(late_lane, root), task_prompt(late_lane, "il-h1", 20, own_task)],
        "inc-late-lane.jsonl",
        "opencode",
    )
    _write(
        db,
        [_session(remote_late), task_prompt(remote_late, "ix-h1", 21, new_task)],
        "inc-remote-late.jsonl",
        "opencode",
    )
    expected |= {
        "inc-late-lane": (run_id, own_task),
        "inc-remote-late": (run_id, new_task),
    }
    check(expected)

    # A reparse gives the lane another task, then none, so it inherits the root's again.
    def reparse_lane(text):
        db.execute("UPDATE ah.message SET text = %s WHERE event_uid = 'il-h1'", (text,))
        db.execute(
            "INSERT INTO ah.dirty_session SELECT id FROM ah.session WHERE session_uid = 'inc-late-lane'"
        )

    reparse_lane(f"Your task ID is: {linked_task}\n")
    check(expected | {"inc-late-lane": (run_id, linked_task)})
    reparse_lane("Carry on.")
    check(expected | {"inc-late-lane": (run_id, root_task)})

    # The root loses its ID: unchanged members that inherited it lose it too.
    db.execute("UPDATE ah.message SET text = 'Carry on.' WHERE event_uid = 'ir-h1'")
    db.execute(
        "INSERT INTO ah.dirty_session SELECT id FROM ah.session WHERE session_uid = 'inc-root'"
    )
    check(
        expected
        | dict.fromkeys(("inc-root", "inc-plain", "inc-dispatcher", "inc-late-lane"), (None, None))
    )


@pytest.mark.parametrize("root_text", ["Run ID: run_feedbead1234\n", "Go."])
def test_upgrade_through_078_stores_links_held_only_by_an_unchanged_child(db, root_text):
    """Neither the child nor its worker changes after the upgrade, whether or not 078 queues the root."""
    run_id, task = "run_feedbead1234", "task_e4e4e4e4e4e4"
    root = SessionKey("opencode", "up-root")
    child = SessionKey("opencode", "up-child")
    worker = SessionKey("opencode", "up-worker")
    _write(
        db,
        [_session(root), _msg(root, "ur-h1", 1, "human_prompt", root_text)],
        "up-root.jsonl",
        "opencode",
    )
    _write(
        db,
        [_member(child, root), _tool_row(child, "uc-t1", 10, {"taskId": task, "runId": run_id})],
        "up-child.jsonl",
        "opencode",
    )
    _write(
        db,
        [_session(worker), _msg(worker, "uw-h1", 20, "human_prompt", f"Your task ID is: {task}\n")],
        "up-worker.jsonl",
        "opencode",
    )
    load.post_passes(db, None)
    db.commit()

    # Undo 078 in this transaction, which the fixture rolls back: a settled catalogue without it.
    db.execute("DROP TABLE ah.orca_task_run")
    db.execute("DROP INDEX ah.session_orca_task_id_idx")
    db.execute("DELETE FROM ah.meta WHERE key = 'migration:078_orca_task_run_links.sql'")
    db.execute("UPDATE ah.session SET orca_run_id = NULL WHERE session_uid = 'up-worker'")
    assert db.execute("SELECT count(*) FROM ah.dirty_session").fetchone() == (0,)

    load.apply_schema(db, force=True)
    load.post_passes(db, None)
    sessions, links = _orca_state(db)
    assert links == [(task, run_id, "up-child")]
    assert ("up-worker", run_id, task) in sessions

    # The migration is recorded, so a later schema pass queues nothing.
    load.apply_schema(db, force=True)
    assert db.execute("SELECT count(*) FROM ah.dirty_session").fetchone() == (0,)

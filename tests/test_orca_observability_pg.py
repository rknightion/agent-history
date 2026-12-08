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

from agent_history import load  # noqa: E402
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
    key: SessionKey, uid: str, off: int, cls: str, text: str, role: str = "user"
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

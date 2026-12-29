"""Live-loop attribution ordering, nested/batch/alias resolution and ah.v_live_loops view."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta

import pytest
from test_loop_identity_pg import conn  # noqa: F401 - disposable ParadeDB fixture
from test_loop_identity_v3 import AT as V3_AT
from test_loop_identity_v3 import CHARTER, DIGEST
from test_loop_identity_v3 import CLOSEOUT as V3_CLOSEOUT
from test_loop_identity_v3 import HEADER as V3_HEADER
from test_loop_launch_v3_pg import transcript
from test_loop_links_pg import assistant, header, message, write

from agent_history import load, loops

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
READER_DSN = os.environ.get("AGENT_HISTORY_TEST_READER_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)

psycopg = pytest.importorskip("psycopg")

MARKERS = (
    "loops_identity_v3_projection_v1",
    "loops_run_projection_v1",
    "git_repo_aliases",
    loops.LANE_RETURNS_MARKER,
)


def _wipe(db) -> None:
    db.execute("DELETE FROM ah.loop_run_metadata")
    db.execute("DELETE FROM ah.loop_receipt")
    db.execute("DELETE FROM ah.loop_state")
    db.execute("DELETE FROM ah.git_commit")
    db.execute("DELETE FROM ah.meta WHERE key = ANY(%s)", (list(MARKERS),))
    db.commit()


@pytest.fixture
def clean(conn):  # noqa: F811
    conn.execute(
        "TRUNCATE "
        + ", ".join(f"ah.{table}" for table in load.DATA_TABLES)
        + " RESTART IDENTITY CASCADE"
    )
    _wipe(conn)
    yield conn
    conn.rollback()
    _wipe(conn)


def _stamp(record, at):
    record["timestamp"] = at.isoformat()
    if "message" in record:
        record["message"]["timestamp"] = at.isoformat()
    return record


def _pi_write(uid, at, path, content):
    return [
        _stamp(
            assistant(
                f"{uid}-call",
                [
                    {
                        "type": "toolCall",
                        "id": uid,
                        "name": "write",
                        "arguments": {"path": path, "content": content},
                    }
                ],
                stopReason="toolUse",
            ),
            at,
        ),
        _stamp(
            message(
                f"{uid}-result",
                "toolResult",
                [{"type": "text", "text": "Done."}],
                toolCallId=uid,
                toolName="write",
                isError=False,
            ),
            at + timedelta(seconds=1),
        ),
    ]


def _write_pi_run(source, *, uid, cwd, run_name, at, extra=()):
    authority = f"{cwd}/codex/{run_name}/AUTHORITY.md"
    body = f"# Authority: project {run_name}\nprotocol: v5\n\nScope.\n"
    hdr = header(uid)
    hdr["cwd"] = cwd
    records = [
        _stamp(hdr, at),
        _stamp(message("ask", "user", "Run the ready queue."), at),
        *_pi_write("authority", at + timedelta(seconds=5), authority, body),
        *extra,
        _stamp(
            assistant("idle", [{"type": "text", "text": "Working."}], stopReason="stop"),
            at + timedelta(seconds=30),
        ),
    ]
    write(source / "sessions" / "synthetic" / f"{uid}.jsonl", records)
    return authority, f"{cwd}/codex/{run_name}/CLOSEOUT.md"


def _refresh(db, sources=None):
    if sources is not None:
        stats = load.refresh(db, sources=sources, textfile=None, log=lambda *_: None)
        assert stats.errors == 0
    else:
        load.post_passes(db)
    db.commit()


def test_first_dirty_pass_populates_loop_repo_immediately(clean, tmp_path):
    """sync_repos runs before loops.run/refresh_live so brand-new checkouts get repo on pass 1."""
    clean.execute(
        "INSERT INTO ah.git_commit (repo_slug, sha, context, committed_at) "
        "VALUES ('github.com/example-org/fresh-service', %s, 'personal', now())",
        ("a" * 40,),
    )
    clean.commit()
    at = datetime.now(UTC) - timedelta(minutes=15)
    cwd = "/home/dev/repos/fresh-service"
    _write_pi_run(tmp_path, uid="fresh-root", cwd=cwd, run_name="run-20261215-1", at=at)

    _refresh(clean, {"pi-test": tmp_path})

    assert clean.execute("SELECT slug FROM ah.repo WHERE local_root = %s", (cwd,)).fetchone() == (
        "github.com/example-org/fresh-service",
    )
    assert clean.execute(
        "SELECT repo_id IS NOT NULL FROM ah.session WHERE session_uid = 'fresh-root'"
    ).fetchone() == (True,)
    assert clean.execute("SELECT repo, status FROM ah.loops").fetchone() == (
        "example-org/fresh-service",
        "running",
    )


@pytest.mark.parametrize("parent_slug", ["local/group-a", "github.com/example-org/other-service"])
@pytest.mark.parametrize("source_kind", ["metadata", "git_commit", "conflicting_metadata"])
def test_nested_checkout_resolves_without_truncating_to_parent(
    clean, tmp_path, parent_slug, source_kind
):
    """Nested checkouts under ~/repos/<group>/<service> resolve from exact checkout root evidence."""
    clean.execute(
        "INSERT INTO ah.repo (local_root, slug) VALUES ('/home/dev/repos/group-a', %s)",
        (parent_slug,),
    )
    cwd = "/home/dev/repos/group-a/service-x"
    at = datetime.now(UTC) - timedelta(minutes=20)
    if source_kind == "metadata":
        clean.execute(
            "INSERT INTO ah.loop_run_metadata "
            "(machine, path, kind, sha256, line1, file_mtime, repo_origin, protocol) "
            "VALUES ('machine-a', %s, 'run_closeout', %s, '# Closeout: svc run-20261210-1', %s, "
            "'example-org/service-x', 'v5')",
            (f"{cwd}/codex/run-20261210-1/CLOSEOUT.md", "b" * 64, at - timedelta(days=5)),
        )
    elif source_kind == "git_commit":
        clean.execute(
            "INSERT INTO ah.git_commit (repo_slug, sha, context, committed_at) "
            "VALUES ('github.com/example-org/service-x', %s, 'personal', now())",
            ("c" * 40,),
        )
    else:
        # Conflicting unaliased metadata under the same nested checkout blocks git_commit guessing.
        for machine, origin in (
            ("machine-a", "example-org/service-x"),
            ("machine-b", "example-org/service-y"),
        ):
            clean.execute(
                "INSERT INTO ah.loop_run_metadata "
                "(machine, path, kind, sha256, line1, file_mtime, repo_origin, protocol) "
                "VALUES (%s, %s, 'run_closeout', %s, '# Closeout: svc run-20261210-1', %s, %s, 'v5')",
                (
                    machine,
                    f"{cwd}/codex/run-20261210-1/CLOSEOUT.md",
                    "b" * 64,
                    at - timedelta(days=5),
                    origin,
                ),
            )
        clean.execute(
            "INSERT INTO ah.git_commit (repo_slug, sha, context, committed_at) "
            "VALUES ('github.com/example-org/service-x', %s, 'personal', now())",
            ("d" * 40,),
        )
    clean.commit()

    _write_pi_run(tmp_path, uid="nested-root", cwd=cwd, run_name="run-20261215-1", at=at)
    _refresh(clean, {"pi-test": tmp_path})

    got = clean.execute("SELECT repo FROM ah.loops").fetchone()[0]
    if source_kind in ("metadata", "git_commit"):
        assert got == "example-org/service-x"
    elif parent_slug == "local/group-a":
        assert got is None
    else:
        # Conflicting metadata blocked git_commit guessing, leaving only the parent ah.repo fallback.
        assert got == "example-org/other-service"


def test_batch_mode_uses_session_remote_url_and_refreshes_stale_repo(clean):
    """mode='batch' (report_path IS NULL) uses session.git_remote_url and self-heals stale repos."""
    at = datetime.now(UTC) - timedelta(minutes=30)
    cwd = "/home/dev/repos/group-a/service-x"
    batch = "batch-20261217-1"
    stale_repo_id = clean.execute(
        "INSERT INTO ah.repo (local_root, slug) VALUES ('/home/dev/repos/group-a', "
        "'github.com/example-org/wrong-service') RETURNING id"
    ).fetchone()[0]
    root_id = clean.execute(
        "INSERT INTO ah.session (agent, session_uid, namespace, profile, is_stub, cwd, "
        "git_remote_url, repo_id, first_event_at, last_event_at) "
        "VALUES ('codex', 'batch-root', 'codex-test', 'test', false, %s, "
        "'https://github.com/example-org/service-x.git', %s, %s, %s) RETURNING id",
        (cwd, stale_repo_id, at, at + timedelta(minutes=10)),
    ).fetchone()[0]
    child_id = clean.execute(
        "INSERT INTO ah.session (agent, session_uid, agent_id, is_stub, is_subagent, "
        "root_session_id, parent_session_id, first_event_at, last_event_at, agent_type) "
        "VALUES ('codex', 'batch-child', '', false, true, %s, %s, %s, %s, 'worker') RETURNING id",
        (root_id, root_id, at + timedelta(minutes=1), at + timedelta(minutes=5)),
    ).fetchone()[0]
    clean.execute(
        "INSERT INTO ah.subagent_spawn (agent, spawn_uid, parent_session_id, child_session_id, "
        "spawned_at, source_id, byte_offset) VALUES ('codex', 'sp-1', %s, %s, %s, 0, 0)",
        (root_id, child_id, at + timedelta(minutes=1)),
    )
    clean.execute(
        "INSERT INTO ah.artifact (agent, event_uid, session_id, ts, kind, action, path, "
        "evidence_type, source_id, byte_offset) VALUES ('codex', 'plan-1', %s, %s, 'document', "
        "'linked', %s, 'assistant_link', 0, 0)",
        (root_id, at + timedelta(minutes=2), f"{cwd}/codex/{batch}/PLAN.md"),
    )
    clean.execute(
        "INSERT INTO ah.message (agent, event_uid, session_id, namespace, profile, ts, role, "
        "message_class, text, content_sha256, source_id, byte_offset, byte_length) "
        "VALUES ('codex', 'rep-1', %s, 'codex-test', 'test', %s, 'assistant', 'subagent_report', "
        "%s, 'x', 0, 0, 1)",
        (child_id, at + timedelta(minutes=5), f"Completed {batch}/worker-1."),
    )
    clean.execute("INSERT INTO ah.dirty_session VALUES (%s) ON CONFLICT DO NOTHING", (root_id,))
    clean.commit()

    _refresh(clean)

    row = clean.execute(
        "SELECT lr.mode, lr.report_path, l.repo, l.loop, l.status "
        "FROM ah.loop_run lr JOIN ah.loops l USING (launch_uid)"
    ).fetchone()
    assert row == ("batch", None, "example-org/service-x", batch, "running")

    # Simulate an existing batch row stuck on a stale repo from before this fix; a clean refresh fixes it.
    clean.execute("UPDATE ah.loops SET repo = 'example-org/wrong-service'")
    clean.commit()
    post = load.post_passes(clean)
    clean.commit()
    assert post["dirty_sessions"] == 0
    assert clean.execute("SELECT repo FROM ah.loops").fetchone() == ("example-org/service-x",)


def test_checkout_fallback_agrees_for_projected_runs_and_batches(clean):
    parent = "/home/dev/repos/fallback-fixture"
    clean.execute(
        "INSERT INTO ah.meta (key,value) VALUES ('git_repo_aliases',%s)",
        (json.dumps({"old-org/old-name": "new-org/new-name"}),),
    )
    for n, slug in enumerate(
        (
            "github.com/old-org/old-name",
            "github.com/old-org/old-name",
            "github.com/new-org/new-name",
            "github.com/first-org/ambiguous",
            "github.com/second-org/ambiguous",
            "github.com/commit-org/sibling",
        )
    ):
        clean.execute(
            "INSERT INTO ah.git_commit (repo_slug,sha,context,committed_at) VALUES (%s,%s,'personal',now())",
            (slug, f"{n:040x}"),
        )
    for checkout, slug in (
        (parent, "example/parent"),
        (f"{parent}/ambiguous", "example/exact"),
        ("/tmp/fallback-root", "example/session"),
        ("/tmp/fallback-local", "local/scratch"),
    ):
        clean.execute("INSERT INTO ah.repo (local_root,slug) VALUES (%s,%s)", (checkout, slug))
    clean.execute(
        "INSERT INTO ah.loop_run_metadata (machine,path,kind,sha256,file_mtime,repo_origin) "
        "VALUES ('machine-a',%s,'charter',%s,now(),'example/sibling')",
        (f"{parent}/sibling/codex/charter-synthetic-loop1.md", "b" * 64),
    )
    cases = (
        ("raw-name", f"{parent}/Old-Name", None, None, "new-org/new-name"),
        ("canonical-name", f"{parent}/New-Name", None, None, "new-org/new-name"),
        ("ambiguous", f"{parent}/ambiguous", None, None, "example/exact"),
        (
            "remote",
            f"{parent}/sibling",
            "https://github.com/example/remote.git",
            None,
            "example/remote",
        ),
        ("sibling", f"{parent}/sibling", None, None, "example/sibling"),
        ("parent", f"{parent}/no-match", None, None, "example/parent"),
        ("session", "/tmp/fallback-session", None, "/tmp/fallback-root", "example/session"),
        ("local", "/tmp/fallback-scratch", None, "/tmp/fallback-local", None),
    )
    expected = {}
    for case, checkout, remote, repo_root, repo in cases:
        root = clean.execute(
            "INSERT INTO ah.session (agent,session_uid,git_remote_url,repo_id) "
            "VALUES ('pi',%s,%s,(SELECT id FROM ah.repo WHERE local_root=%s)) RETURNING id",
            (case, remote, repo_root),
        ).fetchone()[0]
        for mode, doc in (
            ("run", "run-20261215-1/AUTHORITY.md"),
            ("batch", "batch-20261215-1/PLAN.md"),
        ):
            uid = f"{case}-{mode}"
            expected[uid] = repo
            clean.execute(
                "INSERT INTO ah.loop_run (launch_uid,root_session_id,mode,goal_path,launch_ts,protocol) "
                "VALUES (%s,%s,%s,%s,now()-interval '1 minute',%s)",
                (uid, root, mode, f"{checkout}/codex/{doc}", "v5" if mode == "run" else None),
            )
    _refresh(clean)
    assert dict(clean.execute("SELECT launch_uid,repo FROM ah.loops")) == expected


def test_transferred_repo_aliases_agree_in_v3_run_and_v_live_loops(clean, tmp_path):
    """git_repo_aliases lets pre/post-transfer origins agree without failing closed."""
    clean.execute(
        "INSERT INTO ah.meta (key, value) VALUES ('git_repo_aliases', %s)",
        (json.dumps({"old-org/proj": "new-org/proj"}),),
    )
    clean.commit()

    # 1. V3 run with old-org/proj on machine-a and new-org/proj on machine-b agrees and closes.
    v3_dir = tmp_path / "v3"
    transcript(v3_dir, "claude")
    _refresh(clean, {"claude-test": v3_dir})
    for machine, kind, path, sha, line1, origin in (
        ("machine-a", "charter", CHARTER, DIGEST, None, "old-org/proj"),
        ("machine-b", "closeout", V3_CLOSEOUT, "b" * 64, V3_HEADER, "new-org/proj"),
    ):
        clean.execute(
            "INSERT INTO ah.loop_run_metadata (machine, path, kind, sha256, line1, file_mtime, repo_origin) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (machine, path, kind, sha, line1, V3_AT + timedelta(minutes=1), origin),
        )
    clean.commit()
    _refresh(clean)
    assert clean.execute(
        "SELECT l.repo, l.status, lr.end_evidence FROM ah.loops l "
        "JOIN ah.loop_run lr USING (launch_uid) WHERE lr.mode = 'v3'"
    ).fetchone() == ("new-org/proj", "finished", "closeout")

    # 2. Run-folder dialect with split pre/post-transfer collected origins also agrees and closes.
    run_dir = tmp_path / "run"
    run_at = datetime.now(UTC) - timedelta(hours=1)
    cwd = "/home/dev/repos/proj"
    run_name = "run-20261215-2"
    authority, closeout = _write_pi_run(
        run_dir, uid="transfer-run", cwd=cwd, run_name=run_name, at=run_at
    )
    _refresh(clean, {"pi-test": run_dir})
    closeout_body = f"# Closeout: proj {run_name}\nprotocol: v5\n\n## Landed\n- #1 Done\n"
    for machine, kind, path, sha, line1, origin in (
        (
            "machine-a",
            "authority",
            authority,
            "a" * 64,
            f"# Authority: proj {run_name}",
            "old-org/proj",
        ),
        (
            "machine-b",
            "run_closeout",
            closeout,
            hashlib.sha256(closeout_body.encode()).hexdigest(),
            f"# Closeout: proj {run_name}",
            "new-org/proj",
        ),
    ):
        clean.execute(
            "INSERT INTO ah.loop_run_metadata "
            "(machine, path, kind, sha256, line1, file_mtime, repo_origin, protocol) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, 'v5')",
            (machine, path, kind, sha, line1, run_at + timedelta(minutes=10), origin),
        )
    clean.commit()
    _refresh(clean)
    assert clean.execute(
        "SELECT l.repo, l.status, lr.end_evidence FROM ah.loops l "
        "JOIN ah.loop_run lr USING (launch_uid) WHERE lr.mode = 'run'"
    ).fetchone() == ("new-org/proj", "finished", "closeout")

    # 3. Genuine disagreement with an unaliased third-org/proj still fails closed on closeout.
    clean.execute(
        "INSERT INTO ah.loop_run_metadata "
        "(machine, path, kind, sha256, line1, file_mtime, repo_origin, protocol) "
        "VALUES ('machine-c', %s, 'run_closeout', %s, %s, %s, 'third-org/proj', 'v5')",
        (
            closeout,
            hashlib.sha256(closeout_body.encode()).hexdigest(),
            f"# Closeout: proj {run_name}",
            run_at + timedelta(minutes=10),
        ),
    )
    clean.commit()
    _refresh(clean)
    assert clean.execute(
        "SELECT l.status, lr.end_evidence FROM ah.loops l "
        "JOIN ah.loop_run lr USING (launch_uid) WHERE lr.mode = 'run'"
    ).fetchone() == ("running", "root_last_event")

    # 4. ah.v_live_loops exposes canonical_repo alongside raw repo when an open loop holds an alias.
    clean.execute(
        "UPDATE ah.loops SET repo = 'old-org/proj' WHERE status IN ('running', 'waiting', 'paused')"
    )
    clean.commit()
    assert clean.execute("SELECT repo, canonical_repo FROM ah.v_live_loops").fetchall() == [
        ("old-org/proj", "new-org/proj")
    ]


def test_v_live_loops_activity_window_statuses_and_reader_grants(clean):
    """ah.v_live_loops enforces 2-hour root+lane is_active while keeping ah.loops' 24-hour status."""
    # Finish unrelated historical catch-up on an empty catalogue. Start the successor repair
    # with retained rows and no dirty sessions, regardless of test execution order.
    load.post_passes(clean)
    clean.execute("DELETE FROM ah.meta WHERE key='loops_run_projection_v1'")
    clean.execute(
        "INSERT INTO ah.meta (key, value) VALUES ('git_repo_aliases', %s)",
        (json.dumps({"old-org/alpha": "new-org/alpha"}),),
    )
    now = clean.execute("SELECT now()").fetchone()[0]

    def add_loop(
        uid: str,
        *,
        repo: str,
        status: str,
        mode: str = "run",
        protocol: str | None = "v5",
        root_last: datetime,
        launch_ts: datetime,
        lane_last: datetime | None = None,
        waiting_until: datetime | None = None,
        end_ts: datetime | None = None,
        lanes_total: int | None = None,
        lanes_returned: int | None = None,
    ) -> None:
        root_id = clean.execute(
            "INSERT INTO ah.session (agent, session_uid, namespace, profile, is_stub, "
            "git_remote_url, first_event_at, last_event_at) "
            "VALUES ('pi', %s, 'pi-test', 'test', false, %s, %s, %s) RETURNING id",
            (f"root-{uid}", f"https://github.com/{repo}.git", launch_ts, root_last),
        ).fetchone()[0]
        loop_id = clean.execute(
            "INSERT INTO ah.loop_run (launch_uid, root_session_id, status, mode, protocol, "
            "launch_ts, end_ts, end_evidence) VALUES (%s, %s, 'resolved', %s, %s, %s, %s, %s) "
            "RETURNING id",
            (
                uid,
                root_id,
                mode,
                protocol,
                launch_ts,
                end_ts or root_last,
                "closeout" if status == "finished" else "root_last_event",
            ),
        ).fetchone()[0]
        if lane_last is not None:
            lane_id = clean.execute(
                "INSERT INTO ah.session (agent, session_uid, namespace, profile, is_stub, "
                "is_subagent, root_session_uid, parent_session_uid, spawn_depth, "
                "root_session_id, parent_session_id, loop_run_id, loop_link_method, "
                "first_event_at, last_event_at) VALUES ('pi', %s, 'pi-test', 'test', false, true, "
                "%s, %s, 1, %s, %s, %s, 'lineage', %s, %s) RETURNING id",
                (
                    f"lane-{uid}",
                    f"root-{uid}",
                    f"root-{uid}",
                    root_id,
                    root_id,
                    loop_id,
                    launch_ts + timedelta(minutes=1),
                    lane_last,
                ),
            ).fetchone()[0]
            clean.execute(
                "INSERT INTO ah.lane (loop_run_id, session_id, lane_name, role, link_method) "
                "VALUES (%s, %s, 'w1', 'worker', 'lineage')",
                (loop_id, lane_id),
            )
        last_activity = max(t for t in (root_last, lane_last) if t is not None)
        clean.execute(
            "INSERT INTO ah.loops (launch_uid, status, launch_ts, end_ts, observed_at, repo, loop, "
            "waiting_until, last_activity_at, lanes_total, lanes_returned, root_agent) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pi')",
            (
                uid,
                status,
                launch_ts,
                end_ts if status in ("finished", "stale") else None,
                now,
                repo,
                f"run-{uid}",
                waiting_until,
                last_activity,
                lanes_total,
                lanes_returned,
            ),
        )

    # 1. Recent running root (< 2 h) -> active (refreshed through real post_passes).
    add_loop(
        "running-recent-root",
        repo="old-org/alpha",
        status="running",
        launch_ts=now - timedelta(hours=1),
        root_last=now - timedelta(minutes=25),
        lanes_total=2,
        lanes_returned=1,
    )
    # 2. Idle root (4 h, still < 24 h) but active lane (15 min) -> active via lane last_activity_at.
    add_loop(
        "running-active-lane",
        repo="example-org/beta",
        status="running",
        launch_ts=now - timedelta(hours=5),
        root_last=now - timedelta(hours=4),
        lane_last=now - timedelta(minutes=15),
    )
    # 3. Idle root (4 h) with no recent lane -> ah.loops.status stays 'running', is_active is False.
    add_loop(
        "running-idle-4h",
        repo="example-org/gamma",
        status="running",
        launch_ts=now - timedelta(hours=5),
        root_last=now - timedelta(hours=4),
    )
    # 4. Finished and stale loops are excluded from ah.v_live_loops.
    add_loop(
        "finished-loop",
        repo="example-org/theta",
        status="finished",
        launch_ts=now - timedelta(hours=2),
        root_last=now - timedelta(hours=1),
        end_ts=now - timedelta(hours=1),
    )
    add_loop(
        "stale-loop",
        repo="example-org/iota",
        status="stale",
        launch_ts=now - timedelta(hours=30),
        root_last=now - timedelta(hours=26),
        end_ts=now - timedelta(hours=26),
    )
    clean.commit()

    # Exercise real post_passes so last_activity_at (root + lane) and 24-hour status are proved live.
    assert load.post_passes(clean)["dirty_sessions"] == 0
    assert clean.execute(
        "SELECT l.status,r.end_evidence,l.end_ts FROM ah.loops l JOIN ah.loop_run r USING (launch_uid) "
        "WHERE launch_uid = 'finished-loop'"
    ).fetchone() == ("finished", "closeout", now - timedelta(hours=1))
    clean.execute(
        "UPDATE ah.loops SET repo = 'old-org/alpha', lanes_total = 2, lanes_returned = 1 "
        "WHERE launch_uid = 'running-recent-root'"
    )
    # 5. Waiting with future deadline -> active.
    add_loop(
        "waiting-future",
        repo="example-org/delta",
        status="waiting",
        mode="v3",
        protocol="v4",
        launch_ts=now - timedelta(hours=4),
        root_last=now - timedelta(hours=3),
        waiting_until=now + timedelta(hours=1),
    )
    # 6. Waiting with NULL deadline -> active.
    add_loop(
        "waiting-null",
        repo="example-org/epsilon",
        status="waiting",
        mode="v3",
        protocol="v4",
        launch_ts=now - timedelta(hours=4),
        root_last=now - timedelta(hours=3),
        waiting_until=None,
    )
    # 7. Expired waiting older than 2 h (before next status refresh) -> inactive.
    add_loop(
        "waiting-expired",
        repo="example-org/zeta",
        status="waiting",
        mode="v3",
        protocol="v4",
        launch_ts=now - timedelta(hours=6),
        root_last=now - timedelta(hours=4),
        waiting_until=now - timedelta(minutes=30),
    )
    # 8. Paused (even with old activity) -> active.
    add_loop(
        "paused-old",
        repo="example-org/eta",
        status="paused",
        mode="v3",
        protocol="v4",
        launch_ts=now - timedelta(hours=12),
        root_last=now - timedelta(hours=10),
    )
    clean.commit()

    # Verify ah.loops keeps its 24-hour 'running' window for running-idle-4h after refresh.
    assert clean.execute(
        "SELECT status FROM ah.loops WHERE launch_uid = 'running-idle-4h'"
    ).fetchone() == ("running",)

    cur = clean.execute("SELECT * FROM ah.v_live_loops ORDER BY launch_uid")
    columns = [d.name for d in cur.description]
    assert columns == [
        "launch_uid",
        "repo",
        "canonical_repo",
        "loop",
        "mode",
        "protocol",
        "status",
        "launch_ts",
        "last_activity_at",
        "root_last_activity_at",
        "observed_at",
        "waiting_until",
        "lanes_total",
        "lanes_returned",
        "root_agent",
        "is_active",
    ]
    by_uid = {row[0]: dict(zip(columns, row, strict=True)) for row in cur.fetchall()}

    assert set(by_uid) == {
        "running-recent-root",
        "running-active-lane",
        "running-idle-4h",
        "waiting-future",
        "waiting-null",
        "waiting-expired",
        "paused-old",
    }
    assert by_uid["running-recent-root"]["repo"] == "old-org/alpha"
    assert by_uid["running-recent-root"]["canonical_repo"] == "new-org/alpha"
    assert by_uid["running-recent-root"]["is_active"] is True
    assert by_uid["running-recent-root"]["lanes_total"] == 2
    assert by_uid["running-recent-root"]["lanes_returned"] == 1
    assert by_uid["running-recent-root"]["root_agent"] == "pi"
    assert by_uid["running-recent-root"]["mode"] == "run"
    assert by_uid["running-recent-root"]["protocol"] == "v5"

    assert by_uid["running-active-lane"]["is_active"] is True
    assert (
        by_uid["running-active-lane"]["last_activity_at"]
        > by_uid["running-active-lane"]["root_last_activity_at"]
    )
    assert by_uid["running-idle-4h"]["is_active"] is False
    assert by_uid["waiting-future"]["is_active"] is True
    assert by_uid["waiting-null"]["is_active"] is True
    assert by_uid["waiting-expired"]["is_active"] is False
    assert by_uid["paused-old"]["is_active"] is True

    # Confirm ah_reader automatically has SELECT on ah.v_live_loops.
    assert READER_DSN, "AGENT_HISTORY_TEST_READER_DSN must be set to verify ah_reader grants"
    with psycopg.connect(READER_DSN) as reader:
        reader_rows = reader.execute(
            "SELECT launch_uid, canonical_repo, is_active FROM ah.v_live_loops ORDER BY launch_uid"
        ).fetchall()
    assert reader_rows == [
        (uid, by_uid[uid]["canonical_repo"], by_uid[uid]["is_active"]) for uid in sorted(by_uid)
    ]


def test_alias_change_reprojects_stale_run_and_v3_closeouts(clean):
    """Publishing git_repo_aliases later re-evaluates stale runs whose origins previously disagreed."""
    old_t0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    old_t1 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    old_seen = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
    run_cwd = "/home/dev/repos/proj-transfer-run"
    run_auth = f"{run_cwd}/codex/run-20261201-1/AUTHORITY.md"
    run_close = f"{run_cwd}/codex/run-20261201-1/CLOSEOUT.md"
    v3_cwd = "/home/dev/repos/proj-transfer-v3"
    v3_charter = f"{v3_cwd}/codex/charter-2026-12-01-loop7.md"
    v3_close = f"{v3_cwd}/codex/closeout-2026-12-01-loop7.md"
    charter_sha = "c" * 64
    close_sha = "d" * 64

    s_run = clean.execute(
        "INSERT INTO ah.session (agent, session_uid, agent_id, namespace, profile, cwd, first_event_at, last_event_at, is_stub) "
        "VALUES ('claude', 'run-stale-alias', '', 'claude-local', 'local', %s, %s, %s, false) RETURNING id",
        (run_cwd, old_t0, old_t1),
    ).fetchone()[0]
    s_v3 = clean.execute(
        "INSERT INTO ah.session (agent, session_uid, agent_id, namespace, profile, cwd, first_event_at, last_event_at, is_stub) "
        "VALUES ('claude', 'v3-stale-alias', '', 'claude-local', 'local', %s, %s, %s, false) RETURNING id",
        (v3_cwd, old_t0, old_t1),
    ).fetchone()[0]
    clean.execute(
        "INSERT INTO ah.loop_run (launch_uid, root_session_id, naming, mode, protocol, goal_path, report_path, launch_ts, end_ts, end_evidence) "
        "VALUES (%s, %s, 'run', 'run', 'v5', %s, %s, %s, %s, 'root_last_event')",
        ("run-stale-uid", s_run, run_auth, run_close, old_t0, old_t1),
    )
    clean.execute(
        "INSERT INTO ah.loop_run (launch_uid, root_session_id, naming, mode, loop_number, goal_path, report_path, launch_ts, end_ts, end_evidence) "
        "VALUES (%s, %s, 'loop', 'v3', 7, %s, %s, %s, %s, 'root_last_event')",
        ("v3-stale-uid", s_v3, v3_charter, v3_close, old_t0, old_t1),
    )
    # Conflicting pre-/post-transfer origins across two machines, with old seen_at.
    clean.execute(
        "INSERT INTO ah.loop_run_metadata (machine, kind, path, sha256, file_mtime, repo_origin, seen_at, line1, protocol, landed_count, parked_count) "
        "VALUES "
        "('host-a', 'authority', %s, %s, %s, 'old-org/proj-run', %s, '# Authority: old-org/proj-run run-20261201-1', 'v5', NULL, NULL), "
        "('host-b', 'run_closeout', %s, %s, %s, 'new-org/proj-run', %s, '# Closeout: new-org/proj-run run-20261201-1', 'v5', 2, 0), "
        "('host-a', 'charter', %s, %s, %s, 'old-org/proj-v3', %s, NULL, NULL, NULL, NULL), "
        "('host-b', 'closeout', %s, %s, %s, 'new-org/proj-v3', %s, %s, NULL, 3, 1)",
        (
            run_auth,
            "a" * 64,
            old_t0,
            old_seen,
            run_close,
            close_sha,
            old_t1,
            old_seen,
            v3_charter,
            charter_sha,
            old_t0,
            old_seen,
            v3_close,
            close_sha,
            old_t1,
            old_seen,
            f"# Closeout: new-org/proj-v3 loop7 · Charter: {charter_sha}",
        ),
    )
    clean.execute(
        "CREATE TEMP TABLE IF NOT EXISTS dirty_now (session_id bigint PRIMARY KEY) ON COMMIT DROP"
    )
    clean.execute("TRUNCATE dirty_now")
    clean.execute("INSERT INTO dirty_now VALUES (%s), (%s)", (s_run, s_v3))
    loops.refresh_live(clean)
    clean.commit()

    # Before alias publication, both runs fail closed on conflicting origins and stay stale.
    before = {
        r[0]: r[1:]
        for r in clean.execute(
            "SELECT l.launch_uid, l.status, l.repo, lr.end_evidence, l.tasks_landed "
            "FROM ah.loops l JOIN ah.loop_run lr USING (launch_uid) "
            "WHERE l.launch_uid IN ('run-stale-uid', 'v3-stale-uid')"
        )
    }
    assert before["run-stale-uid"][0] == "stale"
    assert before["run-stale-uid"][2] == "root_last_event"
    assert before["v3-stale-uid"][0] == "stale"
    assert before["v3-stale-uid"][2] == "root_last_event"

    # Now publish the transfer aliases and run a clean refresh (dirty_now empty, seen_at unchanged).
    clean.execute(
        "INSERT INTO ah.meta (key, value) VALUES ('git_repo_aliases', %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (
            json.dumps(
                {"old-org/proj-run": "new-org/proj-run", "old-org/proj-v3": "new-org/proj-v3"}
            ),
        ),
    )
    clean.execute(
        "CREATE TEMP TABLE IF NOT EXISTS dirty_now (session_id bigint PRIMARY KEY) ON COMMIT DROP"
    )
    clean.execute("TRUNCATE dirty_now")
    loops.refresh_live(clean)
    clean.commit()

    after = {
        r[0]: r[1:]
        for r in clean.execute(
            "SELECT l.launch_uid, l.status, l.repo, lr.end_evidence, l.tasks_landed "
            "FROM ah.loops l JOIN ah.loop_run lr USING (launch_uid) "
            "WHERE l.launch_uid IN ('run-stale-uid', 'v3-stale-uid')"
        )
    }
    assert after["run-stale-uid"] == ("finished", "new-org/proj-run", "closeout", 2)
    assert after["v3-stale-uid"] == ("finished", "new-org/proj-v3", "closeout", 3)

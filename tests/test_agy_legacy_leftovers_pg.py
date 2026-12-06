"""Migration 072: what the legacy Antigravity converter left once raw capture superseded it."""

from datetime import UTC, datetime
from importlib import resources

import pytest
from test_loop_identity_pg import TEST_DB, clean, conn  # noqa: F401 - disposable catalogue fixtures

# An imported fixture does not carry its module's skip mark: never run against a real catalogue.
pytestmark = pytest.mark.skipif(
    TEST_DB != "agent_history_test", reason="exact disposable catalogue required"
)

T0 = datetime(2026, 12, 6, 9, 51, 40, tzinfo=UTC)
ROOT = "antigravity/conv-root/"


def session(db, uid, agent_id="", parent=None):
    return db.execute(
        "INSERT INTO ah.session (agent, session_uid, agent_id, parent_session_id, root_session_id) "
        "VALUES ('antigravity', %s, %s, %s, %s) RETURNING id",
        (uid, agent_id, parent, parent),
    ).fetchone()[0]


def run(db, launch_uid, root):
    return db.execute(
        "INSERT INTO ah.loop_run (launch_uid, root_session_id, status, mode, launch_ts) "
        "VALUES (%s, %s, 'resolved', 'run', %s) RETURNING id",
        (launch_uid, root, T0),
    ).fetchone()[0]


def migrate(db):
    db.execute(
        resources.files("agent_history")
        .joinpath("sql/migrations/072_antigravity_legacy_leftovers.sql")
        .read_text()
    )


def test_a_legacy_keyed_run_and_its_empty_lanes_go(clean):  # noqa: F811
    root = session(clean, "conv-root")
    raw_lane = session(clean, "conv-lane", parent=root)
    legacy_lane = session(clean, "conv-root", "child-1", parent=root)
    kept_lane = session(clean, "conv-root", "child-2", parent=root)
    source = clean.execute(
        "INSERT INTO ah.source_file (rel_path, namespace, agent, profile, file_role, tier) "
        "VALUES ('x.agy.jsonl', 'antigravity-personal', 'antigravity', 'p', 'antigravity_raw', 'hot') "
        "RETURNING id"
    ).fetchone()[0]
    clean.execute(
        "INSERT INTO ah.tool_call (agent, call_uid, session_id, tool_name, source_id, byte_offset) "
        "VALUES ('antigravity', 'c1', %s, 'view_file', %s, 0)",
        (kept_lane, source),
    )
    old = run(clean, ROOT + ":toolu_agy_8c399a77", root)
    new = run(clean, ROOT + ":conv-root:32:1", root)
    orphan = run(clean, "antigravity/conv-other/:toolu_agy_0000", root)
    clean.execute(
        "INSERT INTO ah.loops (launch_uid, status, launch_ts, observed_at) VALUES (%s, 'running', %s, %s)",
        (ROOT + ":toolu_agy_8c399a77", T0, T0),
    )
    clean.execute(
        "INSERT INTO ah.lane (loop_run_id, session_id, link_method) VALUES (%s, %s, 'lineage')",
        (old, legacy_lane),
    )
    clean.execute(
        "UPDATE ah.session SET loop_run_id = %s WHERE id IN (%s, %s)", (old, root, legacy_lane)
    )
    clean.execute("UPDATE ah.session SET loop_run_id = %s WHERE id = %s", (new, raw_lane))
    clean.execute(
        "UPDATE ah.loop_run SET launch_ts = launch_ts + interval '1 hour' WHERE id = %s", (orphan,)
    )

    clean.execute("DELETE FROM ah.dirty_session")
    migrate(clean)

    runs = {r for (r,) in clean.execute("SELECT id FROM ah.loop_run")}
    # The duplicate goes; a legacy run with no raw counterpart stays.
    assert runs == {new, orphan}
    assert clean.execute("SELECT count(*) FROM ah.loops").fetchone()[0] == 0
    sessions = {s for (s,) in clean.execute("SELECT id FROM ah.session")}
    # The legacy lane that owns no rows goes; one that still owns a row and the raw sessions stay.
    assert sessions == {root, raw_lane, kept_lane}
    assert dict(
        clean.execute(
            "SELECT id, loop_run_id FROM ah.session WHERE id IN (%s, %s)", (root, raw_lane)
        )
    ) == {
        root: new,
        raw_lane: new,
    }
    assert {s for (s,) in clean.execute("SELECT session_id FROM ah.dirty_session")} == {root}

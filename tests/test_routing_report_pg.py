"""ah.routing_report prices its lanes in one pass and returns what the per-lane lookup returned."""

import os
from datetime import timedelta
from decimal import Decimal

import psycopg
from test_loop_usage_pg import AT, PRICED, call, clean, conn, pytestmark, session  # noqa: F401
from test_pi_lane_accounting_pg import (
    CHILD,
    NAMESPACE,
    OWNER,
    REVIVAL,
    RUN,
    append,
    detail,
    entry,
    summary,
)

from agent_history import load

# The report as it was: one ah.session_cost lookup per lane, through ah.v_spawn_outcome.
PER_LANE = """
SELECT v.resolved_model, v.child_agent_type, count(*),
       count(*) FILTER (WHERE v.completion_status IS NOT NULL),
       count(*) FILTER (WHERE v.redo), round(count(*) FILTER (WHERE v.redo)::numeric / count(*), 3),
       round(avg(v.duration_s), 1), sum(v.priced_cost_usd), sum(v.child_commits),
       count(*) FILTER (WHERE v.child_ci_conclusion = 'success'),
       count(*) FILTER (WHERE v.child_ci_conclusion = 'failure'),
       round(count(*) FILTER (WHERE v.child_ci_conclusion = 'success')::numeric
             / NULLIF(count(*) FILTER (WHERE v.child_ci_conclusion IS NOT NULL), 0), 3)
FROM ah.v_spawn_outcome v
WHERE v.spawned_at >= %(since)s AND (%(ns)s::text[] IS NULL OR v.parent_namespace = ANY(%(ns)s))
GROUP BY v.resolved_model, v.child_agent_type
"""


def resumed_pi_lane(db, tmp_path):
    """A pi session whose resumed lane wrote native detail, so one of its summaries is not counted."""
    root = tmp_path / "sessions" / "-synthetic-" / f"session_{OWNER}.jsonl"
    child = root.with_suffix("") / RUN / "run-0" / "session.jsonl"
    call_entry = entry(
        "message",
        "resume",
        10,
        message={
            "role": "assistant",
            "stopReason": "toolUse",
            "content": [
                {
                    "type": "toolCall",
                    "id": "resume",
                    "name": "subagent",
                    "arguments": {"action": "resume", "id": RUN},
                }
            ],
        },
    )
    result = entry(
        "message",
        "resume-result",
        11,
        message={
            "role": "toolResult",
            "toolName": "subagent",
            "toolCallId": "resume",
            "content": [],
            "isError": False,
            "details": {"mode": "single", "runId": REVIVAL},
        },
    )
    append(
        root,
        entry("session", OWNER, 0),
        detail("own", 1),
        call_entry,
        result,
        summary("revived", REVIVAL, 0, 12),
    )
    append(child, entry("session", CHILD, 1), detail("native", 11))
    stats = load.refresh(
        db, sources={NAMESPACE: tmp_path}, cold_sources={}, textfile=None, log=lambda *_: None
    )
    assert stats.errors == 0
    ids = dict(db.execute("SELECT session_uid, id FROM ah.session").fetchall())
    return ids[OWNER], ids[CHILD]


def test_routing_report_matches_the_per_lane_lookup(clean, tmp_path):  # noqa: F811
    db = clean
    db.execute(
        "INSERT INTO ah.model_pricing (model,effective_from,input_per_mtok,output_per_mtok) "
        "VALUES (%s,'2026-01-01',1,2)",
        (PRICED,),
    )
    db.commit()
    pi_lane, pi_detail = resumed_pi_lane(db, tmp_path)
    parent = session(db, "synthetic-routing-parent")
    first = session(db, "synthetic-routing-first")
    second = session(db, "synthetic-routing-second")
    unpriced = session(db, "synthetic-routing-unpriced")
    silent = session(db, "synthetic-routing-silent")
    db.execute("UPDATE ah.session SET namespace='claude-synthetic' WHERE id = ANY(%s)", ([parent],))
    call(db, first, "first", AT)
    call(db, second, "second", AT)
    call(db, unpriced, "unpriced", AT, model="synthetic-usage-unpriced")
    spawns = (
        ("two-a", parent, first, "both", 0),
        ("two-b", parent, second, "both", 1),
        ("again", parent, first, "both", 2),  # a second lane on the same child session
        ("no-price", parent, unpriced, "no-price", 3),
        ("no-calls", parent, silent, "no-calls", 4),
        ("no-child", parent, None, "no-child", 5),
        ("pi-lane", parent, pi_lane, "pi", 6),
        ("pi-detail", pi_lane, pi_detail, "pi-detail", 7),
        ("too-old", parent, second, "both", -100),
    )
    for uid, owner, child, model, minutes in spawns:
        db.execute(
            "INSERT INTO ah.subagent_spawn (agent,spawn_uid,parent_session_id,child_session_id,"
            "resolved_model,spawned_at,source_id,byte_offset) "
            "VALUES ('claude',%s,%s,%s,%s,%s,0,0)",
            (uid, owner, child, model, AT + timedelta(minutes=minutes)),
        )
    db.commit()

    def report(since, namespaces):
        args = {"since": since, "ns": namespaces}
        old = db.execute(PER_LANE, args).fetchall()
        new = db.execute("SELECT * FROM ah.routing_report(%(since)s, %(ns)s)", args).fetchall()
        assert sorted(new, key=repr) == sorted(old, key=repr)
        return {row[0]: (row[2], row[7]) for row in new}

    costs = report(AT, None)
    # Both prices are per million tokens: $1 in and $2 out for each synthetic Claude call.
    assert costs["both"] == (3, Decimal(9))
    assert costs["no-price"] == (1, None)
    assert costs["no-calls"] == (1, None)
    assert costs["no-child"] == (1, None)
    # The pi lane's own priority call only: its resumed-lane summary gives way to the native detail.
    assert costs["pi"] == (1, Decimal(2))
    assert costs["pi-detail"] == (1, Decimal(2))
    assert set(report(AT, ["claude-synthetic"])) == {
        "both",
        "no-price",
        "no-calls",
        "no-child",
        "pi",
    }
    assert set(report(AT, [NAMESPACE])) == {"pi-detail"}
    assert report(AT + timedelta(days=1), None) == {}
    db.rollback()

    # The lanes are priced together, never looked up one at a time.
    with psycopg.connect(os.environ["AGENT_HISTORY_TEST_ADMIN_DSN"]) as admin:
        admin.execute("SET track_functions = 'all'")
        # The cost column must be selected: the planner drops the work for a column nobody reads.
        total = "SELECT sum(total_priced_cost_usd) FROM ah.routing_report(%s)"
        summed = admin.execute(total, (AT,)).fetchone()
        assert summed is not None and summed[0] == Decimal(13)
        lookups = admin.execute(
            "SELECT coalesce(sum(calls),0) FROM pg_stat_xact_user_functions "
            "WHERE schemaname='ah' AND funcname='session_cost'"
        ).fetchone()
    assert lookups is not None and lookups[0] == 0

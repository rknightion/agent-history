"""pi compaction method, checkpoint columns, ah.v_compaction and migration 087 on a real database."""

import shutil
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from test_loop_usage_pg import AT, DSN, clean, conn, launch, pytestmark, session  # noqa: F401

from agent_history import load

SQL_DIR = Path(load.SQL_DIR)
FIXTURE = (
    Path(__file__).parent
    / "fixtures/pi/sessions/--example-project--/2026-09-01T12-00-00-000Z_01900000-0000-7000-8000-00000000a005.jsonl"
)
MIGRATION = SQL_DIR / "migrations" / "087_compaction_method.sql"
MODEL = "model-large"


def load_fixture(db, tmp_path):
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    base = hot / "pi-local" / "sessions" / "--example-project--"
    base.mkdir(parents=True)
    shutil.copy(FIXTURE, base / FIXTURE.name)
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    stats = load.refresh(db, hot, cold, textfile=None, log=lambda *_: None)
    assert stats.errors == 0 and stats.files_parsed == 1
    return db.execute("SELECT id FROM ah.session WHERE agent = 'pi'").fetchone()[0]


def price_model(db):
    db.execute(
        "INSERT INTO ah.model_pricing (model, effective_from, input_per_mtok, output_per_mtok) "
        "VALUES (%s, '2026-01-01', 1, 2) ON CONFLICT DO NOTHING",
        (MODEL,),
    )


def teardown_pricing(db):
    db.rollback()
    db.execute("DELETE FROM ah.model_pricing WHERE model = %s", (MODEL,))
    db.commit()


def test_real_parser_rows_and_view_for_native_extension_and_manual_compactions(clean, tmp_path):  # noqa: F811
    db = clean
    price_model(db)
    try:
        sid = load_fixture(db, tmp_path)
        stored = db.execute(
            "SELECT trigger, method, pre_tokens, post_tokens, duration_ms, checkpoint_id, checkpoint_model, "
            "checkpoint_chars, retained_messages FROM ah.compaction WHERE session_id = %s ORDER BY ts",
            (sid,),
        ).fetchall()
        assert stored == [
            ("extension", "native", 90000, None, None, "cmp_example_1", "model-native", 3600, 3),
            ("extension", "summary", 40000, None, None, None, None, None, None),
            (None, "summary", 30000, None, None, None, None, None, None),
        ]
        # The opaque checkpoint and the retained list are never stored, anywhere.
        assert db.execute(
            "SELECT count(*) FROM ah.compaction c WHERE c::text LIKE '%SYNTHETICSYNTHETIC%'"
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT count(*) FROM ah.session_event e WHERE e::text LIKE '%SYNTHETICSYNTHETIC%'"
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT count(*) FROM ah.message m WHERE m::text LIKE '%SYNTHETICSYNTHETIC%'"
        ).fetchone() == (0,)
        # pi still records no after-size: the session event keeps that.
        assert {
            (d["after_tokens"], d["after_tokens_source"])
            for (d,) in db.execute(
                "SELECT detail FROM ah.session_event WHERE kind = 'compaction'"
            ).fetchall()
        } == {(None, None)}

        rows = db.execute(
            "SELECT session_uid, namespace, agent, is_subagent, agent_type, trigger, method, pre_tokens, post_tokens, "
            "post_tokens_source, dropped_tokens, checkpoint_id, call_input_uncached, call_cache_read, call_output, "
            "call_cost_usd FROM ah.v_compaction WHERE session_id = %s ORDER BY ts",
            (sid,),
        ).fetchall()
        ident = ("01900000-0000-7000-8000-00000000a005", "pi-local", "pi", False, None)
        assert rows == [
            # The whole-lane total (777000 input), the failed call and the empty call are not the next call.
            (
                *ident,
                "extension",
                "native",
                90000,
                15000,
                "next_call",
                75000,
                "cmp_example_1",
                8000,
                2000,
                40,
                Decimal("0.01008"),
            ),
            (
                *ident,
                "extension",
                "summary",
                40000,
                7000,
                "next_call",
                33000,
                None,
                3000,
                500,
                30,
                Decimal("0.00356"),
            ),
            (
                *ident,
                None,
                "summary",
                30000,
                None,
                None,
                None,
                None,
                2000,
                0,
                10,
                Decimal("0.00202"),
            ),
        ]
        assert db.execute(
            "SELECT compactions, compactions_native FROM ah.v_session_summary WHERE session_id = %s",
            (sid,),
        ).fetchone() == (3, 1)
    finally:
        teardown_pricing(db)


def test_loop_summary_scopes_native_compactions_as_it_scopes_compactions(clean, tmp_path):  # noqa: F811
    db = clean
    sid = load_fixture(db, tmp_path)
    first, second, third = [
        r[0]
        for r in db.execute(
            "SELECT ts FROM ah.compaction WHERE session_id = %s ORDER BY ts", (sid,)
        ).fetchall()
    ]
    # One root, two launches: [first, second) holds the native one and [second, later) holds the other two.
    early = launch(db, "native:early", sid, first, second)
    late = launch(db, "native:late", sid, second, third + timedelta(hours=1))
    # A linked session counts whole, whatever the window: one native and one summary compaction.
    linked = session(db, "synthetic-native-linked", loop_id=early, method="lineage", agent="pi")
    db.execute(
        "INSERT INTO ah.session_rollup (session_id, computed_at, compactions) VALUES (%s, now(), 2)",
        (linked,),
    )
    for index, method in enumerate(("native", "summary")):
        db.execute(
            "INSERT INTO ah.compaction (agent, event_uid, session_id, ts, method, source_id, byte_offset) "
            "VALUES ('pi', %s, %s, %s, %s, 0, 0)",
            (f"linked:{index}", linked, third + timedelta(days=30), method),
        )
    db.commit()
    got = {
        run: counts
        for run, *counts in db.execute(
            "SELECT loop_run_id, compactions, compactions_native FROM ah.v_loop_summary"
        ).fetchall()
    }
    assert got == {early: [1 + 2, 1 + 1], late: [2, 0]}
    columns = [
        r[0]
        for r in db.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'ah' AND table_name = 'v_loop_summary' "
            "ORDER BY ordinal_position"
        ).fetchall()
    ]
    assert columns[-1] == "compactions_native"
    # The functions that return the view's row type follow it.
    assert db.execute(
        "SELECT compactions_native FROM ah.loop_compare(ARRAY[%s::bigint])", (early,)
    ).fetchone() == (2,)


def test_view_never_reads_lane_totals_and_only_looks_inside_its_own_window(clean):  # noqa: F811
    db = clean
    sid = session(db, "synthetic-window", agent="pi")
    base = AT
    for index, minutes in enumerate((0, 10)):
        db.execute(
            "INSERT INTO ah.compaction (agent, event_uid, session_id, ts, method, pre_tokens, source_id, byte_offset) "
            "VALUES ('pi', %s, %s, %s, 'summary', 5000, 0, 0)",
            (f"window:{index}", sid, base + timedelta(minutes=minutes)),
        )

    def call(uid, minutes, stop, *, tokens, model=MODEL, lane=None, error=False):
        db.execute(
            "INSERT INTO ah.llm_call (agent, response_id, session_id, ts, model, stop_reason, input_uncached, "
            "pi_lane_run_id, is_api_error, source_id, byte_offset) VALUES ('pi', %s, %s, %s, %s, %s, %s, %s, %s, 0, 0)",
            (uid, sid, base + timedelta(minutes=minutes), model, stop, tokens, lane, error),
        )

    # Everything between the first compaction and its next call that must be skipped, then the call itself.
    call("pi:lane", 1, "usage:subagent", tokens=900000, lane="run")
    call("pi:usage", 1, "usage:other", tokens=800000)
    call("pi:branch", 2, "branch_summary", tokens=700000)
    call("pi:compaction", 2, "compaction", tokens=600000)
    call("pi:synthetic", 3, "stop", tokens=500000, model="<synthetic>")
    call("pi:error", 3, "error", tokens=400000, error=True)
    call("pi:zero", 4, "stop", tokens=0)
    call("real-1", 5, "stop", tokens=1234)
    call("real-2", 6, "stop", tokens=9999)
    # A call after the second compaction belongs to the second, never the first.
    call("real-3", 12, "stop", tokens=4321)
    db.commit()
    assert db.execute(
        "SELECT post_tokens, post_tokens_source, dropped_tokens FROM ah.v_compaction WHERE session_id = %s ORDER BY ts",
        (sid,),
    ).fetchall() == [(1234, "next_call", 3766), (4321, "next_call", 679)]

    # A recorded value always wins, and its source says so; the lookup then never runs.
    db.execute("UPDATE ah.compaction SET post_tokens = 111 WHERE event_uid = 'window:0'")
    db.commit()
    assert db.execute(
        "SELECT post_tokens, post_tokens_source, dropped_tokens FROM ah.v_compaction WHERE event_uid = 'window:0'"
    ).fetchone() == (111, "recorded", 4889)
    # Another agent's compaction is never given the next call's context.
    other = session(db, "synthetic-other-agent", agent="claude")
    db.execute(
        "INSERT INTO ah.compaction (agent, event_uid, session_id, ts, trigger, pre_tokens, source_id, byte_offset) "
        "VALUES ('claude', 'other:0', %s, %s, 'auto', 5000, 0, 0)",
        (other, base),
    )
    db.execute(
        "INSERT INTO ah.llm_call (agent, response_id, session_id, ts, model, stop_reason, input_uncached, source_id, "
        "byte_offset) VALUES ('claude', 'other-call', %s, %s, %s, 'end_turn', 100, 0, 0)",
        (other, base + timedelta(minutes=1), MODEL),
    )
    db.commit()
    assert db.execute(
        "SELECT method, post_tokens, post_tokens_source, dropped_tokens, call_output FROM ah.v_compaction "
        "WHERE session_id = %s",
        (other,),
    ).fetchone() == (None, None, None, None, None)


def test_migration_backfills_retained_pi_rows_in_the_old_shape(clean):  # noqa: F811
    db = clean
    pi = session(db, "synthetic-backfill", agent="pi")
    claude = session(db, "synthetic-backfill-claude", agent="claude")
    at = datetime(2026, 11, 1, tzinfo=UTC)

    def compaction(agent, sid, uid):
        db.execute(
            "INSERT INTO ah.compaction (agent, event_uid, session_id, ts, trigger, pre_tokens, source_id, byte_offset) "
            "VALUES (%s, %s, %s, %s, 'extension', 1000, 0, 0)",
            (agent, uid, sid, at),
        )

    def summary(agent, sid, uid, text):
        db.execute(
            "INSERT INTO ah.message (agent, event_uid, session_id, namespace, profile, ts, role, message_class, text, "
            "content_sha256, source_id, byte_offset, byte_length) "
            "VALUES (%s, %s, %s, 'ns', 'p', %s, 'user', 'compaction_summary', %s, 'x', 0, 0, 1)",
            (agent, uid, sid, at, text),
        )

    def request(uid, sid, model):
        db.execute(
            "INSERT INTO ah.llm_call (agent, response_id, session_id, ts, model, stop_reason, source_id, byte_offset) "
            "VALUES ('pi', %s, %s, %s, %s, 'compaction', 0, 0)",
            (f"pi:{uid}", sid, at, model),
        )

    native, no_request, plain, other = "u:native", "u:no-request", "u:plain", "u:claude"
    marker = "[loop-pi native checkpoint cmp_old_1]\nstored summary"
    compaction("pi", pi, native)
    summary("pi", pi, native, marker)
    request(native, pi, "model-old-checkpoint")
    compaction("pi", pi, no_request)
    summary("pi", pi, no_request, "[loop-pi native checkpoint cmp_old_2]\nno request row")
    compaction("pi", pi, plain)
    summary(
        "pi",
        pi,
        plain,
        "An ordinary summary that mentions [loop-pi native checkpoint cmp_x] later.",
    )
    request(plain, pi, "model-old-plain")
    compaction("claude", claude, other)
    summary("claude", claude, other, marker)
    db.commit()
    # The old shape: nothing classified.
    db.execute(
        "UPDATE ah.compaction SET method = NULL, checkpoint_id = NULL, checkpoint_model = NULL"
    )
    db.commit()

    def classified():
        return db.execute(
            "SELECT event_uid, method, checkpoint_id, checkpoint_model, checkpoint_chars, retained_messages "
            "FROM ah.compaction ORDER BY event_uid"
        ).fetchall()

    expected = [
        (other, None, None, None, None, None),
        (native, "native", "cmp_old_1", "model-old-checkpoint", None, None),
        (no_request, "native", "cmp_old_2", None, None, None),
        (plain, "summary", None, None, None, None),
    ]
    for _ in range(2):  # additive and safe to replay
        db.execute(MIGRATION.read_text())
        db.commit()
        assert classified() == expected
    assert (
        db.execute("SELECT post_tokens, duration_ms FROM ah.compaction").fetchall()
        == [(None, None)] * 4
    )
    # The check admits only the two methods.
    with pytest.raises(psycopg.errors.CheckViolation, match="compaction_method_check"):
        db.execute("UPDATE ah.compaction SET method = 'other' WHERE event_uid = %s", (native,))
    db.rollback()

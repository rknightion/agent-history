"""Explicit optional pricing through the CLI and real catalogue cost views."""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import uuid
from decimal import Decimal
from typing import LiteralString, cast

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from agent_history import load

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
ADMIN_DSN = os.environ.get("AGENT_HISTORY_TEST_ADMIN_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)
MODEL = "gpt-6-sol"
# The approved gpt-6.1-sol list price, USD per million tokens: input, cached input, cache write,
# 1-hour cache write (none published), output. It is the contract, not a copy of the seed file.
MODEL_61 = "gpt-6.1-sol"
RATE_61 = (Decimal("2.00"), Decimal("0.10"), Decimal("2.50"), None, Decimal("10.00"))


# The vendor list prices of the models added from the pricing pages, on 2026-11-23 unless SOURCE_DATES
# says otherwise, USD per million
# tokens: input, cached input, cache write, 1-hour cache write, output. The OpenAI page publishes a
# 12-hour write price, which no column models, so the 1-hour column stays NULL for those rows.
NEW_RATES = {
    "gpt-6.2-sol": (Decimal("2.00"), Decimal("0.10"), Decimal("2.50"), None, Decimal("10.00")),
    "gpt-6.1-terra": (Decimal("1.00"), Decimal("0.05"), Decimal("1.25"), None, Decimal("5.00")),
    "gpt-6.2-astra": (Decimal("8.00"), Decimal("0.40"), Decimal("10.00"), None, Decimal("40.00")),
    "gpt-6.3-astra": (Decimal("8.00"), Decimal("0.40"), Decimal("10.00"), None, Decimal("40.00")),
    "gpt-6.2-sol-fast": (Decimal("4.00"), Decimal("0.20"), Decimal("5.00"), None, Decimal("20.00")),
    "gpt-6.2-astra-fast": (
        Decimal("16.00"),
        Decimal("0.80"),
        Decimal("20.00"),
        None,
        Decimal("80.00"),
    ),
    "claude-fable-5-2": (
        Decimal("8.00"),
        Decimal("0.20"),
        Decimal("10.00"),
        Decimal("16.00"),
        Decimal("40.00"),
    ),
}
SOURCE_DATES = {
    "gpt-6.3-astra": "2026-12-13",
    "gpt-6.2-sol-fast": "2026-12-03",
    "gpt-6.2-astra-fast": "2026-12-03",
}


def insert_session(conn, model):
    """One synthetic session with 1M uncached input, 1M cached input and 1M output tokens."""
    session = conn.execute(
        "INSERT INTO ah.session (agent, session_uid, agent_id, is_stub) VALUES ('pi', %s, '', false) RETURNING id",
        (f"synthetic-pricing-{model}",),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO ah.llm_call (agent, response_id, session_id, ts, model, "
        "input_uncached, cache_read, cache_write_5m, cache_write_1h, output, source_id, byte_offset) "
        "VALUES ('pi', %s, %s, '2026-09-26', %s, "
        "1000000, 1000000, 0, 0, 1000000, 0, 0)",
        (f"synthetic-pricing-call-{model}", session, model),
    )
    return session


@contextlib.contextmanager
def priced_session(model):
    conn = load.connect(DSN)
    load.apply_schema(conn, force=True)
    conn.commit()
    original = conn.execute("SELECT * FROM ah.model_pricing").fetchall()
    description = conn.execute("SELECT * FROM ah.model_pricing LIMIT 0").description
    assert description is not None
    columns = [d.name for d in description]
    conn.execute("DELETE FROM ah.model_pricing")
    conn.commit()
    session = None
    try:
        # Reinitialising a schema must not opt an operator into list prices.
        load.apply_schema(conn, force=True)
        session = insert_session(conn, model)
        conn.commit()
        yield conn, session
    finally:
        conn.rollback()
        if session is not None:
            conn.execute("DELETE FROM ah.llm_call WHERE session_id = %s", (session,))
            conn.execute("DELETE FROM ah.session WHERE id = %s", (session,))
        conn.execute("DELETE FROM ah.model_pricing")
        if original:
            with conn.cursor() as cur:
                query = f"INSERT INTO ah.model_pricing ({', '.join(columns)}) VALUES ({', '.join(['%s'] * len(columns))})"
                # Only the test catalogue's fixed schema supplies column names; row values are bound.
                cur.executemany(cast(LiteralString, query), original)
        conn.commit()
        conn.close()


@pytest.fixture
def catalogue():
    with priced_session(MODEL) as state:
        yield state


@pytest.fixture
def catalogue_61():
    with priced_session(MODEL_61) as state:
        yield state


def writer_dsn(dbname=None):
    return make_conninfo(DSN, dbname=dbname) if dbname else DSN


def run_cli(command, expected, dbname=None):
    # Takes a database name, never a DSN: pytest prints the arguments of a failing frame.
    result = subprocess.run(
        [sys.executable, "-m", "agent_history.cli", "--dsn", writer_dsn(dbname), command],
        env={**os.environ, "AGENT_HISTORY_CONFIG": "/dev/null/absent"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    # Do not echo process diagnostics: a connection failure may contain the DSN.
    assert result.returncode == 0, f"{command} CLI failed"
    assert result.stdout.strip() == expected


def seed_pricing(dbname=None):
    run_cli("seed-pricing", "seeded", dbname)


@pytest.fixture
def fresh_database():
    """Name of a database that has roles and an empty schema but has never been initialised."""
    name = f"agent_history_test_fresh_{uuid.uuid4().hex}"
    drop = sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        # What roles.sql does for a new database; the roles themselves are cluster-wide.
        with psycopg.connect(make_conninfo(ADMIN_DSN, dbname=name), autocommit=True) as admin:
            admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
            admin.execute("CREATE EXTENSION IF NOT EXISTS pg_search")
            admin.execute("CREATE SCHEMA ah AUTHORIZATION ah_writer")
        yield name
    finally:
        with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
            admin.execute(drop)


def cost(conn, session):
    return conn.execute(
        "SELECT llm_calls, unpriced_calls, priced_cost_usd, ah.session_cost(session_id) "
        "FROM ah.v_session_cost WHERE session_id = %s",
        (session,),
    ).fetchone()


def test_explicit_sol_seed_cost_and_operator_override(catalogue):
    conn, session = catalogue
    seed_pricing()
    assert cost(conn, session) == (1, None, Decimal("12.20"), Decimal("12.20"))
    before = conn.execute(
        "SELECT * FROM ah.model_pricing ORDER BY model, effective_from"
    ).fetchall()
    conn.commit()
    seed_pricing()
    assert (
        conn.execute("SELECT * FROM ah.model_pricing ORDER BY model, effective_from").fetchall()
        == before
    )
    conn.execute(
        "UPDATE ah.model_pricing SET input_per_mtok = 7, source = 'operator override' "
        "WHERE model = %s AND effective_from = '2000-01-01'",
        (MODEL,),
    )
    conn.commit()
    seed_pricing()
    assert conn.execute(
        "SELECT input_per_mtok, source FROM ah.model_pricing WHERE model = %s AND effective_from = '2000-01-01'",
        (MODEL,),
    ).fetchone() == (Decimal(7), "operator override")
    assert cost(conn, session) == (1, None, Decimal("17.20"), Decimal("17.20"))


def test_schema_without_seed_is_visibly_unpriced(catalogue):
    conn, session = catalogue
    assert conn.execute(
        "SELECT count(*) FROM ah.model_pricing WHERE model = %s", (MODEL,)
    ).fetchone() == (0,)
    assert cost(conn, session) == (1, 1, None, None)


def rate_61(conn):
    return conn.execute(
        "SELECT input_per_mtok, cached_input_per_mtok, cache_write_per_mtok, cache_write_1h_per_mtok, "
        "output_per_mtok, effective_from::text FROM ah.model_pricing WHERE model = %s",
        (MODEL_61,),
    ).fetchall()


def test_explicit_seed_prices_gpt_6_1_sol_and_keeps_operator_row(catalogue_61):
    conn, session = catalogue_61
    seed_pricing()
    assert rate_61(conn) == [(*RATE_61, "2000-01-01")]
    # 1M uncached input, 1M cached input and 1M output: 2.00 + 0.10 + 10.00.
    assert cost(conn, session) == (1, None, Decimal("12.10"), Decimal("12.10"))
    before = conn.execute(
        "SELECT * FROM ah.model_pricing ORDER BY model, effective_from"
    ).fetchall()
    conn.commit()
    seed_pricing()
    assert (
        conn.execute("SELECT * FROM ah.model_pricing ORDER BY model, effective_from").fetchall()
        == before
    )
    conn.execute(
        "UPDATE ah.model_pricing SET cached_input_per_mtok = 0.50, source = 'operator override' "
        "WHERE model = %s AND effective_from = '2000-01-01'",
        (MODEL_61,),
    )
    conn.commit()
    seed_pricing()
    assert conn.execute(
        "SELECT cached_input_per_mtok, source FROM ah.model_pricing WHERE model = %s",
        (MODEL_61,),
    ).fetchall() == [(Decimal("0.50"), "operator override")]
    assert cost(conn, session) == (1, None, Decimal("12.50"), Decimal("12.50"))


@pytest.mark.parametrize("model", sorted(NEW_RATES))
def test_explicit_seed_prices_each_added_model_with_a_dated_source(model):
    with priced_session(model) as (conn, session):
        assert cost(conn, session) == (1, 1, None, None)
        conn.commit()
        seed_pricing()
        rows = conn.execute(
            "SELECT input_per_mtok, cached_input_per_mtok, cache_write_per_mtok, cache_write_1h_per_mtok, "
            "output_per_mtok, effective_from::text, source FROM ah.model_pricing WHERE model = %s",
            (model,),
        ).fetchall()
        assert [row[:6] for row in rows] == [(*NEW_RATES[model], "2000-01-01")]
        date = SOURCE_DATES.get(model, "2026-11-23")
        assert re.fullmatch(rf"(openai|anthropic) pricing {date} \(.+\)", rows[0][6])
        # 1M uncached input, 1M cached input and 1M output tokens.
        total = NEW_RATES[model][0] + NEW_RATES[model][1] + NEW_RATES[model][4]
        assert cost(conn, session) == (1, None, total, total)


def test_unseeded_gpt_6_1_sol_session_is_unpriced_not_zero(catalogue_61):
    conn, session = catalogue_61
    # The fixture emptied the price table and reapplied the schema: nothing but the seed refills it.
    assert rate_61(conn) == []
    assert cost(conn, session) == (1, 1, None, None)


@pytest.mark.skipif(
    "agent_history_test" not in ADMIN_DSN, reason="AGENT_HISTORY_TEST_ADMIN_DSN not set"
)
def test_init_alone_on_a_fresh_database_leaves_gpt_6_1_sol_unpriced(fresh_database):
    run_cli("init", "applied", fresh_database)
    with psycopg.connect(writer_dsn(fresh_database)) as conn:
        session = insert_session(conn, MODEL_61)
        conn.commit()
        # Initialisation alone prices nothing: no row, and a NULL cost rather than 0 or the list price.
        assert rate_61(conn) == []
        assert cost(conn, session) == (1, 1, None, None)
        conn.commit()
        seed_pricing(fresh_database)
        assert rate_61(conn) == [(*RATE_61, "2000-01-01")]
        assert cost(conn, session) == (1, None, Decimal("12.10"), Decimal("12.10"))


def test_existing_catalogue_init_does_not_replay_recorded_migrations(catalogue_61):
    conn, session = catalogue_61
    before = conn.execute(
        "SELECT key, value FROM ah.meta WHERE key LIKE 'migration:%%' ORDER BY key"
    ).fetchall()
    assert [key for key, _ in before] == [
        f"migration:{path.name}" for path in sorted((load.SQL_DIR / "migrations").glob("*.sql"))
    ]
    assert "migration:022_live_loops.sql" in dict(before)
    conn.commit()
    # Force a schema pass as well as ordinary init. Replaying 020 would refill the empty price table.
    load.apply_schema(conn, force=True)
    conn.commit()
    run_cli("init", "applied")
    assert (
        conn.execute(
            "SELECT key, value FROM ah.meta WHERE key LIKE 'migration:%%' ORDER BY key"
        ).fetchall()
        == before
    )
    assert rate_61(conn) == []
    assert cost(conn, session) == (1, 1, None, None)


def test_namespace_adjustment_priority_tier_and_recorded_fallback(catalogue):
    """ah.cost_usd: the namespace multiplier in effect on the call's day, priority doubled, list kept
    apart, and a model with no price falls back to the cost the harness recorded."""
    conn, session = catalogue
    seed_pricing()
    conn.execute("UPDATE ah.session SET namespace = 'synthetic-work' WHERE id = %s", (session,))
    conn.execute(
        "INSERT INTO ah.price_adjustment (namespace, effective_from, multiplier, source) VALUES "
        "('synthetic-work', '2026-08-01', 9, 'test'), ('synthetic-work', '2026-09-01', 0.5, 'test'), "
        "('synthetic-work', '2026-10-01', 3, 'test')"
    )
    try:
        list_cost = (
            "SELECT priced_cost_usd, list_cost_usd FROM ah.v_session_cost WHERE session_id = %s"
        )
        # The 2026-09-26 call takes the September row: not the earlier August one, not the later October one.
        assert conn.execute(list_cost, (session,)).fetchone() == (Decimal("6.10"), Decimal("12.20"))
        assert conn.execute(
            "SELECT sum(priced_cost_usd), sum(list_cost_usd) FROM ah.v_daily_usage WHERE namespace = 'synthetic-work'"
        ).fetchone() == (Decimal("6.10"), Decimal("12.20"))
        conn.execute(
            "UPDATE ah.llm_call SET service_tier = 'priority' WHERE session_id = %s", (session,)
        )
        assert conn.execute(list_cost, (session,)).fetchone() == (
            Decimal("12.20"),
            Decimal("12.20"),
        )
        # Another namespace pays list price.
        conn.execute(
            "UPDATE ah.session SET namespace = 'synthetic-personal' WHERE id = %s", (session,)
        )
        assert conn.execute(list_cost, (session,)).fetchone() == (
            Decimal("24.40"),
            Decimal("12.20"),
        )
        conn.execute(
            "UPDATE ah.llm_call SET model = 'synthetic-unpriced', cost_usd = 0.75 WHERE session_id = %s",
            (session,),
        )
        assert conn.execute(
            "SELECT priced_cost_usd, list_cost_usd, unpriced_calls FROM ah.v_session_cost WHERE session_id = %s",
            (session,),
        ).fetchone() == (Decimal("0.75"), None, None)
        # A recorded cost is taken as list price, so the namespace multiplier applies to it too.
        conn.execute("UPDATE ah.session SET namespace = 'synthetic-work' WHERE id = %s", (session,))
        assert conn.execute(list_cost, (session,)).fetchone() == (Decimal("0.375"), None)
        # One call without a recorded cost leaves the bundle unpriced rather than partly priced.
        conn.execute(
            "UPDATE ah.llm_call SET cost_usd = NULL WHERE ctid = "
            "(SELECT ctid FROM ah.llm_call WHERE session_id = %s LIMIT 1)",
            (session,),
        )
        assert conn.execute(list_cost, (session,)).fetchone() == (None, None)
        assert conn.execute(
            "SELECT sum(priced_cost_usd) FROM ah.v_daily_usage WHERE namespace = 'synthetic-work'"
        ).fetchone() == (None,)
    finally:
        conn.rollback()
        conn.execute("DELETE FROM ah.price_adjustment WHERE namespace = 'synthetic-work'")
        conn.commit()


def test_gpt_62_speed_tier_rates(catalogue):
    conn, _ = catalogue
    seed_pricing()
    cases = [
        ("gpt-6.2-sol", "priority", "2026-12-02", Decimal(20)),
        ("gpt-6.2-astra", "fast", "2026-12-02", Decimal(80)),
        ("gpt-6.3-astra", "fast", "2026-12-13", Decimal(80)),
        ("gpt-6.2-sol", "ultrafast", "2027-02-28", Decimal(30)),
        ("gpt-6.2-astra", "ultrafast", "2027-03-01", Decimal(240)),
        ("gpt-6.2-sol", None, "2026-12-02", Decimal(10)),
    ]
    for model, tier, day, expected in cases:
        assert (
            conn.execute(
                "SELECT ah.cost_usd('synthetic', %s, %s, %s, 0, 0, 0, 0, 1000000)",
                (model, day, tier),
            ).fetchone()[0]
            == expected
        )

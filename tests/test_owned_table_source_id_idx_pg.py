"""Migration 084 indexes source_id on every loader-owned table on fresh and upgraded catalogues."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

psycopg = pytest.importorskip("psycopg")
from agent_history import load  # noqa: E402

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
ADMIN_DSN = os.environ.get("AGENT_HISTORY_TEST_ADMIN_DSN", "")
pytestmark = pytest.mark.skipif(
    "agent_history_test" not in DSN, reason="disposable catalogue DSN not set"
)
MIGRATION = "084_owned_table_source_id_indexes.sql"
INDEXED_TABLES = tuple(t for t in load.OWNED_TABLES if t != "parse_issue")


def scalar(cursor):
    row = cursor.fetchone()
    assert row is not None
    return row[0]


@pytest.fixture
def db():
    reset_schema()
    try:
        with psycopg.connect(DSN) as conn:
            try:
                yield conn
            finally:
                conn.rollback()
    finally:
        reset_schema()
        with psycopg.connect(DSN) as conn:
            load.apply_schema(conn, force=True)


def reset_schema():
    assert "agent_history_test" in ADMIN_DSN, "disposable administrative DSN required"
    with psycopg.connect(DSN) as writer:
        target = scalar(writer.execute("SELECT current_database()"))
    with psycopg.connect(ADMIN_DSN) as admin:
        actual = scalar(admin.execute("SELECT current_database()"))
        assert "agent_history_test" in actual and actual == target, "disposable catalogue required"
        admin.execute("DROP SCHEMA IF EXISTS ah CASCADE")
        admin.execute("CREATE SCHEMA ah AUTHORIZATION ah_writer")
        admin.execute("GRANT USAGE ON SCHEMA ah TO ah_reader")
        admin.execute(
            "ALTER DEFAULT PRIVILEGES FOR ROLE ah_writer IN SCHEMA ah GRANT SELECT ON TABLES TO ah_reader"
        )


def sql_dir() -> Path:
    return Path(getattr(load, "SQL_DIR", load.PACKAGE_DIR))


def full_leading_source_id_indexes(conn, table: str) -> list[tuple[str, bool, list[str]]]:
    """Full (non-partial) indexes on ah.<table> whose leading key column is source_id."""
    rows = conn.execute(
        "SELECT c.relname, i.indisvalid, array_agg(a.attname ORDER BY k.ord) "
        "FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
        "JOIN pg_class t ON t.oid = i.indrelid "
        "JOIN LATERAL unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord) ON true "
        "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
        "WHERE c.relnamespace = 'ah'::regnamespace "
        "AND t.relnamespace = 'ah'::regnamespace AND t.relname = %s "
        "AND i.indpred IS NULL "
        "GROUP BY c.relname, i.indisvalid "
        "ORDER BY c.relname",
        (table,),
    ).fetchall()
    return [
        (name, valid, list(cols)) for name, valid, cols in rows if cols and cols[0] == "source_id"
    ]


def collect_plan_nodes(plan: dict) -> list[dict]:
    nodes = [plan]
    for child in plan.get("Plans", ()):
        nodes.extend(collect_plan_nodes(child))
    return nodes


def test_fresh_init_covers_every_owned_table_with_source_id_index(db):
    load.apply_schema(db, force=True)
    for table in load.OWNED_TABLES:
        indexes = full_leading_source_id_indexes(db, table)
        assert indexes, f"ah.{table} has no full leading source_id index"
        assert all(valid for _, valid, _ in indexes), (
            f"ah.{table} has invalid source_id index: {indexes}"
        )
        if table != "parse_issue":
            assert any(
                name == f"{table}_source_id_idx" and cols == ["source_id"]
                for name, _, cols in indexes
            ), f"ah.{table} missing {table}_source_id_idx: {indexes}"


def test_upgrade_from_ledger_before_084_adds_indexes_and_uses_index_scan(db, tmp_path, monkeypatch):
    source = sql_dir()
    old = tmp_path / "sql083"
    shutil.copytree(source, old)
    pending = old / "migrations" / MIGRATION
    if pending.exists():
        pending.unlink()
    attr = "SQL_DIR" if hasattr(load, "SQL_DIR") else "PACKAGE_DIR"
    with monkeypatch.context() as patch:
        patch.setattr(load, attr, old)
        load.apply_schema(db, force=True)
    for table in INDEXED_TABLES:
        assert full_leading_source_id_indexes(db, table) == []
    assert db.execute(
        "SELECT count(*) FROM ah.meta WHERE key = %s", ("migration:" + MIGRATION,)
    ).fetchone() == (0,)
    db.commit()

    assert load.apply_schema(db, force=True)
    for table in INDEXED_TABLES:
        indexes = full_leading_source_id_indexes(db, table)
        assert (f"{table}_source_id_idx", True, ["source_id"]) in indexes
    assert db.execute(
        "SELECT count(*) FROM ah.meta WHERE key = %s", ("migration:" + MIGRATION,)
    ).fetchone() == (1,)

    # Replaying the DDL is harmless.
    db.execute((source / "migrations" / MIGRATION).read_text())
    for table in INDEXED_TABLES:
        assert (f"{table}_source_id_idx", True, ["source_id"]) in full_leading_source_id_indexes(
            db, table
        )

    # Confirm the planner can scan every purge_source and retract_lines target via its source_id index.
    db.execute("SET LOCAL enable_seqscan = off")
    for table in ("tool_call", "message", "tool_io", "llm_call"):
        for sql in (
            f"EXPLAIN (FORMAT JSON) DELETE FROM ah.{table} WHERE source_id = 12345",
            f"EXPLAIN (FORMAT JSON) DELETE FROM ah.{table} WHERE source_id = 12345 AND byte_offset = ANY(ARRAY[10, 20])",
        ):
            plan = scalar(db.execute(sql))[0]["Plan"]
            nodes = collect_plan_nodes(plan)
            index_names = {node.get("Index Name") for node in nodes if node.get("Index Name")}
            assert f"{table}_source_id_idx" in index_names, (
                f"{sql} did not use {table}_source_id_idx: {nodes}"
            )

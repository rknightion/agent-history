"""Role configuration and ParadeDB query plan checks against a disposable database.

Needs, as `just pg-test` sets them up (`src/agent_history/sql/roles.sql` in a `*_test` database):
  AGENT_HISTORY_TEST_DSN         ah_writer: owns schema ah
  AGENT_HISTORY_TEST_READER_DSN  ah_reader: SELECT-only reader
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, LiteralString, cast

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
READER_DSN = os.environ.get("AGENT_HISTORY_TEST_READER_DSN", "")


def _database_name(dsn: str) -> str:
    return cast(str, conninfo_to_dict(dsn).get("dbname", "")) if dsn else ""


pytestmark = pytest.mark.skipif(
    not (
        "agent_history_test" in _database_name(DSN)
        and "agent_history_test" in _database_name(READER_DSN)
    ),
    reason="AGENT_HISTORY_TEST_DSN and AGENT_HISTORY_TEST_READER_DSN (*_test database) not set",
)


def _custom_scan_providers(plan_json: list[dict[str, Any]]) -> list[str]:
    providers: list[str] = []

    def walk(node: dict[str, Any]) -> None:
        if node.get("Node Type") == "Custom Scan":
            provider = node.get("Custom Plan Provider")
            if isinstance(provider, str):
                providers.append(provider)
        for child in node.get("Plans", ()):
            walk(child)

    for root in plan_json:
        plan = root.get("Plan")
        if isinstance(plan, dict):
            walk(plan)
    return providers


@pytest.fixture(scope="module")
def indexed_source_id(tmp_path_factory: pytest.TempPathFactory) -> int:
    from agent_history import load

    sys.path.insert(0, str(Path(__file__).parent))
    from test_loader_pg import build_tree

    with load.connect(DSN) as conn:
        load.apply_schema(conn, force=True)
        conn.execute(
            "TRUNCATE "
            + ", ".join(f"ah.{table}" for table in load.DATA_TABLES)
            + " RESTART IDENTITY CASCADE"
        )
        conn.commit()
        hot, cold = build_tree(tmp_path_factory.mktemp("roles_plan"))
        stats = load.refresh(conn, hot, cold, textfile=None, log=lambda *_: None)
        assert stats.errors == 0
        load.create_post_load_indexes(conn)
        conn.autocommit = True
        conn.execute("ANALYZE ah.message")
        conn.execute("ANALYZE ah.tool_io")
        conn.autocommit = False

        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'ah' "
                "AND indexname IN ('message_search_idx', 'tool_io_search_idx')"
            ).fetchall()
        }
        assert indexes == {"message_search_idx", "tool_io_search_idx"}

        row = conn.execute("SELECT id FROM ah.source_file ORDER BY id LIMIT 1").fetchone()
        assert row is not None
        return int(row[0])


def test_writer_distinct_lookups_avoid_paradedb_aggregate_custom_scan(
    indexed_source_id: int,
) -> None:
    writer_queries: list[tuple[str, LiteralString, tuple[Any, ...]]] = [
        (
            "tool_io call trigger lookup",
            (
                "EXPLAIN (FORMAT JSON) SELECT DISTINCT i.session_id FROM ah.tool_io i "
                "WHERE i.kind = 'call' AND i.seq IS NOT NULL AND i.agent = 'claude' "
                "AND i.call_uid = %s"
            ),
            ("toolu_b1",),
        ),
        (
            "tool_io op trigger lookup",
            (
                "EXPLAIN (FORMAT JSON) SELECT DISTINCT i.session_id FROM ah.tool_io i "
                "WHERE i.kind = 'op' AND i.seq IS NOT NULL AND i.agent = 'codex' "
                "AND i.item_uid = %s"
            ),
            ("item_1",),
        ),
        (
            "message purge lookup",
            "EXPLAIN (FORMAT JSON) SELECT DISTINCT session_id FROM ah.message WHERE source_id = %s",
            (indexed_source_id,),
        ),
        (
            "message retract lookup",
            (
                "EXPLAIN (FORMAT JSON) SELECT DISTINCT session_id FROM ah.message "
                "WHERE source_id = %s AND byte_offset = ANY(%s)"
            ),
            (indexed_source_id, [0]),
        ),
    ]

    with psycopg.connect(DSN) as conn:
        for label, query, params in writer_queries:
            plan_row = conn.execute(query, params).fetchone()
            assert plan_row is not None
            providers = _custom_scan_providers(cast(list[dict[str, Any]], plan_row[0]))
            assert "ParadeDB Aggregate Scan" not in providers, (
                f"{label} unexpectedly planned ParadeDB Aggregate Scan: {plan_row[0]}"
            )


def test_roles_sql_sets_aggregate_custom_scan_per_role(indexed_source_id: int) -> None:
    assert indexed_source_id > 0
    agg_query = (
        """SELECT pdb.agg('{"terms": {"field": "agent"}}') """
        "FROM ah.message WHERE id @@@ pdb.all()"
    )

    with psycopg.connect(DSN) as writer_conn:
        writer_guc = writer_conn.execute("SHOW paradedb.enable_aggregate_custom_scan").fetchone()
        assert writer_guc == ("off",)

    with psycopg.connect(READER_DSN) as reader_conn:
        reader_guc = reader_conn.execute("SHOW paradedb.enable_aggregate_custom_scan").fetchone()
        assert reader_guc == ("on",)

        plan_row = reader_conn.execute("EXPLAIN (FORMAT JSON) " + agg_query).fetchone()
        assert plan_row is not None
        providers = _custom_scan_providers(cast(list[dict[str, Any]], plan_row[0]))
        assert "ParadeDB Aggregate Scan" in providers

        result_row = reader_conn.execute(agg_query).fetchone()
        assert result_row is not None
        buckets = {bucket["key"]: bucket["doc_count"] for bucket in result_row[0]["buckets"]}
        assert buckets.get("claude", 0) > 0
        assert buckets.get("codex", 0) > 0

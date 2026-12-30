import json
from datetime import UTC, datetime
from unittest.mock import MagicMock, Mock, call

import psycopg
import pytest

from agent_history import mcp_server as server

TIMEOUT = "canceling statement due to statement timeout"
MATCH = {"namespace": "pi-lab", "snippet": "synthetic match", "bm25_rank": 1, "vec_rank": None}


@pytest.fixture
def search_db(monkeypatch, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('[contexts]\nlab = ["claude-other"]\n')
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(config))
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", "dbname=synthetic")

    def configure(*outcomes, vector="[1]"):
        monkeypatch.setattr(server, "query_vector", lambda query, **kwargs: vector)
        connections = []
        for outcome in outcomes:
            conn = MagicMock()
            conn.execute.return_value.fetchone.return_value = (False, "on", *(False,) * 6)
            cursor = conn.cursor.return_value.__enter__.return_value
            cursor.execute.side_effect = [None, outcome]  # SET LOCAL, then the search.
            cursor.fetchall.return_value = [MATCH]
            connections.append(conn)
        connect = Mock(side_effect=connections)
        monkeypatch.setattr(psycopg.Connection, "connect", connect)
        return connect, connections

    return configure


def test_hybrid_timeout_retries_bm25_with_identical_scope(monkeypatch, tmp_path):
    calls = []
    (tmp_path / "config.toml").touch()
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(tmp_path / "config.toml"))

    def run(sql, params):
        calls.append((sql, params))
        if len(calls) == 1:
            raise server.ToolError("query failed") from psycopg.errors.QueryCanceled(
                "canceling statement due to statement timeout"
            )
        return []

    monkeypatch.setattr(server, "_run", run)
    monkeypatch.setattr(server, "_ns", lambda ctx: (["synthetic"], ctx))
    monkeypatch.setattr(server, "query_vector", lambda query, **kwargs: "[1]")
    result = server.search_impl("query", "hybrid", None, 7, "local", "exclude")
    assert "timed out, BM25 only" in result
    (sql, params), retry = calls
    assert retry == (sql, (params[0], None, *params[2:]))


@pytest.mark.parametrize("tool", ["search", "search_summaries"])
def test_search_tools_retry_timeout(search_db, tool):
    connect, connections = search_db(psycopg.errors.QueryCanceled(TIMEOUT), None)
    query, namespaces = "synthetic query", ["pi-lab", "codex-lab"]
    options = {"automation": "exclude"} if tool == "search" else {}
    result = getattr(server, tool)(
        query,
        since="2026-01-01T00:00:00Z",
        limit=7,
        context="lab",
        namespaces=namespaces,
        **options,
    )
    header, body = result.split("\n", 1)
    assert (
        header
        == "[context=explicit namespaces=pi-lab,codex-lab hybrid search timed out, BM25 only]"
    )
    assert json.loads(body) == [MATCH]
    assert connect.call_count == 2

    first, retry = [conn.cursor.return_value.__enter__.return_value for conn in connections]
    statement, params = first.execute.call_args.args
    scope = (namespaces, datetime(2026, 1, 1, tzinfo=UTC), 7, 0.35)
    if tool == "search":
        assert "ah.hybrid_search(" in statement and "ah.conversation_classes()" in statement
        scope += ("exclude",)
    else:
        assert "ah.hybrid_search_summaries(" in statement
    assert params == (query, "[1]", *scope)
    assert retry.execute.call_args == call(statement, (query, None, *scope))
    for conn in connections:
        conn.execute.assert_called_once()  # Reader-role probe on both connections.
        assert conn.read_only is True
        conn.close.assert_called_once()


@pytest.mark.parametrize(
    ("error", "message", "vector", "attempts"),
    [
        (psycopg.errors.QueryCanceled, "canceling statement due to user request", "[1]", 1),
        (psycopg.errors.InsufficientPrivilege, "permission denied", "[1]", 1),
        (psycopg.errors.QueryCanceled, TIMEOUT, None, 1),
        (psycopg.errors.QueryCanceled, TIMEOUT, "[1]", 2),
    ],
    ids=["user-cancel", "permission-denied", "no-vector", "retry-timeout"],
)
def test_summary_search_timeout_does_not_mask_failures(search_db, error, message, vector, attempts):
    failures = [error(message) for _ in range(attempts)]
    connect, _ = search_db(*failures, vector=vector)
    with pytest.raises(server.ToolError, match=message) as failure:
        server.search_summaries("synthetic query", namespaces=["pi-lab"])
    assert failure.value.__cause__ is failures[-1]
    assert connect.call_count == attempts


def test_summary_search_retry_refuses_unsafe_role(search_db):
    connect, (_, retry) = search_db(psycopg.errors.QueryCanceled(TIMEOUT), None)
    retry.execute.return_value.fetchone.return_value = (True, "on", *(False,) * 6)
    with pytest.raises(server.UnsafeRole, match="superuser"):
        server.search_summaries("synthetic query", namespaces=["pi-lab"])
    assert connect.call_count == 2
    retry.cursor.assert_not_called()

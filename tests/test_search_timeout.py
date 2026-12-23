import psycopg

from agent_history import mcp_server as server


def test_hybrid_timeout_retries_bm25_with_identical_scope(monkeypatch, tmp_path):
    calls = []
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

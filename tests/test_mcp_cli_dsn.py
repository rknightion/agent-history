"""`agent-history --dsn ... mcp` hands the server that DSN, and only for the run."""

from __future__ import annotations

import os

import pytest

from agent_history import cli, mcp_server


@pytest.mark.parametrize(
    "options,expected",
    [(["--dsn", "dbname=chosen"], "dbname=chosen"), ([], "dbname=environment")],
)
def test_mcp_cli_dsn(monkeypatch, tmp_path, options, expected):
    config = tmp_path / "config.toml"
    config.write_text('reader_dsn = "dbname=configured"\n')
    monkeypatch.delenv("AGENT_HISTORY_CONFIG", raising=False)
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", "dbname=environment")
    monkeypatch.setenv("AGENT_HISTORY_MCP_DSN", "dbname=other")
    before = dict(os.environ)
    seen = []

    def serve():
        seen.append((mcp_server._dsn(), os.environ.get("AGENT_HISTORY_CONFIG")))
        return 0

    monkeypatch.setattr(mcp_server, "main", serve)

    assert cli.main(["--config", str(config), *options, "mcp"]) == 0
    assert seen == [(expected, str(config))]
    assert dict(os.environ) == before

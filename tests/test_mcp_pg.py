"""The read-only MCP server (agent_history.mcp_server) against a disposable ParadeDB.

Needs, as `just ci` sets them up (sql/roles.sql in a *_test database):
  AGENT_HISTORY_TEST_DSN         ah_writer: owns schema ah (the server must refuse it)
  AGENT_HISTORY_TEST_READER_DSN  ah_reader: SELECT only, default_transaction_read_only = on
  AGENT_HISTORY_TEST_ADMIN_DSN   a superuser (the server must refuse it)
The statement-timeout test takes about 30 seconds by design.
"""

from __future__ import annotations

import json
import os
import secrets
from datetime import UTC, datetime

import psycopg
import pytest
from psycopg import sql

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
READER = os.environ.get("AGENT_HISTORY_TEST_READER_DSN", "")
ADMIN = os.environ.get("AGENT_HISTORY_TEST_ADMIN_DSN", "")
pytestmark = pytest.mark.skipif(
    not (DSN and READER and "agent_history_test" in DSN),
    reason="AGENT_HISTORY_TEST_DSN and AGENT_HISTORY_TEST_READER_DSN not set",
)

pytest.importorskip("mcp")
from agent_history import load, mcp_server  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def schema():
    conn = load.connect(DSN)
    load.apply_schema(conn, force=True)
    conn.commit()
    conn.close()


@pytest.fixture
def reader(monkeypatch, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('[contexts]\nlocal = ["claude-local", "codex-local", "pi-local"]\n')
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(config))
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", READER)
    monkeypatch.delenv("AGENT_HISTORY_CONTEXT", raising=False)
    return mcp_server


def test_reader_role_is_accepted_and_header_names_the_context(reader):
    out = reader.sql_impl("SELECT count(*) AS n FROM ah.session")
    header, _, body = out.partition("\n")
    assert header == "[context=all (unscoped)]"
    assert json.loads(body)[0]["n"] >= 0


def test_writer_role_is_refused(reader, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", DSN)
    with pytest.raises(mcp_server.UnsafeRole, match="owns schema ah"):
        reader.sql_impl("SELECT 1")


@pytest.mark.skipif(not ADMIN, reason="AGENT_HISTORY_TEST_ADMIN_DSN not set")
def test_superuser_is_refused(reader, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", ADMIN)
    with pytest.raises(mcp_server.UnsafeRole, match="superuser"):
        reader.sql_impl("SELECT 1")


@pytest.mark.skipif(not ADMIN, reason="AGENT_HISTORY_TEST_ADMIN_DSN not set")
def test_server_file_role_member_is_refused(reader, monkeypatch):
    role = "mcp_probe_" + secrets.token_hex(8)
    password = secrets.token_urlsafe(24)
    with psycopg.connect(ADMIN, autocommit=True) as admin:
        try:
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)
                )
            )
            admin.execute(sql.SQL("GRANT pg_read_server_files TO {}").format(sql.Identifier(role)))
            admin.execute(
                sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(
                    sql.Identifier(role)
                )
            )
            from psycopg.conninfo import make_conninfo

            monkeypatch.setenv(
                "AGENT_HISTORY_READER_DSN", make_conninfo(ADMIN, user=role, password=password)
            )
            with pytest.raises(mcp_server.UnsafeRole, match="pg_read_server_files"):
                reader.sql_impl("SELECT 1")
        finally:
            admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def test_second_statement_is_rejected_by_the_server(reader):
    with pytest.raises(mcp_server.ToolError, match="multiple commands"):
        reader.sql_impl("SELECT 1; SELECT 2")


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO ah.meta(key, value) VALUES ('mcp_probe', 'x')",
        "SELECT * INTO t_probe_mcp FROM ah.meta",
        "SELECT lo_from_bytea(0, 'x')",
        "CREATE TABLE t_probe_mcp (x int)",
    ],
)
def test_writes_are_rejected(reader, statement):
    with pytest.raises(mcp_server.ToolError, match="read-only"):
        reader.sql_impl(statement)


def test_percent_in_like_patterns_is_literal(reader):
    out = reader.sql_impl("SELECT 'abc' LIKE '%bc' AS hit")
    assert json.loads(out.partition("\n")[2]) == [{"hit": True}]


def test_row_cap_and_cell_truncation(reader, monkeypatch):
    original_stream = psycopg.Cursor.stream
    streamed_rows = 0

    def count_stream(cursor, *args, **kwargs):
        nonlocal streamed_rows
        for row in original_stream(cursor, *args, **kwargs):
            streamed_rows += 1
            yield row

    monkeypatch.setattr(psycopg.Cursor, "stream", count_stream)
    out = reader.sql_impl("SELECT generate_series(1, 250) AS n")
    body, _, note = out.partition("\n[truncated")
    assert len(json.loads(body.partition("\n")[2])) == 200 and "showing first 200 rows" in note
    assert streamed_rows == 201
    row = json.loads(reader.sql_impl("SELECT repeat('a', 3000) AS s").partition("\n")[2])[0]
    assert len(row["s"]) < 3000 and row["s"].endswith("[truncated]")


def test_unknown_context_is_an_error(reader):
    with pytest.raises(mcp_server.ToolError, match="unknown context"):
        reader.search_impl("anything", "bm25", None, 5, "elsewhere")


def test_statement_timeout_is_per_call(reader):
    """A session-level override in one call cannot reach the next: every call gets a fresh
    connection and its own SET LOCAL statement_timeout."""
    reader.sql_impl("SELECT set_config('statement_timeout', '0', false)")
    start = datetime.now(UTC)
    with pytest.raises(mcp_server.ToolError, match="timeout"):
        reader.sql_impl("SELECT pg_sleep(35)")
    elapsed = (datetime.now(UTC) - start).total_seconds()
    assert 25 <= elapsed <= 40


@pytest.fixture
def loaded(reader, tmp_path):
    import shutil
    from pathlib import Path

    fixtures = Path(__file__).parent / "fixtures"
    shutil.copytree(fixtures / "claude" / "projects", tmp_path / "claude-home" / "projects")
    shutil.copytree(fixtures / "pi", tmp_path / "pi-home")
    conn = load.connect(DSN)
    conn.execute(
        "TRUNCATE " + ", ".join(f"ah.{t}" for t in load.DATA_TABLES) + " RESTART IDENTITY CASCADE"
    )
    conn.commit()
    sources = {"claude-local": tmp_path / "claude-home", "pi-local": tmp_path / "pi-home"}
    assert (
        load.refresh(conn, None, None, sources=sources, textfile=None, log=lambda *_: None).errors
        == 0
    )
    load.create_post_load_indexes(conn)
    conn.close()
    return reader


def test_search_and_session_stay_inside_the_context(loaded, tmp_path, monkeypatch):
    config = tmp_path / "scoped.toml"
    config.write_text('[contexts]\nclaude = ["claude-local"]\npi = ["pi-local"]\n')
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(config))
    hits = json.loads(loaded.search_impl("repository", "bm25", None, 20, "pi").partition("\n")[2])
    assert hits and {h["namespace"] for h in hits} == {"pi-local"}
    claude_hits = json.loads(
        loaded.search_impl("repository", "bm25", None, 20, "claude").partition("\n")[2]
    )
    assert all(h["namespace"] == "claude-local" for h in claude_hits)
    root = "01900000-0000-7000-8000-00000000a001"
    assert "resp_root" not in loaded.session_impl(root, "", "pi")  # a timeline, not raw calls
    with pytest.raises(mcp_server.ToolError, match="no session"):
        loaded.session_impl(root, "", "claude")
    rows = json.loads(loaded.efficiency_impl(root, "", True, "pi").partition("\n")[2])
    assert [r["trigger"] for r in rows][:2] == ["user", "status"]
    # A context without the pi namespace finds nothing; naming it explicitly reaches the root.
    assert json.loads(loaded.efficiency_impl(root, "", False, "claude").partition("\n")[2]) == []
    explicit = mcp_server.efficiency(root, "", False, "claude", namespaces=["pi-local"])
    assert explicit.startswith("[context=explicit namespaces=pi-local]")
    assert [r["role"] for r in json.loads(explicit.partition("\n")[2])] == ["root"]


UNSCOPED = "[context=all (unscoped)]"
SCOPED = "[context=local namespaces=claude-local,codex-local,pi-local]"


def test_headers_say_when_no_context_filter_was_applied(loaded):
    sha = "abc1234def567"
    uid = "11111111-1111-4111-8111-111111111111"
    for out in (
        loaded.why_impl(sha),
        loaded.touched_impl("%"),
        loaded.loops_impl(5),
        loaded.session_impl(uid, ""),
        loaded.task_impl("synthetic-task"),
        loaded.sql_impl("SELECT 1 AS n"),
        loaded.schema_impl("session"),
    ):
        assert out.partition("\n")[0] == UNSCOPED
    for out in (
        loaded.why_impl(sha, "local"),
        loaded.touched_impl("%", "local"),
        loaded.loops_impl(5, "local"),
        loaded.session_impl(uid, "", "local"),
    ):
        assert out.partition("\n")[0] == SCOPED
    rows = json.loads(loaded.why_impl(sha).partition("\n")[2])
    expected = loaded._run("SELECT * FROM ah.why(%s)", (sha,))
    assert rows and rows == json.loads(json.dumps(expected, default=str))


@pytest.mark.parametrize(
    "command", [["efficiency"], ["bm25-search", "repository"]], ids=["efficiency", "bm25-search"]
)
def test_global_format_json_matches_the_json_flag(loaded, capsys, command):
    from agent_history import cli

    assert cli.main([*command, "--context", "local", "--json"]) == 0
    flag = capsys.readouterr().out
    assert cli.main(["--format", "json", *command, "--context", "local"]) == 0
    assert capsys.readouterr().out == flag
    assert json.loads(flag)


def test_efficiency_summary_bounds_recent_sessions_and_preserves_single_session(loaded, capsys):
    from datetime import timedelta

    from agent_history import cli

    with load.connect(DSN) as conn:
        sessions = conn.execute(
            "SELECT s.id, s.namespace, s.session_uid, s.agent_id "
            "FROM ah.session s JOIN ah.session_rollup r ON r.session_id = s.id "
            "WHERE s.namespace = ANY(%s) AND NOT s.is_stub AND COALESCE(r.llm_calls, 0) > 0 "
            "ORDER BY s.id",
            (["claude-local", "codex-local", "pi-local"],),
        ).fetchall()
        assert len(sessions) >= 3
        oversized = sessions[0]
        covered = sessions[1:]
        base_ts = datetime(2026, 6, 1, 10, 15, 0, tzinfo=UTC)
        conn.execute(
            "UPDATE ah.session SET last_event_at = %s WHERE id = %s",
            (base_ts + timedelta(days=len(covered) + 1), oversized[0]),
        )
        conn.execute(
            "UPDATE ah.session_rollup SET tool_calls = 100000 WHERE session_id = %s",
            (oversized[0],),
        )
        for offset, row in enumerate(covered):
            conn.execute(
                "UPDATE ah.session SET last_event_at = %s WHERE id = %s",
                (base_ts + timedelta(hours=offset), row[0]),
            )
            conn.execute(
                "UPDATE ah.session_rollup SET tool_calls = 5 WHERE session_id = %s",
                (row[0],),
            )
        conn.commit()

    oldest_iso = "2026-06-01T10:15:00Z"
    single_expected = loaded._run(
        "SELECT * FROM ah.efficiency(%s, %s, %s)",
        ([oversized[1]], oversized[2], oversized[3]),
    )

    out = loaded.efficiency_impl(None, None, False, "local")
    header, _, body = out.partition("\n")
    rows = json.loads(body)

    returned_keys = {(r["session_uid"], r["agent_id"]) for r in rows}
    assert (oversized[2], oversized[3]) not in returned_keys
    assert len(rows) == len(covered)
    for row in rows:
        exact = loaded._run(
            "SELECT * FROM ah.efficiency(%s, %s, %s)",
            ([row["namespace"]], row["session_uid"], row["agent_id"]),
        )
        assert [row] == json.loads(json.dumps(exact, default=str))

    assert f"recent {len(covered)} sessions" in header
    assert oldest_iso in header
    assert "1 oversized session skipped" in header
    assert "session_uid" in header

    single_out = loaded.efficiency_impl(oversized[2], oversized[3], False, "local")
    single_header, _, single_body = single_out.partition("\n")
    assert single_header == SCOPED
    assert json.loads(single_body) == json.loads(json.dumps(single_expected, default=str))

    assert cli.main(["efficiency", "--context", "local", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == rows
    assert f"recent {len(covered)} sessions" in captured.err
    assert oldest_iso in captured.err
    assert "1 oversized session skipped" in captured.err
    assert "--session" in captured.err

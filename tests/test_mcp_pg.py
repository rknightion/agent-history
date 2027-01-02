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
        loaded.task_impl("synthetic-task"),
        loaded.sql_impl("SELECT 1 AS n"),
        loaded.schema_impl("session"),
    ):
        assert out.partition("\n")[0] == UNSCOPED
    for out in (
        loaded.why_impl(sha, "local"),
        loaded.touched_impl("%", "local"),
        loaded.loops_impl(5, "local"),
    ):
        assert out.partition("\n")[0] == SCOPED
    unscoped_session = loaded.session_impl(uid, "")
    unscoped_header, _, unscoped_body = unscoped_session.partition("\n")
    unscoped_n = len(json.loads(unscoped_body))
    assert unscoped_n > 0
    assert unscoped_header == f"[context=all (unscoped) rows 1-{unscoped_n} of {unscoped_n}]"
    scoped_session = loaded.session_impl(uid, "", "local")
    scoped_header, _, scoped_body = scoped_session.partition("\n")
    assert len(json.loads(scoped_body)) == unscoped_n
    assert (
        scoped_header
        == f"[context=local namespaces=claude-local,codex-local,pi-local rows 1-{unscoped_n} of {unscoped_n}]"
    )
    rows = json.loads(loaded.why_impl(sha).partition("\n")[2])
    expected = loaded._run("SELECT * FROM ah.why(%s)", (sha,))
    assert rows and rows == json.loads(json.dumps(expected, default=str))


def test_loops_finds_context_loops_older_than_the_newest_hundred(reader):
    """One loop a minute: 1 to 3 are in the context, 4 has no namespace, 5 to 110 are elsewhere."""
    with load.connect(DSN) as conn:
        conn.execute(
            "TRUNCATE "
            + ", ".join(f"ah.{t}" for t in load.DATA_TABLES)
            + " RESTART IDENTITY CASCADE"
        )
        conn.execute(
            "INSERT INTO ah.session (agent, session_uid, is_stub, namespace) "
            "SELECT 'claude', 'loop-root-' || n, false, CASE WHEN n <= 3 THEN 'claude-local' "
            "WHEN n > 4 THEN 'claude-elsewhere' END FROM generate_series(1, 110) n"
        )
        conn.execute(
            "INSERT INTO ah.loop_run (launch_uid, root_session_id, launch_ts) "
            "SELECT session_uid, id, %s::timestamptz + id * interval '1 minute' FROM ah.session",
            (datetime(2026, 7, 1, tzinfo=UTC),),
        )

    def roots(*args):
        body = reader.loops_impl(*args).partition("\n")[2]
        return [int(r["root_session_uid"].removeprefix("loop-root-")) for r in json.loads(body)]

    assert roots(20) == list(range(110, 90, -1))  # no context: the newest loops of every namespace
    assert roots(20, "local") == [4, 3, 2, 1]
    assert roots(2, "local") == [4, 3]


@pytest.fixture
def scoped_activity(reader):
    """One session a minute: 1 to 3 are in the context, 4 has no namespace, 5 to 210 are elsewhere.

    Each edits one file and records the same commit, so the context's rows are always the oldest."""
    at = datetime(2026, 7, 1, tzinfo=UTC)
    with load.connect(DSN) as conn:
        conn.execute(
            "TRUNCATE "
            + ", ".join(f"ah.{t}" for t in load.DATA_TABLES)
            + " RESTART IDENTITY CASCADE"
        )
        conn.execute(
            "INSERT INTO ah.session (agent, session_uid, is_stub, namespace) "
            "SELECT 'claude', 'scoped-' || n, false, CASE WHEN n <= 3 THEN 'claude-local' "
            "WHEN n > 4 THEN 'claude-elsewhere' END FROM generate_series(1, 210) n"
        )
        conn.execute(
            "INSERT INTO ah.artifact (agent, event_uid, session_id, ts, kind, action, path, evidence_type, "
            "source_id, byte_offset) SELECT 'claude', session_uid, id, %s::timestamptz + id * interval '1 minute', "
            "'file', 'edited', '/synthetic/project/shared.py', 'tool', 0, 0 FROM ah.session",
            (at,),
        )
        conn.execute(
            "INSERT INTO ah.git_event (agent, event_uid, session_id, ts, op, sha_short, evidence, source_id, "
            "byte_offset) SELECT 'claude', session_uid, id, %s::timestamptz + id * interval '1 minute', "
            "'commit', 'abcdef1', 'tool', 0, 0 FROM ah.session",
            (at,),
        )
    return reader


def _scoped_sessions(out):
    rows = json.loads(out.partition("\n")[2])
    return [int(r["session_uid"].removeprefix("scoped-")) for r in rows]


def test_touched_finds_context_touches_older_than_the_newest_two_hundred(scoped_activity):
    touched = scoped_activity.touched_impl
    assert _scoped_sessions(touched("%/shared.py")) == list(range(210, 160, -1))
    assert _scoped_sessions(touched("%/shared.py", "local")) == [4, 3, 2, 1]
    assert _scoped_sessions(touched("%/other.py", "local")) == []


def test_why_finds_context_commits_older_than_the_newest_twenty(scoped_activity):
    why = scoped_activity.why_impl
    assert sorted(_scoped_sessions(why("abcdef1"))) == list(range(191, 211))
    assert sorted(_scoped_sessions(why("abcdef1", "local"))) == [1, 2, 3, 4]


def test_why_keeps_its_context_on_a_catalogue_that_is_not_upgraded(reader):
    """An older catalogue has only ah.why(text), which takes no namespaces."""
    with load.connect(DSN) as conn:
        try:
            conn.execute("DROP FUNCTION IF EXISTS ah.why(text), ah.why(text, text[])")
            conn.execute(
                "CREATE FUNCTION ah.why(sha_prefix text) RETURNS TABLE (kind text, namespace text) LANGUAGE sql "
                "AS $$ VALUES ('agent_commit', 'claude-local'), ('agent_commit', 'claude-elsewhere'), "
                "('git_commit', NULL) $$"
            )
            conn.commit()
            rows = json.loads(reader.why_impl("abcdef1", "local").partition("\n")[2])
            assert rows == [
                {"kind": "agent_commit", "namespace": "claude-local"},
                {"kind": "git_commit", "namespace": None},
            ]
        finally:
            conn.rollback()
            load.apply_schema(conn, force=True)
            conn.commit()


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


@pytest.fixture
def long_timeline_session(reader, tmp_path, monkeypatch):
    from datetime import timedelta

    uid = "22222222-2222-4222-8222-222222222222"
    base_ts = datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)
    expected_tags: list[dict[str, str | None]] = []
    expected_timed: list[tuple[datetime, str, str]] = []

    config = tmp_path / "paging.toml"
    config.write_text('[contexts]\nclaude = ["claude-local"]\npi = ["pi-local"]\n')
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(config))

    with load.connect(DSN) as conn:
        conn.execute(
            "TRUNCATE "
            + ", ".join(f"ah.{t}" for t in (*load.DATA_TABLES, "session_manual_tag"))
            + " RESTART IDENTITY CASCADE"
        )
        source_row = conn.execute(
            "INSERT INTO ah.source_file "
            "(rel_path, namespace, agent, profile, file_role, tier, status) "
            "VALUES ('paging/session.jsonl', 'pi-local', 'pi', 'local', 'main', 'hot', 'indexed') "
            "RETURNING id"
        ).fetchone()
        assert source_row is not None
        source_id = source_row[0]
        session_row = conn.execute(
            "INSERT INTO ah.session "
            "(agent, session_uid, agent_id, is_stub, namespace, profile) "
            "VALUES ('pi', %s, '', false, 'pi-local', 'local') RETURNING id",
            (uid,),
        ).fetchone()
        assert session_row is not None
        session_id = session_row[0]

        for tag in ("beta:paging", "alpha:paging"):
            conn.execute(
                "INSERT INTO ah.session_manual_tag (agent, session_uid, agent_id, tag) "
                "VALUES ('pi', %s, '', %s)",
                (uid, tag),
            )
            expected_tags.append({"ts": None, "kind": "tag", "detail": f"{tag} manual"})

        # Build 450 timed rows (452 total with tags): include equal-timestamp clusters that
        # straddle both the 150-row and 300-row page boundaries so unstable ordering fails.
        for idx in range(450):
            if 144 <= idx < 160:
                ts = base_ts + timedelta(seconds=150)
            elif 294 <= idx < 310:
                ts = base_ts + timedelta(seconds=300)
            else:
                ts = base_ts + timedelta(seconds=idx)

            slot = idx % 9
            if slot == 0:
                text = f"prompt-{idx:03d}"
                conn.execute(
                    "INSERT INTO ah.message "
                    "(agent, event_uid, session_id, namespace, profile, ts, role, message_class, "
                    "text, content_sha256, source_id, byte_offset, byte_length) "
                    "VALUES ('pi', %s, %s, 'pi-local', 'local', %s, 'user', 'human_prompt', "
                    "%s, %s, %s, %s, %s)",
                    (f"ev-{idx}", session_id, ts, text, f"sha-{idx}", source_id, idx * 10, 10),
                )
                expected_timed.append((ts, "human_prompt", text))
            elif slot in (1, 2, 3):
                text = f"reply-{idx:03d}"
                conn.execute(
                    "INSERT INTO ah.message "
                    "(agent, event_uid, session_id, namespace, profile, ts, role, message_class, "
                    "text, content_sha256, source_id, byte_offset, byte_length) "
                    "VALUES ('pi', %s, %s, 'pi-local', 'local', %s, 'assistant', 'assistant_text', "
                    "%s, %s, %s, %s, %s)",
                    (f"ev-{idx}", session_id, ts, text, f"sha-{idx}", source_id, idx * 10, 10),
                )
                expected_timed.append((ts, "assistant_text", text))
            elif slot in (4, 5, 6, 7):
                tool_name = f"tool_{idx:03d}"
                conn.execute(
                    "INSERT INTO ah.tool_call "
                    "(agent, call_uid, session_id, tool_name, started_at, duration_ms, outcome, "
                    "source_id, byte_offset) "
                    "VALUES ('pi', %s, %s, %s, %s, %s, 'ok', %s, %s)",
                    (f"call-{idx}", session_id, tool_name, ts, idx, source_id, idx * 10),
                )
                expected_timed.append((ts, "tool", f"{tool_name} ok {idx}ms"))
            else:
                conn.execute(
                    "INSERT INTO ah.turn "
                    "(session_id, turn_key, origin, started_at, duration_ms, status, model, source_id) "
                    "VALUES (%s, %s, 'user', %s, %s, 'completed', %s, %s)",
                    (session_id, f"turn-{idx}", ts, idx, f"model-{idx:03d}", source_id),
                )
                expected_timed.append((ts, "turn", f"user model-{idx:03d} completed {idx}ms"))
        conn.commit()

    expected_tags.sort(key=lambda r: str(r["detail"]))
    expected_timed.sort(key=lambda r: (r[0], r[1], r[2]))
    expected = expected_tags + [
        {"ts": str(ts), "kind": kind, "detail": detail} for ts, kind, detail in expected_timed
    ]
    return uid, expected


def test_session_timeline_paging_and_header_across_pages(long_timeline_session):
    uid, expected = long_timeline_session
    total = len(expected)
    assert total == 452

    # AC5: With no new arguments, the first 300 rows are returned with range and total in the header.
    default_out = mcp_server.session(uid)
    default_header, _, default_body = default_out.partition("\n")
    assert default_header == f"[context=all (unscoped) rows 1-300 of {total}]"
    assert json.loads(default_body) == expected[:300]

    # AC1 + AC2: Successive offsets walk every row once with no gap or duplicate across >400 rows.
    collected: list[dict[str, str | None]] = []
    for offset, expected_range in (
        (0, f"rows 1-150 of {total}"),
        (150, f"rows 151-300 of {total}"),
        (300, f"rows 301-450 of {total}"),
        (450, f"rows 451-{total} of {total}"),
    ):
        out = mcp_server.session(uid, "", offset=offset, limit=150)
        header, _, body = out.partition("\n")
        assert header == f"[context=all (unscoped) {expected_range}]"
        collected.extend(json.loads(body))
    assert collected == expected

    # Limit above 300 is capped at 300; offset past the end reports 0 rows with the real total.
    capped_out = mcp_server.session(uid, "", offset=0, limit=500)
    capped_header, _, capped_body = capped_out.partition("\n")
    assert capped_header == f"[context=all (unscoped) rows 1-300 of {total}]"
    assert json.loads(capped_body) == expected[:300]

    past_out = mcp_server.session(uid, "", offset=total + 10, limit=50)
    past_header, _, past_body = past_out.partition("\n")
    assert past_header == f"[context=all (unscoped) rows 0 of {total}]"
    assert json.loads(past_body) == []


def test_session_timeline_paging_kinds_filter_and_context_guard(long_timeline_session):
    uid, expected = long_timeline_session
    expected_human = [r for r in expected if r["kind"] == "human_prompt"]
    assert len(expected_human) == 50

    # AC3: kinds=["human_prompt"] returns only matching rows with the filtered total in the header.
    filtered_out = mcp_server.session(uid, "", kinds=["human_prompt"])
    filtered_header, _, filtered_body = filtered_out.partition("\n")
    assert (
        filtered_header
        == f"[context=all (unscoped) rows 1-{len(expected_human)} of {len(expected_human)}]"
    )
    assert json.loads(filtered_body) == expected_human

    paged_filtered = mcp_server.session(uid, "", offset=20, limit=15, kinds=["human_prompt"])
    pf_header, _, pf_body = paged_filtered.partition("\n")
    assert pf_header == f"[context=all (unscoped) rows 21-35 of {len(expected_human)}]"
    assert json.loads(pf_body) == expected_human[20:35]

    # AC4: Context check still rejects a session outside the context and allows its own context.
    with pytest.raises(mcp_server.ToolError, match="no session"):
        mcp_server.session(uid, "", context="claude", offset=0, limit=50, kinds=["human_prompt"])

    scoped_out = mcp_server.session(uid, "", context="pi", offset=300, limit=200)
    scoped_header, _, scoped_body = scoped_out.partition("\n")
    assert (
        scoped_header
        == f"[context=pi namespaces=pi-local rows 301-{len(expected)} of {len(expected)}]"
    )
    assert json.loads(scoped_body) == expected[300:]

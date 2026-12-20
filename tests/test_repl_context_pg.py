"""PostgreSQL integration tests for REPL action context, permission_log migration 083, and backfill."""

from __future__ import annotations

import json
import os
import time

import pytest

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
ADMIN_DSN = os.environ.get("AGENT_HISTORY_TEST_ADMIN_DSN", "")
READER_DSN = os.environ.get("AGENT_HISTORY_TEST_READER_DSN", "")
pytestmark = pytest.mark.skipif(
    not all("agent_history_test" in dsn for dsn in (DSN, ADMIN_DSN, READER_DSN)),
    reason="disposable AGENT_HISTORY_TEST_* DSNs not set",
)

psycopg = pytest.importorskip("psycopg")
from psycopg import conninfo, sql  # noqa: E402

from agent_history import collect_git, load  # noqa: E402


@pytest.fixture(scope="module")
def conn():
    connection = load.connect(DSN)
    load.apply_schema(connection, force=True)
    connection.commit()
    yield connection
    connection.close()


@pytest.fixture
def clean(conn):
    conn.execute(
        "TRUNCATE ah.permission_log, "
        + ", ".join(f"ah.{t}" for t in load.DATA_TABLES)
        + " RESTART IDENTITY CASCADE"
    )
    conn.commit()
    return conn


@pytest.fixture
def ingest_role(clean):
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute("DROP OWNED BY ah_ingest") if admin.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = 'ah_ingest'"
        ).fetchone() else None
        admin.execute("DROP ROLE IF EXISTS ah_ingest")
        admin.execute("CREATE ROLE ah_ingest LOGIN")
        admin.execute("GRANT USAGE ON SCHEMA ah TO ah_ingest")
        admin.execute("GRANT SELECT, INSERT, UPDATE ON ah.permission_log TO ah_ingest")
        password = conninfo.conninfo_to_dict(ADMIN_DSN).get("password")
        if password:
            admin.execute(sql.SQL("ALTER ROLE ah_ingest PASSWORD {}").format(sql.Literal(password)))
    yield conninfo.make_conninfo(ADMIN_DSN, user="ah_ingest")
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute("DROP OWNED BY ah_ingest")
        admin.execute("DROP ROLE IF EXISTS ah_ingest")


def test_migration_083_and_permission_log_ingest_upsert_backfill(clean, ingest_role, tmp_path):
    cols = {
        r[0]
        for r in clean.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'ah' AND table_name = 'permission_log'"
        ).fetchall()
    }
    assert {"description", "agent_type", "session_uid", "inner_tools", "cmd_verbs"} <= cols
    assert clean.execute(
        "SELECT has_table_privilege('ah_reader', 'ah.permission_log', 'SELECT'), "
        "has_table_privilege('ah_reader', 'ah.permission_log', 'INSERT')"
    ).fetchone() == (True, False)

    gh_tok = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz012345"
    home = tmp_path / ".claude"
    (home / "logs").mkdir(parents=True)
    raw_line = json.dumps(
        {
            "ts": "2026-12-01T10:00:00Z",
            "tool": "REPL",
            "session": "sess-perm-1",
            "mode": "auto",
            "subagent": True,
            "agent_type": "worker",
            "description": f"Run git status using {gh_tok}",
            "target": 'await tools.Read({file_path: "a.py"}); await tools.Bash({command: "git status"});',
        }
    )
    (home / "logs" / "permission-denied.jsonl").write_text(raw_line + "\n")
    rows = collect_git.permission_rows(home)
    assert len(rows) == 1
    line_hash = rows[0]["line_hash"]

    # Simulate a pre-migration row where the new columns are NULL.
    clean.execute(
        "INSERT INTO ah.permission_log (machine, home, namespace, ts, line_hash, tool_name, cmd_verb, reason, is_subagent) "
        "VALUES ('mac-test', '~/.claude', 'claude-local', '2026-12-01T10:00:00Z', %s, 'REPL', NULL, 'classifier:auto', true)",
        (line_hash,),
    )
    clean.commit()

    writer = collect_git.connect(ingest_role)
    try:
        collector = collect_git.Collector(writer, False, time.monotonic() + 30)
        perms = [
            dict(r, machine="mac-test", home="~/.claude", namespace="claude-local") for r in rows
        ]
        collector.write(
            "permission_log", collect_git.PERM_COLS, ["machine", "home", "line_hash"], perms
        )
        assert collector.counts["permission_log"]["updated"] == 1
    finally:
        writer.close()

    got = clean.execute(
        "SELECT cmd_verb, description, agent_type, session_uid, inner_tools, cmd_verbs "
        "FROM ah.permission_log WHERE line_hash = %s",
        (line_hash,),
    ).fetchone()
    assert got == (
        "git",
        "Run git status using [REDACTED]",
        "worker",
        "sess-perm-1",
        ["Read", "Bash"],
        ["git"],
    )


def test_parse_claude_repl_meta_and_analytics_queries(clean, tmp_path):
    gh_tok = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz012345"
    sid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    hot = tmp_path / "hot"
    cold = tmp_path / "cold"
    cold.mkdir()
    proj = hot / "claude-local" / "projects" / "demo"
    proj.mkdir(parents=True)
    base = {"sessionId": sid, "isSidechain": False, "userType": "external", "entrypoint": "cli"}
    records = [
        {
            **base,
            "type": "assistant",
            "uuid": "r1",
            "timestamp": "2026-12-10T10:00:00Z",
            "message": {
                "id": "m1",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_repl_deny",
                        "name": "REPL",
                        "input": {
                            "code": 'await tools.Bash({command: "git push origin main"});',
                            "description": f"Push branch with {gh_tok}",
                        },
                    }
                ],
            },
        },
        {
            **base,
            "type": "user",
            "uuid": "r2",
            "timestamp": "2026-12-10T10:00:05Z",
            "toolDenialKind": "auto-mode",
            "permissionDecision": {
                "decision": "deny",
                "source": "classifier",
                "reasonType": "push",
            },
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_repl_deny",
                        "content": "Denied",
                        "is_error": True,
                    }
                ],
            },
        },
        {
            **base,
            "type": "assistant",
            "uuid": "r3",
            "timestamp": "2026-12-10T10:01:00Z",
            "message": {
                "id": "m2",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_repl_ok",
                        "name": "REPL",
                        "input": {
                            "code": 'await tools.Bash({command: "git push origin main"});',
                            "description": "Retry push",
                        },
                    }
                ],
            },
        },
        {
            **base,
            "type": "user",
            "uuid": "r4",
            "timestamp": "2026-12-10T10:01:05Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_repl_ok",
                        "content": "ok",
                        "is_error": False,
                    }
                ],
            },
        },
    ]
    (proj / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    assert stats.errors == 0

    meta, outcome, denial_kind = clean.execute(
        "SELECT meta, outcome, denial_kind FROM ah.tool_call WHERE call_uid = 'toolu_repl_deny'"
    ).fetchone()
    assert outcome == "denied" and denial_kind == "auto-mode"
    assert meta["inner_tools"] == ["Bash"]
    assert meta["cmd_verbs"] == ["git"]
    assert meta["cmd_verb"] == "git"
    assert meta["description"] == "Push branch with [REDACTED]"
    assert meta["permission_decision"] == "deny"
    assert meta["permission_reason"] == "push"

    # tool_io stays unredacted
    input_text = clean.execute(
        "SELECT input_text FROM ah.tool_io WHERE io_uid = 'toolu_repl_deny' AND kind = 'call'"
    ).fetchone()[0]
    assert gh_tok in input_text

    # Seed a permission_log REPL row too and query ah.denials and ah.permission_candidates
    clean.execute(
        "INSERT INTO ah.permission_log "
        "(machine, home, namespace, ts, line_hash, tool_name, cmd_verb, reason, is_subagent, "
        "description, agent_type, session_uid, inner_tools, cmd_verbs) "
        "VALUES ('mac-test', '~/.claude', 'claude-local', '2026-12-10T10:02:00Z', 'h_repl', 'REPL', "
        "'pytest', 'classifier:auto', false, 'Run tests', 'general-purpose', 's1', ARRAY['Bash'], ARRAY['pytest'])"
    )
    clean.commit()

    denials = clean.execute(
        "SELECT source, category, tool_name, cmd_verb FROM ah.denials('2026-12-01T00:00:00Z', ARRAY['claude-local'])"
    ).fetchall()
    assert ("transcript", "auto-mode", "REPL", "git") in denials
    assert ("permission_log", "prompt-log", "REPL", "pytest") in denials

    candidates = clean.execute(
        "SELECT source, tool_name, cmd_verb, denials, retried_ok "
        "FROM ah.permission_candidates('2026-12-01T00:00:00Z', ARRAY['claude-local'])"
    ).fetchall()
    assert ("transcript", "REPL", "git", 1, 1) in candidates
    assert ("permission_log", "REPL", "pytest", 1, None) in candidates


def test_post_passes_one_off_backfills_retained_denied_repl_calls(clean):
    gh_tok = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz012345"
    clean.execute("DELETE FROM ah.meta WHERE key = 'repl_context_backfill_v1'")
    sess_id = clean.execute(
        "INSERT INTO ah.session (agent, session_uid, agent_id, namespace, machine, first_event_at, last_event_at) "
        "VALUES ('claude', 'sess-backfill', '', 'claude-local', 'mac-test', now(), now()) RETURNING id"
    ).fetchone()[0]
    raw_denied = json.dumps(
        {
            "code": 'await tools.Read({file_path: "f.py"}); await tools.Bash({command: "FOO=1 pytest -q"});',
            "description": f"Check with {gh_tok}",
        }
    )
    raw_ok = json.dumps({"code": 'await tools.Bash({command: "ls"});', "description": "Ok call"})
    clean.execute(
        "INSERT INTO ah.tool_call (agent, call_uid, session_id, tool_name, outcome, denial_kind, source_id, byte_offset, meta) VALUES "
        "('claude', 'c_denied', %s, 'REPL', 'denied', 'auto-mode', 0, 10, '{\"permission_reason\": \"auto-mode\"}'::jsonb), "
        "('claude', 'c_ok', %s, 'REPL', 'ok', NULL, 0, 20, NULL)",
        (sess_id, sess_id),
    )
    clean.execute(
        "INSERT INTO ah.tool_io (agent, io_uid, session_id, namespace, profile, ts, source_id, byte_offset, kind, tool_name, call_uid, input_text) VALUES "
        "('claude', 'c_denied', %s, 'claude-local', 'local', now(), 0, 10, 'call', 'REPL', 'c_denied', %s), "
        "('claude', 'c_ok', %s, 'claude-local', 'local', now(), 0, 20, 'call', 'REPL', 'c_ok', %s)",
        (sess_id, raw_denied, sess_id, raw_ok),
    )
    clean.execute(
        "INSERT INTO ah.meta (key, value) VALUES ('repl_context_backfill_v1', 'seed') "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
    )
    clean.commit()
    load.post_passes(clean)  # Drain queues so the next pass truly starts with 0 dirty sessions.
    clean.execute(
        'UPDATE ah.tool_call SET meta = \'{"permission_reason": "auto-mode"}\'::jsonb '
        "WHERE call_uid = 'c_denied'"
    )
    clean.execute("UPDATE ah.tool_call SET meta = NULL WHERE call_uid = 'c_ok'")
    clean.execute("DELETE FROM ah.meta WHERE key = 'repl_context_backfill_v1'")
    clean.commit()

    # Even with zero dirty sessions, the one-off backfill runs once and marks ah.meta.
    res = load.post_passes(clean)
    assert res["dirty_sessions"] == 0
    assert res["repl_context_backfill"] == 1
    assert (
        clean.execute("SELECT value FROM ah.meta WHERE key = 'repl_context_backfill_v1'").fetchone()
        is not None
    )

    denied_meta = clean.execute(
        "SELECT meta FROM ah.tool_call WHERE call_uid = 'c_denied'"
    ).fetchone()[0]
    assert denied_meta == {
        "inner_tools": ["Read", "Bash"],
        "cmd_verbs": ["pytest"],
        "cmd_verb": "pytest",
        "description": "Check with [REDACTED]",
        "permission_reason": "auto-mode",
    }
    # Non-denied call and unredacted ah.tool_io stay untouched.
    assert (
        clean.execute("SELECT meta FROM ah.tool_call WHERE call_uid = 'c_ok'").fetchone()[0] is None
    )
    assert (
        clean.execute(
            "SELECT input_text FROM ah.tool_io WHERE io_uid = 'c_denied' AND kind = 'call'"
        ).fetchone()[0]
        == raw_denied
    )

    # Subsequent post_passes skips re-scanning (gated by ah.meta).
    clean.execute(
        "UPDATE ah.tool_call SET meta = '{\"permission_reason\": \"sentinel\"}'::jsonb WHERE call_uid = 'c_denied'"
    )
    clean.commit()
    res2 = load.post_passes(clean)
    assert res2["repl_context_backfill"] == 0
    assert clean.execute("SELECT meta FROM ah.tool_call WHERE call_uid = 'c_denied'").fetchone()[
        0
    ] == {"permission_reason": "sentinel"}


def test_nul_and_surrogates_in_permission_log_and_backfill_pg(clean, ingest_role, tmp_path):
    # 1. collect_git permission_log ingestion with JSON-encoded NUL and lone surrogate.
    home = tmp_path / ".claude"
    (home / "logs").mkdir(parents=True)
    raw_line = (
        '{"ts":"2026-12-01T10:05:00Z","tool":"REPL","session":"sess-nul-1","mode":"auto\\u0000\\ud800",'
        '"subagent":false,"agent_type":"worker",'
        '"description":"Check \\u0000 status \\ud800 safely",'
        '"target":"await tools.Bash({command: \\"git status\\"});"}'
    )
    (home / "logs" / "permission-denied.jsonl").write_text(raw_line + "\n")
    rows = collect_git.permission_rows(home)
    assert len(rows) == 1
    line_hash = rows[0]["line_hash"]

    writer = collect_git.connect(ingest_role)
    try:
        collector = collect_git.Collector(writer, False, time.monotonic() + 30)
        perms = [
            dict(r, machine="mac-test", home="~/.claude", namespace="claude-local") for r in rows
        ]
        collector.write(
            "permission_log", collect_git.PERM_COLS, ["machine", "home", "line_hash"], perms
        )
        assert collector.counts["permission_log"]["inserted"] == 1
    finally:
        writer.close()

    got = clean.execute(
        "SELECT description, inner_tools, cmd_verbs FROM ah.permission_log WHERE line_hash = %s",
        (line_hash,),
    ).fetchone()
    assert got == ("Check status safely", ["Bash"], ["git"])

    # 2. _backfill_repl_context when input_text JSON decodes to NUL and lone surrogates.
    sess_id = clean.execute(
        "INSERT INTO ah.session (agent, session_uid, agent_id, namespace, machine, first_event_at, last_event_at) "
        "VALUES ('claude', 'sess-nul-bf', '', 'claude-local', 'mac-test', now(), now()) RETURNING id"
    ).fetchone()[0]
    raw_input = (
        '{"code":"await tools.Bash({command: \\"pytest -q\\"});",'
        '"description":"Run \\u0000 tests \\ud800 cleanly"}'
    )
    clean.execute(
        "INSERT INTO ah.tool_call (agent, call_uid, session_id, tool_name, outcome, denial_kind, source_id, byte_offset, meta) "
        "VALUES ('claude', 'c_nul_bf', %s, 'REPL', 'denied', 'auto-mode', 0, 10, NULL)",
        (sess_id,),
    )
    clean.execute(
        "INSERT INTO ah.tool_io (agent, io_uid, session_id, namespace, profile, ts, source_id, byte_offset, kind, tool_name, call_uid, input_text) "
        "VALUES ('claude', 'c_nul_bf', %s, 'claude-local', 'local', now(), 0, 10, 'call', 'REPL', 'c_nul_bf', %s)",
        (sess_id, raw_input),
    )
    clean.execute("DELETE FROM ah.meta WHERE key = 'repl_context_backfill_v1'")
    clean.commit()

    res = load.post_passes(clean)
    assert res["repl_context_backfill"] == 1
    assert (
        clean.execute("SELECT value FROM ah.meta WHERE key = 'repl_context_backfill_v1'").fetchone()
        is not None
    )
    meta = clean.execute("SELECT meta FROM ah.tool_call WHERE call_uid = 'c_nul_bf'").fetchone()[0]
    assert meta == {
        "inner_tools": ["Bash"],
        "cmd_verbs": ["pytest"],
        "cmd_verb": "pytest",
        "description": "Run tests cleanly",
    }


def test_backfill_repl_context_batches_and_skips_complete_meta(clean):
    sess_id = clean.execute(
        "INSERT INTO ah.session (agent, session_uid, agent_id, namespace, machine, first_event_at, last_event_at) "
        "VALUES ('claude', 'sess-batch-bf', '', 'claude-local', 'mac-test', now(), now()) RETURNING id"
    ).fetchone()[0]
    raw_inp = json.dumps(
        {
            "code": 'await tools.Bash({command: "pytest -q"});',
            "description": "Batch check",
        }
    )
    # 1 already-complete row + 210 rows needing backfill (> 200 batch boundary).
    complete_meta = json.dumps(
        {
            "inner_tools": ["Bash"],
            "cmd_verbs": ["pytest"],
            "cmd_verb": "pytest",
            "description": "Batch check",
        }
    )
    clean.execute(
        "INSERT INTO ah.tool_call (agent, call_uid, session_id, tool_name, outcome, denial_kind, source_id, byte_offset, meta) "
        "VALUES ('claude', 'c_complete', %s, 'REPL', 'denied', 'auto-mode', 0, 1, %s::jsonb)",
        (sess_id, complete_meta),
    )
    clean.execute(
        "INSERT INTO ah.tool_io (agent, io_uid, session_id, namespace, profile, ts, source_id, byte_offset, kind, tool_name, call_uid, input_text) "
        "VALUES ('claude', 'c_complete', %s, 'claude-local', 'local', now(), 0, 1, 'call', 'REPL', 'c_complete', %s)",
        (sess_id, raw_inp),
    )
    with clean.cursor() as cur:
        cur.executemany(
            "INSERT INTO ah.tool_call (agent, call_uid, session_id, tool_name, outcome, denial_kind, source_id, byte_offset, meta) "
            "VALUES ('claude', %s, %s, 'REPL', 'denied', 'auto-mode', 0, %s, NULL)",
            [(f"c_batch_{i:03d}", sess_id, i + 10) for i in range(210)],
        )
        cur.executemany(
            "INSERT INTO ah.tool_io (agent, io_uid, session_id, namespace, profile, ts, source_id, byte_offset, kind, tool_name, call_uid, input_text) "
            "VALUES ('claude', %s, %s, 'claude-local', 'local', now(), 0, %s, 'call', 'REPL', %s, %s)",
            [
                (f"c_batch_{i:03d}", sess_id, i + 10, f"c_batch_{i:03d}", raw_inp)
                for i in range(210)
            ],
        )
    clean.execute(
        "INSERT INTO ah.meta (key, value) VALUES ('repl_context_backfill_v1', 'seed') "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
    )
    clean.commit()
    load.post_passes(clean)  # Drain queues so only _backfill_repl_context runs next.
    clean.execute("DELETE FROM ah.meta WHERE key = 'repl_context_backfill_v1'")
    clean.commit()

    ctid_before = clean.execute(
        "SELECT ctid::text FROM ah.tool_call WHERE call_uid = 'c_complete'"
    ).fetchone()[0]

    res = load.post_passes(clean)
    assert res["repl_context_backfill"] == 210

    ctid_after = clean.execute(
        "SELECT ctid::text FROM ah.tool_call WHERE call_uid = 'c_complete'"
    ).fetchone()[0]
    assert ctid_after == ctid_before

    filled = clean.execute(
        "SELECT count(*) FROM ah.tool_call "
        "WHERE call_uid LIKE 'c_batch_%' AND meta->>'cmd_verb' = 'pytest' AND meta->>'description' = 'Batch check'"
    ).fetchone()[0]
    assert filled == 210

"""PostgreSQL contract for ah.parse_issue detail key, sentinel index and migration 082."""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
ADMIN_DSN = os.environ.get("AGENT_HISTORY_TEST_ADMIN_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)

psycopg = pytest.importorskip("psycopg")

from agent_history import load  # noqa: E402
from agent_history.model import FileContext, ParseIssueRow  # noqa: E402

MIGRATION = "082_parse_issue_detail_key.sql"
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def clean():
    connection = load.connect(DSN)
    load.apply_schema(connection, force=True)
    truncate = (
        "TRUNCATE " + ", ".join(f"ah.{t}" for t in load.DATA_TABLES) + " RESTART IDENTITY CASCADE"
    )
    connection.execute(truncate)
    connection.commit()
    try:
        yield connection
    finally:
        connection.rollback()
        connection.execute(truncate)
        connection.commit()
        connection.close()


def _reset_schema() -> None:
    assert "agent_history_test" in ADMIN_DSN, "disposable administrative DSN required"
    with psycopg.connect(ADMIN_DSN) as admin:
        admin.execute("DROP SCHEMA IF EXISTS ah CASCADE")
        admin.execute("CREATE SCHEMA ah AUTHORIZATION ah_writer")
        admin.execute("GRANT USAGE ON SCHEMA ah TO ah_reader")
        admin.execute(
            "ALTER DEFAULT PRIVILEGES FOR ROLE ah_writer IN SCHEMA ah GRANT SELECT ON TABLES TO ah_reader"
        )


@pytest.fixture
def fresh_db():
    _reset_schema()
    try:
        with psycopg.connect(DSN) as conn:
            try:
                yield conn
            finally:
                conn.rollback()
    finally:
        _reset_schema()
        with psycopg.connect(DSN) as conn:
            load.apply_schema(conn, force=True)


def _insert_source(conn, rel_path: str = "claude-local/projects/p/s.jsonl") -> int:
    row = conn.execute(
        "INSERT INTO ah.source_file (rel_path, namespace, agent, profile, file_role, tier) "
        "VALUES (%s, 'claude-local', 'claude', 'personal', 'main', 'hot') RETURNING id",
        (rel_path,),
    ).fetchone()
    assert row is not None
    return row[0]


def test_null_detail_dedupes_and_long_details_truncate_to_120_chars(clean):
    source_id = _insert_source(clean)
    ctx = FileContext(
        path="/tmp/s.jsonl",
        rel_path="claude-local/projects/p/s.jsonl",
        namespace="claude-local",
        agent="claude",
        profile="personal",
        machine=None,
        file_role="main",
    )
    writer = load.Writer(clean)
    prefix = "col/" + "x" * 116
    writer.write(
        [
            ParseIssueRow(byte_offset=10, kind="json_error", line_number=2, detail=None),
            ParseIssueRow(byte_offset=10, kind="json_error", line_number=2, detail=None),
            ParseIssueRow(byte_offset=20, kind="unknown_field", line_number=3, detail="col/a"),
            ParseIssueRow(byte_offset=20, kind="unknown_field", line_number=3, detail="col/b"),
            ParseIssueRow(
                byte_offset=30, kind="unknown_field", line_number=4, detail=prefix + "_1"
            ),
        ],
        source_id,
        ctx,
    )
    writer.write(
        [
            ParseIssueRow(byte_offset=10, kind="json_error", line_number=2, detail=None),
            ParseIssueRow(
                byte_offset=30, kind="unknown_field", line_number=4, detail=prefix + "_2"
            ),
        ],
        source_id,
        ctx,
    )
    clean.commit()

    rows = clean.execute(
        "SELECT byte_offset, kind, detail FROM ah.parse_issue WHERE source_id = %s "
        "ORDER BY byte_offset, kind, detail NULLS FIRST",
        (source_id,),
    ).fetchall()
    assert rows == [
        (10, "json_error", None),
        (20, "unknown_field", "col/a"),
        (20, "unknown_field", "col/b"),
        (30, "unknown_field", prefix),
    ]


def test_loader_sentinel_upserts_update_in_place_without_42p10(clean, tmp_path, monkeypatch):
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "r.json").write_text("{}")

    rel = "claude-local/projects/synthetic/11111111-1111-4111-8111-111111111111.jsonl"
    claude_file = hot / rel
    claude_file.parent.mkdir(parents=True)
    prompt_line = (
        json.dumps(
            {
                "type": "user",
                "sessionId": "11111111-1111-4111-8111-111111111111",
                "uuid": "u-1",
                "timestamp": "2026-01-01T00:00:00Z",
                "message": {"role": "user", "content": "<system-reminder>x</system-reminder>hi"},
            }
        )
        + "\n"
    ).encode()

    # 1. nul_tail updates detail in place as trailing NUL bytes grow.
    claude_file.write_bytes(prompt_line + b"\0" * 16)
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    claude_file.write_bytes(prompt_line + b"\0" * 40)
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    assert clean.execute(
        "SELECT kind, detail FROM ah.parse_issue WHERE kind = 'nul_tail'"
    ).fetchall() == [("nul_tail", "bytes=40")]

    # 2. source_rewritten updates detail in place across multiple prefix rewrites.
    claude_file.write_bytes(b'{"type":"noise"}\n' + prompt_line)
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    claude_file.write_bytes(prompt_line)
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    rewritten = clean.execute(
        "SELECT detail FROM ah.parse_issue WHERE kind = 'source_rewritten'"
    ).fetchall()
    assert len(rewritten) == 1 and rewritten[0][0].startswith(f"size={len(prompt_line)} ")

    # 3. prompt_reclassified updates in place on repeated reclassify_prompts runs.
    clean.execute("UPDATE ah.message SET message_class = 'human_prompt'")
    clean.commit()
    load.reclassify_prompts(clean, hot, cold, log=lambda *_: None)
    clean.execute("UPDATE ah.message SET message_class = 'human_prompt'")
    clean.commit()
    load.reclassify_prompts(clean, hot, cold, log=lambda *_: None)
    assert (
        len(
            clean.execute(
                "SELECT detail FROM ah.parse_issue WHERE kind = 'prompt_reclassified'"
            ).fetchall()
        )
        == 1
    )

    # 4. parser_upgraded keeps the first row cleanly (DO NOTHING) on repeated refusals.
    clean.execute("UPDATE ah.source_file SET parser_version = '0' WHERE rel_path = %s", (rel,))
    clean.commit()
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    clean.execute("UPDATE ah.source_file SET parser_version = '1' WHERE rel_path = %s", (rel,))
    clean.commit()
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    assert clean.execute(
        "SELECT detail FROM ah.parse_issue WHERE kind = 'parser_upgraded'"
    ).fetchall() == [(f"0->{load.model.PARSER_VERSION_CLAUDE}",)]

    # 5. parser_reparsed updates detail in place for a REPARSE_ROLES source (pi).
    pi_dir = hot / "pi-local" / "sessions" / "--tmp-proj--"
    pi_dir.mkdir(parents=True)
    pi_file = pi_dir / "2026-01-01T00-00-00-000Z_pi-synth-1.jsonl"
    pi_file.write_text(
        json.dumps(
            {
                "type": "session",
                "version": 3,
                "id": "pi-synth-1",
                "timestamp": "2026-01-01T00:00:00Z",
                "cwd": "/tmp/proj",
            }
        )
        + "\n"
    )
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    clean.execute("UPDATE ah.source_file SET parser_version = '0' WHERE agent = 'pi'")
    clean.commit()
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    clean.execute("UPDATE ah.source_file SET parser_version = '1' WHERE agent = 'pi'")
    clean.commit()
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    reparsed = clean.execute(
        "SELECT detail FROM ah.parse_issue WHERE kind = 'parser_reparsed'"
    ).fetchall()
    assert len(reparsed) == 1 and reparsed[0][0].startswith("1->")

    # 6. load_error updates detail in place across repeated failures on the same source.
    pi_file.write_text(
        pi_file.read_text()
        + json.dumps(
            {
                "type": "message",
                "id": "m1",
                "timestamp": "2026-01-01T00:00:01Z",
                "message": {"role": "user", "content": "hi"},
            }
        )
        + "\n"
    )
    real_parser_for = load.parser_for
    exc_msg = iter(["first_boom", "second_boom"])

    def exploding_for(agent: str, role: str | None = None):
        cls, ver = real_parser_for(agent, role)
        if agent != "pi":
            return cls, ver

        class Exploding(cls):  # ty: ignore[unsupported-base]
            def flush(self):
                raise RuntimeError(next(exc_msg))

        return Exploding, ver

    with monkeypatch.context() as patch:
        patch.setattr(load, "parser_for", exploding_for)
        load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
        clean.execute("UPDATE ah.source_file SET status = 'indexed' WHERE agent = 'pi'")
        clean.commit()
        load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)

    assert clean.execute(
        "SELECT detail FROM ah.parse_issue WHERE kind = 'load_error'"
    ).fetchall() == [("RuntimeError:",)]


def test_migration_082_upgrades_from_old_constraint(fresh_db, tmp_path, monkeypatch):
    source = Path(load.SQL_DIR)
    old_sql = tmp_path / "sql081"
    shutil.copytree(source, old_sql)
    pending = old_sql / "migrations" / MIGRATION
    if pending.exists():
        pending.unlink()

    with monkeypatch.context() as patch:
        patch.setattr(load, "SQL_DIR", old_sql)
        load.apply_schema(fresh_db, force=True)

    # Confirm the pre-082 schema still holds the 3-column constraint.
    assert fresh_db.execute(
        "SELECT conname FROM pg_constraint "
        "WHERE conrelid = 'ah.parse_issue'::regclass AND contype = 'u'"
    ).fetchall() == [("parse_issue_source_id_byte_offset_kind_key",)]

    s1 = _insert_source(fresh_db, "claude-local/projects/p/s1.jsonl")
    t_old = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)

    fresh_db.execute(
        "INSERT INTO ah.parse_issue (source_id, byte_offset, kind, detail, created_at) VALUES "
        "(%s, 0, 'json_error', NULL, %s), "
        "(%s, 50, 'unknown_field', 'column/a', %s), "
        "(%s, -1, 'load_error', 'RuntimeError:', %s), "
        "(%s, 100, 'nul_tail', 'bytes=5', %s)",
        (s1, t_old, s1, t_old, s1, t_old, s1, t_old),
    )
    fresh_db.commit()

    # Run migration 082 via apply_schema while the old constraint is active, then replay directly.
    assert load.apply_schema(fresh_db, force=True)
    fresh_db.execute((source / "migrations" / MIGRATION).read_text())
    fresh_db.commit()

    # Old constraint is gone; new NULLS NOT DISTINCT constraint and partial index exist.
    constraints = fresh_db.execute(
        "SELECT c.conname, i.indnullsnotdistinct "
        "FROM pg_constraint c JOIN pg_index i ON i.indexrelid = c.conindid "
        "WHERE c.conrelid = 'ah.parse_issue'::regclass AND c.contype = 'u'"
    ).fetchall()
    assert constraints == [("parse_issue_source_id_byte_offset_kind_detail_key", True)]

    sentinel_idx = fresh_db.execute(
        "SELECT indexdef FROM pg_indexes "
        "WHERE schemaname = 'ah' AND tablename = 'parse_issue' AND indexname = 'parse_issue_loader_sentinel_key'"
    ).fetchone()
    assert sentinel_idx is not None and "byte_offset = '-1'::integer" in sentinel_idx[0]

    # Post-upgrade: two unknown_field rows on (s1, 50) both insert, and NULL detail dedupes.
    fresh_db.execute(
        "INSERT INTO ah.parse_issue (source_id, byte_offset, kind, detail) VALUES "
        "(%s, 50, 'unknown_field', 'column/b'), "
        "(%s, 0, 'json_error', NULL) "
        "ON CONFLICT (source_id, byte_offset, kind, detail) DO NOTHING",
        (s1, s1),
    )
    fresh_db.execute(
        "INSERT INTO ah.parse_issue (source_id, byte_offset, kind, detail) VALUES (%s, 100, 'nul_tail', 'bytes=99') "
        "ON CONFLICT (source_id, byte_offset, kind) WHERE byte_offset = -1 OR kind = 'nul_tail' "
        "DO UPDATE SET detail = EXCLUDED.detail, created_at = now()",
        (s1,),
    )
    s1_rows = fresh_db.execute(
        "SELECT byte_offset, kind, detail FROM ah.parse_issue WHERE source_id = %s "
        "ORDER BY byte_offset, kind, detail NULLS FIRST",
        (s1,),
    ).fetchall()
    assert s1_rows == [
        (-1, "load_error", "RuntimeError:"),
        (0, "json_error", None),
        (50, "unknown_field", "column/a"),
        (50, "unknown_field", "column/b"),
        (100, "nul_tail", "bytes=99"),
    ]


def test_migration_082_deduplicates_preexisting_colliding_rows(clean):
    source = Path(load.SQL_DIR)
    s2 = _insert_source(clean, "claude-local/projects/p/s2.jsonl")
    t_old = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    t_new = t_old + timedelta(minutes=5)

    clean.execute(
        "ALTER TABLE ah.parse_issue DROP CONSTRAINT parse_issue_source_id_byte_offset_kind_detail_key"
    )
    clean.execute("DROP INDEX IF EXISTS ah.parse_issue_loader_sentinel_key")
    clean.execute(
        "INSERT INTO ah.parse_issue (source_id, byte_offset, kind, detail, created_at) VALUES "
        "(%s, 0, 'json_error', NULL, %s), "
        "(%s, 0, 'json_error', NULL, %s), "
        "(%s, -1, 'load_error', 'older', %s), "
        "(%s, -1, 'load_error', 'newer', %s), "
        "(%s, 80, 'nul_tail', 'bytes=10', %s), "
        "(%s, 80, 'nul_tail', 'bytes=20', %s)",
        (s2, t_old, s2, t_new, s2, t_old, s2, t_new, s2, t_old, s2, t_new),
    )
    clean.execute((source / "migrations" / MIGRATION).read_text())
    clean.commit()

    s2_rows = clean.execute(
        "SELECT byte_offset, kind, detail, created_at FROM ah.parse_issue "
        "WHERE source_id = %s ORDER BY byte_offset, kind",
        (s2,),
    ).fetchall()
    assert s2_rows == [
        (-1, "load_error", "newer", t_new),
        (0, "json_error", None, t_new),
        (80, "nul_tail", "bytes=20", t_new),
    ]

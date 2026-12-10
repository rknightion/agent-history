"""Migration 075: enrichment columns and tables on an existing catalogue, and their rebuild survival."""

from __future__ import annotations

import os
import uuid
from decimal import Decimal
from typing import LiteralString, cast

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from test_loader_pg import DSN, build_tree, clean, conn  # noqa: F401

from agent_history import load

ADMIN_DSN = os.environ.get("AGENT_HISTORY_TEST_ADMIN_DSN", "")
MIGRATION = "075_session_enrichment.sql"
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)
needs_admin = pytest.mark.skipif(not ADMIN_DSN, reason="AGENT_HISTORY_TEST_ADMIN_DSN not set")


@pytest.fixture
def before_075():
    """A writer connection to a new database holding the schema as it was before migration 075."""
    name = f"agent_history_test_enrich_{uuid.uuid4().hex}"
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        with psycopg.connect(make_conninfo(ADMIN_DSN, dbname=name), autocommit=True) as admin:
            admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
            admin.execute("CREATE EXTENSION IF NOT EXISTS pg_search")
            admin.execute("CREATE SCHEMA ah AUTHORIZATION ah_writer")
        connection = psycopg.connect(make_conninfo(DSN, dbname=name))
        try:
            # What apply_schema does on fresh init, stopping before this migration.
            with connection.transaction():
                connection.execute(cast(LiteralString, (load.SQL_DIR / "baseline.sql").read_text()))
                connection.execute("SET LOCAL search_path = ah, public")
                applied = {
                    r[0]
                    for r in connection.execute(
                        "SELECT key FROM ah.meta WHERE key LIKE 'migration:%%'"
                    )
                }
                for script in sorted((load.SQL_DIR / "migrations").glob("*.sql")):
                    if script.name >= MIGRATION:
                        break
                    if f"migration:{script.name}" not in applied:
                        connection.execute(cast(LiteralString, script.read_text()))
                        connection.execute(
                            "INSERT INTO ah.meta VALUES (%s, now()::text)",
                            (f"migration:{script.name}",),
                        )
            yield connection
        finally:
            connection.close()
    finally:
        with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def journal_rows(db):
    """Journal-era rows: one linked summary with a summary chunk, and two summaries with no key."""
    session = db.execute(
        "INSERT INTO ah.session (agent, session_uid, agent_id, is_stub) "
        "VALUES ('claude', 'synthetic-root', '', false) RETURNING id"
    ).fetchone()[0]
    summary = db.execute(
        "INSERT INTO ah.session_summary (journal_conversation_id, session_id, journal_revision_id, namespace, "
        "title, analysed_at, agent, session_uid, agent_id) VALUES ('synthetic-linked', %s, 'rev-1', "
        "'claude-synthetic', 'kept', now(), 'claude', 'synthetic-root', '') RETURNING id",
        (session,),
    ).fetchone()[0]
    for conversation in ("synthetic-unlinked-1", "synthetic-unlinked-2"):
        db.execute(
            "INSERT INTO ah.session_summary (journal_conversation_id, journal_revision_id, namespace, analysed_at) "
            "VALUES (%s, 'rev-0', 'claude-synthetic', now())",
            (conversation,),
        )
    db.execute(
        "INSERT INTO ah.session_topic (journal_conversation_id, topic, session_id, provenance) "
        "VALUES ('synthetic-linked', 'synthetic-topic', %s, 'agentic-journal')",
        (session,),
    )
    chunk = db.execute(
        "INSERT INTO ah.chunk (summary_id, session_id, namespace, ts, chunk_no, char_start, char_end, "
        "source_sha256, model, input_sha256) VALUES (%s, %s, 'claude-synthetic', now(), 0, 0, 4, 'rev-1', "
        "'synthetic-embedding', 'synthetic-input') RETURNING id",
        (summary, session),
    ).fetchone()[0]
    return summary, chunk


@needs_admin
@pytest.mark.parametrize("priced", [True, False], ids=["prices-seeded", "unpriced"])
def test_migration_keeps_journal_rows_and_chunk_links(before_075, priced):
    db = before_075
    summary, chunk = journal_rows(db)
    if priced:
        db.execute(
            "INSERT INTO ah.model_pricing (model, effective_from, input_per_mtok, output_per_mtok, source) "
            "VALUES ('synthetic-model', '2000-01-01', 1, 2, 'synthetic')"
        )
    db.commit()
    assert db.execute("SELECT to_regclass('ah.tag_vocab')").fetchone() == (None,)

    assert load.apply_schema(db)
    db.commit()

    assert db.execute(
        "SELECT id, title, source, status, work_kind, content_fingerprint, cost_usd FROM ah.session_summary "
        "WHERE journal_conversation_id = 'synthetic-linked'"
    ).fetchone() == (summary, "kept", "agentic-journal", None, None, None, None)
    assert db.execute("SELECT count(*) FROM ah.session_summary").fetchone() == (3,)
    assert db.execute("SELECT summary_id FROM ah.chunk WHERE id = %s", (chunk,)).fetchone() == (
        summary,
    )
    assert db.execute(
        "SELECT provenance, vocab_version, content_fingerprint FROM ah.session_topic"
    ).fetchall() == [("agentic-journal", None, None)]

    # Two rows with no natural key coexisted under the new unique index (NULLs are distinct) ...
    assert db.execute(
        "SELECT indisunique FROM pg_index WHERE indexrelid = 'ah.session_summary_session_key'::regclass"
    ).fetchone() == (True,)
    # ... but a second summary for the same session is refused.
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.execute(
            "INSERT INTO ah.session_summary (journal_conversation_id, journal_revision_id, namespace, "
            "analysed_at, agent, session_uid, agent_id) VALUES ('synthetic-second', 'rev-2', "
            "'claude-synthetic', now(), 'claude', 'synthetic-root', '')"
        )
    db.rollback()

    luna = db.execute(
        "SELECT effective_from::text, input_per_mtok, cached_input_per_mtok, cache_write_per_mtok, "
        "cache_write_1h_per_mtok, output_per_mtok FROM ah.model_pricing WHERE model = 'gpt-6-luna'"
    ).fetchall()
    expected = (
        "2026-09-22",
        Decimal("0.10"),
        Decimal("0.01"),
        Decimal("0.125"),
        None,
        Decimal("0.50"),
    )
    assert luna == ([expected] if priced else [])

    # The migration is idempotent: running it again changes nothing and adds no second price row.
    db.execute(cast(LiteralString, (load.SQL_DIR / "migrations" / MIGRATION).read_text()))
    assert db.execute(
        "SELECT count(*) FROM ah.model_pricing WHERE model = 'gpt-6-luna'"
    ).fetchone() == (int(priced),)
    db.rollback()


def test_new_tables_refuse_unknown_facets_and_steps(clean):  # noqa: F811
    for statement in (
        "INSERT INTO ah.tag_vocab (slug, facet, description) VALUES ('synthetic', 'project', 'x')",
        (
            "INSERT INTO ah.enrich_failure (agent, session_uid, agent_id, step, attempts) "
            "VALUES ('claude', 'synthetic', '', 'embed', 1)"
        ),
    ):
        with pytest.raises(psycopg.errors.CheckViolation):
            clean.execute(statement)
        clean.rollback()


def test_rebuild_keeps_summary_topic_vocab_and_failure_rows(clean, tmp_path, monkeypatch):  # noqa: F811
    def tidy():
        clean.execute(
            "DELETE FROM ah.session_topic WHERE journal_conversation_id LIKE 'synthetic-enrich%%'"
        )
        clean.execute(
            "DELETE FROM ah.session_summary WHERE journal_conversation_id LIKE 'synthetic-enrich%%'"
        )
        clean.execute("DELETE FROM ah.tag_vocab WHERE slug = 'synthetic-enrich'")
        clean.execute("DELETE FROM ah.enrich_failure WHERE session_uid LIKE 'synthetic-enrich%%'")
        clean.commit()

    tidy()
    hot, cold = build_tree(tmp_path)
    assert load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None).errors == 0
    # A session no other test's summary row is linked to, by id or by key: one summary per session.
    agent, uid, agent_id, old_id = clean.execute(
        "SELECT agent, session_uid, agent_id, id FROM ah.session s WHERE NOT is_stub AND NOT EXISTS ("
        "SELECT 1 FROM ah.session_summary ss WHERE ss.session_id = s.id "
        "OR (ss.agent, ss.session_uid, ss.agent_id) = (s.agent, s.session_uid, s.agent_id)) ORDER BY id LIMIT 1"
    ).fetchone()
    conversation = f"synthetic-enrich:{agent}:{uid}:{agent_id}"
    clean.execute(
        "INSERT INTO ah.session_summary (journal_conversation_id, session_id, journal_revision_id, namespace, "
        "title, analysed_at, agent, session_uid, agent_id, source, status, work_kind, content_fingerprint, "
        "prompt_version, effort, input_tokens, output_tokens, reasoning_tokens, cost_usd) VALUES "
        "(%s, %s, 'fp:v1', 'claude-synthetic', 'catalogue title', now(), %s, %s, %s, 'catalogue', 'completed', "
        "'build', 'fp', 'v1', 'max', 100, 20, 5, 0.001)",
        (conversation, old_id, agent, uid, agent_id),
    )
    clean.execute(
        "INSERT INTO ah.session_topic (journal_conversation_id, topic, session_id, provenance, confidence, "
        "session_agent, session_uid, session_agent_id, vocab_version, content_fingerprint) "
        "VALUES (%s, 'synthetic-enrich', %s, 'decisions', 0.9, %s, %s, %s, 'vocab-1', 'fp')",
        (conversation, old_id, agent, uid, agent_id),
    )
    clean.execute(
        "INSERT INTO ah.tag_vocab (slug, facet, description) VALUES ('synthetic-enrich', 'topic', 'Synthetic.')"
    )
    clean.execute(
        "INSERT INTO ah.enrich_failure (agent, session_uid, agent_id, step, attempts, last_reason, last_at) "
        "VALUES (%s, 'synthetic-enrich-gone', '', 'tags', 2, 'status', now())",
        (agent,),
    )
    clean.commit()
    snapshot = (
        "SELECT (SELECT array_agg(f ORDER BY f::text) FROM ah.enrich_failure f WHERE session_uid LIKE 'synthetic-enrich%%'), "
        "(SELECT array_agg(v ORDER BY v::text) FROM ah.tag_vocab v WHERE slug = 'synthetic-enrich')"
    )
    kept = clean.execute(snapshot).fetchone()
    clean.commit()
    try:
        monkeypatch.setattr(load, "cold_tier_ok", lambda _: True)
        assert load.rebuild(clean, hot, cold, textfile=None, log=lambda *_: None).errors == 0
        new_id = clean.execute(
            "SELECT id FROM ah.session WHERE (agent, session_uid, agent_id) = (%s, %s, %s)",
            (agent, uid, agent_id),
        ).fetchone()[0]
        assert clean.execute(
            "SELECT session_id, source, status, work_kind, content_fingerprint, prompt_version, effort, "
            "input_tokens, output_tokens, reasoning_tokens, cost_usd FROM ah.session_summary "
            "WHERE journal_conversation_id = %s",
            (conversation,),
        ).fetchone() == (
            new_id,
            "catalogue",
            "completed",
            "build",
            "fp",
            "v1",
            "max",
            100,
            20,
            5,
            Decimal("0.001"),
        )
        assert clean.execute(
            "SELECT session_id, confidence, vocab_version, content_fingerprint FROM ah.session_topic "
            "WHERE journal_conversation_id = %s",
            (conversation,),
        ).fetchone() == (new_id, Decimal("0.9"), "vocab-1", "fp")
        assert clean.execute(snapshot).fetchone() == kept
        assert kept[0] is not None and kept[1] is not None
    finally:
        clean.rollback()
        tidy()

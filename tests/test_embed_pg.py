"""Embedder + hybrid search against the disposable test database, with a deterministic fake provider.

Skipped unless AGENT_HISTORY_TEST_DSN names a *_test database (see test_loader_pg.py).
"""

from __future__ import annotations

import hashlib
import os
import re
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TypedDict

import pytest

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
pytestmark = pytest.mark.skipif(not DSN or "agent_history_test" not in DSN,
                                reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set")

psycopg = pytest.importorskip("psycopg")

from test_loader_pg import build_tree, refresh  # noqa: E402

from agent_history import embed, load  # noqa: E402
from agent_history.drain import Drain  # noqa: E402

MODEL = "fake-bow-1024"
TEXTS = {
    "alloy": "Alloy silently dropped the host labels after the config reload on buildhost, fixed with a relabel rule",
    "traefik": "Traefik answered 404 for about twelve seconds after the container reported healthy",
    "photos": "osxphotos treated the string false as true so the backup exported everything once",
}


class FakeProvider(embed.Provider):
    """Bag-of-words hashing into 1024 dims: shared words -> nearby vectors. Counts calls."""

    def __init__(self):
        super().__init__("fake", MODEL, "t", "a", 16)
        self.inputs = 0

    def embed(self, texts, kind="document"):
        self.inputs += len(texts)
        out = []
        for text in texts:
            vec = [0.0] * embed.DIMS
            for word in re.findall(r"[a-z0-9]+", text.lower()):
                vec[int(hashlib.md5(word.encode()).hexdigest(), 16) % embed.DIMS] += 1.0
            out.append(embed.normalise(vec))
        self.usage["tokens"] += sum(embed.estimate_tokens(t) for t in texts)
        return out


@pytest.fixture
def db(tmp_path):
    conn = load.connect(DSN)
    load.apply_schema(conn, force=True)
    conn.execute("TRUNCATE " + ", ".join(f"ah.{t}" for t in load.DATA_TABLES) + " RESTART IDENTITY CASCADE")
    conn.execute("TRUNCATE ah.embedding, ah.embed_failure")
    conn.execute("DELETE FROM ah.meta WHERE key LIKE 'embed%%' OR key = 'rebuild_in_progress'")
    conn.commit()
    hot, cold = build_tree(tmp_path)
    assert refresh(conn, hot, cold).errors == 0
    load.create_post_load_indexes(conn)
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM ah.message WHERE message_class = 'human_prompt' ORDER BY id LIMIT 3")]
    assert len(ids) == 3
    for mid, text in zip(ids, TEXTS.values()):
        conn.execute("UPDATE ah.message SET text = %s, content_sha256 = %s WHERE id = %s",
                     (text, hashlib.sha256(text.encode()).hexdigest(), mid))
    conn.commit()
    yield conn, dict(zip(TEXTS, ids))
    conn.close()


def run(conn, provider):
    return embed.run(conn, provider, cap_tokens=0, daily_cap=0, log=lambda *_: None)


def qvec(provider, text):
    return embed.halfvec_literal(provider.embed([text], kind="query")[0])


def test_embed_is_incremental_and_rebuild_costs_nothing(db):
    conn, ids = db
    provider = FakeProvider()
    first = run(conn, provider)
    assert first.items > 0 and first.api_inputs > 0 and first.failed_inputs == 0
    chunks = conn.execute("SELECT count(*) FROM ah.chunk WHERE model = %s", (MODEL,)).fetchone()[0]
    assert chunks >= 3

    provider.inputs = 0
    assert run(conn, provider).items == 0 and provider.inputs == 0

    # rebuild truncates chunk (derived); the cache answers every input
    conn.execute("TRUNCATE ah.chunk")
    conn.commit()
    again = run(conn, provider)
    assert provider.inputs == 0 and again.api_inputs == 0 and again.cached > 0
    assert conn.execute("SELECT count(*) FROM ah.chunk").fetchone()[0] == chunks

    # a changed message is re-embedded alone
    text = TEXTS["traefik"] + " and it recurred"
    conn.execute("UPDATE ah.message SET text = %s, content_sha256 = %s WHERE id = %s",
                 (text, hashlib.sha256(text.encode()).hexdigest(), ids["traefik"]))
    conn.commit()
    changed = run(conn, provider)
    assert changed.items == 1 and provider.inputs == 1



class RejectingProvider(FakeProvider):
    """Answers 400 for any input containing a rejected word, like a provider refusing one input."""

    def __init__(self, rejected: str):
        super().__init__()
        self.rejected = rejected

    def embed(self, texts, kind="document"):
        if any(self.rejected in text for text in texts):
            raise embed.ProviderError(400, "rejected")
        return super().embed(texts, kind)


def _failures(conn):
    rows = conn.execute("SELECT input_sha256, attempts FROM ah.embed_failure WHERE model = %s", (MODEL,))
    return dict(rows.fetchall())


def test_a_later_success_clears_the_failure_row(db, tmp_path):
    conn, _ids = db
    run(conn, RejectingProvider("Traefik"))
    failed = _failures(conn)
    assert len(failed) == 1 and max(failed.values()) < embed.MAX_ATTEMPTS   # still retrying
    run(conn, FakeProvider())
    assert _failures(conn) == {}
    assert conn.execute("SELECT count(*) FROM ah.embedding WHERE model = %s AND input_sha256 = %s",
                        (MODEL, next(iter(failed)))).fetchone()[0] == 1
    path = tmp_path / "agent-history-embed.prom"
    embed.write_metrics(conn, embed.EmbedStats(), True, path)
    assert "agent_history_embed_failed_inputs 0" in path.read_text().splitlines()


def test_run_prunes_stale_failure_rows_and_keeps_live_ones(db, tmp_path):
    conn, _ids = db
    run(conn, FakeProvider())   # every input now has a vector and a chunk
    embedded = conn.execute("SELECT input_sha256 FROM ah.chunk WHERE model = %s AND input_sha256 <> '' "
                            "LIMIT 1", (MODEL,)).fetchone()[0]
    # Rows left behind by a manual retry (attempts reset to 0) during an outage, as on a live catalogue:
    # one input since embedded, one no chunk references any more, and a recent unreferenced retry.
    conn.execute("INSERT INTO ah.embed_failure (model, input_sha256, attempts, last_error, last_at) VALUES "
                 "(%(m)s, %(e)s, 0, '400', now() - interval '6 days'), "
                 "(%(m)s, 'orphan', 0, '400', now() - interval '5 days'), "
                 "(%(m)s, 'young', 1, '400', now() - interval '2 hours')",
                 {"m": MODEL, "e": embedded})
    # A permanently failed input stays failing while its chunk still references it, however old.
    conn.execute("INSERT INTO ah.embed_failure (model, input_sha256, attempts, last_error, last_at) "
                 "VALUES (%s, 'dead', %s, '400', now() - interval '30 days')", (MODEL, embed.MAX_ATTEMPTS))
    conn.execute("UPDATE ah.chunk SET input_sha256 = 'dead' WHERE id = "
                 "(SELECT min(id) FROM ah.chunk WHERE model = %s AND input_sha256 <> %s)", (MODEL, embedded))
    _meta(conn, "chunks_reset_at", "now() - interval '10 days'")
    conn.commit()
    lines = []
    stats = embed.run(conn, FakeProvider(), cap_tokens=0, daily_cap=0, log=lines.append)
    assert set(_failures(conn)) == {"young", "dead"}
    assert "embed: cleared failure rows embedded=1 orphaned=1" in lines
    path = tmp_path / "agent-history-embed.prom"
    embed.write_metrics(conn, stats, True, path)
    assert "agent_history_embed_failed_inputs 2" in path.read_text().splitlines()


@pytest.mark.parametrize("guard", ["recent_chunk_reset", "rebuild_in_progress", "no_reset_marker"])
def test_orphan_prune_waits_for_chunks_to_refill_but_vector_prune_never_waits(db, guard):
    conn, _ids = db
    run(conn, FakeProvider())
    embedded = conn.execute("SELECT input_sha256 FROM ah.chunk WHERE model = %s AND input_sha256 <> '' "
                            "LIMIT 1", (MODEL,)).fetchone()[0]
    conn.execute("INSERT INTO ah.embed_failure (model, input_sha256, attempts, last_error, last_at) VALUES "
                 "(%(m)s, %(e)s, 0, '400', now() - interval '6 days'), "
                 "(%(m)s, 'awaiting-rechunk', 2, '400', now() - interval '5 days')", {"m": MODEL, "e": embedded})
    # A rebuild or re-chunk has emptied ah.chunk: every failure row now looks unreferenced.
    conn.execute("DELETE FROM ah.chunk")
    if guard == "recent_chunk_reset":
        _meta(conn, "chunks_reset_at", "now() - interval '1 day'")
    elif guard == "rebuild_in_progress":
        _meta(conn, "chunks_reset_at", "now() - interval '10 days'")
        _meta(conn, "rebuild_in_progress", "now() - interval '4 hours'")   # old enough for embed to run
    else:
        conn.execute("DELETE FROM ah.meta WHERE key = 'chunks_reset_at'")
    conn.commit()
    lines = []
    embed.run(conn, RejectingProvider("never-matches"), cap_tokens=0, daily_cap=0, log=lines.append)
    # Under every guard the input that already has a vector is still cleared (that delete is
    # ungated), while the unreferenced row keeps its retry count until chunks refill.
    assert _failures(conn) == {"awaiting-rechunk": 2}
    assert f"embed: orphaned failure rows kept ({guard})" in lines


def test_a_capped_input_keeps_its_attempts_while_its_item_awaits_a_slow_rechunk(db):
    conn, _ids = db
    for _ in range(embed.MAX_ATTEMPTS):
        run(conn, RejectingProvider("Traefik"))
    dead = _failures(conn)
    assert len(dead) == 1 and set(dead.values()) == {embed.MAX_ATTEMPTS}   # capped, chunk written for it
    (h,) = dead
    # A re-chunk emptied ah.chunk more than the quiet period ago and the refill has not reached this
    # item yet (it is rate limited by the token caps): nothing references the capped input.
    conn.execute("DELETE FROM ah.chunk")
    _meta(conn, "chunks_reset_at", "now() - interval '10 days'")
    conn.execute("UPDATE ah.embed_failure SET last_at = now() - interval '30 days'")
    conn.commit()
    provider = RejectingProvider("Traefik")
    embed.run(conn, provider, cap_tokens=0, daily_cap=0, log=lambda *_: None)
    assert _failures(conn) == {h: embed.MAX_ATTEMPTS}   # not retried from zero
    assert conn.execute("SELECT count(*) FROM ah.chunk WHERE model = %s AND input_sha256 = %s",
                        (MODEL, h)).fetchone()[0] == 1


def test_orphan_prune_waits_for_a_drained_backlog(db):
    conn, _ids = db
    run(conn, FakeProvider())
    conn.execute("INSERT INTO ah.embed_failure (model, input_sha256, attempts, last_error, last_at) "
                 "VALUES (%s, 'orphan', %s, '400', now() - interval '30 days')", (MODEL, embed.MAX_ATTEMPTS))
    _meta(conn, "chunks_reset_at", "now() - interval '10 days'")
    conn.commit()
    assert embed.prune_failures(conn, backlog_pending=True) == (0, 0, "backlog_pending")
    assert _failures(conn) == {"orphan": embed.MAX_ATTEMPTS}
    assert embed.prune_failures(conn, backlog_pending=False) == (0, 1, None)
    assert _failures(conn) == {}


def test_a_pass_stopped_by_the_token_cap_does_not_prune_orphans(db):
    conn, _ids = db
    conn.execute("INSERT INTO ah.embed_failure (model, input_sha256, attempts, last_error, last_at) "
                 "VALUES (%s, 'orphan', %s, '400', now() - interval '30 days')", (MODEL, embed.MAX_ATTEMPTS))
    _meta(conn, "chunks_reset_at", "now() - interval '10 days'")
    _meta(conn, "embed_input_version", f"'{embed.INPUT_VERSION}'")   # no re-chunk, so no fresh reset
    conn.commit()
    lines = []
    embed.run(conn, FakeProvider(), cap_tokens=1, daily_cap=0, batch_items=1, log=lines.append)
    assert _failures(conn) == {"orphan": embed.MAX_ATTEMPTS}
    assert "embed: orphaned failure rows kept (backlog_pending)" in lines


def test_empty_candidate_lookup_does_not_visit_embedded_history(db):
    conn, ids = db
    provider = FakeProvider()
    run(conn, provider)
    conn.execute("""
        INSERT INTO ah.message (agent, event_uid, session_id, namespace, profile, ts, role,
                                message_class, text, content_sha256, source_id, byte_offset, byte_length)
        SELECT m.agent, 'covered-history-' || n, m.session_id, m.namespace, m.profile, m.ts, m.role,
               m.message_class, m.text, m.content_sha256, m.source_id, m.byte_offset + n, m.byte_length
        FROM ah.message m CROSS JOIN generate_series(1, 4000) n WHERE m.id = %s
    """, (ids["alloy"],))
    conn.execute("""
        INSERT INTO ah.chunk (message_id, session_id, namespace, ts, chunk_no, char_start, char_end,
                              source_sha256, model, input_sha256)
        SELECT id, session_id, namespace, ts, 0, 0, 0, content_sha256, %s, ''
        FROM ah.message WHERE event_uid LIKE 'covered-history-%%'
    """, (MODEL,))
    conn.execute("ANALYZE ah.message")
    conn.execute("ANALYZE ah.chunk")
    conn.commit()
    provider.inputs = 0
    assert run(conn, provider).items == 0 and provider.inputs == 0
    plan = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + embed.MESSAGE_SQL,
                        {"classes": list(embed.EMBED_CLASSES), "model": MODEL, "lim": 2000}).fetchone()[0][0]

    def message_visits(node):
        own = 0
        if node.get("Relation Name") == "message":
            own = (node["Actual Rows"] + node.get("Rows Removed by Filter", 0)) * node["Actual Loops"]
        return own + sum(message_visits(child) for child in node.get("Plans", []))

    assert message_visits(plan["Plan"]) < 100, plan
    # The daily GC guard also runs on an empty pass; it must not undo the candidate-query saving.
    gc_plan = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + embed.BACKLOG_SQL,
                           {"classes": list(embed.EMBED_CLASSES), "model": MODEL}).fetchone()[0][0]
    assert message_visits(gc_plan["Plan"]) < 100, gc_plan
    metric_plan = conn.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + embed.PENDING_COUNT_SQL,
                               {"classes": list(embed.EMBED_CLASSES), "model": MODEL}).fetchone()[0][0]
    assert message_visits(metric_plan["Plan"]) < 100, metric_plan


def test_a_drain_request_stops_embed_after_the_committed_batch(db):
    conn, _ = db
    stopper = Drain("embed")

    class StopAfterFirst(FakeProvider):
        calls = 0

        def embed(self, texts, kind="document"):
            self.calls += 1
            stopper._request(signal.SIGTERM, None)  # the stop arrives while this batch is in flight
            return super().embed(texts, kind)

    provider = StopAfterFirst()
    with stopper:
        stats = embed.run(conn, provider, cap_tokens=0, daily_cap=0, batch_items=1, log=lambda *_: None)
    assert provider.calls == 1  # the in-flight batch finished; no batch after the stop reached the provider
    assert stats.items >= 1 and stats.failed_inputs == 0
    assert run(conn, FakeProvider()).items > 0  # the rest is still pending for the next worker


def test_message_queue_matches_source_after_registration_and_mutations(db):
    conn, ids = db
    provider = FakeProvider()
    run(conn, provider)
    # Upgrade registration must recognise existing coverage, including another model's work.
    conn.execute("DELETE FROM ah.embed_message_model")
    conn.commit()
    provider.inputs = 0
    assert run(conn, provider).items == 0 and provider.inputs == 0
    other_model = MODEL + "-other"
    embed._ensure_message_queue(conn, other_model)
    conn.commit()

    def check_selection():
        for model in (MODEL, other_model):
            expected = conn.execute("""
                SELECT m.id FROM ah.message m
                WHERE m.message_class = ANY(%s) AND """ + embed.LONG_MESSAGE_SQL + """
                  AND NOT EXISTS (SELECT 1 FROM ah.chunk c WHERE c.message_id = m.id
                                  AND c.model = %s AND c.source_sha256 = m.content_sha256)
                ORDER BY m.id DESC
            """, (list(embed.EMBED_CLASSES), model)).fetchall()
            params = {"classes": list(embed.EMBED_CLASSES), "model": model, "lim": 10000}
            assert [(r[0],) for r in conn.execute(embed.MESSAGE_SQL, params)] == expected
            assert conn.execute(embed.PENDING_COUNT_SQL, params).fetchone()[0] == len(expected)

    check_selection()
    mid = ids["alloy"]
    conn.execute("DELETE FROM ah.chunk WHERE message_id = %s", (mid,))
    check_selection()
    conn.execute("UPDATE ah.message SET message_class = 'reasoning' WHERE id = %s", (mid,))
    check_selection()
    conn.execute("UPDATE ah.message SET message_class = 'human_prompt', text = 'short' WHERE id = %s", (mid,))
    check_selection()
    text = TEXTS["alloy"] + " changed"
    conn.execute("UPDATE ah.message SET text = %s, content_sha256 = %s WHERE id = %s",
                 (text, embed.sha(text), mid))
    check_selection()
    conn.execute("UPDATE ah.chunk SET source_sha256 = 'stale' WHERE message_id = %s", (ids["photos"],))
    check_selection()
    conn.execute("DELETE FROM ah.message WHERE id = %s", (ids["traefik"],))
    check_selection()
    conn.execute("TRUNCATE ah.chunk")
    check_selection()
    conn.commit()
    # Switching back to an existing model uses the paid cache for unchanged input.
    conn.execute("UPDATE ah.meta SET value = %s WHERE key = 'embedding_model'", (other_model,))
    conn.commit()
    alternate = FakeProvider()
    alternate.model = other_model
    assert run(conn, alternate).api_inputs > 0
    conn.execute("UPDATE ah.meta SET value = %s WHERE key = 'embedding_model'", (MODEL,))
    conn.commit()
    assert run(conn, provider).api_inputs == 1  # only the changed text
    check_selection()


@pytest.mark.parametrize("reset", [False, True])
def test_chunk_completion_waits_for_a_concurrent_message_edit(db, reset):
    conn, ids = db
    run(conn, FakeProvider())
    mid = ids["alloy"]
    if reset:
        conn.execute("UPDATE ah.meta SET value = 'old-input-version' WHERE key = 'embed_input_version'")
    else:
        conn.execute("DELETE FROM ah.chunk WHERE message_id = %s", (mid,))
    conn.commit()
    item = None if reset else next(
        it for it in embed._items(conn, MODEL, 10000) if it.kind == "message" and it.ref == mid)
    with load.connect(DSN) as editor, load.connect(DSN) as worker:
        worker.execute("SET statement_timeout = '5s'")
        worker.commit()
        text = TEXTS["alloy"] + " concurrently edited"
        editor.execute("SET lock_timeout = '1s'")
        editor.execute("UPDATE ah.message SET text = %s, content_sha256 = %s WHERE id = %s",
                       (text, embed.sha(text), mid))
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = (pool.submit(run, worker, FakeProvider()) if item is None
                      else pool.submit(embed._write_chunks, worker, MODEL, item))
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    waiting = conn.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s",
                                           (worker.info.backend_pid,)).fetchone()
                    conn.commit()
                    if waiting and waiting[0] == "Lock":
                        break
                    time.sleep(0.01)
                else:
                    pytest.fail("chunk writer did not reach the locked message")
                if reset:
                    # The loader deletes the parent before cascading into its chunks. A reset
                    # must not hold the chunk while waiting for that parent's lock.
                    editor.execute("DELETE FROM ah.chunk WHERE message_id = %s", (mid,))
            finally:
                editor.commit()
            result = future.result(timeout=6)
            if reset:
                assert isinstance(result, embed.EmbedStats)
                assert result.items > 0
                return
            assert result == 0
    assert conn.execute("SELECT count(*) FROM ah.chunk WHERE message_id = %s", (mid,)).fetchone()[0] == 0
    conn.commit()
    assert run(conn, FakeProvider()).items == 1


def test_chunks_hold_offsets_not_text(db):
    conn, ids = db
    run(conn, FakeProvider())
    cols = {r[0] for r in conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'ah' AND table_name = 'chunk'")}
    assert not cols & {"text", "input", "content"}
    start, end = conn.execute("SELECT char_start, char_end FROM ah.chunk WHERE message_id = %s",
                              (ids["alloy"],)).fetchone()
    assert (start, end) == (0, len(TEXTS["alloy"]))


def test_hybrid_search_finds_paraphrase_by_vector(db):
    conn, ids = db
    provider = FakeProvider()
    run(conn, provider)
    ns = conn.execute("SELECT namespace FROM ah.message WHERE id = %s", (ids["alloy"],)).fetchone()[0]
    q = "why were host labels dropped after reload"
    rows = conn.execute("SELECT message_id, bm25_rank, vec_rank FROM ah.hybrid_search(%s, %s::halfvec, %s)",
                        (q, qvec(provider, q), [ns])).fetchall()
    assert rows and rows[0][0] == ids["alloy"] and rows[0][2] == 1

    bm25_only = conn.execute("SELECT message_id, vec_rank FROM ah.hybrid_search(%s, NULL, %s)",
                             ("traefik", [ns])).fetchall()
    assert bm25_only and bm25_only[0][0] == ids["traefik"] and bm25_only[0][1] is None


def test_embed_skips_while_refresh_holds_lock(db):
    conn, _ids = db
    other = load.connect(DSN)
    try:
        assert load.try_lock(other)
        stats = run(conn, FakeProvider())
        assert stats.skipped == "refresh_running" and stats.items == 0
    finally:
        load.unlock(other)
        other.close()


def test_input_version_change_rechunks_and_only_changed_inputs_cost(db, monkeypatch):
    conn, _ids = db
    provider = FakeProvider()
    run(conn, provider)
    chunks = conn.execute("SELECT count(*) FROM ah.chunk").fetchone()[0]
    provider.inputs = 0
    monkeypatch.setattr(embed, "INPUT_VERSION", "test-next")
    again = run(conn, provider)
    assert provider.inputs == 0 and again.items > 0
    assert conn.execute("SELECT count(*) FROM ah.chunk").fetchone()[0] == chunks
    assert conn.execute("SELECT value FROM ah.meta WHERE key = 'embed_input_version'").fetchone()[0] == "test-next"


# --- embed-gc ------------------------------------------------------

VEC = embed.halfvec_literal(embed.normalise([1.0] * embed.DIMS))


def _orphan(conn, name, age_days):
    conn.execute("INSERT INTO ah.embedding (model, input_sha256, embedding, created_at) "
                 "VALUES (%s, %s, %s::halfvec, now() - make_interval(days => %s))", (MODEL, name, VEC, age_days))


def _meta(conn, key, value_sql):
    conn.execute(f"INSERT INTO ah.meta VALUES (%s, ({value_sql})::text) "
                 "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (key,))


def _present(conn, name):
    return conn.execute("SELECT 1 FROM ah.embedding WHERE model = %s AND input_sha256 = %s",
                        (MODEL, name)).fetchone() is not None


@pytest.fixture
def gc_db(db):
    """Embedded catalogue, drained backlog, last chunk reset 10 days ago, no GC yet."""
    conn, ids = db
    run(conn, FakeProvider())
    _meta(conn, "chunks_reset_at", "now() - interval '10 days'")
    conn.execute("DELETE FROM ah.meta WHERE key = 'embed_gc_at'")
    # one referenced vector old enough to be a candidate by age alone
    conn.execute("UPDATE ah.embedding SET created_at = now() - interval '40 days' WHERE input_sha256 = "
                 "(SELECT input_sha256 FROM ah.chunk WHERE model = %s AND input_sha256 <> '' LIMIT 1)", (MODEL,))
    _orphan(conn, "old-orphan", 40)
    _orphan(conn, "young-orphan", 20)
    conn.commit()
    yield conn, ids


def test_gc_deletes_only_old_unreferenced_vectors(gc_db):
    conn, _ids = gc_db
    before = conn.execute("SELECT count(*) FROM ah.embedding").fetchone()[0]
    dry = embed.gc(conn, dry_run=True, log=lambda *_: None)
    assert (dry.skipped, dry.eligible, dry.deleted) == ("", 1, 0)
    assert conn.execute("SELECT count(*) FROM ah.embedding").fetchone()[0] == before
    assert conn.execute("SELECT 1 FROM ah.meta WHERE key = 'embed_gc_at'").fetchone() is None

    real = embed.gc(conn, log=lambda *_: None)
    assert (real.skipped, real.eligible, real.deleted) == ("", 1, 1)
    assert not _present(conn, "old-orphan") and _present(conn, "young-orphan")
    assert conn.execute("SELECT count(*) FROM ah.embedding").fetchone()[0] == before - 1
    assert conn.execute("SELECT count(*) FROM ah.embedding e WHERE NOT EXISTS (SELECT 1 FROM ah.chunk c "
                        "WHERE c.model = e.model AND c.input_sha256 = e.input_sha256)").fetchone()[0] == 1
    assert conn.execute("SELECT 1 FROM ah.meta WHERE key = 'embed_gc_at'").fetchone()


def test_gc_caps_rows_per_run(gc_db):
    conn, _ids = gc_db
    for i in range(4):
        _orphan(conn, f"old-{i}", 35)
    conn.commit()
    first = embed.gc(conn, max_rows=2, log=lambda *_: None)
    assert (first.eligible, first.deleted) == (5, 2)
    assert embed.gc(conn, max_rows=2, log=lambda *_: None).deleted == 2
    assert embed.gc(conn, max_rows=2, log=lambda *_: None).deleted == 1


@pytest.mark.parametrize("setup, reason", [
    ("DELETE FROM ah.meta WHERE key = 'chunks_reset_at'", "no_reset_marker"),
    ("UPDATE ah.meta SET value = 'not a time' WHERE key = 'chunks_reset_at'", "bad_reset_marker"),
    ("UPDATE ah.meta SET value = (now() - interval '6 days')::text WHERE key = 'chunks_reset_at'",
     "recent_chunk_reset"),
    # any age: a rebuild killed a day ago still blocks GC, although the embedder ignores it after 3 h
    ("INSERT INTO ah.meta VALUES ('rebuild_in_progress', (now() - interval '1 day')::text)", "rebuild_in_progress"),
    ("DELETE FROM ah.chunk WHERE ctid IN (SELECT ctid FROM ah.chunk WHERE message_id IS NOT NULL LIMIT 1)",
     "backlog_pending"),
])
def test_gc_guards_skip_without_deleting(gc_db, setup, reason):
    conn, _ids = gc_db
    conn.execute(setup)
    conn.commit()
    stats = embed.gc(conn, log=lambda *_: None)
    assert stats.skipped == reason and stats.deleted == 0
    assert _present(conn, "old-orphan")


def test_gc_skips_while_embed_or_refresh_lock_held(gc_db):
    conn, _ids = gc_db
    other = load.connect(DSN)
    try:
        other.execute("SELECT pg_advisory_lock(%s)", (embed.EMBED_LOCK,))
        other.commit()
        assert embed.gc(conn, log=lambda *_: None).skipped == "embed_running"
        other.execute("SELECT pg_advisory_unlock(%s)", (embed.EMBED_LOCK,))
        assert load.try_lock(other)
        assert embed.gc(conn, log=lambda *_: None).skipped == "refresh_running"
    finally:
        load.unlock(other)
        other.close()
    assert _present(conn, "old-orphan")


def test_embed_run_gcs_at_most_once_per_interval(gc_db):
    conn, _ids = gc_db
    first = embed.run(conn, FakeProvider(), cap_tokens=0, daily_cap=0, log=lambda *_: None, gc_interval_hours=24)
    assert first.gc and first.gc["deleted"] == 1 and not _present(conn, "old-orphan")
    _orphan(conn, "later-orphan", 40)
    conn.commit()
    second = embed.run(conn, FakeProvider(), cap_tokens=0, daily_cap=0, log=lambda *_: None, gc_interval_hours=24)
    assert second.gc is None and _present(conn, "later-orphan")
    # the embed lock is released afterwards
    assert conn.execute("SELECT pg_try_advisory_lock(%s)", (embed.EMBED_LOCK,)).fetchone()[0]
    conn.execute("SELECT pg_advisory_unlock(%s)", (embed.EMBED_LOCK,))
    conn.commit()


def _reset_age(conn):
    return conn.execute("SELECT now() - value::timestamptz FROM ah.meta WHERE key = 'chunks_reset_at'").fetchone()[0]


def test_input_version_rechunk_marks_chunk_reset(gc_db, monkeypatch):
    conn, _ids = gc_db
    monkeypatch.setattr(embed, "INPUT_VERSION", "test-gc-next")
    run(conn, FakeProvider())
    assert _reset_age(conn).total_seconds() < 60


def test_rebuild_marks_chunk_reset_at_start_and_end(gc_db, monkeypatch):
    conn, _ids = gc_db
    seen = {}

    def fake_refresh(c, *a, **k):
        seen["reset_age"] = _reset_age(c)
        seen["flag"] = c.execute("SELECT 1 FROM ah.meta WHERE key = 'rebuild_in_progress'").fetchone()
        c.execute("UPDATE ah.meta SET value = (now() - interval '1 hour')::text WHERE key = 'chunks_reset_at'")
        c.commit()
        return load.RunStats()

    monkeypatch.setattr(load, "cold_tier_ok", lambda cold: True)
    monkeypatch.setattr(load, "refresh", fake_refresh)
    load.rebuild(conn, None, None, None, log=lambda *_: None)
    assert seen["flag"] and seen["reset_age"].total_seconds() < 60
    assert _reset_age(conn).total_seconds() < 60          # rewritten when the rebuild finished
    assert conn.execute("SELECT 1 FROM ah.meta WHERE key = 'rebuild_in_progress'").fetchone() is None


def test_embed_run_survives_a_failing_gc_and_retries_next_day(gc_db, monkeypatch):
    conn, _ids = gc_db
    monkeypatch.setattr(embed, "GC_COUNT_SQL", "SELECT count(*) FROM ah.no_such_table")
    stats = embed.run(conn, FakeProvider(), cap_tokens=0, daily_cap=0, log=lambda *_: None, gc_interval_hours=24)
    assert stats.gc and stats.gc["skipped"] == "error" and _present(conn, "old-orphan")
    assert conn.execute("SELECT 1 FROM ah.meta WHERE key = 'embed_gc_at'").fetchone()


@pytest.fixture
def upstream():
    """Local HTTP process-edge fixture; no credentials or external provider."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Response(TypedDict):
        status: int
        body: dict | str

    response: Response = {"status": 402, "body": {"error": {"code": "insufficient_quota"}}}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if response["status"] == 0:
                self.connection.close()
                return
            self.send_response(response["status"])
            if response["body"] == "broken-chunk":
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if response["body"] == "broken-chunk":
                self.wfile.write(b"invalid-chunk-size\r\n")
                self.close_connection = True
                return
            data = response["body"]
            if response["status"] == 200 and response["body"] == "malformed":
                self.wfile.write(b"not JSON")
                return
            if response["status"] == 200:
                data = {"data": [{"index": i, "embedding": [1.0] + [0.0] * 1023}
                                 for i in range(len(body["input"]))]}
            self.wfile.write(json.dumps(data).encode())

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    provider = embed.Provider("fake-http", MODEL, "", f"http://127.0.0.1:{server.server_port}")
    try:
        yield provider, response
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def scrape_embed(directory):
    from agent_history.metrics.catalogue import RunCollector
    from agent_history.metrics.collection import State, exposition

    return exposition(list(RunCollector(directory).collect()), State(directory / "collection-state"))


@pytest.mark.parametrize(("status", "body", "reason"), [
    (401, {}, "auth"), (403, {}, "auth"), (402, {}, "billing_quota"),
    (429, {"error": {"code": "insufficient_quota"}}, "billing_quota"),
    (429, {"error": {"type": "billing_hard_limit_reached"}}, "billing_quota"),
    (429, {"error": {"message": "quota billing echoed input"}}, "rate_limit"),
    (429, {"error": {"code": ["insufficient_quota"]}}, "rate_limit"),
    (429, "broken-chunk", "rate_limit"),
    (404, {}, "route"), (500, {}, "provider_error"), (503, {}, "provider_error"),
    (408, {}, "network"), (0, {}, "network"), (200, "malformed", "other"),
])
def test_http_run_failure_reason_and_success_clear(db, upstream, tmp_path, monkeypatch, status, body, reason):
    conn, _ids = db
    provider, response = upstream
    response.update(status=status, body=body)
    # Only retry backoff is replaced; HTTP, run orchestration and DB are real.
    monkeypatch.setattr(embed.time, "sleep", lambda _delay: None)
    path = tmp_path / "agent-history-embed.prom"
    import json
    with pytest.raises(json.JSONDecodeError if status == 200 else embed.ProviderError):
        run(conn, provider)
    # The CLI makes a fresh stats object when run raises: preserve that real boundary.
    embed.write_metrics(conn, embed.EmbedStats(), False, path)
    output = scrape_embed(tmp_path)
    assert f'agent_history_embed_last_failure_reason{{reason="{reason}"}} 1' in output
    assert "agent_history_embed_run_success 0" in output
    assert "echoed input" not in output
    response.update(status=200, body={})
    stats = run(conn, provider)
    embed.write_metrics(conn, stats, True, path)
    output = scrape_embed(tmp_path)
    assert "agent_history_embed_last_failure_reason" not in output
    assert "agent_history_embed_run_success 1" in output


def test_embed_existing_family_exposition_matches_main(tmp_path):
    from pathlib import Path

    from agent_history.metrics.catalogue import RUN_METRICS

    lines = [name + ('{' + labels[0] + '="none"}' if labels else '') + ' 1'
             for name, labels in RUN_METRICS.items() if name.startswith("agent_history_embed_")
             and name != "agent_history_embed_last_failure_reason"]
    lines.append('agent_history_embed_last_failure_reason{reason="auth"} 1')
    (tmp_path / "agent-history-embed.prom").write_text("\n".join(lines) + "\n")
    output = scrape_embed(tmp_path)
    existing = "\n".join(line for line in output.splitlines()
                         if "agent_history_embed_last_failure_reason" not in line) + "\n"
    assert existing == (Path(__file__).parent / "fixtures/embed_metrics_main.prom").read_text()
    assert 'agent_history_embed_last_failure_reason{reason="auth"} 1' in output
    # The new family's vocabulary is isolated from all existing skip-reason families.
    (tmp_path / "agent-history-embed.prom").write_text(
        'agent_history_embed_last_failure_reason{reason="daily_cap"} 1\n'
        'agent_history_embed_run_skipped{reason="auth"} 1\n'
    )
    assert scrape_embed(tmp_path) == "\n"

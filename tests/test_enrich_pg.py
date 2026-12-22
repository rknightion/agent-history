"""The enrich worker against the disposable test database, with a scripted model client.

Skipped unless AGENT_HISTORY_TEST_DSN names a *_test database (see test_loader_pg.py). Sessions are
synthetic rows; the model client is a fake except in the one HTTP end-to-end test.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)

psycopg = pytest.importorskip("psycopg")

from opentelemetry.sdk.metrics import MeterProvider  # noqa: E402
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint  # noqa: E402

from agent_history import embed, enrich, load, telemetry, vocab  # noqa: E402
from agent_history.embed import ProviderError  # noqa: E402

NS = "claude-synthetic"
SUMMARY = {
    "title": "Synthetic work",
    "objective": "Do the synthetic thing.",
    "narrative": "It was done.",
    "outcomes": ["one"],
    "unfinished": [],
    "status": "completed",
    "project": "from-model",
    "work_kind": "bug-fix",
}
VOCAB = {
    "work_kind": [
        {"value": "feature", "description": "New behaviour."},
        {"value": "bug-fix", "description": "A defect fixed."},
    ],
    "topics": [
        {"slug": "alpha", "description": "Alpha work."},
        {"slug": "beta", "description": "Beta work."},
        {"slug": "gamma", "description": "Gamma work."},
    ],
}
PROSE = "please refactor the synthetic widget so that the frobnicator is configurable "


class FakeClient:
    """Scripted model calls. summaries / tags: a callable(session text) returning an Outcome."""

    def __init__(self, summary=None, tags=None):
        self.summary = summary or (lambda text: usage(value=dict(SUMMARY)))
        self.tags = tags or (
            lambda text: enrich.Outcome(
                value={"alpha": 0.9, "beta": 0.2, "gamma": 0.19}, input_tokens=4000
            )
        )
        self.calls: list[tuple[str, str]] = []
        self.lock = threading.Lock()

    def summarise(self, model, effort, prompt, text, work_kinds):
        with self.lock:
            self.calls.append(("summary", text))
        return self.summary(text)

    def decide(self, model, text, topics):
        with self.lock:
            self.calls.append(("tags", text))
        return self.tags(text)

    def steps(self, step):
        return [c for c in self.calls if c[0] == step]


def usage(**values: Any) -> enrich.Outcome:
    """An outcome with the synthetic summary call usage."""
    return enrich.Outcome(input_tokens=12000, output_tokens=9000, reasoning_tokens=8000, **values)


@pytest.fixture
def db():
    conn = load.connect(DSN)
    load.apply_schema(conn, force=True)
    conn.execute(
        "TRUNCATE " + ", ".join(f"ah.{t}" for t in load.DATA_TABLES) + " RESTART IDENTITY CASCADE"
    )
    conn.execute(
        "TRUNCATE ah.session_summary, ah.session_topic, ah.enrich_failure, ah.enrich_call, "
        "ah.tag_vocab, ah.chunk CASCADE"
    )
    conn.execute("DELETE FROM ah.meta WHERE key = 'rebuild_in_progress'")
    conn.execute(
        "INSERT INTO ah.model_pricing (model, effective_from, input_per_mtok, cached_input_per_mtok, "
        "output_per_mtok, source) VALUES ('gpt-6-luna', '2000-01-01', 0.10, 0.01, 0.50, 'synthetic') "
        "ON CONFLICT DO NOTHING"
    )
    vocab.load(conn, vocab.parse(VOCAB))
    conn.commit()
    yield conn
    conn.rollback()
    # Leave nothing behind: a later test's embed pass would otherwise find these summaries.
    conn.execute(
        "TRUNCATE ah.session_summary, ah.session_topic, ah.enrich_failure, ah.enrich_call, "
        "ah.tag_vocab, ah.chunk CASCADE"
    )
    conn.execute("DELETE FROM ah.model_pricing WHERE source = 'synthetic'")
    conn.execute("DELETE FROM ah.meta WHERE key = 'rebuild_in_progress'")
    conn.commit()
    conn.close()


def make_session(
    conn,
    uid,
    *,
    namespace=NS,
    ended="2 hours",
    prompts=(PROSE * 10,),
    replies=("done",),
    subagent=False,
    stub=False,
    fingerprint="fp-1",
    open_turn=False,
):
    profile = namespace.split("-", 1)[1]
    source = conn.execute(
        "INSERT INTO ah.source_file (rel_path, namespace, agent, profile, file_role, tier) "
        "VALUES (%s, %s, 'claude', %s, 'main', 'hot') RETURNING id",
        (f"{namespace}/{uid}.jsonl", namespace, profile),
    ).fetchone()[0]
    sid = conn.execute(
        "INSERT INTO ah.session (agent, session_uid, agent_id, is_stub, namespace, profile, is_subagent, "
        "first_event_at, last_event_at, cwd) VALUES ('claude', %s, %s, %s, %s, %s, %s, "
        "now() - %s::interval - interval '1 hour', now() - %s::interval, '/work/widget') RETURNING id",
        (uid, "agent-1" if subagent else "", stub, namespace, profile, subagent, ended, ended),
    ).fetchone()[0]
    seq = 0
    for cls, texts in (("human_prompt", prompts), ("assistant_text", replies)):
        for text in texts:
            seq += 1
            conn.execute(
                "INSERT INTO ah.message (agent, event_uid, session_id, namespace, profile, ts, role, "
                "message_class, text, content_sha256, source_id, byte_offset, byte_length, seq) VALUES "
                "('claude', %s, %s, %s, %s, now() - %s::interval - interval '30 minutes' + %s * interval '1 second', "
                "%s, %s, %s, %s, %s, %s, 1, %s)",
                (
                    f"{uid}-{seq}",
                    sid,
                    namespace,
                    profile,
                    ended,
                    seq,
                    "user" if cls == "human_prompt" else "assistant",
                    cls,
                    text,
                    hashlib.sha256(text.encode()).hexdigest(),
                    source,
                    seq,
                    seq,
                ),
            )
    conn.execute(
        "INSERT INTO ah.session_rollup (session_id, computed_at, content_fingerprint, final_turn_status) "
        "VALUES (%s, now(), %s, %s)",
        (sid, fingerprint, "open" if open_turn else "completed"),
    )
    conn.commit()
    return sid


def settings(**overrides):
    values: dict[str, Any] = {"namespaces": [NS], "concurrency": 2, "daily_budget_usd": 100.0}
    values.update(overrides)
    return enrich.Settings(**values)


def run(conn, client, **overrides):
    return enrich.run(conn, settings(**overrides), client)


def due(conn, **overrides):
    v = enrich.load_vocabulary(conn)
    s = settings(**overrides)
    rows = enrich.candidates(conn, v, s.namespaces, 100)
    conn.commit()
    return {c.session_uid: (c.summary_due, c.tags_due) for c in rows}


def test_queue_is_settled_non_stub_roots_in_namespaces_newest_first(db):
    make_session(db, "older", ended="3 hours")
    make_session(db, "newer", ended="1 hour")
    make_session(db, "still-open", ended="5 minutes")
    make_session(db, "open-turn", ended="2 hours", open_turn=True)
    make_session(db, "a-subagent", subagent=True)
    make_session(db, "a-stub", stub=True)
    make_session(db, "elsewhere", namespace="claude-elsewhere")
    v = enrich.load_vocabulary(db)
    order = [c.session_uid for c in enrich.candidates(db, v, [NS], 100)]
    assert order == ["newer", "older"]
    assert [c.session_uid for c in enrich.candidates(db, v, [NS], 1)] == ["newer"]
    assert [c.session_uid for c in enrich.candidates(db, v, [NS], 100, "older")] == ["older"]
    db.commit()


def test_rebuild_marker_of_any_age_and_a_held_refresh_skip_the_pass(db):
    make_session(db, "s1")
    db.execute("INSERT INTO ah.meta VALUES ('rebuild_in_progress', '2000-01-01 00:00:00+00')")
    db.commit()
    client = FakeClient()
    assert run(db, client).skipped == "rebuild_in_progress"
    db.execute("DELETE FROM ah.meta WHERE key = 'rebuild_in_progress'")
    db.commit()
    other = load.connect(DSN)
    try:
        assert load.try_lock(other)
        assert run(db, client).skipped == "refresh_running"
    finally:
        load.unlock(other)
        other.close()
    assert client.calls == []


def test_a_rebuild_starting_mid_pass_stops_it_before_the_next_batch(db):
    make_session(db, "a", ended="1 hour")
    make_session(db, "b", ended="2 hours")

    def summary(text):
        writer = load.connect(DSN)
        try:
            writer.execute(
                "INSERT INTO ah.meta VALUES ('rebuild_in_progress', now()::text) ON CONFLICT DO NOTHING"
            )
            writer.commit()
        finally:
            writer.close()
        return usage(value=dict(SUMMARY))

    client = FakeClient(summary=summary)
    stats = run(db, client, concurrency=1)
    assert stats.sessions == 1 and stats.skipped == "rebuild_in_progress"
    assert len(client.steps("summary")) == 1
    db.commit()


def test_a_slow_call_does_not_hold_back_the_sessions_after_it(db):
    # A pass keeps every slot busy: while the newest session's summary is still running, the
    # sessions queued after it start and finish.
    make_session(db, "slow", ended="1 hour", prompts=("slowmarker " + PROSE * 10,))
    make_session(db, "b", ended="2 hours")
    make_session(db, "c", ended="3 hours", prompts=("lastmarker " + PROSE * 10,))
    last_started = threading.Event()
    waited = []

    def summary(text):
        if "lastmarker" in text:
            last_started.set()
        elif "slowmarker" in text:
            waited.append(last_started.wait(10))
        return usage(value=dict(SUMMARY))

    stats = run(db, FakeClient(summary=summary), concurrency=2)
    assert waited == [True]
    assert (stats.sessions, stats.summarised, stats.tagged) == (3, 3, 3)


def test_one_pass_summarises_and_tags_then_nothing_is_due(db):
    sid = make_session(db, "s1")
    client = FakeClient()
    stats = run(db, client)
    assert (stats.summarised, stats.tagged, stats.failed_steps) == (1, 1, 0)
    row = db.execute(
        "SELECT source, model, effort, status, work_kind, content_fingerprint, prompt_version, "
        "journal_conversation_id, journal_revision_id, session_id, namespace, classification, project, "
        "input_tokens, output_tokens, reasoning_tokens, cost_usd, outcomes FROM ah.session_summary"
    ).fetchone()
    expected_cost = db.execute(
        "SELECT ah.priced_usd('gpt-6-luna', current_date, 12000, 0, 0, 0, 9000)"
    ).fetchone()[0]
    assert row == (
        "catalogue",
        "gpt-6-luna",
        "max",
        "completed",
        "bug-fix",
        "fp-1",
        enrich.PROMPT_VERSION,
        "ah:claude:s1:",
        enrich.summary_revision("fp-1", SUMMARY),
        sid,
        NS,
        "personal",
        "from-model",
        12000,
        9000,
        8000,
        expected_cost,
        ["one"],
    )
    tags = db.execute(
        "SELECT topic, provenance, confidence, vocab_version, content_fingerprint, session_id "
        "FROM ah.session_topic ORDER BY topic"
    ).fetchall()
    version = vocab.version(db)
    # The 0.2 floor: beta (0.2) is stored, gamma (0.19) is not.
    assert [(t[0], t[1], float(t[2]), t[3], t[4], t[5]) for t in tags] == [
        ("alpha", "decisions", 0.9, version, "fp-1", sid),
        ("beta", "decisions", 0.2, version, "fp-1", sid),
    ]
    ledger = db.execute(
        "SELECT step, outcome, version, cost_usd > 0 FROM ah.enrich_call ORDER BY step"
    ).fetchall()
    assert ledger == [("summary", "ok", enrich.PROMPT_VERSION, True), ("tags", "ok", version, True)]
    db.commit()
    # Committed, not just visible to the worker's own connection.
    other = load.connect(DSN)
    try:
        assert other.execute(
            "SELECT (SELECT count(*) FROM ah.session_summary), (SELECT count(*) FROM ah.session_topic), "
            "(SELECT count(*) FROM ah.enrich_call)"
        ).fetchone() == (1, 2, 2)
    finally:
        other.close()
    assert due(db) == {}
    assert run(db, client).summarised == 0 and len(client.calls) == 2


def test_each_step_has_its_own_staleness(db):
    sid = make_session(db, "s1")
    run(db, FakeClient())
    db.execute(
        "UPDATE ah.session_rollup SET content_fingerprint = 'fp-2' WHERE session_id = %s", (sid,)
    )
    db.commit()
    assert due(db) == {"s1": (True, True)}
    run(db, FakeClient())
    assert due(db) == {}
    # A vocabulary edit makes only the tags stale.
    vocab.load(db, vocab.parse({**VOCAB, "topics": VOCAB["topics"][:2]}))
    db.commit()
    assert due(db) == {"s1": (False, True)}
    run(db, FakeClient())
    # A different prompt version (or a journal row) makes only the summary stale.
    db.execute("UPDATE ah.session_summary SET prompt_version = 'summary-v0'")
    db.commit()
    assert due(db) == {"s1": (True, False)}
    db.execute(
        "UPDATE ah.session_summary SET prompt_version = %s, source = 'agentic-journal'",
        (enrich.PROMPT_VERSION,),
    )
    db.commit()
    assert due(db) == {"s1": (True, False)}


def test_no_active_topics_means_no_tagging(db):
    make_session(db, "s1")
    vocab.load(db, vocab.parse({"work_kind": [], "topics": []}))
    db.commit()
    assert due(db) == {"s1": (True, False)}
    client = FakeClient(
        summary=lambda text: usage(value={k: v for k, v in SUMMARY.items() if k != "work_kind"})
    )
    stats = run(db, client)
    assert (stats.summarised, stats.tagged) == (1, 0) and client.steps("tags") == []
    assert db.execute("SELECT work_kind FROM ah.session_summary").fetchone() == (None,)
    db.commit()


def test_resummary_keeps_the_row_id_and_its_chunk_link(db):
    sid = make_session(db, "s1")
    journal = db.execute(
        "INSERT INTO ah.session_summary (journal_conversation_id, session_id, journal_revision_id, "
        "namespace, title, analysed_at, agent, session_uid, agent_id) VALUES ('journal-1', %s, 'rev-1', "
        "%s, 'old', now(), 'claude', 's1', '') RETURNING id",
        (sid, NS),
    ).fetchone()[0]
    db.execute(
        "INSERT INTO ah.session_topic (journal_conversation_id, topic, session_id, provenance, "
        "session_agent, session_uid, session_agent_id) VALUES ('journal-1', 'free-form', %s, "
        "'agentic-journal', 'claude', 's1', '')",
        (sid,),
    )
    chunk = db.execute(
        "INSERT INTO ah.chunk (summary_id, session_id, namespace, ts, chunk_no, char_start, char_end, "
        "source_sha256, model, input_sha256) VALUES (%s, %s, %s, now(), 0, 0, 3, 'rev-1', 'emb', 'x') "
        "RETURNING id",
        (journal, sid, NS),
    ).fetchone()[0]
    db.commit()
    run(db, FakeClient())
    row = db.execute(
        "SELECT id, journal_conversation_id, journal_revision_id, source, title FROM ah.session_summary"
    ).fetchall()
    assert row == [
        (
            journal,
            "journal-1",
            enrich.summary_revision("fp-1", SUMMARY),
            "catalogue",
            "Synthetic work",
        )
    ]
    assert db.execute("SELECT summary_id FROM ah.chunk WHERE id = %s", (chunk,)).fetchone() == (
        journal,
    )
    # Topic rows of both provenances were replaced, keyed by the journal's conversation id.
    assert db.execute(
        "SELECT DISTINCT journal_conversation_id, provenance FROM ah.session_topic"
    ).fetchall() == [("journal-1", "decisions")]
    # The embedder sees the new revision and re-embeds that summary.
    pending = db.execute(embed.SUMMARY_SQL, {"model": "emb", "lim": 10}).fetchall()
    assert [p[0] for p in pending] == [journal] and pending[0][1] == enrich.summary_revision(
        "fp-1", SUMMARY
    )
    db.commit()


def test_regenerated_summary_text_changes_the_revision_and_keeps_the_row(db):
    make_session(db, "s1")
    run(db, FakeClient())
    summary_id, first = db.execute(
        "SELECT id, journal_revision_id FROM ah.session_summary"
    ).fetchone()
    # The embedder has embedded the current revision: nothing is pending.
    db.execute(
        "INSERT INTO ah.chunk (summary_id, session_id, namespace, ts, chunk_no, char_start, char_end, "
        "source_sha256, model, input_sha256) SELECT id, session_id, namespace, now(), 0, 0, 3, "
        "journal_revision_id, 'emb', 'x' FROM ah.session_summary"
    )
    db.commit()
    assert db.execute(embed.SUMMARY_SQL, {"model": "emb", "lim": 10}).fetchall() == []
    # enrich retag --summaries: same fingerprint and prompt version, different text.
    changed = {**SUMMARY, "narrative": "It was done again, another way."}
    enrich.retag(db, summaries=True)
    db.commit()
    run(db, FakeClient(summary=lambda text: usage(value=dict(changed))))
    second = db.execute(
        "SELECT id, journal_revision_id, narrative FROM ah.session_summary"
    ).fetchall()
    assert len(second) == 1 and second[0][0] == summary_id and second[0][2] == changed["narrative"]
    assert second[0][1] != first and second[0][1].startswith(f"fp-1:{enrich.PROMPT_VERSION}:")
    pending = db.execute(embed.SUMMARY_SQL, {"model": "emb", "lim": 10}).fetchall()
    assert [(p[0], p[1]) for p in pending] == [(summary_id, second[0][1])]
    # The same text again keeps the revision, so nothing new is embedded.
    enrich.retag(db, summaries=True)
    db.commit()
    run(db, FakeClient(summary=lambda text: usage(value=dict(changed))))
    assert db.execute("SELECT journal_revision_id FROM ah.session_summary").fetchone() == (
        second[0][1],
    )
    db.commit()


def test_tiny_sessions_get_a_deterministic_row_and_no_calls(db):
    make_session(db, "no-prompt", prompts=(), replies=("x" * 2000,))
    make_session(db, "short", prompts=("fix the build\nplease",), replies=("ok",), ended="3 hours")
    client = FakeClient()
    stats = run(db, client)
    assert client.calls == [] and stats.deterministic == 2
    rows = db.execute(
        "SELECT session_uid, title, status, model, cost_usd, outcomes, prompt_version FROM "
        "ah.session_summary ORDER BY session_uid"
    ).fetchall()
    assert rows == [
        ("no-prompt", "(no content)", "unclear", "none", 0, [], enrich.PROMPT_VERSION),
        ("short", "fix the build", "unclear", "none", 0, [], enrich.PROMPT_VERSION),
    ]
    assert db.execute("SELECT count(*) FROM ah.session_topic").fetchone() == (0,)
    db.commit()
    assert due(db) == {}


def test_failures_back_off_then_cap(db):
    make_session(db, "s1")
    client = FakeClient(summary=lambda text: usage(reason="other"))
    stats = run(db, client)
    assert (stats.failed_steps, stats.tagged) == (1, 1)
    assert db.execute(
        "SELECT step, attempts, last_reason, content_fingerprint FROM ah.enrich_failure"
    ).fetchall() == [("summary", 1, "other", "fp-1")]
    # The failed call still cost money: it is in the ledger the budget reads.
    assert db.execute(
        "SELECT outcome, cost_usd > 0 FROM ah.enrich_call WHERE step = 'summary'"
    ).fetchall() == [("failed", True)]
    db.commit()
    assert due(db) == {}  # 5 minutes have not passed
    schedule = {1: 5, 2: 30, 3: 120, 4: 1440}
    for attempts, minutes in schedule.items():
        for elapsed, expected in ((minutes - 1, {}), (minutes + 1, {"s1": (True, False)})):
            db.execute(
                "UPDATE ah.enrich_failure SET attempts = %s, last_at = now() - %s * interval '1 minute'",
                (attempts, elapsed),
            )
            db.commit()
            assert due(db) == expected, (attempts, elapsed)
    db.execute("UPDATE ah.enrich_failure SET attempts = 5, last_at = now() - interval '30 days'")
    db.commit()
    assert due(db) == {}
    # Only changed content retries a capped step, and its attempts start again.
    db.execute("UPDATE ah.session_rollup SET content_fingerprint = 'fp-2'")
    db.commit()
    assert due(db) == {"s1": (True, True)}
    run(db, client)
    assert db.execute("SELECT attempts, content_fingerprint FROM ah.enrich_failure").fetchone() == (
        1,
        "fp-2",
    )
    run(db, FakeClient())  # not yet due: the new failure is a minute old
    db.execute("UPDATE ah.enrich_failure SET last_at = now() - interval '6 minutes'")
    db.commit()
    run(db, FakeClient())
    assert db.execute("SELECT count(*) FROM ah.enrich_failure").fetchone() == (0,)
    db.commit()


def test_transient_failure_stops_the_pass_and_systemic_blames_no_session(db):
    for uid, ended in (("a", "1 hour"), ("b", "2 hours"), ("c", "3 hours")):
        make_session(db, uid, ended=ended)

    def down(text):
        raise ProviderError(503, "down", "provider_error")

    stats = run(db, FakeClient(summary=down), concurrency=1)
    # The first session's summary was recorded against it; the pass stopped there.
    assert stats.sessions == 1 and stats.failed_steps == 1 and stats.tagged == 1
    db.commit()

    def denied(text):
        raise ProviderError(401, "denied", "auth")

    db.execute("TRUNCATE ah.enrich_failure")
    db.commit()
    with pytest.raises(ProviderError):
        run(db, FakeClient(summary=denied, tags=denied), concurrency=1)
    assert db.execute("SELECT count(*) FROM ah.enrich_failure").fetchone() == (0,)
    db.commit()


def test_a_transient_reason_returned_as_an_outcome_also_stops_the_pass(db):
    # A stream that ends in response.failed comes back as an outcome, not an exception.
    for uid, ended in (("a", "1 hour"), ("b", "2 hours"), ("c", "3 hours")):
        make_session(db, uid, ended=ended)
    stats = run(db, FakeClient(summary=lambda text: usage(reason="provider_error")), concurrency=1)
    assert stats.sessions == 1 and stats.failed_steps == 1 and stats.tagged == 1
    assert db.execute("SELECT session_uid, last_reason FROM ah.enrich_failure").fetchall() == [
        ("a", "provider_error")
    ]
    db.commit()


def test_a_systemic_reason_with_paid_usage_is_spent_but_blames_no_session(db):
    # Decisions paid for an earlier batch, then a later one was refused for the whole account.
    make_session(db, "a")
    tags = lambda text: enrich.Outcome(reason="auth", input_tokens=4000)
    with pytest.raises(ProviderError) as caught:
        run(db, FakeClient(tags=tags), concurrency=1)
    assert caught.value.reason == "auth"
    assert db.execute("SELECT count(*) FROM ah.enrich_failure").fetchone() == (0,)
    assert db.execute(
        "SELECT outcome, input_tokens, cost_usd > 0 FROM ah.enrich_call WHERE step = 'tags'"
    ).fetchall() == [("failed", 4000, True)]
    db.commit()


def test_systemic_failures_are_counted_as_enrichment_steps(db, monkeypatch):
    # One failure raised by the call and one returned as an outcome: both were attempts.
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("synthetic")
    monkeypatch.setattr(telemetry, "meter", lambda: meter)
    make_session(db, "a")

    def denied(text):
        raise ProviderError(401, "denied", "auth")

    tags = lambda text: enrich.Outcome(reason="billing_quota", input_tokens=4000)
    with pytest.raises(ProviderError):
        run(db, FakeClient(summary=denied, tags=tags), concurrency=1)
    data = reader.get_metrics_data()
    assert data is not None
    counted = {
        tuple(sorted((point.attributes or {}).items())): point.value
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "agent_history.enrich.steps"
        for point in metric.data.data_points
        if isinstance(point, NumberDataPoint)
    }
    assert counted == {
        (
            ("agent_history.enrich.step", step),
            ("agent_history.outcome", "error"),
            ("error.type", reason),
        ): 1
        for step, reason in (("summary", "auth"), ("tags", "billing_quota"))
    }
    db.commit()


def test_daily_budget_stops_starting_calls(db):
    for uid, ended in (("a", "1 hour"), ("b", "2 hours"), ("c", "3 hours")):
        make_session(db, uid, ended=ended)
    db.execute(
        "INSERT INTO ah.enrich_call (agent, session_uid, agent_id, step, outcome, model, cost_usd) "
        "VALUES ('claude', 'earlier', '', 'summary', 'ok', 'gpt-6-luna', 1.5), "
        "('claude', 'yesterday', '', 'summary', 'ok', 'gpt-6-luna', 50)"
    )
    db.execute(
        "UPDATE ah.enrich_call SET at = now() - interval '1 day' WHERE session_uid = 'yesterday'"
    )
    db.commit()
    client = FakeClient()
    stats = run(db, client, daily_budget_usd=1.5)
    assert client.calls == [] and stats.skipped == "deferred_budget" and stats.deferred == 3
    # Under budget, one session's calls push today's spend over it and the pass stops there.
    stats = run(db, client, daily_budget_usd=1.5001, concurrency=1)
    assert stats.sessions == 1 and stats.deferred == 2 and stats.skipped == "deferred_budget"
    assert {c[0] for c in client.calls} == {"summary", "tags"} and len(client.calls) == 2
    db.commit()


def test_unpriced_models_skip_the_pass(db):
    make_session(db, "s1")
    client = FakeClient()
    assert (
        enrich.run(db, settings(summary_model="synthetic-unpriced"), client).skipped == "unpriced"
    )
    assert client.calls == []
    db.commit()


def test_retag_marks_tags_or_summaries_stale(db):
    make_session(db, "s1")
    make_session(db, "s2", ended="3 hours")
    client = FakeClient(tags=lambda text: enrich.Outcome(value={"alpha": 0.9}, input_tokens=10))
    run(db, client)
    db.execute("UPDATE ah.session_topic SET topic = 'beta' WHERE session_uid = 's2'")
    db.commit()
    assert enrich.retag(db, topic="beta") == {"tags": 1}
    db.commit()
    assert due(db) == {"s2": (False, True)}
    assert enrich.retag(db) == {"tags": 1}  # s1; s2's row is already superseded
    db.commit()
    assert due(db) == {"s1": (False, True), "s2": (False, True)}
    run(db, client)
    assert enrich.retag(db, summaries=True) == {"summaries": 2}
    db.commit()
    assert due(db) == {"s1": (True, False), "s2": (True, False)}


def test_retag_by_topic_clears_those_sessions_tagging_retry_state(db):
    make_session(db, "s1")
    make_session(db, "s2", ended="3 hours")
    run(db, FakeClient(tags=lambda text: enrich.Outcome(value={"alpha": 0.9}, input_tokens=10)))
    db.execute("UPDATE ah.session_topic SET topic = 'beta' WHERE session_uid = 's2'")
    # Both sessions then hit the tagging cap at their current content.
    db.execute(
        "INSERT INTO ah.enrich_failure (agent, session_uid, agent_id, step, attempts, last_reason, "
        "last_at, content_fingerprint) SELECT 'claude', uid, '', 'tags', 5, 'other', "
        "now() - interval '30 days', 'fp-1' FROM unnest(ARRAY['s1', 's2']) uid"
    )
    db.execute("UPDATE ah.enrich_call SET superseded = true WHERE session_uid = 's1'")
    db.commit()
    assert due(db) == {}
    assert enrich.retag(db, topic="beta") == {"tags": 1}
    db.commit()
    # The retag requeues the selected session only; the other keeps its retry state.
    assert due(db) == {"s2": (False, True)}
    assert db.execute("SELECT session_uid FROM ah.enrich_failure").fetchall() == [("s1",)]
    db.commit()


def test_question_answers_reach_the_model_from_the_stored_tool_results(db):
    sid = make_session(db, "s1")
    calls = (
        ("q1", "AskUserQuestion", 'User has answered your questions: "Ship it?"="yes, ship it"'),
        ("q2", "request_user_input", '{"answers": {"scope": {"answers": ["only the widget"]}}}'),
        ("r1", "Read", "file body that is never sent"),
    )
    for n, (uid, tool, output) in enumerate(calls, 1):
        db.execute(
            "INSERT INTO ah.tool_call (agent, call_uid, session_id, tool_name, started_at, outcome, "
            "source_id, byte_offset, seq) VALUES ('claude', %s, %s, %s, now() - interval '150 minutes', "
            "'ok', 0, 0, %s)",
            (uid, sid, tool, 10 + n),
        )
        db.execute(
            "INSERT INTO ah.tool_io (agent, io_uid, session_id, namespace, profile, kind, tool_name, "
            "call_uid, ts, output_text, source_id, byte_offset) VALUES ('claude', %s, %s, %s, "
            "'synthetic', 'call', %s, %s, now(), %s, 0, 0)",
            (uid, sid, NS, tool, uid, output),
        )
    db.commit()
    client = FakeClient()
    run(db, client)
    (_, text), *_ = client.steps("summary")
    assert (
        'tool AskUserQuestion: answer: User has answered your questions: "Ship it?"="yes, ship it"'
        in text
    )
    assert "tool request_user_input: answer: " + calls[1][2] in text
    assert "tool Read\n" in text and "never sent" not in text
    db.commit()


@pytest.fixture
def gateway():
    """A local streaming Responses and Decisions endpoint; no credentials or external provider."""
    state: dict[str, Any] = {"summary": json.dumps(SUMMARY), "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append((self.path, dict(self.headers), body))
            self.send_response(200)
            self.end_headers()
            if self.path.endswith("/responses"):
                response = {
                    "status": "completed",
                    "usage": {"input_tokens": 100, "output_tokens": 50},
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": state["summary"]}],
                        }
                    ],
                }
                for event in (
                    {"type": "response.created"},
                    {"type": "response.completed", "response": response},
                ):
                    self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            else:
                answers = [
                    {"type": "predicate", "name": q["name"], "probability": 0.6}
                    for q in body["questions"]
                ]
                self.wfile.write(
                    json.dumps({"answers": answers, "usage": {"input_tokens": 70}}).encode()
                )

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield enrich.Client(f"http://127.0.0.1:{server.server_port}/v1", "t"), state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_http_end_to_end_and_schema_invalid_output_is_a_failure(db, gateway):
    client, state = gateway
    secret = "gh" + "p_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
    make_session(db, "s1", prompts=(PROSE * 10 + secret,))
    stats = enrich.run(db, settings(), client)
    assert (stats.summarised, stats.tagged) == (1, 1)
    sent = [r[2]["input"] for r in state["requests"]]
    assert all("Z9y8X7" not in text and "[REDACTED]" in text for text in sent)
    assert db.execute("SELECT count(*) FROM ah.session_topic").fetchone() == (3,)
    db.execute("UPDATE ah.session_rollup SET content_fingerprint = 'fp-2'")
    db.commit()
    state["summary"] = json.dumps({**SUMMARY, "status": "finished"})
    stats = enrich.run(db, settings(), client)
    assert (stats.summarised, stats.failed_steps, stats.reasons) == (0, 1, {"other": 1})
    assert db.execute("SELECT step, attempts, last_reason FROM ah.enrich_failure").fetchall() == [
        ("summary", 1, "other")
    ]
    # The earlier summary stays in place until a valid one replaces it.
    assert db.execute("SELECT status, content_fingerprint FROM ah.session_summary").fetchone() == (
        "completed",
        "fp-1",
    )
    db.commit()

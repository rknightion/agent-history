-- Migration 075 (additive): catalogue-native session enrichment.
--
-- ah.session_summary and ah.session_topic gain the columns the catalogue's own enricher writes.
-- Existing rows came from agentic-journal and keep source 'agentic-journal'. ah.tag_vocab holds the
-- controlled tag vocabulary (loaded with `agent-history vocab load`) and ah.enrich_failure the
-- per-step retry state. None of these tables has a foreign key to ah.session (migration 015's rule),
-- so a rebuild's TRUNCATE ... CASCADE keeps every row.
--
-- Safe on a live catalogue: ADD COLUMN with a constant default or none is metadata-only. Replayed on
-- fresh init, where the tables are empty.

ALTER TABLE ah.session_summary
    ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'agentic-journal',
    ADD COLUMN IF NOT EXISTS status text,
    ADD COLUMN IF NOT EXISTS work_kind text,
    ADD COLUMN IF NOT EXISTS content_fingerprint text,
    ADD COLUMN IF NOT EXISTS prompt_version text,
    ADD COLUMN IF NOT EXISTS effort text,
    ADD COLUMN IF NOT EXISTS input_tokens bigint,
    ADD COLUMN IF NOT EXISTS output_tokens bigint,
    ADD COLUMN IF NOT EXISTS reasoning_tokens bigint,
    ADD COLUMN IF NOT EXISTS cost_usd numeric;

-- One summary per session, so the enricher can upsert by natural key. Postgres treats NULLs as
-- distinct here: a row whose key is not yet recorded never conflicts with another.
CREATE UNIQUE INDEX IF NOT EXISTS session_summary_session_key
    ON ah.session_summary (agent, session_uid, agent_id);

ALTER TABLE ah.session_topic
    ADD COLUMN IF NOT EXISTS vocab_version text,
    ADD COLUMN IF NOT EXISTS content_fingerprint text;

CREATE TABLE IF NOT EXISTS ah.tag_vocab (
    slug text NOT NULL,
    facet text NOT NULL CHECK (facet IN ('topic', 'work_kind')),
    description text NOT NULL,
    aliases text[] NOT NULL DEFAULT '{}',
    active boolean NOT NULL DEFAULT true,
    added_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (facet, slug)
);
COMMENT ON TABLE ah.tag_vocab IS
    'Controlled tag vocabulary, loaded from an operator file by agent-history vocab load. Inactive rows are kept as history.';

CREATE TABLE IF NOT EXISTS ah.enrich_failure (
    agent text NOT NULL,
    session_uid text NOT NULL,
    agent_id text NOT NULL,
    step text NOT NULL CHECK (step IN ('summary', 'tags')),
    attempts integer NOT NULL DEFAULT 0,
    last_reason text,
    last_at timestamptz,
    PRIMARY KEY (agent, session_uid, agent_id, step)
);
COMMENT ON TABLE ah.enrich_failure IS
    'Retry state of a failing enrichment step per session, by natural key; no foreign key, so it survives a rebuild.';

-- gpt-6-luna list prices in USD per million tokens (standard tier, short context, 30-minute cache
-- write). Source: OpenAI pricing page https://developers.openai.com/api/docs/pricing, 2026-12-10.
-- List prices are opt-in (seed_pricing.sql): only a catalogue that already holds prices gets these
-- rows, so fresh init and a catalogue whose operator never seeded stay visibly unpriced.
INSERT INTO ah.model_pricing (model, effective_from, input_per_mtok, cached_input_per_mtok,
                             cache_write_per_mtok, cache_write_1h_per_mtok, output_per_mtok, source)
SELECT 'gpt-6-luna', DATE '2026-09-22', 0.10, 0.01, 0.125, NULL, 0.50,
       'developers.openai.com/api/docs/pricing 2026-12-10'
WHERE EXISTS (SELECT 1 FROM ah.model_pricing)
ON CONFLICT (model, effective_from) DO NOTHING;

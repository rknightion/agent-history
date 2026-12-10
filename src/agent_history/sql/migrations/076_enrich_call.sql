-- Migration 076 (additive): the enrichment call ledger.
--
-- One row per enrichment step a worker completed or attempted for a session: a model call (summary or
-- tags), or a deterministic result that needed no call (model 'none'). It carries what the daily
-- budget counts (cost_usd, by UTC day of `at`) and what makes a session's tags current: a successful
-- 'tags' row at the session's content fingerprint and the active vocabulary version, which also
-- covers a session whose answers all fell below the probability floor and so left no topic row.
-- `agent-history enrich retag` sets superseded on tags rows to make those sessions' tags stale again.
-- ah.enrich_failure gains the fingerprint of the last failure, so a capped step retries only once the
-- session's content changes. No foreign key to ah.session (migration 015's rule): a rebuild keeps it.
--
-- Safe on a live catalogue: a new table and a nullable column. Replayed on fresh init.

CREATE TABLE IF NOT EXISTS ah.enrich_call (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    agent text NOT NULL,
    session_uid text NOT NULL,
    agent_id text NOT NULL,
    step text NOT NULL CHECK (step IN ('summary', 'tags')),
    outcome text NOT NULL CHECK (outcome IN ('ok', 'failed')),
    at timestamptz NOT NULL DEFAULT now(),
    model text NOT NULL,
    content_fingerprint text,
    version text,
    input_tokens bigint,
    cached_tokens bigint,
    output_tokens bigint,
    reasoning_tokens bigint,
    cost_usd numeric,
    superseded boolean NOT NULL DEFAULT false
);
COMMENT ON TABLE ah.enrich_call IS
    'Enrichment ledger: one row per summary or tags step attempted for a session (model none when no call was needed). version is the prompt version (summary) or vocabulary version (tags). Feeds the daily budget and tag currency.';
CREATE INDEX IF NOT EXISTS enrich_call_session_idx ON ah.enrich_call (agent, session_uid, agent_id, step);
CREATE INDEX IF NOT EXISTS enrich_call_at_idx ON ah.enrich_call (at);

ALTER TABLE ah.enrich_failure ADD COLUMN IF NOT EXISTS content_fingerprint text;

-- Migration 077 (additive): manual session tags.
--
-- ah.session_manual_tag holds the tags the owner puts on a root session by hand (`agent-history tag
-- add`), beside the generated Decisions tags in ah.session_topic. It is owner data, keyed on the
-- session's natural key with no session_id and no foreign key: a tag added before the indexer has
-- seen the session links itself when the session appears, and a rebuild (whose TRUNCATE ... CASCADE
-- never reaches it) or a restore needs no relink. The enricher and `enrich retag` never write it.
-- Writes come from the narrow ah_tagger role (sql/tagger_role.sql); ah_reader reads it as it reads
-- every ah table.
--
-- ah.v_session_tags unions manual tags and Decisions tags of indexed, non-stub sessions, with the
-- session's namespace and id for scoping and joins. Decisions rows keep their probability; readers
-- apply the default threshold (0.5). Manual tags have no confidence: they match outright.
--
-- Safe on a live catalogue: a new table and a new view. Replayed on fresh init.

CREATE TABLE IF NOT EXISTS ah.session_manual_tag (
    agent text NOT NULL,
    session_uid text NOT NULL,
    -- Manual tags attach to root sessions; a sub-agent is resolved to its root before writing.
    agent_id text NOT NULL DEFAULT '' CHECK (agent_id = ''),
    -- Lowercase letters, digits and . _ : -, starting with a letter or digit, at most 64 characters.
    -- PostgreSQL's $ matches only at the end of the string, so a trailing newline is refused too.
    tag text NOT NULL CHECK (tag ~ '^[a-z0-9][a-z0-9._:-]{0,63}$'),
    note text CHECK (char_length(note) <= 500),
    added_at timestamptz NOT NULL DEFAULT now(),
    added_by text NOT NULL DEFAULT 'cli' CHECK (added_by ~ '^[a-z0-9][a-z0-9._-]{0,31}$'),
    PRIMARY KEY (agent, session_uid, agent_id, tag)
);
COMMENT ON TABLE ah.session_manual_tag IS
    'Owner-written tags on root sessions by natural key (agent-history tag add). No session_id or foreign key: links by natural key, survives rebuild. Never written by the enricher.';
CREATE INDEX IF NOT EXISTS session_manual_tag_tag_idx ON ah.session_manual_tag (tag);

CREATE OR REPLACE VIEW ah.v_session_tags AS
SELECT s.agent, s.session_uid, s.agent_id, t.tag, t.source, t.confidence, s.namespace, s.id AS session_id
FROM (SELECT m.agent, m.session_uid, m.agent_id, m.tag, 'manual'::text AS source, NULL::numeric AS confidence
      FROM ah.session_manual_tag m
      UNION ALL
      SELECT d.session_agent, d.session_uid, d.session_agent_id, d.topic, 'decisions', d.confidence
      FROM ah.session_topic d
      WHERE d.provenance = 'decisions') t
JOIN ah.session s ON s.agent = t.agent AND s.session_uid = t.session_uid AND s.agent_id = t.agent_id
WHERE NOT s.is_stub;
COMMENT ON VIEW ah.v_session_tags IS
    'Manual and Decisions tags of indexed sessions. source manual (confidence NULL, matches outright) or decisions (confidence = probability; the default reading threshold is 0.5).';

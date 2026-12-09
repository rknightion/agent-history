-- Orca workspace & ~/.agents repository root recognition, backfill for NULL session.repo_id,
-- and parent Orca run grouping columns (orca_run_id, orca_task_id) on ah.session and ah.loop_run.
--
-- Safe on a live catalogue: ADD COLUMN with no default is metadata-only, CHECK constraints are
-- added NOT VALID, and partial indexes cover only populated orca_run_id rows. Replayed on fresh
-- init (where tables are empty so the backfill and dirty-session enqueues are no-ops).
SET search_path = ah, public;

CREATE OR REPLACE FUNCTION ah.repo_root(p text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT COALESCE(
        substring(p FROM '^(/(?:Users|home)/[^/]+/\.codex[^/]*/worktrees/[^/]+/[^/]+)'),
        substring(p FROM '^(/(?:Users|home)/[^/]+/repos/[^/]+/\.claude/worktrees/[^/]+)'),
        substring(p FROM '^(/(?:Users|home)/[^/]+/orca/workspaces/[^/]+/[^/]+)'),
        substring(p FROM '^(/(?:Users|home)/[^/]+/repos/[^/]+)'),
        substring(p FROM '^(/(?:Users|home)/[^/]+/\.(?:claude|codex)[^/]*)(?:/|$)'),
        substring(p FROM '^(/(?:Users|home)/[^/]+/\.agents)(?:/|$)'))
$$;

CREATE OR REPLACE FUNCTION ah.repo_name(root text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT regexp_replace(
        regexp_replace(
            regexp_replace(root, '/\.claude/worktrees/[^/]+$', ''),
            '^/(?:Users|home)/[^/]+/orca/workspaces/([^/]+)/[^/]+$', '\1'),
        '^.*/', '')
$$;

-- Parent Orca run / task identifiers extracted from dispatched worker prompts and inherited by
-- descendants and owned loop runs.
ALTER TABLE ah.session ADD COLUMN IF NOT EXISTS orca_run_id text;
ALTER TABLE ah.session ADD COLUMN IF NOT EXISTS orca_task_id text;
ALTER TABLE ah.session DROP CONSTRAINT IF EXISTS session_orca_run_id_check;
ALTER TABLE ah.session
    ADD CONSTRAINT session_orca_run_id_check CHECK (orca_run_id ~ '^run_[0-9a-f]{8,64}$') NOT VALID;
ALTER TABLE ah.session DROP CONSTRAINT IF EXISTS session_orca_task_id_check;
ALTER TABLE ah.session
    ADD CONSTRAINT session_orca_task_id_check CHECK (orca_task_id ~ '^task_[0-9a-f]{8,64}$') NOT VALID;
CREATE INDEX IF NOT EXISTS session_orca_run_id_idx
    ON ah.session (orca_run_id) WHERE orca_run_id IS NOT NULL;

ALTER TABLE ah.loop_run ADD COLUMN IF NOT EXISTS orca_run_id text;
ALTER TABLE ah.loop_run ADD COLUMN IF NOT EXISTS orca_task_id text;
ALTER TABLE ah.loop_run DROP CONSTRAINT IF EXISTS loop_run_orca_run_id_check;
ALTER TABLE ah.loop_run
    ADD CONSTRAINT loop_run_orca_run_id_check CHECK (orca_run_id ~ '^run_[0-9a-f]{8,64}$') NOT VALID;
ALTER TABLE ah.loop_run DROP CONSTRAINT IF EXISTS loop_run_orca_task_id_check;
ALTER TABLE ah.loop_run
    ADD CONSTRAINT loop_run_orca_task_id_check CHECK (orca_task_id ~ '^task_[0-9a-f]{8,64}$') NOT VALID;
CREATE INDEX IF NOT EXISTS loop_run_orca_run_id_idx
    ON ah.loop_run (orca_run_id) WHERE orca_run_id IS NOT NULL;

-- Backfill ah.repo and ah.session.repo_id for sessions whose cwd now resolves through ah.repo_root.
-- Inline the remote_slug normalisation so this migration stays self-contained on fresh init before
-- analytics.sql has run.
WITH missing_roots AS MATERIALIZED (
    SELECT DISTINCT ah.repo_root(s.cwd) AS root
    FROM ah.session s
    WHERE s.repo_id IS NULL
      AND ah.repo_root(s.cwd) IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM ah.repo known WHERE known.local_root = ah.repo_root(s.cwd))
),
slugs AS (SELECT DISTINCT repo_slug FROM ah.git_commit),
remotes AS (
    SELECT ah.repo_root(cwd) AS root,
           min(NULLIF(lower(regexp_replace(regexp_replace(git_remote_url, '(\.git)?/*$', ''),
                      '^(?:[a-z+]+://)?(?:[^@/]+@)?([^:/]+)(?::[0-9]+)?[:/]+', '\1/')), '')) AS slug
    FROM ah.session
    WHERE git_remote_url IS NOT NULL AND ah.repo_root(cwd) IS NOT NULL
    GROUP BY 1
)
INSERT INTO ah.repo (local_root, slug, remote_url)
SELECT r.root,
       COALESCE((SELECT CASE WHEN count(*) = 1 THEN min(g.repo_slug) END FROM slugs g
                 WHERE g.repo_slug LIKE '%/' || ah.repo_name(r.root)),
                (SELECT x.slug FROM remotes x WHERE x.root = r.root),
                'local/' || ah.repo_name(r.root)),
       NULL
FROM missing_roots r
ON CONFLICT (local_root) DO NOTHING;

WITH linked AS (
    UPDATE ah.session s SET repo_id = r.id
    FROM ah.repo r
    WHERE s.repo_id IS NULL
      AND r.local_root = ah.repo_root(s.cwd)
    RETURNING s.id, r.slug
),
rollups AS (
    UPDATE ah.session_rollup sr SET repo_slug = l.slug
    FROM linked l
    WHERE sr.session_id = l.id AND sr.repo_slug IS NULL
)
INSERT INTO ah.dirty_session (session_id)
SELECT id FROM linked
ON CONFLICT DO NOTHING;

-- Enqueue existing Antigravity/OpenCode roots with unprefixed role spawns so fanout_root is
-- projected on the next refresh without a rebuild.
INSERT INTO ah.dirty_session (session_id)
SELECT DISTINCT COALESCE(s.root_session_id, s.id)
FROM ah.subagent_spawn sp
JOIN ah.session s ON s.id = sp.parent_session_id
WHERE sp.agent IN ('antigravity', 'opencode')
  AND sp.requested_type ~* '^(worker|senior(-escalation)?|scout|reviewer|composer)$'
ON CONFLICT DO NOTHING;

-- Enqueue existing sessions whose prompts or child dispatch briefs mention Orca run/task
-- identifiers so orca_run_id and orca_task_id are projected on the next refresh without a rebuild.
INSERT INTO ah.dirty_session (session_id)
SELECT DISTINCT COALESCE(s.root_session_id, s.id)
FROM ah.message m
JOIN ah.session s ON s.id = m.session_id
WHERE (
    m.message_class IN ('human_prompt', 'queued_prompt', 'system_prompt', 'system_reminder', 'context_injection')
    OR (
        m.message_class = 'subagent_brief'
        AND (s.is_subagent OR s.parent_session_id IS NOT NULL)
        AND m.role = 'user'
        AND COALESCE(m.detail->>'source', '') <> 'subagent_tool'
        AND m.event_uid !~ ':brief(:|$)'
    )
)
  AND (m.text ~* 'run_[0-9a-f]{8,}' OR m.text ~* 'task_[0-9a-f]{8,}')
ON CONFLICT DO NOTHING;

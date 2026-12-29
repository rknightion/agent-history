"""Parser-v4 structure post-passes: repos, continuations, ordering, genuine first prompt, failure detail,
session rollups, orchestration classification, change feed and session embeddings.

Runs inside load.post_passes' transaction over `dirty_now` (the sessions touched since the last pass;
every session after a rebuild, which is the backfill). Every statement is set-based and idempotent:
it recomputes and only writes rows whose value changed, so a rebuild reproduces the same result.
Helper functions and views are in structure.sql.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import LiteralString

import psycopg

from . import run_refusals, telemetry

# --- repos -----------------------------------------------------------------------------------

REPO_SQL: list[LiteralString] = [
    # Checkout roots seen in dirty sessions' cwd and touched paths (relative paths resolve against cwd).
    # Explicit session remotes take precedence over git_commit basename guessing; commit slugs are
    # deduplicated by canonical repository so transferred repos do not fall back to local/<name>.
    """
    WITH roots AS (
        SELECT DISTINCT ah.repo_root(s.cwd) AS root FROM ah.session s JOIN dirty_now d ON d.session_id = s.id
        UNION
        SELECT DISTINCT ah.repo_root(CASE WHEN starts_with(f.path, '/') THEN f.path ELSE s.cwd || '/' || f.path END)
        FROM ah.file_touch f JOIN dirty_now d ON d.session_id = f.session_id JOIN ah.session s ON s.id = f.session_id
    ),
    missing_roots AS MATERIALIZED (
        SELECT root FROM roots r WHERE root IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM ah.repo known WHERE known.local_root = r.root)
    ),
    remote_raw AS (
        SELECT ah.repo_root(s.cwd) AS root, ah.remote_slug(s.git_remote_url) AS raw_slug
        FROM ah.session s
        WHERE s.git_remote_url IS NOT NULL
          AND ah.repo_root(s.cwd) IN (SELECT root FROM missing_roots)
    ),
    remote_canon AS (
        SELECT root, raw_slug, ah.canonical_repo(raw_slug) AS canon,
               lower(split_part(raw_slug, '/', 1)) AS host
        FROM remote_raw
        WHERE raw_slug ~ '^[^/]+/[a-z0-9_.-]+/[a-z0-9_.-]+$'
    ),
    remotes AS (
        SELECT root,
               CASE WHEN count(DISTINCT canon) = 1 THEN
                    CASE WHEN count(DISTINCT host) = 1
                         THEN min(host) || '/' || min(canon)
                         WHEN count(DISTINCT host) FILTER (WHERE regexp_replace(raw_slug, '^[^/]+/', '') = canon) = 1
                         THEN min(host) FILTER (WHERE regexp_replace(raw_slug, '^[^/]+/', '') = canon) || '/' || min(canon)
                         ELSE min(canon) END
               END AS slug
        FROM remote_canon
        GROUP BY root
    ),
    slugs AS MATERIALIZED (
        SELECT repo_slug, ah.canonical_repo(repo_slug) AS canon,
               CASE WHEN repo_slug ~ '^[^/]+/[^/]+/[^/]+$' THEN lower(split_part(repo_slug, '/', 1)) END AS host
        FROM (SELECT DISTINCT repo_slug FROM ah.git_commit) raw
        WHERE EXISTS (SELECT 1 FROM missing_roots)
    )
    INSERT INTO ah.repo (local_root, slug, remote_url)
    SELECT r.root,
           COALESCE(
               (SELECT x.slug FROM remotes x WHERE x.root = r.root),
               (SELECT CASE WHEN count(DISTINCT g.canon) = 1 THEN
                            CASE WHEN count(DISTINCT g.host) = 1 AND bool_and(g.host IS NOT NULL)
                                 THEN min(g.host) || '/' || min(g.canon)
                                 WHEN count(DISTINCT g.host) FILTER (
                                      WHERE g.host IS NOT NULL
                                        AND lower(regexp_replace(g.repo_slug, '^[^/]+/', '')) = g.canon) = 1
                                 THEN min(g.host) FILTER (
                                      WHERE g.host IS NOT NULL
                                        AND lower(regexp_replace(g.repo_slug, '^[^/]+/', '')) = g.canon)
                                      || '/' || min(g.canon)
                                 ELSE min(g.canon) END
                       END
                FROM slugs g
                WHERE (position('/' in g.repo_slug) > 0
                       AND lower(split_part(g.repo_slug, '/', -1)) = lower(ah.repo_name(r.root)))
                   OR (position('/' in g.canon) > 0
                       AND lower(split_part(g.canon, '/', -1)) = lower(ah.repo_name(r.root)))),
               'local/' || ah.repo_name(r.root)),
           NULL
    FROM missing_roots r
    ON CONFLICT (local_root) DO NOTHING
    """,
    # Late slug resolution for local/<name> roots from session remotes or canonicalised git_commit slugs.
    """
    WITH local_repos AS MATERIALIZED (
        SELECT id, local_root, ah.repo_name(local_root) AS name
        FROM ah.repo
        WHERE starts_with(slug, 'local/')
    ),
    remote_canon AS (
        SELECT lr.id,
               ah.remote_slug(s.git_remote_url) AS raw_slug,
               ah.canonical_repo(ah.remote_slug(s.git_remote_url)) AS canon,
               lower(split_part(ah.remote_slug(s.git_remote_url), '/', 1)) AS host
        FROM local_repos lr
        JOIN ah.session s ON ah.repo_root(s.cwd) = lr.local_root
        WHERE s.git_remote_url IS NOT NULL
          AND ah.remote_slug(s.git_remote_url) ~ '^[^/]+/[a-z0-9_.-]+/[a-z0-9_.-]+$'
    ),
    remotes AS (
        SELECT id,
               CASE WHEN count(DISTINCT canon) = 1 THEN
                    CASE WHEN count(DISTINCT host) = 1
                         THEN min(host) || '/' || min(canon)
                         WHEN count(DISTINCT host) FILTER (WHERE regexp_replace(raw_slug, '^[^/]+/', '') = canon) = 1
                         THEN min(host) FILTER (WHERE regexp_replace(raw_slug, '^[^/]+/', '') = canon) || '/' || min(canon)
                         ELSE min(canon) END
               END AS slug
        FROM remote_canon
        GROUP BY id
    ),
    slugs AS MATERIALIZED (
        SELECT repo_slug, ah.canonical_repo(repo_slug) AS canon,
               CASE WHEN repo_slug ~ '^[^/]+/[^/]+/[^/]+$' THEN lower(split_part(repo_slug, '/', 1)) END AS host
        FROM (SELECT DISTINCT repo_slug FROM ah.git_commit) raw
        WHERE EXISTS (SELECT 1 FROM local_repos)
    ),
    by_commit AS (
        SELECT lr.id,
               CASE WHEN count(DISTINCT g.canon) = 1 THEN
                    CASE WHEN count(DISTINCT g.host) = 1 AND bool_and(g.host IS NOT NULL)
                         THEN min(g.host) || '/' || min(g.canon)
                         WHEN count(DISTINCT g.host) FILTER (
                              WHERE g.host IS NOT NULL
                                AND lower(regexp_replace(g.repo_slug, '^[^/]+/', '')) = g.canon) = 1
                         THEN min(g.host) FILTER (
                              WHERE g.host IS NOT NULL
                                AND lower(regexp_replace(g.repo_slug, '^[^/]+/', '')) = g.canon)
                              || '/' || min(g.canon)
                         ELSE min(g.canon) END
               END AS slug
        FROM local_repos lr
        JOIN slugs g
          ON (position('/' in g.repo_slug) > 0 AND lower(split_part(g.repo_slug, '/', -1)) = lower(lr.name))
          OR (position('/' in g.canon) > 0 AND lower(split_part(g.canon, '/', -1)) = lower(lr.name))
        GROUP BY lr.id
    ),
    resolved AS (
        SELECT lr.id, COALESCE(rm.slug, bc.slug) AS slug
        FROM local_repos lr
        LEFT JOIN remotes rm ON rm.id = lr.id
        LEFT JOIN by_commit bc ON bc.id = lr.id
    )
    UPDATE ah.repo r SET slug = x.slug
    FROM resolved x
    WHERE r.id = x.id AND x.slug IS NOT NULL AND r.slug IS DISTINCT FROM x.slug
    """,
    # Refresh pre-transfer slugs whose owner/repo maps to a newer target in ah.meta['git_repo_aliases'].
    """
    WITH aliased AS (
        SELECT r.id,
               CASE WHEN r.slug ~ '^[^/]+/[^/]+/[^/]+$'
                    THEN split_part(r.slug, '/', 1) || '/' || ah.canonical_repo(r.slug)
                    ELSE ah.canonical_repo(r.slug) END AS slug
        FROM ah.repo r
        WHERE NOT starts_with(r.slug, 'local/')
          AND ah.canonical_repo(r.slug) IS DISTINCT FROM lower(
              CASE WHEN r.slug ~ '^[^/]+/[^/]+/[^/]+$'
                   THEN regexp_replace(r.slug, '^[^/]+/', '')
                   ELSE r.slug END)
    )
    UPDATE ah.repo r SET slug = a.slug
    FROM aliased a
    WHERE r.id = a.id AND a.slug IS NOT NULL AND r.slug IS DISTINCT FROM a.slug
    """,
    """
    UPDATE ah.session s SET repo_id = r.id
    FROM dirty_now d, ah.repo r
    WHERE s.id = d.session_id AND r.local_root = ah.repo_root(s.cwd) AND s.repo_id IS DISTINCT FROM r.id
    """,
    """
    UPDATE ah.file_touch f SET repo_id = r.id,
           repo_path = substr(x.abs, length(r.local_root) + 2)
    FROM (SELECT f2.id, CASE WHEN starts_with(f2.path, '/') THEN f2.path ELSE s.cwd || '/' || f2.path END AS abs
          FROM ah.file_touch f2 JOIN dirty_now d ON d.session_id = f2.session_id
          JOIN ah.session s ON s.id = f2.session_id) x, ah.repo r
    WHERE f.id = x.id AND r.local_root = ah.repo_root(x.abs) AND f.repo_id IS DISTINCT FROM r.id
    """,
]

# --- continuations ---------------------------------------------------------------------------

CONTINUATION_SQL: list[LiteralString] = [
    """
    UPDATE ah.session_continuation c SET child_session_id = s.id
    FROM ah.session s
    WHERE c.child_session_id IS NULL AND s.agent = c.agent AND s.session_uid = c.child_uid AND s.agent_id = ''
    """,
    """
    UPDATE ah.session_continuation c SET parent_session_id = s.id
    FROM ah.session s
    WHERE c.parent_session_id IS NULL AND s.agent = c.agent AND s.session_uid = c.parent_uid AND s.agent_id = ''
    """,
    # One predecessor per session: explicit evidence first (resume > fork > compaction > clear > other),
    # then a Codex fork of a top-level thread (subagent forks are spawns, not continuations).
    """
    WITH cand AS (
        SELECT c.child_session_id AS sid, c.parent_session_id AS pid, c.kind,
               CASE c.kind WHEN 'resume' THEN 1 WHEN 'fork' THEN 2 WHEN 'compaction_continuation' THEN 3
                           WHEN 'clear' THEN 4 ELSE 5 END AS pr, c.ts
        FROM ah.session_continuation c
        WHERE c.child_session_id IS NOT NULL AND c.parent_session_id IS NOT NULL
          AND c.child_session_id <> c.parent_session_id
        UNION ALL
        SELECT s.id, p.id, 'fork', 2, s.first_event_at
        FROM ah.session s JOIN ah.session p ON p.agent = 'codex' AND p.session_uid = s.forked_from_uid AND p.agent_id = ''
        WHERE s.agent = 'codex' AND s.forked_from_uid IS NOT NULL AND NOT s.is_subagent AND p.id <> s.id),
    pick AS (SELECT DISTINCT ON (sid) sid, pid, kind FROM cand ORDER BY sid, pr, ts)
    UPDATE ah.session s SET continued_from_session_id = pick.pid, continuation_kind = pick.kind
    FROM pick
    WHERE s.id = pick.sid
      AND (s.continued_from_session_id IS DISTINCT FROM pick.pid OR s.continuation_kind IS DISTINCT FROM pick.kind)
    """,
]

# --- ordering --------------------------------------------------------------------------------

# The queue and watermark are derived data. Appends read only queued rows; changes
# to an existing position or a late row invalidate that session's watermark.
SEQ_SQL: list[LiteralString] = [
    "INSERT INTO ah.session_sequence_state(session_id) SELECT session_id FROM dirty_now ON CONFLICT DO NOTHING",
    "SELECT s.session_id FROM ah.session_sequence_state s JOIN dirty_now d USING (session_id) ORDER BY s.session_id FOR UPDATE OF s",
    "DROP TABLE IF EXISTS seq_queue, seq_pending, seq_full, seq_now, seq_io_now",
    """
    CREATE TEMP TABLE seq_queue ON COMMIT DROP AS
    SELECT q.* FROM ah.session_sequence_pending q JOIN dirty_now d USING (session_id)
    """,
    "ANALYZE seq_queue",
    """
    CREATE TEMP TABLE seq_pending ON COMMIT DROP AS
    WITH items AS (
        SELECT 1 AS t, m.id, m.session_id, m.source_id, m.byte_offset,
               CASE WHEN m.message_class = 'reasoning' THEN 0 ELSE 1 END AS r, m.event_uid AS u
        FROM seq_queue q JOIN ah.message m ON q.row_type = 1 AND m.id = q.row_id
        UNION ALL
        SELECT 2, c.id, c.session_id, c.source_id, c.byte_offset, 2, c.call_uid
        FROM seq_queue q JOIN ah.tool_call c ON q.row_type = 2 AND c.id = q.row_id
        UNION ALL
        SELECT 3, o.id, o.session_id, o.source_id, o.byte_offset, 3, o.item_uid
        FROM seq_queue q JOIN ah.tool_op o ON q.row_type = 3 AND o.id = q.row_id
        UNION ALL
        SELECT 4, i.id, i.session_id, i.source_id, i.byte_offset, 2, i.io_uid
        FROM seq_queue q JOIN ah.tool_io i ON q.row_type = 4 AND i.id = q.row_id
        WHERE NOT (i.kind = 'call' AND EXISTS (SELECT 1 FROM ah.tool_call c WHERE c.agent = i.agent AND c.call_uid = i.call_uid))
          AND NOT (i.kind = 'op' AND EXISTS (SELECT 1 FROM ah.tool_op o WHERE o.agent = i.agent AND o.item_uid = i.item_uid)))
    SELECT items.*, f.rel_path FROM items JOIN ah.source_file f ON f.id = items.source_id
    """,
    """
    CREATE TEMP TABLE seq_full ON COMMIT DROP AS
    SELECT s.session_id FROM ah.session_sequence_state s JOIN dirty_now d USING (session_id)
    WHERE s.needs_full OR EXISTS (
        SELECT 1 FROM seq_pending p WHERE p.session_id = s.session_id AND s.last_seq > 0
          AND (p.rel_path, p.byte_offset, p.r, p.u, p.t)
              <= (s.last_path, s.last_offset, s.last_rank, s.last_uid, s.last_type))
    """,
    "CREATE UNIQUE INDEX ON seq_full(session_id)",
    "ANALYZE seq_full",
    """
    CREATE TEMP TABLE seq_now ON COMMIT DROP AS
    WITH historical AS (
        SELECT 1 AS t, m.id, m.session_id, m.source_id, m.byte_offset,
               CASE WHEN m.message_class = 'reasoning' THEN 0 ELSE 1 END AS r, m.event_uid AS u
        FROM seq_full d JOIN ah.message m ON d.session_id = m.session_id
        UNION ALL
        SELECT 2, c.id, c.session_id, c.source_id, c.byte_offset, 2, c.call_uid
        FROM seq_full d JOIN ah.tool_call c ON d.session_id = c.session_id
        UNION ALL
        SELECT 3, o.id, o.session_id, o.source_id, o.byte_offset, 3, o.item_uid
        FROM seq_full d JOIN ah.tool_op o ON d.session_id = o.session_id
        UNION ALL
        SELECT 4, i.id, i.session_id, i.source_id, i.byte_offset, 2, i.io_uid
        FROM seq_full d JOIN ah.tool_io i ON d.session_id = i.session_id
        WHERE NOT (i.kind = 'call' AND EXISTS (SELECT 1 FROM ah.tool_call c WHERE c.agent = i.agent AND c.call_uid = i.call_uid))
          AND NOT (i.kind = 'op' AND EXISTS (SELECT 1 FROM ah.tool_op o WHERE o.agent = i.agent AND o.item_uid = i.item_uid))), items AS (
        SELECT h.*, f.rel_path, 0::bigint AS base
        FROM historical h JOIN ah.source_file f ON f.id = h.source_id
        UNION ALL
        SELECT p.*, s.last_seq FROM seq_pending p JOIN ah.session_sequence_state s USING (session_id)
        WHERE NOT EXISTS (SELECT 1 FROM seq_full f WHERE f.session_id = p.session_id))
    SELECT items.*,
           base + row_number() OVER (PARTITION BY session_id ORDER BY rel_path, byte_offset, r, u, t) AS seq
    FROM items
    """,
    "ANALYZE seq_now",
    "UPDATE ah.message m SET seq = n.seq FROM seq_now n WHERE n.t = 1 AND m.id = n.id AND m.seq IS DISTINCT FROM n.seq",
    "UPDATE ah.tool_call c SET seq = n.seq FROM seq_now n WHERE n.t = 2 AND c.id = n.id AND c.seq IS DISTINCT FROM n.seq",
    "UPDATE ah.tool_op o SET seq = n.seq FROM seq_now n WHERE n.t = 3 AND o.id = n.id AND o.seq IS DISTINCT FROM n.seq",
    "UPDATE ah.tool_io i SET seq = n.seq FROM seq_now n WHERE n.t = 4 AND i.id = n.id AND i.seq IS DISTINCT FROM n.seq",
    # Refresh linked I/O only for pending rows, changed targets and full sessions.
    """
    CREATE TEMP TABLE seq_io_now ON COMMIT DROP AS
    SELECT row_id AS id FROM seq_queue WHERE row_type = 4
    UNION SELECT i.id FROM seq_full f JOIN ah.tool_io i USING (session_id)
    UNION SELECT i.id FROM seq_now n JOIN ah.tool_call c ON n.t = 2 AND c.id = n.id
          JOIN ah.tool_io i ON i.kind = 'call' AND i.agent = c.agent AND i.call_uid = c.call_uid
    UNION SELECT i.id FROM seq_now n JOIN ah.tool_op o ON n.t = 3 AND o.id = n.id
          JOIN ah.tool_io i ON i.kind = 'op' AND i.agent = o.agent AND i.item_uid = o.item_uid
    """,
    "ANALYZE seq_io_now",
    """
    UPDATE ah.tool_io i SET seq = c.seq
    FROM seq_io_now n, ah.tool_call c
    WHERE i.id = n.id AND i.kind = 'call' AND c.agent = i.agent AND c.call_uid = i.call_uid
      AND i.seq IS DISTINCT FROM c.seq
    """,
    """
    UPDATE ah.tool_io i SET seq = o.seq
    FROM seq_io_now n, ah.tool_op o
    WHERE i.id = n.id AND i.kind = 'op' AND o.agent = i.agent AND o.item_uid = i.item_uid
      AND i.seq IS DISTINCT FROM o.seq
    """,
    """
    UPDATE ah.session_sequence_state s SET needs_full = false, last_seq = COALESCE(n.seq, 0),
        last_path = n.rel_path, last_offset = n.byte_offset, last_rank = n.r, last_uid = n.u, last_type = n.t
    FROM dirty_now d LEFT JOIN (
        SELECT DISTINCT ON (session_id) * FROM seq_now ORDER BY session_id, seq DESC) n USING (session_id)
    WHERE s.session_id = d.session_id
      AND (n.session_id IS NOT NULL OR EXISTS (SELECT 1 FROM seq_full f WHERE f.session_id = s.session_id))
    """,
    "DELETE FROM ah.session_sequence_pending p USING seq_queue q WHERE p.session_id = q.session_id AND p.row_type = q.row_type AND p.row_id = q.row_id",
]

FIRST_PROMPT_SQL = """
WITH first AS (
    SELECT DISTINCT ON (m.session_id) m.session_id, m.event_uid, m.ts
    FROM ah.message m JOIN dirty_now d ON d.session_id = m.session_id
    WHERE ah.is_genuine_prompt(m.message_class, m.prompt_origin, m.text)
    ORDER BY m.session_id, m.seq NULLS LAST, m.ts, m.event_uid)
UPDATE ah.session s SET first_prompt_event_uid = f.event_uid, first_prompt_at = f.ts
FROM dirty_now d LEFT JOIN first f ON f.session_id = d.session_id
WHERE s.id = d.session_id AND s.first_prompt_event_uid IS DISTINCT FROM f.event_uid
"""

# --- failure detail --------------------------------------------------------------------------

# fake_cell_wait: a Codex code-mode `wait` failing with "exec cell <id> not found" where <id> was never
# returned ("Script running with cell ID <id>") by an exec or wait call in the same session: an invented
# id (none, x, bogus, ...) where the model meant collaboration wait_agent. A wait on the session's own
# cell that has since finished stays not_found. migrations/008_fake_cell_wait.sql backfills the same rule.
ERROR_SQL: list[LiteralString] = [
    """
    WITH own_cells AS MATERIALIZED (
        SELECT DISTINCT c.session_id,
               substring(left(i.output_text, 80) FROM '^Script running with cell ID ([^[:space:]]+)') AS cell_id
        FROM ah.tool_call c JOIN ah.tool_io i ON i.agent = c.agent AND i.io_uid = c.call_uid
        WHERE c.agent = 'codex' AND c.tool_name IN ('exec', 'wait')
          AND left(i.output_text, 28) = 'Script running with cell ID '
          AND c.session_id IN (SELECT w.session_id FROM error_now q JOIN ah.tool_call w ON q.row_type=1 AND w.id=q.row_id
                               WHERE w.agent = 'codex' AND w.tool_name = 'wait'
                                 AND (COALESCE(w.is_error, false) OR w.outcome = 'error'))),
    x0 AS (
        SELECT c.id, c.session_id, c.agent, c.tool_name,
               ah.error_class_of(c.denial_kind, c.timed_out, c.interrupted, c.exit_code, c.is_error,
                                 c.outcome, e.excerpt) AS cls, e.excerpt
        FROM error_now q JOIN ah.tool_call c ON q.row_type=1 AND c.id=q.row_id
        LEFT JOIN ah.tool_io i ON i.agent = c.agent AND i.io_uid = c.call_uid
        CROSS JOIN LATERAL (SELECT CASE WHEN COALESCE(c.is_error, false) OR COALESCE(c.exit_code, 0) <> 0
                                             OR COALESCE(c.timed_out, false) OR COALESCE(c.interrupted, false)
                                             OR c.denial_kind IS NOT NULL
                                             OR c.outcome IN ('error', 'denied', 'interrupted', 'timeout')
                                        THEN ah.error_excerpt(i.stderr_text, i.output_text) END AS excerpt) e),
    x AS (
        SELECT x0.id, x0.excerpt,
               CASE WHEN x0.agent = 'codex' AND x0.tool_name = 'wait' AND x0.cls IS NOT NULL
                         AND x0.excerpt ~ 'exec cell .* not found'
                         AND NOT EXISTS (SELECT 1 FROM own_cells o WHERE o.session_id = x0.session_id
                                         AND o.cell_id = substring(x0.excerpt FROM 'exec cell (.*?) not found'))
                    THEN 'fake_cell_wait' ELSE x0.cls END AS cls
        FROM x0)
    UPDATE ah.tool_call c SET error_class = x.cls, error_excerpt = CASE WHEN x.cls IS NOT NULL THEN x.excerpt END
    FROM x
    WHERE c.id = x.id AND (c.error_class IS DISTINCT FROM x.cls
                           OR c.error_excerpt IS DISTINCT FROM CASE WHEN x.cls IS NOT NULL THEN x.excerpt END)
    """,
    """
    WITH x AS (
        SELECT o.id, ah.error_class_of(NULL, NULL, COALESCE(o.status = 'interrupted' OR o.exit_code = 130, false), o.exit_code,
                                       o.is_error, CASE WHEN o.status = 'failed' THEN 'error' END, e.excerpt) AS cls,
               e.excerpt
        FROM error_now q JOIN ah.tool_op o ON q.row_type=2 AND o.id=q.row_id
        LEFT JOIN ah.tool_io i ON i.agent = o.agent AND i.io_uid = 'item:' || o.item_uid
        CROSS JOIN LATERAL (SELECT CASE WHEN COALESCE(o.is_error, false) OR COALESCE(o.exit_code, 0) <> 0
                                             OR o.status IN ('failed', 'interrupted')
                                        THEN ah.error_excerpt(i.stderr_text, i.output_text) END AS excerpt) e)
    UPDATE ah.tool_op o SET error_class = x.cls, error_excerpt = CASE WHEN x.cls IS NOT NULL THEN x.excerpt END
    FROM x
    WHERE o.id = x.id AND (o.error_class IS DISTINCT FROM x.cls
                           OR o.error_excerpt IS DISTINCT FROM CASE WHEN x.cls IS NOT NULL THEN x.excerpt END)
    """,
]

# --- session rollups -------------------------------------------------------------------------

def prepare_rollup(conn: psycopg.Connection) -> None:
    # Usage reflects native lineage before loop linking. Price uses lineage after it. Only
    # covered pi summaries can make those inputs differ; retain their keys, not the call rows.
    conn.execute("""
        CREATE TEMP TABLE rollup_now ON COMMIT DROP AS
        WITH summaries AS MATERIALIZED (
            -- Restrict the candidates before looking up detail, not after expanding the view.
            SELECT c.session_id, c.id FROM dirty_now d JOIN ah.llm_call c USING (session_id)
            WHERE c.agent = 'pi' AND c.stop_reason = 'usage:subagent'
              AND c.pi_lane_run_id IS NOT NULL AND c.pi_lane_step IS NOT NULL
        ), covered AS (
            SELECT c.session_id, jsonb_object_agg(c.id::text, true) AS ids
            FROM summaries c CROSS JOIN LATERAL (
                SELECT 1 FROM ah.v_pi_lane_usage_detail v WHERE v.summary_id = c.id LIMIT 1
            ) detail
            GROUP BY c.session_id
        )
        SELECT d.session_id, covered.ids AS covered FROM dirty_now d LEFT JOIN covered USING (session_id)
    """)


ROLLUP_SQL = """
MERGE INTO ah.session_rollup r USING (
    SELECT s.id AS session_id, f.session_id IS NOT NULL AS full_rollup, now() AS computed_at,
           t.human AS turns_human, t.other AS turns_other, m.messages,
           l.calls AS llm_calls, l.input_uncached, l.cache_read, l.cache_write, l.output, l.reasoning,
           l.peak AS peak_context_tokens, tc.calls AS tool_calls, tc.errors AS tool_errors,
           tc.denials AS tool_denials, tc.interrupts AS tool_interrupts,
           (SELECT count(*) FROM ah.subagent_spawn x WHERE x.parent_session_id = s.id) AS subagents,
           (SELECT count(*) FROM ah.compaction x WHERE x.session_id = s.id) AS compactions,
           g.commits, g.pushes, l.api_errors,
           (SELECT count(*) FROM ah.session_event e WHERE e.session_id = s.id AND e.kind = 'interrupt') AS interrupts,
           l.models, ARRAY_REMOVE(ARRAY[s.cli_version_first, NULLIF(s.cli_version_last, s.cli_version_first)], NULL)
               AS cli_versions,
           EXTRACT(EPOCH FROM (s.last_event_at - s.first_event_at))::bigint AS duration_s,
           (SELECT c.total_cost_usd FROM ah.cost_state c WHERE c.session_id = s.id ORDER BY c.ts DESC LIMIT 1)
               AS claude_cost_usd,
           CASE WHEN s.agent = 'claude' THEN l.snapshot_calls END AS snapshot_calls, l.synthetic_calls,
           m.human_prompts, tc.families AS tool_calls_by_family,
           tc.classified + (SELECT count(*) FROM ah.tool_op o WHERE o.session_id = s.id AND o.error_class IS NOT NULL)
               AS error_count,
           l.priced_cost_usd, p.slug AS repo_slug, s.git_branch,
           (SELECT t.status FROM ah.turn t WHERE t.session_id = s.id
            ORDER BY t.started_at DESC NULLS LAST, t.id DESC LIMIT 1) AS final_turn_status,
           -- Activity follows raw events, including calls not used in accounting.
           (SELECT COALESCE(EXTRACT(EPOCH FROM sum(gap) FILTER (WHERE gap <= interval '5 minutes')), 0)::bigint FROM (
                SELECT e.ts - lag(e.ts) OVER (ORDER BY e.ts) AS gap FROM (
                    SELECT m.ts FROM ah.message m WHERE m.session_id = s.id
                    UNION ALL SELECT l.ts FROM ah.llm_call l WHERE l.session_id = s.id
                    UNION ALL SELECT c.started_at FROM ah.tool_call c WHERE c.session_id = s.id AND c.started_at IS NOT NULL
                    UNION ALL SELECT c.ended_at FROM ah.tool_call c WHERE c.session_id = s.id AND c.ended_at IS NOT NULL
                ) e) gaps) AS active_s,
           -- Fingerprint the stored content in stable natural-key order.
           md5(COALESCE(m.fingerprint_input, '') || '|' ||
               COALESCE((SELECT string_agg(i.io_uid || ':' || COALESCE(i.input_sha256, '-') || ':' || COALESCE(i.output_sha256, '-')
                                           || ':' || COALESCE(i.stdout_sha256, '-') || ':' || COALESCE(i.stderr_sha256, '-')
                                           || ':' || COALESCE(i.result_sha256, '-'), ',' ORDER BY i.io_uid)
                         FROM ah.tool_io i WHERE i.session_id = s.id), '') || '|' ||
               COALESCE((SELECT string_agg(a.attachment_uid || ':' || COALESCE(a.text_sha256, '-') || ':'
                                           || COALESCE(a.size_bytes::text, '-'), ',' ORDER BY a.attachment_uid)
                         FROM ah.attachment a WHERE a.session_id = s.id), '')) AS content_fingerprint
    FROM dirty_now d JOIN ah.session s ON s.id = d.session_id
    LEFT JOIN rollup_now f ON f.session_id = d.session_id
    LEFT JOIN ah.repo p ON p.id = s.repo_id
    CROSS JOIN LATERAL (
        SELECT count(*) FILTER (WHERE origin = 'human') AS human,
               count(*) FILTER (WHERE origin IS DISTINCT FROM 'human') AS other
        FROM ah.turn WHERE session_id = s.id
    ) t
    CROSS JOIN LATERAL (
        SELECT count(*) FILTER (WHERE message_class = ANY(ah.conversation_classes())) AS messages,
               count(*) FILTER (WHERE ah.is_genuine_prompt(message_class, prompt_origin, text)) AS human_prompts,
               string_agg(event_uid || ':' || content_sha256, ',' ORDER BY event_uid) AS fingerprint_input
        FROM ah.message WHERE session_id = s.id
    ) m
    CROSS JOIN LATERAL (
        SELECT count(*) FILTER (WHERE op IN ('commit', 'cherry_pick')) AS commits,
               count(DISTINCT CASE WHEN sha_short IS NOT NULL THEN 'sha:' || sha_short || ':' || COALESCE(branch, '')
                                   ELSE 'event:' || id END) FILTER (WHERE op = 'push') AS pushes
        FROM ah.git_event WHERE session_id = s.id
    ) g
    CROSS JOIN LATERAL (
        SELECT COALESCE(sum(calls), 0) AS calls, COALESCE(sum(errors), 0) AS errors,
               COALESCE(sum(denials), 0) AS denials, COALESCE(sum(interrupts), 0) AS interrupts,
               COALESCE(sum(classified), 0) AS classified, jsonb_object_agg(family, calls) AS families
        FROM (
            SELECT COALESCE(tool_family, 'unknown') AS family, count(*) AS calls,
                   count(*) FILTER (WHERE outcome = 'error') AS errors,
                   count(*) FILTER (WHERE outcome = 'denied') AS denials,
                   count(*) FILTER (WHERE outcome = 'interrupted') AS interrupts,
                   count(*) FILTER (WHERE error_class IS NOT NULL) AS classified
            FROM ah.tool_call WHERE session_id = s.id GROUP BY 1
        ) per_family
    ) tc
    CROSS JOIN LATERAL (
        -- Match the pricing groups of v_session_cost, including its recorded-cost fallback.
        -- Synthetic records are not model calls, but can still record API errors.
        SELECT COALESCE(sum(n) FILTER (WHERE model IS DISTINCT FROM '<synthetic>'), 0) AS calls,
               sum(input_uncached) AS input_uncached, sum(cache_read) AS cache_read,
               sum(cache_write) AS cache_write, sum(output) AS output, sum(reasoning) AS reasoning, max(peak) AS peak,
               COALESCE(sum(api_errors), 0) AS api_errors, COALESCE(sum(snapshot_calls), 0) AS snapshot_calls,
               COALESCE(sum(n) FILTER (WHERE model = '<synthetic>'), 0) AS synthetic_calls,
               array_agg(DISTINCT model ORDER BY model) FILTER (WHERE n > 0 AND model <> '<synthetic>') AS models,
               sum(ah.cost_usd(s.namespace, model, day, service_tier, price_input, price_read,
                               price_write_5m, price_write_1h, price_output, recorded))
                   FILTER (WHERE priced_n > 0) AS priced_cost_usd
        FROM (
            SELECT model, ts::date AS day, service_tier, count(*) FILTER (WHERE used) AS n,
                   sum(input_uncached) FILTER (WHERE used) AS input_uncached,
                   sum(cache_read) FILTER (WHERE used) AS cache_read,
                   sum(COALESCE(cache_write_5m, 0) + COALESCE(cache_write_1h, 0)) FILTER (WHERE used) AS cache_write,
                   sum(output) FILTER (WHERE used) AS output, sum(reasoning) FILTER (WHERE used) AS reasoning,
                   max(context_tokens) FILTER (WHERE used) AS peak,
                   count(*) FILTER (WHERE used AND is_api_error) AS api_errors,
                   count(*) FILTER (WHERE used AND stop_reason IS NULL AND NOT is_api_error
                                      AND model IS DISTINCT FROM '<synthetic>') AS snapshot_calls,
                   count(*) FILTER (WHERE priced) AS priced_n,
                   sum(input_uncached) FILTER (WHERE priced) AS price_input,
                   sum(cache_read) FILTER (WHERE priced) AS price_read,
                   sum(cache_write_5m) FILTER (WHERE priced) AS price_write_5m,
                   sum(cache_write_1h) FILTER (WHERE priced) AS price_write_1h,
                   sum(output) FILTER (WHERE priced) AS price_output,
                   CASE WHEN count(cost_usd) FILTER (WHERE priced) = count(*) FILTER (WHERE priced)
                        THEN sum(cost_usd) FILTER (WHERE priced) END AS recorded
            FROM (
                -- Keep the accounting predicates in this projection so the aggregates share them.
                SELECT c.*, NOT COALESCE(f.covered ? c.id::text, false) AS used,
                       (c.pi_lane_run_id IS NULL OR NOT EXISTS (
                            SELECT 1 FROM ah.v_pi_lane_usage_detail v WHERE v.summary_id = c.id)) AS priced
                FROM ah.llm_call c WHERE c.session_id = s.id OFFSET 0
            ) calls
            GROUP BY 1, 2, 3
        ) per_price
    ) l
) x ON r.session_id = x.session_id
WHEN MATCHED AND x.full_rollup THEN UPDATE SET
    computed_at = x.computed_at, turns_human = x.turns_human, turns_other = x.turns_other,
    messages = x.messages, llm_calls = x.llm_calls, input_uncached = x.input_uncached, cache_read = x.cache_read,
    cache_write = x.cache_write, output = x.output, reasoning = x.reasoning, peak_context_tokens = x.peak_context_tokens,
    tool_calls = x.tool_calls, tool_errors = x.tool_errors, tool_denials = x.tool_denials, tool_interrupts = x.tool_interrupts,
    subagents = x.subagents, compactions = x.compactions, commits = x.commits, pushes = x.pushes,
    api_errors = x.api_errors, interrupts = x.interrupts, models = x.models, cli_versions = x.cli_versions,
    duration_s = x.duration_s, claude_cost_usd = x.claude_cost_usd, snapshot_calls = x.snapshot_calls,
    synthetic_calls = x.synthetic_calls, active_s = x.active_s, human_prompts = x.human_prompts,
    tool_calls_by_family = x.tool_calls_by_family, error_count = x.error_count, priced_cost_usd = x.priced_cost_usd,
    repo_slug = x.repo_slug, git_branch = x.git_branch, final_turn_status = x.final_turn_status,
    content_fingerprint = x.content_fingerprint
-- Loop linking can add dirty sessions after the full-rollup scope was established.
WHEN MATCHED THEN UPDATE SET
    active_s = x.active_s, human_prompts = x.human_prompts, tool_calls_by_family = x.tool_calls_by_family,
    error_count = x.error_count, priced_cost_usd = x.priced_cost_usd, repo_slug = x.repo_slug,
    git_branch = x.git_branch, final_turn_status = x.final_turn_status, content_fingerprint = x.content_fingerprint
WHEN NOT MATCHED AND x.full_rollup THEN INSERT (
    session_id, computed_at, turns_human, turns_other, messages, llm_calls, input_uncached, cache_read, cache_write,
    output, reasoning, peak_context_tokens, tool_calls, tool_errors, tool_denials, tool_interrupts, subagents,
    compactions, commits, pushes, api_errors, interrupts, models, cli_versions, duration_s, claude_cost_usd,
    snapshot_calls, synthetic_calls, active_s, human_prompts, tool_calls_by_family, error_count, priced_cost_usd,
    repo_slug, git_branch, final_turn_status, content_fingerprint
) VALUES (
    x.session_id, x.computed_at, x.turns_human, x.turns_other, x.messages, x.llm_calls, x.input_uncached, x.cache_read,
    x.cache_write, x.output, x.reasoning, x.peak_context_tokens, x.tool_calls, x.tool_errors, x.tool_denials,
    x.tool_interrupts, x.subagents, x.compactions, x.commits, x.pushes, x.api_errors, x.interrupts, x.models,
    x.cli_versions, x.duration_s, x.claude_cost_usd, x.snapshot_calls, x.synthetic_calls, x.active_s, x.human_prompts,
    x.tool_calls_by_family, x.error_count, x.priced_cost_usd, x.repo_slug, x.git_branch, x.final_turn_status,
    x.content_fingerprint
)
"""

# --- orchestration ---------------------------------------------------------------------------

LOOP_SKILL = r"^/?(loop|agent-workflows:(loop|evidence-led-unattended-campaign))$"
WAVE_SKILL = r"^/?agent-workflows:wave-(cycle|fan-out)$"
LANE_ROLE = r"(lane[-_ ]?worker|complex[-_ ]?(lane[-_ ]?)?worker|gate[-_ ]?runner|mapper|rescue|worktree[-_ ]?auditor)"
# New names are exact recorded types, not display-name fragments such as "networker".
V3_LANE_ROLE = r"(^|[[:space:]])(agent-workflows:)?(lane-)?(worker|senior(-escalation)?|scout|composer)($|[[:space:]])"
# Only bare worker/explorer collide with Codex built-ins. Independent explicit
# v3 evidence must win even when another metadata field records a built-in role.
V3_EXPLICIT_LANE_ROLE = (
    r"(^|[[:space:]])((agent-workflows:)?lane-worker|agent-workflows:worker|"
    r"(agent-workflows:)?(lane-)?(senior(-escalation)?|scout|composer))($|[[:space:]])"
)
CODEX_BUILTIN_ROLE = r"(^|[[:space:]])(worker|explorer)($|[[:space:]])"
POLLER_ROLE = r"poller"
REVIEWER_ROLE = r"(review|auditor)"
FANOUT_TYPES = r"^(agent-workflows:)"
# Antigravity and OpenCode publish the six Loop v5 roles unprefixed; ordinary Codex built-in
# worker/explorer spawns stay excluded so non-loop Codex sessions never become fanout_root.
FANOUT_UNPREFIXED_TYPES = r"^(worker|senior(-escalation)?|scout|reviewer|composer)$"
FANOUT_UNPREFIXED_AGENTS = "('antigravity', 'opencode')"
FANOUT_MIN_SPAWNS = 8

ORCH_SQL: list[LiteralString] = [
    "DROP TABLE IF EXISTS orch_roots, orch_tree, orch_root_kind, orch_launch, orch_new",
    # Trees to recompute: the roots of dirty sessions, plus loop roots of dirty heuristic members.
    """
    CREATE TEMP TABLE orch_roots ON COMMIT DROP AS
    SELECT DISTINCT COALESCE(s.root_session_id, s.id) AS root_id
    FROM dirty_now d JOIN ah.session s ON s.id = d.session_id
    UNION
    SELECT l.root_session_id FROM dirty_now d JOIN ah.session s ON s.id = d.session_id
    JOIN ah.loop_run l ON l.id = s.loop_run_id WHERE l.root_session_id IS NOT NULL
    """,
    # Members: the lineage tree plus sessions linked by the loop command heuristic and their subtrees.
    # A session in several trees keeps its lineage tree.
    """
    CREATE TEMP TABLE orch_tree ON COMMIT DROP AS
    SELECT DISTINCT ON (session_id) root_id, session_id, via FROM (
        SELECT r.root_id, s.id AS session_id, 0 AS via FROM orch_roots r
        JOIN ah.session s ON s.id = r.root_id OR s.root_session_id = r.root_id
        UNION ALL
        SELECT r.root_id, s.id, 1 FROM orch_roots r JOIN ah.loop_run l ON l.root_session_id = r.root_id
        JOIN ah.session m ON m.loop_run_id = l.id AND m.loop_link_method = 'heuristic'
        JOIN ah.session s ON s.id = m.id OR s.root_session_id = m.id
    ) t
    WHERE NOT EXISTS (SELECT 1 FROM ah.session x WHERE x.id = t.session_id AND x.is_stub)
    ORDER BY session_id, (root_id = session_id), via
    """,
    "CREATE INDEX ON orch_tree (root_id)",
    "ANALYZE orch_tree",
    # launch_kind: the lineage roots of the tree's members whose first human prompt is automation. The
    # first human prompt is the earliest owner-sent prompt row: genuine, or automation (which is not).
    """
    CREATE TEMP TABLE orch_launch ON COMMIT DROP AS
    SELECT x.root_id, 'automation'::text AS kind
    FROM (SELECT DISTINCT COALESCE(s.root_session_id, s.id) AS root_id
          FROM orch_tree t JOIN ah.session s ON s.id = t.session_id) x
    WHERE 'automation' = (
        SELECT m.prompt_origin FROM ah.message m
        WHERE m.session_id = x.root_id AND m.message_class IN ('human_prompt', 'queued_prompt')
          AND (ah.is_genuine_prompt(m.message_class, m.prompt_origin, m.text) OR m.prompt_origin = 'automation')
        ORDER BY m.seq NULLS LAST, m.ts, m.event_uid
        LIMIT 1)
    """,
    "ANALYZE orch_roots",
    f"""
    CREATE TEMP TABLE orch_root_kind ON COMMIT DROP AS
    SELECT r.root_id, k.kind, k.evidence FROM orch_roots r
    CROSS JOIN LATERAL (
        SELECT CASE
            WHEN EXISTS (SELECT 1 FROM ah.loop_run l WHERE l.root_session_id = r.root_id AND l.naming = 'wave')
                THEN 'wave_root'
            WHEN EXISTS (SELECT 1 FROM ah.session_event e WHERE e.session_id = r.root_id
                         AND e.kind IN ('skill_invoke', 'slash_command') AND e.value ~* '{WAVE_SKILL}')
                THEN 'wave_root'
            WHEN EXISTS (SELECT 1 FROM ah.loop_run l WHERE l.root_session_id = r.root_id) THEN 'loop_root'
            WHEN EXISTS (SELECT 1 FROM ah.message m WHERE m.session_id = r.root_id
                         AND m.message_class IN ('human_prompt', 'queued_prompt') AND m.prompt_origin = 'launch_message')
                THEN 'loop_root'
            WHEN EXISTS (SELECT 1 FROM ah.session_event e WHERE e.session_id = r.root_id
                         AND e.kind IN ('skill_invoke', 'slash_command') AND e.value ~* '{LOOP_SKILL}')
              OR EXISTS (SELECT 1 FROM ah.message m WHERE m.session_id = r.root_id
                         AND m.message_class IN ('human_prompt', 'queued_prompt')
                         AND m.text ~* '(^|\\s)\\$(agent-workflows:)?(loop|evidence-led-unattended-campaign)\\M')
                THEN 'loop_root'
            WHEN EXISTS (SELECT 1 FROM orch_tree t JOIN ah.tool_call c ON c.session_id = t.session_id
                         WHERE t.root_id = r.root_id AND c.tool_name = 'Workflow')
                THEN 'workflow_root'
            WHEN EXISTS (SELECT 1 FROM orch_tree t JOIN ah.subagent_spawn sp ON sp.parent_session_id = t.session_id
                         WHERE t.root_id = r.root_id
                           AND (sp.requested_type ~* '{FANOUT_TYPES}'
                                OR (sp.agent IN {FANOUT_UNPREFIXED_AGENTS}
                                    AND sp.requested_type ~* '{FANOUT_UNPREFIXED_TYPES}')))
                THEN 'fanout_root'
            WHEN (SELECT count(*) FROM orch_tree t JOIN ah.subagent_spawn sp ON sp.parent_session_id = t.session_id
                  WHERE t.root_id = r.root_id) >= {FANOUT_MIN_SPAWNS}
                THEN 'fanout_root'
            ELSE 'none' END AS kind,
        CASE
            WHEN EXISTS (SELECT 1 FROM ah.loop_run l WHERE l.root_session_id = r.root_id) THEN 'loop_run'
            WHEN EXISTS (SELECT 1 FROM ah.message m WHERE m.session_id = r.root_id
                         AND m.message_class IN ('human_prompt', 'queued_prompt') AND m.prompt_origin = 'launch_message')
                THEN 'launch_message'
            WHEN EXISTS (SELECT 1 FROM ah.session_event e WHERE e.session_id = r.root_id
                         AND e.kind IN ('skill_invoke', 'slash_command')
                         AND (e.value ~* '{WAVE_SKILL}' OR e.value ~* '{LOOP_SKILL}'))
                THEN 'skill'
            WHEN EXISTS (SELECT 1 FROM ah.message m WHERE m.session_id = r.root_id
                         AND m.message_class IN ('human_prompt', 'queued_prompt')
                         AND m.text ~* '(^|\\s)\\$(agent-workflows:)?(loop|evidence-led-unattended-campaign)\\M')
                THEN 'codex_skill'
            WHEN EXISTS (SELECT 1 FROM orch_tree t JOIN ah.tool_call c ON c.session_id = t.session_id
                         WHERE t.root_id = r.root_id AND c.tool_name = 'Workflow') THEN 'workflow_tool'
            WHEN EXISTS (SELECT 1 FROM orch_tree t JOIN ah.subagent_spawn sp ON sp.parent_session_id = t.session_id
                         WHERE t.root_id = r.root_id
                           AND (sp.requested_type ~* '{FANOUT_TYPES}'
                                OR (sp.agent IN {FANOUT_UNPREFIXED_AGENTS}
                                    AND sp.requested_type ~* '{FANOUT_UNPREFIXED_TYPES}'))) THEN 'lane_agent_types'
            WHEN (SELECT count(*) FROM orch_tree t JOIN ah.subagent_spawn sp ON sp.parent_session_id = t.session_id
                  WHERE t.root_id = r.root_id) >= {FANOUT_MIN_SPAWNS} THEN 'spawn_count'
        END AS evidence
    ) k
    """,
    f"""
    CREATE TEMP TABLE orch_new ON COMMIT DROP AS
    SELECT t.session_id, rk.root_id,
           CASE WHEN t.session_id = rk.root_id THEN rk.kind
                WHEN role.r ~* '{POLLER_ROLE}' THEN 'poller'
                WHEN role.r ~* '{REVIEWER_ROLE}' THEN 'reviewer'
                WHEN role.r ~* '{LANE_ROLE}' OR EXISTS (SELECT 1 FROM ah.lane ln WHERE ln.session_id = t.session_id)
                    THEN 'lane'
                WHEN role.typed ~* '{V3_LANE_ROLE}'
                     AND (s.agent <> 'codex' OR role.typed ~* '{V3_EXPLICIT_LANE_ROLE}'
                          OR rk.kind IN ('loop_root', 'wave_root') OR s.loop_run_id IS NOT NULL)
                    THEN 'lane'
                WHEN s.agent = 'codex' AND role.typed ~* '{CODEX_BUILTIN_ROLE}'
                     AND (rk.kind IN ('loop_root', 'wave_root') OR s.loop_run_id IS NOT NULL)
                    THEN 'lane'
                WHEN s.is_subagent OR s.parent_session_id IS NOT NULL THEN 'subagent'
                ELSE 'other' END AS kind,
           CASE WHEN rk.kind <> 'none' THEN rk.root_id END AS orch_root,
           (rk.kind <> 'none' AND t.session_id <> rk.root_id) AS descendant,
           CASE WHEN t.session_id = rk.root_id THEN rk.evidence
                WHEN t.via = 1 THEN 'loop_heuristic' ELSE 'lineage' END AS evidence,
           (SELECT lk.kind FROM orch_launch lk WHERE lk.root_id = COALESCE(s.root_session_id, s.id)) AS launch_kind
    FROM orch_tree t
    JOIN orch_root_kind rk ON rk.root_id = t.root_id
    JOIN ah.session s ON s.id = t.session_id
    LEFT JOIN LATERAL (
        SELECT concat_ws(' ', s.agent_type, s.agent_role, s.agent_nickname,
                         (SELECT string_agg(sp.requested_type || ' ' || COALESCE(sp.name, ''), ' ')
                          FROM ah.subagent_spawn sp WHERE sp.child_session_id = s.id)) AS r,
               concat_ws(' ', s.agent_type, s.agent_role,
                         (SELECT string_agg(sp.requested_type, ' ')
                          FROM ah.subagent_spawn sp WHERE sp.child_session_id = s.id)) AS typed) role ON true
    """,
]

ORCH_APPLY_SQL = """
UPDATE ah.session s SET orchestration_kind = n.kind, orchestration_root_session_id = n.orch_root,
       is_orchestration_descendant = n.descendant, orchestration_evidence = n.evidence,
       launch_kind = n.launch_kind
FROM orch_new n
WHERE s.id = n.session_id
  AND (s.orchestration_kind IS DISTINCT FROM n.kind OR s.orchestration_root_session_id IS DISTINCT FROM n.orch_root
       OR s.is_orchestration_descendant IS DISTINCT FROM n.descendant
       OR s.orchestration_evidence IS DISTINCT FROM n.evidence
       OR s.launch_kind IS DISTINCT FROM n.launch_kind)
RETURNING s.id
"""

# --- parent Orca run grouping ----------------------------------------------------------------

ORCA_MESSAGE_CLASSES = frozenset({
    "human_prompt",
    "queued_prompt",
    "system_prompt",
    "system_reminder",
    "context_injection",
})
ORCA_CHILD_MESSAGE_CLASSES = ORCA_MESSAGE_CLASSES | {"subagent_brief"}
ORCA_PARENT_BRIEF_UID_RE = re.compile(r":brief(?::|$)")
ORCA_RUN_ID_RE = re.compile(
    r"(?:\b(?:orca[_\s-]?)?run(?:\s+id|_?id)?[*_`'\"]*(?:\s+is)?[*_`'\"]*(?:\s*[:=][*_`'\"]*\s*|\s+)"
    r"|--run(?:\s+|=)|\brun:)[*_`'\"]*(run_[0-9a-f]{8,64})(?![0-9a-z_-])",
    re.IGNORECASE,
)
ORCA_TASK_ID_RE = re.compile(
    r"(?:\b(?:orca[_\s-]?)?task(?:\s+id|_?id)?[*_`'\"]*(?:\s+is)?[*_`'\"]*(?:\s*[:=][*_`'\"]*\s*|\s+)"
    r"|--task(?:\s+|=)|\btask:)[*_`'\"]*(task_[0-9a-f]{8,64})(?![0-9a-z_-])",
    re.IGNORECASE,
)
_EXACT_ORCA_RUN_ID_RE = re.compile(r"^run_[0-9a-f]{8,64}$", re.IGNORECASE)
_EXACT_ORCA_TASK_ID_RE = re.compile(r"^task_[0-9a-f]{8,64}$", re.IGNORECASE)


def _exact_orca_id(value: object, pattern: re.Pattern[str]) -> str | None:
    if isinstance(value, str) and pattern.fullmatch(value):
        return value.lower()
    return None


def _iter_json_objects(text: str) -> Iterable[object]:
    decoder = json.JSONDecoder()
    pos = 0
    length = len(text)
    while pos < length:
        start = text.find("{", pos)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue
        yield obj
        pos = end


def _collect_json_task_run_links(
    obj: object,
    *,
    inherited_run: str | None,
    fallback_run: str | None,
    seen: set[str],
    out: list[tuple[str, str]],
) -> None:
    if isinstance(obj, list):
        for item in obj:
            _collect_json_task_run_links(
                item,
                inherited_run=inherited_run,
                fallback_run=fallback_run,
                seen=seen,
                out=out,
            )
        return
    if not isinstance(obj, dict):
        return
    own_run = _exact_orca_id(obj.get("runId"), _EXACT_ORCA_RUN_ID_RE) or _exact_orca_id(
        obj.get("run_id"), _EXACT_ORCA_RUN_ID_RE
    )
    scope = obj.get("scope")
    scope_run = (
        _exact_orca_id(scope.get("run"), _EXACT_ORCA_RUN_ID_RE)
        if isinstance(scope, dict)
        else None
    )
    effective_run = own_run or scope_run or inherited_run
    task_id = _exact_orca_id(obj.get("taskId"), _EXACT_ORCA_TASK_ID_RE) or _exact_orca_id(
        obj.get("task_id"), _EXACT_ORCA_TASK_ID_RE
    )
    if task_id is not None:
        resolved_run = effective_run or fallback_run
        if resolved_run is not None and task_id not in seen:
            seen.add(task_id)
            out.append((task_id, resolved_run))
    for key, value in obj.items():
        if key != "scope" and isinstance(value, (dict, list)):
            _collect_json_task_run_links(
                value,
                inherited_run=effective_run,
                fallback_run=fallback_run,
                seen=seen,
                out=out,
            )


def extract_orca_task_run_links(
    input_text: str | None, *output_texts: str | None
) -> list[tuple[str, str]]:
    """Extract deterministic `(orca_task_id, orca_run_id)` links from Orca CLI tool I/O.

    Admits JSON objects carrying both `taskId`/`task_id` and `runId`/`run_id` (or an enclosing
    `scope.run`), plus `taskId` JSON objects from an Orca `orchestration` command whose `input_text`
    names exactly one `run_<hex>` identifier.
    """
    fallback_run: str | None = None
    if input_text and "orchestration" in input_text.lower():
        runs = {m.lower() for m in ORCA_RUN_ID_RE.findall(input_text)}
        if len(runs) == 1:
            fallback_run = next(iter(runs))
    seen: set[str] = set()
    links: list[tuple[str, str]] = []
    for text in output_texts:
        if not text or ("taskId" not in text and "task_id" not in text):
            continue
        for obj in _iter_json_objects(text):
            _collect_json_task_run_links(
                obj,
                inherited_run=None,
                fallback_run=fallback_run,
                seen=seen,
                out=links,
            )
    return links


def is_orca_source_message(
    message_class: str | None,
    *,
    is_child: bool = False,
    role: str | None = None,
    detail_source: str | None = None,
    event_uid: str | None = None,
) -> bool:
    """True when one message can supply its own session's Orca run/task identifiers.

    Child sessions also admit their own initial dispatch `subagent_brief` (OpenCode/Antigravity
    `subagent_task` or Claude workflow_agent), while parent-side spawn briefs (`subagent_tool`,
    `:brief` event UIDs, or Codex/pi assistant spawn briefs) are always excluded so spawning a
    child never misattributes the parent's (or a spawning child's) identity.
    """
    if message_class in ORCA_MESSAGE_CLASSES:
        return True
    if message_class != "subagent_brief" or not is_child:
        return False
    if role != "user" or detail_source == "subagent_tool":
        return False
    return not (event_uid and ORCA_PARENT_BRIEF_UID_RE.search(event_uid))


def extract_orca_ids(text: str | None) -> tuple[str | None, str | None]:
    """Extract optional (orca_run_id, orca_task_id) from an Orca-dispatched prompt or preamble."""
    if not text:
        return None, None
    run_match = ORCA_RUN_ID_RE.search(text)
    task_match = ORCA_TASK_ID_RE.search(text)
    return (
        run_match.group(1).lower() if run_match else None,
        task_match.group(1).lower() if task_match else None,
    )


def extract_session_orca_ids(
    messages: Iterable[tuple[str | None, str | None]],
    *,
    allow_subagent_brief: bool = False,
) -> tuple[str | None, str | None]:
    """First extracted (orca_run_id, orca_task_id) across ordered (message_class, text) pairs."""
    allowed = ORCA_CHILD_MESSAGE_CLASSES if allow_subagent_brief else ORCA_MESSAGE_CLASSES
    run_id: str | None = None
    task_id: str | None = None
    for cls, text in messages:
        if cls not in allowed or not text:
            continue
        found_run, found_task = extract_orca_ids(text)
        if run_id is None and found_run is not None:
            run_id = found_run
        if task_id is None and found_task is not None:
            task_id = found_task
        if run_id is not None and task_id is not None:
            break
    return run_id, task_id


def _refresh_orca_ids(conn: psycopg.Connection) -> list[int]:
    """Extract Orca run/task IDs for sessions in `orch_tree`, link cross-host remote workers via
    `ah.orca_task_run`, propagate from roots to descendants and sync them onto owned `ah.loop_run`
    rows. Returns the session IDs whose `orca_run_id` or `orca_task_id` changed.

    Messages are read for the whole tree, because an unchanged root or member still supplies its own
    IDs. Tool output is read for `dirty_now` only: its links are kept in `ah.orca_task_run`, and new
    or changed output marks its session dirty. A change to `extract_orca_task_run_links` therefore
    needs existing sessions marked dirty before it applies to them."""
    by_session: dict[int, list[tuple[str | None, str | None]]] = {}
    for session_id, cls, text in conn.execute(
        "SELECT m.session_id, m.message_class, m.text "
        "FROM orch_tree t "
        "JOIN ah.session s ON s.id = t.session_id "
        "JOIN ah.message m ON m.session_id = t.session_id "
        "WHERE ("
        "    m.message_class IN ('human_prompt', 'queued_prompt', 'system_prompt', 'system_reminder', 'context_injection') "
        "    OR ("
        "        m.message_class = 'subagent_brief' "
        "        AND (s.is_subagent OR s.parent_session_id IS NOT NULL) "
        "        AND m.role = 'user' "
        "        AND COALESCE(m.detail->>'source', '') <> 'subagent_tool' "
        "        AND m.event_uid !~ ':brief(:|$)'"
        "    )"
        ") "
        "AND (m.text ~* 'run_[0-9a-f]{8,}' OR m.text ~* 'task_[0-9a-f]{8,}') "
        "ORDER BY m.session_id, m.seq NULLS LAST, m.ts, m.event_uid"
    ):
        by_session.setdefault(session_id, []).append((cls, text))
    direct = {
        sid: extract_session_orca_ids(msgs, allow_subagent_brief=True)
        for sid, msgs in by_session.items()
    }
    discovered_links: dict[str, tuple[str, int]] = {}
    for sid, (own_run, own_task) in direct.items():
        if own_run and own_task:
            discovered_links.setdefault(own_task, (own_run, sid))
    for session_id, input_text, output_text, stdout_text in conn.execute(
        "SELECT io.session_id, io.input_text, io.output_text, io.stdout_text "
        "FROM orch_tree t "
        "JOIN dirty_now d ON d.session_id = t.session_id "
        "JOIN ah.tool_io io ON io.session_id = t.session_id "
        "WHERE (io.output_text ~* 'task_[0-9a-f]{8,}' OR io.stdout_text ~* 'task_[0-9a-f]{8,}') "
        "ORDER BY io.session_id, io.seq NULLS LAST, io.ts, io.io_uid"
    ):
        for task_id, run_id in extract_orca_task_run_links(input_text, output_text, stdout_text):
            discovered_links.setdefault(task_id, (run_id, session_id))
    if discovered_links:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO ah.orca_task_run (orca_task_id, orca_run_id, source_session_id) "
                "VALUES (%s, %s, %s) ON CONFLICT (orca_task_id) DO NOTHING",
                [(task_id, run_id, sid) for task_id, (run_id, sid) in discovered_links.items()],
            )
    members = conn.execute(
        "SELECT t.session_id, t.root_id, s.orca_run_id, s.orca_task_id "
        "FROM orch_tree t JOIN ah.session s ON s.id = t.session_id"
    ).fetchall()
    unresolved_tasks: set[str] = set()
    for session_id, root_id, _, _ in members:
        own_run, own_task = direct.get(session_id, (None, None))
        root_run, root_task = direct.get(root_id, (None, None))
        if own_run is None and own_task:
            unresolved_tasks.add(own_task)
        if root_run is None and root_task:
            unresolved_tasks.add(root_task)
    task_to_run: dict[str, str] = {}
    if unresolved_tasks:
        for task_id, run_id in conn.execute(
            "SELECT orca_task_id, orca_run_id FROM ah.orca_task_run WHERE orca_task_id = ANY(%s)",
            (sorted(unresolved_tasks),),
        ):
            task_to_run[task_id] = run_id
    updates: list[tuple[str | None, str | None, int]] = []
    for session_id, root_id, old_run, old_task in members:
        own_run, own_task = direct.get(session_id, (None, None))
        root_run, root_task = direct.get(root_id, (None, None))
        resolved_own_run = own_run or (task_to_run.get(own_task) if own_task else None)
        resolved_root_run = root_run or (task_to_run.get(root_task) if root_task else None)
        new_run = resolved_own_run or resolved_root_run
        new_task = own_task or root_task
        if (new_run, new_task) != (old_run, old_task):
            updates.append((new_run, new_task, session_id))
    if updates:
        with conn.cursor() as cur:
            cur.executemany(
                "UPDATE ah.session SET orca_run_id = %s, orca_task_id = %s WHERE id = %s",
                updates,
            )
    conn.execute(
        "UPDATE ah.loop_run l SET orca_run_id = s.orca_run_id, orca_task_id = s.orca_task_id "
        "FROM orch_roots r JOIN ah.session s ON s.id = r.root_id "
        "WHERE l.root_session_id = r.root_id "
        "AND (l.orca_run_id IS DISTINCT FROM s.orca_run_id OR l.orca_task_id IS DISTINCT FROM s.orca_task_id)"
    )
    changed_ids: set[int] = {session_id for _, _, session_id in updates}
    if discovered_links:
        task_ids = sorted(discovered_links)
        matched_rows = conn.execute(
            "UPDATE ah.session s SET orca_run_id = r.orca_run_id "
            "FROM ah.orca_task_run r "
            "WHERE r.orca_task_id = ANY(%s) "
            "AND s.orca_task_id = r.orca_task_id "
            "AND s.orca_run_id IS NULL "
            "RETURNING s.id, COALESCE(s.root_session_id, s.id), s.orca_run_id",
            (task_ids,),
        ).fetchall()
        changed_ids.update(session_id for session_id, _, _ in matched_rows)
        if matched_rows:
            unique_roots: dict[int, str] = {}
            for _, root_id, run_id in matched_rows:
                unique_roots.setdefault(root_id, run_id)
            root_ids = sorted(unique_roots)
            root_runs = [unique_roots[r] for r in root_ids]
            desc = conn.execute(
                "UPDATE ah.session d SET orca_run_id = m.run_id "
                "FROM unnest(%s::bigint[], %s::text[]) AS m(root_id, run_id) "
                "WHERE d.root_session_id = m.root_id AND d.orca_run_id IS NULL "
                "RETURNING d.id",
                (root_ids, root_runs),
            ).fetchall()
            changed_ids.update(row[0] for row in desc)
            conn.execute(
                "UPDATE ah.loop_run l SET orca_run_id = m.run_id "
                "FROM unnest(%s::bigint[], %s::text[]) AS m(root_id, run_id) "
                "WHERE l.root_session_id = m.root_id AND l.orca_run_id IS NULL",
                (root_ids, root_runs),
            )
    return sorted(changed_ids)


def refresh_orca_ids(conn: psycopg.Connection) -> int:
    """Extract Orca run/task IDs for sessions in `orch_tree`, link cross-host remote workers via
    `ah.orca_task_run`, propagate from roots to descendants and sync them onto owned `ah.loop_run` rows."""
    return len(_refresh_orca_ids(conn))

# --- change feed -----------------------------------------------------------------------------

CHANGE_SQL: list[LiteralString] = [
    """
    UPDATE ah.session s SET content_changed_at = now()
    FROM dirty_now d WHERE s.id = d.session_id AND NOT s.is_stub
    """,
    """
    INSERT INTO ah.change_log (refresh_id, agent, session_uid, agent_id, kind)
    SELECT %(rid)s, s.agent, s.session_uid, s.agent_id, 'content'
    FROM dirty_now d JOIN ah.session s ON s.id = d.session_id
    WHERE NOT s.is_stub
    ORDER BY s.last_event_at NULLS FIRST, s.id
    """,
    """
    INSERT INTO ah.change_log (refresh_id, agent, session_uid, agent_id, kind)
    SELECT %(rid)s, s.agent, s.session_uid, s.agent_id, 'orchestration'
    FROM ah.session s
    WHERE s.id = ANY(%(orch)s) AND NOT s.is_stub AND NOT EXISTS (SELECT 1 FROM dirty_now d WHERE d.session_id = s.id)
    """,
    "DELETE FROM ah.change_log WHERE at < now() - interval '90 days'",
]

# --- session embeddings ----------------------------------------------------------------------

SESSION_EMBED_SQL = """
WITH active AS (SELECT value AS model FROM ah.meta WHERE key = 'embedding_model'),
stats AS (
    SELECT c.session_id, count(*) AS n, max(c.id) AS mx FROM ah.chunk c, active a
    WHERE c.model = a.model AND c.message_id IS NOT NULL AND c.session_id IS NOT NULL GROUP BY 1),
todo AS (
    SELECT st.* FROM stats st CROSS JOIN active a
    LEFT JOIN ah.session_embedding se ON se.session_id = st.session_id
    WHERE se.session_id IS NULL OR se.chunk_count <> st.n OR se.chunk_max_id <> st.mx OR se.model <> a.model
    ORDER BY st.session_id LIMIT %(batch)s)
INSERT INTO ah.session_embedding AS se (session_id, model, embedding, chunk_count, chunk_max_id, computed_at)
SELECT t.session_id, a.model, l2_normalize(avg(e.embedding::vector))::halfvec(1024), t.n, t.mx, now()
FROM todo t CROSS JOIN active a
JOIN ah.chunk c ON c.session_id = t.session_id AND c.model = a.model AND c.message_id IS NOT NULL
JOIN ah.embedding e ON e.model = c.model AND e.input_sha256 = c.input_sha256
GROUP BY t.session_id, a.model, t.n, t.mx
ON CONFLICT (session_id) DO UPDATE SET model = EXCLUDED.model, embedding = EXCLUDED.embedding,
    chunk_count = EXCLUDED.chunk_count, chunk_max_id = EXCLUDED.chunk_max_id, computed_at = EXCLUDED.computed_at
"""
SESSION_EMBED_BATCH = 20_000


def session_embeddings(conn: psycopg.Connection) -> dict[str, int]:
    """Refresh session vectors whose chunk set changed (the embedder adds chunks between refreshes)."""
    with telemetry.operation("postpass.session_embeddings"):
        cur = conn.execute(SESSION_EMBED_SQL, {"batch": SESSION_EMBED_BATCH})
        return {"session_embeddings": cur.rowcount or 0}


def prepare_errors(conn: psycopg.Connection) -> None:
    """Publish pending sessions before the post-pass early return, including retained catalogues.

    A later classifier/helper change reclassifies existing rows once. Initial adoption preserves
    existing classifications: the migration seeds dirty sessions. Source-row triggers handle parser
    reparses and rebuilds; generation-checked acknowledgement preserves concurrent publications.
    """
    helpers = (Path(__file__).parent / "sql" / "structure.sql").read_text()
    definitions = []
    for name in ("error_excerpt", "error_class_of"):
        match = re.search(rf"CREATE OR REPLACE FUNCTION ah\.{name}\(.*?\$\$;", helpers, re.DOTALL)
        if match is None:
            raise RuntimeError(f"missing classifier helper definition: {name}")
        definitions.append(match.group())
    definition = "".join(ERROR_SQL + definitions)
    digest = hashlib.sha256(definition.encode()).hexdigest()
    prior = conn.execute("SELECT value FROM ah.meta WHERE key='error_classification_hash'").fetchone()
    if prior is not None and prior[0] != digest:
        conn.execute("""
            INSERT INTO ah.error_classification_pending(row_type,row_id,session_id)
            SELECT 1,id,session_id FROM ah.tool_call
            UNION ALL SELECT 2,id,session_id FROM ah.tool_op
            ON CONFLICT (row_type,row_id) DO UPDATE SET generation=EXCLUDED.generation,
                session_id=EXCLUDED.session_id
        """)
    if prior is None or prior[0] != digest:
        conn.execute("INSERT INTO ah.meta(key,value) VALUES ('error_classification_hash',%s) "
                     "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value", (digest,))
    conn.execute("INSERT INTO dirty_now SELECT DISTINCT session_id FROM ah.error_classification_pending "
                 "ON CONFLICT DO NOTHING")


def classify_errors(conn: psycopg.Connection) -> None:
    with telemetry.operation("postpass.classify_errors"):
        conn.execute("DROP TABLE IF EXISTS error_now")
        conn.execute(
            "CREATE TEMP TABLE error_now ON COMMIT DROP AS "
            "SELECT q.* FROM ah.error_classification_pending q JOIN dirty_now d USING(session_id)"
        )
        conn.execute("ANALYZE error_now")
        for statement in ERROR_SQL:
            conn.execute(statement)
        run_refusals.project_pending(conn)
        conn.execute(
            "DELETE FROM ah.error_classification_pending q USING error_now n "
            "WHERE q.row_type=n.row_type AND q.row_id=n.row_id AND q.generation=n.generation"
        )


def sync_repos(conn: psycopg.Connection) -> None:
    """Discover new checkout roots, enrich repository slugs and link dirty sessions and file touches."""
    with telemetry.operation("postpass.sync_repos"):
        for statement in REPO_SQL:
            conn.execute(statement)


def run(conn: psycopg.Connection, refresh_id: int, *, include_repos: bool = True) -> dict[str, int]:
    if include_repos:
        sync_repos(conn)
    with telemetry.operation("postpass.continuations"):
        for statement in CONTINUATION_SQL:
            conn.execute(statement)
    with telemetry.operation("postpass.sequence_order"):
        for statement in SEQ_SQL:
            conn.execute(statement)
    with telemetry.operation("postpass.first_prompt"):
        conn.execute(FIRST_PROMPT_SQL)
    classify_errors(conn)
    with telemetry.operation("postpass.session_rollup"):
        conn.execute(ROLLUP_SQL)
        conn.execute("DROP TABLE rollup_now")
    with telemetry.operation("postpass.orchestration"):
        for statement in ORCH_SQL:
            conn.execute(statement)
        changed = [row[0] for row in conn.execute(ORCH_APPLY_SQL)]
    with telemetry.operation("postpass.orca_ids"):
        orca_changed = _refresh_orca_ids(conn)
    orch_notify = sorted(set(changed) | set(orca_changed))
    with telemetry.operation("postpass.change_feed"):
        for statement in CHANGE_SQL:
            conn.execute(statement, {"rid": refresh_id, "orch": orch_notify})
    result = {"orchestration_changed": len(changed)}
    result.update(session_embeddings(conn))
    return result

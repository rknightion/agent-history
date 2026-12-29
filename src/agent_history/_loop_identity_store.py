"""Persist projected loop identity and apply checkout-based repository fallback."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from psycopg import Connection


# Resolve commit aliases and ambiguity once per statement, across both raw and canonical names.
_COMMIT_NAMES_CTE = """commit_names AS MATERIALIZED (
    SELECT lower(n.name) AS name, min(g.canon) AS repo
    FROM (
        SELECT repo_slug, ah.canonical_repo(repo_slug) AS canon
        FROM (SELECT DISTINCT repo_slug FROM ah.git_commit) slugs
    ) g
    CROSS JOIN LATERAL (VALUES
        (CASE WHEN position('/' in g.repo_slug) > 0 THEN split_part(g.repo_slug, '/', -1) END),
        (CASE WHEN position('/' in g.canon) > 0 THEN split_part(g.canon, '/', -1) END)
    ) n(name)
    WHERE n.name IS NOT NULL
    GROUP BY lower(n.name)
    HAVING count(DISTINCT g.canon) = 1
)"""


# The repository a launch is attributable to when exact identity (receipts, collected charter and
# closeout origins, the launch text) names none: first the root session's own git_remote_url, then
# the exact checkout root before `/codex/` (via collected loop_run_metadata origins, unique
# canonicalised git_commit basename match, or ah.repo), else the root session's ah.repo. Every
# candidate is canonicalised through ah.canonical_repo and `local/<name>` slugs never count. `%s`
# is the launch uid. A NULL repo reads as "every repo" to readers that arm per-repository work, so
# a known checkout must not leave it NULL.
_REPO_FALLBACK_SQL = r"""(
    WITH target AS (
        SELECT lr.root_session_id,
               lr.report_path,
               lr.goal_path,
               COALESCE(lr.report_path, lr.goal_path) AS doc_path,
               substring(COALESCE(lr.report_path, lr.goal_path) FROM '^(/.+)/codex/') AS checkout_root
        FROM ah.loop_run lr
        WHERE lr.launch_uid = %s
    ),
    meta_origins AS (
        -- Sibling documents in the same checkout's codex/ directory only: never bypass a
        -- fail-closed rejection of this run's own charter, authority or closeout document.
        SELECT count(DISTINCT ah.canonical_repo(m.repo_origin)) AS n,
               bool_and(m.repo_origin ~ '^(?:[^/]+/)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'
                        AND NOT starts_with(lower(m.repo_origin), 'local/')) AS all_valid,
               min(ah.canonical_repo(m.repo_origin)) AS repo
        FROM target t
        JOIN ah.loop_run_metadata m
          ON t.checkout_root IS NOT NULL
         AND NULLIF(m.repo_origin, '') IS NOT NULL
         AND starts_with(m.path, t.checkout_root || '/codex/')
         AND m.path IS DISTINCT FROM t.report_path
         AND m.path IS DISTINCT FROM t.goal_path
    ),
    pick AS (
        SELECT 1 AS rank, ah.canonical_repo(ah.remote_slug(s.git_remote_url)) AS repo
        FROM target t
        JOIN ah.session s ON s.id = t.root_session_id
        WHERE s.git_remote_url IS NOT NULL
          AND ah.remote_slug(s.git_remote_url) ~ '^[^/]+/[a-z0-9_.-]+/[a-z0-9_.-]+$'
        UNION ALL
        SELECT 2, m.repo
        FROM meta_origins m
        WHERE m.n = 1 AND m.all_valid
        UNION ALL
        SELECT 3, g.repo
        FROM target t
        JOIN commit_names g ON g.name = lower(ah.repo_name(t.checkout_root))
        WHERE (SELECT n FROM meta_origins) = 0
        UNION ALL
        SELECT 4, ah.canonical_repo(r.slug)
        FROM target t
        JOIN ah.repo r ON t.checkout_root IS NOT NULL AND r.local_root = t.checkout_root
        WHERE NOT starts_with(lower(r.slug), 'local/')
          AND r.slug ~ '^(?:[^/]+/)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'
        UNION ALL
        SELECT 5, ah.canonical_repo(r.slug)
        FROM target t
        JOIN ah.repo r ON r.local_root = ah.repo_root(t.doc_path)
        WHERE NOT starts_with(lower(r.slug), 'local/')
          AND r.slug ~ '^(?:[^/]+/)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'
        UNION ALL
        SELECT 6, ah.canonical_repo(r.slug)
        FROM target t
        JOIN ah.session s ON s.id = t.root_session_id
        JOIN ah.repo r ON r.id = s.repo_id
        WHERE NOT starts_with(lower(r.slug), 'local/')
          AND r.slug ~ '^(?:[^/]+/)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'
    )
    SELECT pick.repo FROM pick
    WHERE pick.repo ~ '^[a-z0-9_.-]+/[a-z0-9_.-]+$'
      AND NOT starts_with(pick.repo, 'local/')
    ORDER BY pick.rank LIMIT 1
)"""


def write_identity(
    conn: Connection, uid: str, *, repo: str | None, loop: str | None, goal_sha256: str | None
) -> None:
    """Update identity only when its tuple changes, using checkout fallback for a missing repo."""
    conn.execute(
        f"WITH {_COMMIT_NAMES_CTE} "
        "UPDATE ah.loops l SET repo = v.repo, loop = %s, goal_sha256 = %s "
        f"FROM (SELECT COALESCE(%s, {_REPO_FALLBACK_SQL}) AS repo) v "
        "WHERE l.launch_uid = %s AND (l.repo, l.loop, l.goal_sha256) IS DISTINCT FROM "
        "(v.repo, %s, %s)",
        (loop, goal_sha256, repo, uid, uid, loop, goal_sha256),
    )


def refresh_repo_fallback(conn: Connection) -> None:
    """Attribute still-unattributed launches and unversioned batches from checkout or remote evidence.

    The identity passes only revisit selected launches, so this also backfills finished rows that
    were left NULL, and refreshes unversioned batch rows (which have no authoritative identity
    projection). For all other modes it only fills NULL, so exact identity is never overwritten.
    """
    conn.execute(
        f"WITH {_COMMIT_NAMES_CTE} "
        "UPDATE ah.loops l SET repo = f.repo FROM ("
        "SELECT u.launch_uid, r.mode, "
        + _REPO_FALLBACK_SQL.replace("%s", "u.launch_uid")
        + " AS repo "
        "FROM ah.loops u JOIN ah.loop_run r USING (launch_uid) "
        "WHERE u.repo IS NULL OR r.mode = 'batch') f "
        "WHERE l.launch_uid = f.launch_uid "
        "AND ((f.mode = 'batch' AND l.repo IS DISTINCT FROM f.repo) "
        "     OR (l.repo IS NULL AND f.repo IS NOT NULL))"
    )

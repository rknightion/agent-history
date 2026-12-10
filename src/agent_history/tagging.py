"""Manual session tags: the owner's own labels on a root session, beside the generated Decisions tags.

A tag lives in ah.session_manual_tag by the session's natural key, so it can be added before the
indexer has seen the session and survives a rebuild. Writes go through the narrow ah_tagger role
(sql/tagger_role.sql), which may read ah.session and read, add and remove rows of
ah.session_manual_tag and nothing else. Its connection comes from a file of PG variables (PGHOST,
PGPORT, PGDATABASE, PGUSER, PGPASSWORD, ...), like the reader's AGENT_HISTORY_ENV file:
$AGENT_HISTORY_TAGGER_ENV, else ~/.config/agent-history/tagger.env.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import psycopg

TAG = re.compile(r"[a-z0-9][a-z0-9._:-]{0,63}")
CLIENT = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}")
NOTE_MAX = 500
AGENTS = ("claude", "codex", "pi", "opencode", "antigravity")


class TagError(ValueError):
    """A refused tag request; the message names the rule, never a credential or path."""


def check_tag(tag: str) -> str:
    # fullmatch, not $: Python's $ also matches before a trailing newline.
    if not TAG.fullmatch(tag):
        raise TagError(
            "a tag is 1-64 characters of a-z, 0-9 and . _ : -, starting with a letter or digit"
        )
    return tag


def env_file() -> Path:
    explicit = os.environ.get("AGENT_HISTORY_TAGGER_ENV")
    if explicit:
        return Path(explicit)
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "agent-history" / "tagger.env"


def connect(dsn: str | None = None) -> psycopg.Connection:
    """Connect with an explicit DSN, else the tagger environment file."""
    if dsn:
        return psycopg.connect(dsn, application_name="agent-history-tag")
    path = env_file()
    if not path.is_file():
        raise TagError("configure AGENT_HISTORY_TAGGER_ENV or ~/.config/agent-history/tagger.env")
    keywords = {
        option.envvar.decode(): option.keyword.decode()
        for option in psycopg.pq.Conninfo.get_defaults()
        if option.envvar
    }
    params: dict[str, Any] = {}  # libpq keywords, spread into connect's keyword parameters
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            keyword = keywords.get(key.strip())
            if keyword:
                params[keyword] = value.strip().strip("'\"")
    params.setdefault("application_name", "agent-history-tag")
    return psycopg.connect(**params)


def resolve(conn, session_uid: str, agent: str | None) -> tuple[str, str] | None:
    """The root session's (agent, session_uid) for an indexed session or sub-agent, else None.

    A Claude sub-agent shares its root's session_uid; a Codex, pi, OpenCode or Antigravity child has
    its own and points at its root through root_session_id. A child indexed before its root is
    resolved through the root's uid it recorded, and refused when it recorded none: tagging its own
    uid would store a tag that no root-scoped reader, ls or rm could reach once the root links."""
    rows = conn.execute(
        "SELECT r.agent, r.session_uid, s.agent, s.session_uid, s.root_session_uid, "
        "s.is_subagent OR s.agent_id <> '' OR s.parent_session_uid IS NOT NULL "
        "OR COALESCE(s.root_session_uid, s.session_uid) <> s.session_uid "
        "FROM ah.session s LEFT JOIN ah.session r ON r.id = s.root_session_id "
        "WHERE s.session_uid = %s AND (%s::text IS NULL OR s.agent = %s)",
        (session_uid, agent, agent),
    ).fetchall()
    keys: set[tuple[str, str]] = set()
    for root_agent, root_uid, own_agent, own_uid, recorded_root, child in rows:
        if root_uid is not None:
            keys.add((root_agent, root_uid))
        elif not child:
            keys.add((own_agent, own_uid))
        elif recorded_root:
            keys.add((own_agent, recorded_root))
        else:
            raise TagError("the session is a sub-agent whose root is not indexed yet; tag the root")
    if len(keys) > 1:
        raise TagError("several agents have a session with that uid; pass --agent")
    return keys.pop() if keys else None


def add(
    conn,
    session_uid: str,
    tag: str,
    agent: str | None = None,
    note: str | None = None,
    by: str = "cli",
) -> dict:
    check_tag(tag)
    if not CLIENT.fullmatch(by):
        raise TagError(
            "--by is 1-32 characters of a-z, 0-9 and . _ -, starting with a letter or digit"
        )
    if note is not None and len(note) > NOTE_MAX:
        raise TagError(f"a note is at most {NOTE_MAX} characters")
    root = resolve(conn, session_uid, agent)
    if root is None and agent is None:
        raise TagError("the session is not indexed yet; pass --agent")
    key = root or (agent, session_uid)
    added = conn.execute(
        "INSERT INTO ah.session_manual_tag (agent, session_uid, agent_id, tag, note, added_by) "
        "VALUES (%s, %s, '', %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1",
        (*key, tag, note, by),
    ).fetchone()
    conn.commit()
    return {
        "agent": key[0],
        "session_uid": key[1],
        "tag": tag,
        "added": added is not None,
        "indexed": root is not None,
    }


def _scope(conn, session_uid: str, agent: str | None) -> tuple[str, str | None]:
    """The (session_uid, agent) to match: the root when indexed, else the uid under any or one agent."""
    root = resolve(conn, session_uid, agent)
    return (root[1], root[0]) if root else (session_uid, agent)


def remove(conn, session_uid: str, tag: str, agent: str | None = None) -> dict:
    check_tag(tag)
    uid, agent = _scope(conn, session_uid, agent)
    removed = conn.execute(
        "DELETE FROM ah.session_manual_tag WHERE session_uid = %s AND tag = %s "
        "AND (%s::text IS NULL OR agent = %s)",
        (uid, tag, agent, agent),
    ).rowcount
    conn.commit()
    return {"session_uid": uid, "tag": tag, "removed": removed}


def listing(
    conn, session_uid: str | None = None, agent: str | None = None
) -> tuple[list[str], list[tuple]]:
    """Every tag with its session count, or one session's tags."""
    if session_uid is None:
        cur = conn.execute(
            "SELECT tag, count(*) AS sessions, max(added_at) AS last_added_at "
            "FROM ah.session_manual_tag WHERE (%s::text IS NULL OR agent = %s) "
            "GROUP BY tag ORDER BY tag",
            (agent, agent),
        )
    else:
        uid, agent = _scope(conn, session_uid, agent)
        cur = conn.execute(
            "SELECT agent, session_uid, tag, note, added_by, added_at FROM ah.session_manual_tag "
            "WHERE session_uid = %s AND (%s::text IS NULL OR agent = %s) ORDER BY agent, tag",
            (uid, agent, agent),
        )
    columns = [d.name for d in cur.description or ()]
    rows = cur.fetchall()
    conn.commit()
    return columns, rows

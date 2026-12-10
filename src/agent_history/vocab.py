"""The controlled tag vocabulary in `ah.tag_vocab`.

`agent-history vocab load <file>` makes the active rows match an operator's JSON file:

    {"work_kind": [{"value": ..., "description": ...}, ...],
     "topics": [{"slug": ..., "description": ..., "aliases": [...]}, ...],
     "notes": "..."}

`notes` is optional and ignored. Every row in the file is upserted active; a row absent from the file
is deactivated, never deleted, so a tag already assigned keeps its description. Loading the same file
again changes nothing.

The vocabulary version is the sha256 of the active rows sorted by facet and slug, description and
aliases included. It changes exactly when what a tagger would be offered changes.

The vocabulary is operator data: the package ships none, and its text never goes in a log.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

import psycopg

SLUG = re.compile(r"[a-z0-9][a-z0-9._:-]{0,63}")
# (facet stored in ah.tag_vocab, list key in the file, the entry's slug key, extra entry keys)
FACETS = (
    ("work_kind", "work_kind", "value", frozenset()),
    ("topic", "topics", "slug", frozenset({"aliases"})),
)
TOP_LEVEL = frozenset({"work_kind", "topics", "notes"})


class VocabError(ValueError):
    """A vocabulary file that does not have the documented shape. Messages name positions, not values."""


@dataclass(frozen=True)
class Entry:
    facet: str
    slug: str
    description: str
    aliases: tuple[str, ...] = ()


def parse(data: object) -> list[Entry]:
    """Validate a decoded vocabulary file and return its entries in file order."""
    if not isinstance(data, dict):
        raise VocabError("the vocabulary must be a JSON object")
    unknown = set(data) - TOP_LEVEL
    if unknown:
        raise VocabError(f"unknown vocabulary keys: {', '.join(sorted(unknown))}")
    entries: list[Entry] = []
    for facet, key, slug_key, extra in FACETS:
        items = data.get(key)
        if not isinstance(items, list):
            raise VocabError(f"{key} must be a list")
        seen: set[str] = set()
        for position, item in enumerate(items):
            where = f"{key}[{position}]"
            if not isinstance(item, dict):
                raise VocabError(f"{where} must be an object")
            surplus = set(item) - {slug_key, "description"} - extra
            if surplus:
                raise VocabError(f"{where} has unknown keys: {', '.join(sorted(surplus))}")
            slug = item.get(slug_key)
            if not isinstance(slug, str) or not SLUG.fullmatch(slug):
                raise VocabError(
                    f"{where}.{slug_key} must be lowercase letters, digits and . _ : -, "
                    "starting with a letter or digit, at most 64 characters"
                )
            if slug in seen:
                raise VocabError(f"{where}.{slug_key} repeats an earlier entry")
            seen.add(slug)
            description = item.get("description")
            if not isinstance(description, str) or not description.strip():
                raise VocabError(f"{where}.description must be a non-empty string")
            aliases = item.get("aliases", [])
            if not isinstance(aliases, list) or not all(isinstance(a, str) and a for a in aliases):
                raise VocabError(f"{where}.aliases must be a list of non-empty strings")
            entries.append(Entry(facet, slug, description, tuple(aliases)))
    return entries


def digest(rows) -> str:
    """sha256 of (facet, slug, description, aliases) rows, sorted by facet and slug."""
    canonical = sorted(
        [facet, slug, description, list(aliases)] for facet, slug, description, aliases in rows
    )
    payload = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def version(conn: psycopg.Connection) -> str:
    """The version of the active vocabulary."""
    return digest(
        conn.execute(
            "SELECT facet, slug, description, aliases FROM ah.tag_vocab WHERE active"
        ).fetchall()
    )


def load(conn: psycopg.Connection, entries: list[Entry]) -> dict[str, int | str]:
    """Make the active vocabulary equal `entries`, in one transaction. Returns counts and the version."""
    with conn.transaction():
        # Serialise concurrent loads; readers are not blocked.
        conn.execute("LOCK TABLE ah.tag_vocab IN SHARE ROW EXCLUSIVE MODE")
        upserted = 0
        inserted = 0
        for entry in entries:
            row = conn.execute(
                "INSERT INTO ah.tag_vocab (facet, slug, description, aliases, active) "
                "VALUES (%s, %s, %s, %s, true) "
                "ON CONFLICT (facet, slug) DO UPDATE SET description = EXCLUDED.description, "
                "aliases = EXCLUDED.aliases, active = true "
                "WHERE (tag_vocab.description, tag_vocab.aliases, tag_vocab.active) "
                "IS DISTINCT FROM (EXCLUDED.description, EXCLUDED.aliases, true) "
                "RETURNING xmax = 0",
                (entry.facet, entry.slug, entry.description, list(entry.aliases)),
            ).fetchone()
            if row is not None:
                upserted += 1
                inserted += bool(row[0])
        deactivated = conn.execute(
            "UPDATE ah.tag_vocab SET active = false WHERE active "
            "AND (facet, slug) NOT IN (SELECT * FROM unnest(%s::text[], %s::text[]))",
            ([e.facet for e in entries], [e.slug for e in entries]),
        ).rowcount
        current = version(conn)
    return {
        "inserted": inserted,
        "updated": upserted - inserted,
        "deactivated": deactivated,
        "active": len(entries),
        "version": current,
    }

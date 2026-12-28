"""In-memory stand-in for the loader's upsert semantics, for tests and offline validation.

Applies each Row class's KEY and POLICY exactly as load.py does in SQL, so parser tests and
corpus sweeps can assert on the rows the database would hold without a Postgres instance.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .model import (
    CODEX_GUARDIAN_API,
    KEEP,
    MAX,
    MERGE,
    MIN,
    NOTHING,
    OR,
    UPDATE,
    FileContext,
    LinePos,
    LlmCallRow,
    ParseIssueRow,
    RetractRow,
    Row,
)

# Tables whose rows a RetractRow leaves alone, as the loader does: they merge across lines.
RETRACT_KEEP = ("session", "turn", "subagent_spawn", "record_type_seen")


def _merge(policy: str, old: Any, new: Any) -> Any:
    if policy == KEEP:
        return old if old is not None else new
    if policy == UPDATE:
        return new if new is not None else old
    if policy == MAX:
        if old is None:
            return new
        return old if new is None else max(old, new)
    if policy == MIN:
        if old is None:
            return new
        return old if new is None else min(old, new)
    if policy == OR:
        if old is None and new is None:
            return None
        return bool(old) or bool(new)
    if policy == MERGE:
        if old is None or new is None:
            return new if old is None else old
        return {**old, **new}
    raise ValueError(policy)


class MemStore:
    def __init__(self) -> None:
        self.tables: dict[str, dict[tuple, dict[str, Any]]] = {}
        self.issues: list[ParseIssueRow] = []
        self.origin: dict[tuple[str, tuple], str] = {}

    def retract(self, byte_offset: int, source: str = "") -> None:
        """Delete the rows `source` wrote from the line at `byte_offset` (load.retract_lines)."""
        for name, table in self.tables.items():
            if name in RETRACT_KEEP:
                continue
            for key in [k for k, v in table.items()
                        if v.get("byte_offset") == byte_offset and self.origin.get((name, k), "") == source]:
                del table[key]
                self.origin.pop((name, key), None)
        self.issues = [
            ParseIssueRow(
                byte_offset=v["byte_offset"],
                kind=v["kind"],
                line_number=v["line_number"],
                detail=v["detail"],
            )
            for v in self.tables.get("parse_issue", {}).values()
        ]

    def upsert(self, row: Row, source: str = "") -> None:
        if isinstance(row, RetractRow):
            self.retract(row.byte_offset, source)
            return
        cols = row.columns()
        if isinstance(row, ParseIssueRow) and cols.get("detail"):
            cols["detail"] = str(cols["detail"])[:120]
        key = tuple(source if k == "source" else _hashable(cols.get(k)) for k in row.KEY)
        table = self.tables.setdefault(row.TABLE, {})
        existing = table.get(key)
        if existing is None:
            table[key] = dict(cols)
            self.origin[(row.TABLE, key)] = source
            if isinstance(row, ParseIssueRow):
                self.issues.append(
                    ParseIssueRow(
                        byte_offset=row.byte_offset,
                        kind=row.kind,
                        line_number=row.line_number,
                        detail=cols["detail"],
                    )
                )
            return
        if type(row) is LlmCallRow and existing.get("api") == CODEX_GUARDIAN_API:
            # The answering thread's own record takes over a forwarded stand-in (load.py does the same).
            existing.update({name: cols.get(name) for name in ("session", "turn_key", "byte_offset", "api")})
            self.origin[(row.TABLE, key)] = source
        if row.TABLE == "record_type_seen":  # the loader adds counts across batches
            existing["count"] = (existing.get("count") or 0) + (cols.get("count") or 0)
            return
        for name, value in cols.items():
            if name in row.KEY:
                continue
            policy = row.POLICY.get(name, row.DEFAULT_POLICY)
            if policy == NOTHING:
                continue
            existing[name] = _merge(policy, existing.get(name), value)

    def rows(self, table: str) -> list[dict[str, Any]]:
        return list(self.tables.get(table, {}).values())


def _hashable(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True)
    return value


def run_file(parser_cls: type, ctx: FileContext, store: MemStore, *, start: int = 0,
             state: dict[str, Any] | None = None, line_base: int = 0, batch_lines: int = 5000,
             stop_after_lines: int | None = None) -> tuple[int, dict[str, Any]]:
    """Feed a JSONL file through a parser like the loader does; returns (end_offset, state).

    Reads whole lines only, flushes and snapshots state every `batch_lines`, and recreates the
    parser from the snapshot at each batch boundary so tests exercise incremental resumption.
    """
    offset = start
    state = dict(state or {})
    parser = parser_cls(ctx, state)
    count = 0
    with Path(ctx.path).open("rb") as handle:
        handle.seek(start)
        line_number = line_base
        while True:
            raw = handle.readline()
            if not raw or not raw.endswith(b"\n"):
                break
            line_number += 1
            pos = LinePos(offset, len(raw), line_number)
            try:
                record = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                store.upsert(ParseIssueRow(byte_offset=offset, kind="json_error", line_number=line_number),
                             ctx.rel_path)
                record = None
            if isinstance(record, dict):
                for row in parser.line(record, pos):
                    store.upsert(row, ctx.rel_path)
            offset += len(raw)
            count += 1
            if stop_after_lines is not None and count >= stop_after_lines:
                break
            if count % batch_lines == 0:
                for row in parser.flush():
                    store.upsert(row, ctx.rel_path)
                state = json.loads(json.dumps(parser.state()))
                parser = parser_cls(ctx, state)
    for row in parser.flush():
        store.upsert(row, ctx.rel_path)
    return offset, json.loads(json.dumps(parser.state()))

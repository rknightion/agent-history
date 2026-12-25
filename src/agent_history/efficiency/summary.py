"""Bounded recent-session efficiency summary shared by the MCP server and CLI."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, LiteralString

if TYPE_CHECKING:
    import psycopg

# Tuned against large catalogues so the per-session LATERAL ah.efficiency() loop stays well
# inside the 30 s MCP statement timeout across all agent types, including shell-heavy sessions.
SUMMARY_TOOL_CALL_BUDGET = 4_000
SUMMARY_MAX_SESSIONS = 200

_CANDIDATES_SQL: LiteralString = """
SELECT s.id, s.namespace, s.session_uid, s.agent_id, s.last_event_at,
       COALESCE(r.tool_calls, 0) AS tool_calls
FROM ah.session s
JOIN ah.session_rollup r ON r.session_id = s.id
WHERE s.namespace = ANY(%s)
  AND NOT s.is_stub
  AND COALESCE(r.llm_calls, 0) > 0
  AND (%s::text IS NULL OR s.agent_id = %s)
ORDER BY s.last_event_at DESC NULLS LAST, s.id DESC
LIMIT %s
"""

_CLASSIFY_SQL: LiteralString = """
SELECT e.*
FROM unnest(%s::bigint[], %s::text[], %s::text[], %s::text[])
     AS c(session_id, namespace, session_uid, agent_id)
CROSS JOIN LATERAL ah.efficiency(ARRAY[c.namespace], c.session_uid, c.agent_id) e
WHERE e.session_id = c.session_id
ORDER BY e.calls DESC, e.session_id DESC
LIMIT 200
"""


@dataclass(frozen=True)
class SessionCandidate:
    session_id: int
    namespace: str
    session_uid: str
    agent_id: str
    last_event_at: datetime | None
    tool_calls: int


@dataclass(frozen=True)
class EfficiencyCoverage:
    sessions: int
    oldest_activity: datetime | None
    skipped_oversized: int

    def note(self, *, session_arg: str = "session_uid") -> str:
        noun = "session" if self.sessions == 1 else "sessions"
        parts = [f"recent {self.sessions} {noun}"]
        if self.oldest_activity is not None:
            oldest = self.oldest_activity.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            parts.append(f"back to {oldest}")
        text = " ".join(parts)
        if self.skipped_oversized:
            skipped_noun = "session" if self.skipped_oversized == 1 else "sessions"
            text += f", {self.skipped_oversized} oversized {skipped_noun} skipped"
        return f"{text}; pass {session_arg} for any other"


def select_recent_sessions(
    candidates: Sequence[SessionCandidate],
    *,
    tool_call_budget: int = SUMMARY_TOOL_CALL_BUDGET,
    max_sessions: int = SUMMARY_MAX_SESSIONS,
) -> tuple[list[SessionCandidate], EfficiencyCoverage]:
    """Choose the most recently active sessions whose tool calls fit in the budget.

    A single session whose own tool_calls exceeds the budget is skipped and counted so it
    cannot starve the remaining recent window. Once a session that could fit on its own would
    push the cumulative total over budget, selection stops to keep the covered window recent.
    """
    selected: list[SessionCandidate] = []
    skipped = 0
    used = 0
    for candidate in candidates:
        if len(selected) >= max_sessions:
            break
        tc = max(0, int(candidate.tool_calls))
        if tc > tool_call_budget:
            skipped += 1
            continue
        if used + tc > tool_call_budget:
            break
        used += tc
        selected.append(candidate)
    timestamps = [c.last_event_at for c in selected if c.last_event_at is not None]
    oldest = min(timestamps) if timestamps else None
    return selected, EfficiencyCoverage(
        sessions=len(selected),
        oldest_activity=oldest,
        skipped_oversized=skipped,
    )


def bounded_efficiency_summary(
    cur: psycopg.Cursor[dict[str, Any]],
    namespaces: list[str],
    agent_id: str | None = None,
    *,
    tool_call_budget: int = SUMMARY_TOOL_CALL_BUDGET,
    max_sessions: int = SUMMARY_MAX_SESSIONS,
) -> tuple[list[dict[str, Any]], EfficiencyCoverage]:
    """Classify the most recently active sessions within the tool-call budget via LATERAL."""
    cur.execute(_CANDIDATES_SQL, (namespaces, agent_id, agent_id, max_sessions))
    candidates = [
        SessionCandidate(
            session_id=row["id"],
            namespace=row["namespace"],
            session_uid=row["session_uid"],
            agent_id=row["agent_id"],
            last_event_at=row["last_event_at"],
            tool_calls=row["tool_calls"],
        )
        for row in cur.fetchall()
    ]
    selected, coverage = select_recent_sessions(
        candidates, tool_call_budget=tool_call_budget, max_sessions=max_sessions
    )
    if not selected:
        return [], coverage
    cur.execute(
        _CLASSIFY_SQL,
        (
            [c.session_id for c in selected],
            [c.namespace for c in selected],
            [c.session_uid for c in selected],
            [c.agent_id for c in selected],
        ),
    )
    return cur.fetchall(), coverage

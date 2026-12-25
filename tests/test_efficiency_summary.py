"""Offline tests for bounded recent-session efficiency selection and coverage notes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from agent_history.efficiency.summary import SessionCandidate, select_recent_sessions


def _candidate(session_id: int, tool_calls: int, *, hours_ago: int) -> SessionCandidate:
    ts = datetime(2026, 6, 10, 12, 0, 0, tzinfo=UTC) - timedelta(hours=hours_ago)
    return SessionCandidate(
        session_id=session_id,
        namespace="claude-lab",
        session_uid=f"session-{session_id}",
        agent_id="",
        last_event_at=ts,
        tool_calls=tool_calls,
    )


def test_select_recent_sessions_skips_oversized_and_stops_at_budget():
    candidates = [
        _candidate(1, 150, hours_ago=1),  # single session over budget -> skipped
        _candidate(2, 60, hours_ago=2),  # fits (used 60)
        _candidate(3, 120, hours_ago=3),  # single session over budget -> skipped
        _candidate(4, 30, hours_ago=4),  # fits (used 90)
        _candidate(5, 25, hours_ago=5),  # 90 + 25 > 100 -> stop contiguous window
        _candidate(6, 5, hours_ago=6),  # must not jump over #5
        _candidate(7, 500, hours_ago=7),  # older than window -> not counted as skipped
    ]

    selected, coverage = select_recent_sessions(candidates, tool_call_budget=100, max_sessions=10)

    assert [c.session_id for c in selected] == [2, 4]
    assert coverage.sessions == 2
    assert coverage.skipped_oversized == 2
    assert coverage.oldest_activity == candidates[3].last_event_at
    assert (
        coverage.note(session_arg="session_uid")
        == "recent 2 sessions back to 2026-06-10T08:00:00Z, 2 oversized sessions skipped; "
        "pass session_uid for any other"
    )
    assert (
        coverage.note(session_arg="--session")
        == "recent 2 sessions back to 2026-06-10T08:00:00Z, 2 oversized sessions skipped; "
        "pass --session for any other"
    )


def test_select_recent_sessions_respects_max_sessions_and_handles_empty_or_all_oversized():
    many = [_candidate(i, 1, hours_ago=i) for i in range(1, 6)]
    selected, coverage = select_recent_sessions(many, tool_call_budget=100, max_sessions=1)
    assert [c.session_id for c in selected] == [1]
    assert (
        coverage.note()
        == "recent 1 session back to 2026-06-10T11:00:00Z; pass session_uid for any other"
    )

    none_selected, all_skipped = select_recent_sessions(
        [_candidate(10, 200, hours_ago=1)], tool_call_budget=100, max_sessions=5
    )
    assert none_selected == []
    assert (
        all_skipped.note()
        == "recent 0 sessions, 1 oversized session skipped; pass session_uid for any other"
    )

    empty_selected, empty = select_recent_sessions([], tool_call_budget=100, max_sessions=5)
    assert empty_selected == []
    assert empty.note() == "recent 0 sessions; pass session_uid for any other"

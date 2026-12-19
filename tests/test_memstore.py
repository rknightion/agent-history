"""MemStore parity with ah.parse_issue unique key and detail truncation."""

from __future__ import annotations

from agent_history.memstore import MemStore
from agent_history.model import ParseIssueRow, RetractRow


def test_parse_issue_nulls_not_distinct_and_detail_key():
    store = MemStore()
    store.upsert(ParseIssueRow(byte_offset=10, kind="json_error", line_number=2), "src-a")
    store.upsert(ParseIssueRow(byte_offset=10, kind="json_error", line_number=2), "src-a")
    store.upsert(
        ParseIssueRow(byte_offset=10, kind="unknown_field", line_number=2, detail="col/a"),
        "src-a",
    )
    store.upsert(
        ParseIssueRow(byte_offset=10, kind="unknown_field", line_number=2, detail="col/b"),
        "src-a",
    )
    store.upsert(
        ParseIssueRow(byte_offset=10, kind="unknown_field", line_number=2, detail="col/a"),
        "src-a",
    )

    assert [(i.kind, i.detail) for i in store.issues] == [
        ("json_error", None),
        ("unknown_field", "col/a"),
        ("unknown_field", "col/b"),
    ]
    assert len(store.rows("parse_issue")) == 3


def test_parse_issue_truncates_detail_to_120_chars_before_dedupe():
    store = MemStore()
    prefix = "x" * 120
    store.upsert(
        ParseIssueRow(byte_offset=20, kind="unknown_field", line_number=3, detail=prefix + "_1"),
        "src-a",
    )
    store.upsert(
        ParseIssueRow(byte_offset=20, kind="unknown_field", line_number=3, detail=prefix + "_2"),
        "src-a",
    )
    assert [(i.kind, i.detail) for i in store.issues] == [("unknown_field", prefix)]
    assert [r["detail"] for r in store.rows("parse_issue")] == [prefix]


def test_parse_issue_retract_keeps_issues_in_sync():
    store = MemStore()
    store.upsert(
        ParseIssueRow(byte_offset=10, kind="unknown_field", line_number=2, detail="col/a"),
        "src-a",
    )
    store.upsert(
        ParseIssueRow(byte_offset=10, kind="unknown_field", line_number=2, detail="col/b"),
        "src-b",
    )
    store.upsert(RetractRow(byte_offset=10), "src-a")

    assert [(i.kind, i.detail) for i in store.issues] == [("unknown_field", "col/b")]
    assert [(r["kind"], r["detail"]) for r in store.rows("parse_issue")] == [
        ("unknown_field", "col/b")
    ]

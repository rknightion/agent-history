"""`agent-history rules`: a constant number of database calls, however many paths changed."""

from __future__ import annotations

from typing import TypedDict

import pytest

from agent_history import reader


def change(n: int) -> dict[str, str]:
    return {
        "repo_slug": f"github.com/example-org/repo{n}",
        "path": "AGENTS.md",
        "sha": f"{n:040x}",
        "committed_at": f"2026-01-01 00:{n // 60:02}:{n % 60:02}+00",
    }


class RecordedCalls(TypedDict):
    run: list[str]
    query: list[str]
    similar: list[tuple[str, str, str, str, int, list[str] | None]]
    changes: list[dict[str, str]]
    rc: list[int]


@pytest.fixture
def calls(monkeypatch):
    seen: RecordedCalls = {"run": [], "query": [], "similar": [], "changes": [], "rc": [0, 0]}

    def run(sql, variables, fmt="aligned"):
        seen["run"].append(sql)
        return seen["rc"][len(seen["run"]) - 1] if len(seen["run"]) <= len(seen["rc"]) else 0

    def query(sql, variables):
        seen["query"].append(sql)
        return seen["changes"]

    monkeypatch.setattr(reader, "run", run)
    monkeypatch.setattr(reader, "query", query)
    monkeypatch.setattr(reader, "namespaces", lambda args: ["claude-local"])
    monkeypatch.setattr(
        reader, "narrow_rule_similarity", lambda *args: seen["similar"].append(args)
    )
    return seen


def test_database_calls_do_not_grow_with_paths(calls):
    calls["changes"] = [change(n) for n in range(300)]
    assert reader.main(["rules", "--since", "7d"]) == 0
    assert (len(calls["run"]), len(calls["query"])) == (2, 1)
    assert "interval '7 days'" in calls["run"][1]  # effects cover the requested window only


def test_default_branch_reaches_every_query(calls):
    calls["changes"] = [change(1)]
    for flag, value in ((["--default-branch"], "true"), ([], "false")):
        calls["run"].clear()
        calls["query"].clear()
        assert reader.main(["rules", *flag]) == 0
        statements = calls["run"] + calls["query"]
        assert len(statements) == 3
        assert all(f", {value}, {reader.POLICY_CHANGES_CAP})" in sql for sql in statements)


def test_similar_narrows_each_listed_change(calls):
    calls["changes"] = [change(n) for n in range(3)]
    assert reader.main(["rules", "--similar"]) == 0
    assert [args[2] for args in calls["similar"]] == [change(n)["sha"] for n in range(3)]


def test_no_changes_runs_no_effect_query(calls):
    assert reader.main(["rules"]) == 0
    assert (len(calls["run"]), len(calls["query"])) == (1, 1)


def test_capped_listing_says_so(calls, capsys):
    calls["changes"] = [change(n) for n in range(reader.POLICY_CHANGES_CAP)]
    assert reader.main(["rules"]) == 0
    assert f"capped at {reader.POLICY_CHANGES_CAP} changes" in capsys.readouterr().err
    calls["changes"] = calls["changes"][1:]
    assert reader.main(["rules"]) == 0
    assert "capped" not in capsys.readouterr().err


def test_a_failed_effect_query_is_the_exit_code(calls):
    calls["changes"] = [change(1)]
    calls["rc"] = [0, 3]
    assert reader.main(["rules"]) == 3

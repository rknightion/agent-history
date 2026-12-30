"""`agent-history rules`: a constant number of database calls, however many paths changed."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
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


@pytest.mark.parametrize(
    "similar,changes", [(False, []), (False, [change(1)]), (True, [change(1)])]
)
def test_json_rules(monkeypatch, capsys, similar, changes):

    def psql(cmd, *, input, **options):
        rows = changes if "subject" in input else [{"effect": 3}]
        result = json.dumps(rows)
        if not options.get("stdout") and not options.get("capture_output"):
            print(result)
        return subprocess.CompletedProcess(cmd, 0, result)

    def query(sql, variables):
        if "similar_messages" in sql:
            return [{"n": "2", "turns": "4", "days": "7"}]
        return changes

    monkeypatch.setattr(reader, "_psql", psql)
    monkeypatch.setattr(reader, "query", query)
    monkeypatch.setattr(reader, "find_local_checkout", lambda slug: Path("checkout"))
    monkeypatch.setattr(reader, "query_vector", lambda text: "[0]")
    monkeypatch.setattr(
        reader.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "rule text", "")
    )
    args = ["--similar"] if similar else []
    assert reader.main(["--format", "json", "rules", "--all", *args]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["changes"] == changes
    assert result["effects"] == ([{"effect": 3}] if changes else [])
    if similar:
        assert result["similar"][0]["sha"] == change(1)["sha"]
        assert result["similar"][0]["before"]["matches"] == 2
        assert result["similar"][0]["after"]["turns"] == 4
    else:
        assert "similar" not in result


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


def test_rules_explains_context_selection_before_listing_changes(monkeypatch, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('reader_dsn="dbname=synthetic"\n[contexts]\nzone=["pi-zone"]\n')
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(config))
    monkeypatch.setenv("AGENT_HISTORY_CONTEXT", "other")
    monkeypatch.delenv("AGENT_HISTORY_READER_DSN", raising=False)
    monkeypatch.delenv("PGSERVICE", raising=False)
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, stdout="")
    )
    with pytest.raises(SystemExit) as error:
        reader.main(["rules"])
    assert all(word in str(error.value) for word in ("AGENT_HISTORY_CONTEXT", "other", "zone"))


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


def similar_output(monkeypatch, capsys, sides) -> str:
    """Runs `--similar` for one change against a database holding `sides` (matches, turns, days)."""

    def query(sql, variables):
        matches, turns, days = sides["before" if "- interval" in sql else "after"]
        cap = re.search(r", (\d+), 0\.6\)", sql)
        assert cap is not None
        limit = int(cap[1])
        return [{"n": str(min(matches, limit)), "turns": str(turns), "days": str(days)}]

    monkeypatch.setattr(reader, "find_local_checkout", lambda slug: Path("checkout"))
    monkeypatch.setattr(
        reader.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "rule text", "")
    )
    monkeypatch.setattr(reader, "query_vector", lambda text: "[0]")
    monkeypatch.setattr(reader, "query", query)
    row = change(1)
    reader.narrow_rule_similarity(
        row["repo_slug"], row["path"], row["sha"], row["committed_at"], 14, None
    )
    return capsys.readouterr().out


def test_similar_rates_differ_when_both_sides_are_busy(monkeypatch, capsys):
    out = similar_output(
        monkeypatch, capsys, {"before": (300, 1000, 14.0), "after": (600, 4000, 14.0)}
    )
    assert "before=300 of 1000 human turns (30.0 per 100)" in out
    assert "after=600 of 4000 human turns (15.0 per 100)" in out
    assert "covers" not in out


def test_similar_says_at_least_at_the_cap_and_shows_a_short_window(monkeypatch, capsys):
    cap = 5000
    out = similar_output(
        monkeypatch, capsys, {"before": (cap + 1, 20000, 14.0), "after": (0, 0, 3.5)}
    )
    assert "before=at least 5000 of 20000 human turns (at least 25.0 per 100)" in out
    assert "after=0 of 0 human turns (no rate)" in out
    assert "after window covers 3.5 of 14 days" in out


def test_similar_capped_rate_rounds_down_lower_bound(monkeypatch, capsys):
    out = similar_output(
        monkeypatch,
        capsys,
        {"before": (5000, 8_000_000, 14.0), "after": (5000, 30_000, 14.0)},
    )
    assert "before=at least 5000 of 8000000 human turns (at least 0.0 per 100)" in out
    assert "after=at least 5000 of 30000 human turns (at least 16.6 per 100)" in out

"""`agent-history cache`: weekly cached share and low-reuse sessions through one CLI command."""

from __future__ import annotations

import json
import subprocess

from agent_history import reader


def test_cache_cli_runs_both_queries_with_scope_and_window(monkeypatch, capsys):
    seen: list[str] = []

    def fake_run(sql, variables, fmt="aligned", **kwargs):
        seen.append(sql)
        return 0

    monkeypatch.setattr(reader, "run", fake_run)
    monkeypatch.setattr(reader, "namespaces", lambda args: ["pi-local"])
    assert reader.main(["cache", "--since", "14d"]) == 0
    assert len(seen) == 2
    assert "ah.weekly_cache_share(now() - interval '14 days', ARRAY['pi-local']::text[])" in seen[0]
    assert "ah.low_cache_sessions(now() - interval '14 days', ARRAY['pi-local']::text[])" in seen[1]
    assert "low cache sessions" in capsys.readouterr().err


def test_cache_cli_emits_one_json_document(monkeypatch, capsys):
    def fake_psql(cmd, *, input, **options):
        if "weekly_cache_share" in input:
            out = '[{"agent":"pi","model":"model-a","cached_share":0.2222}]'
        else:
            out = '[{"session_uid":"pre-fix-root","turns":12,"cached_share":0.2222}]'
        return subprocess.CompletedProcess(cmd, 0, out)

    monkeypatch.setattr(reader, "_psql", fake_psql)
    monkeypatch.setattr(reader, "namespaces", lambda args: None)
    assert reader.main(["--format", "json", "cache", "--all"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "by_model": [{"agent": "pi", "model": "model-a", "cached_share": 0.2222}],
        "sessions": [{"session_uid": "pre-fix-root", "turns": 12, "cached_share": 0.2222}],
    }


def test_cache_cli_propagates_query_failure(monkeypatch):
    codes = iter([0, 3])
    monkeypatch.setattr(reader, "run", lambda *a, **k: next(codes))
    monkeypatch.setattr(reader, "namespaces", lambda args: None)
    assert reader.main(["cache", "--all"]) == 3

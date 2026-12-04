"""Automation prompt origin: config.toml [classification] automation_prefixes (synthetic fixtures only)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_history import cli, common
from agent_history.config import ConfigError, parse_config
from agent_history.memstore import MemStore, run_file
from agent_history.model import PROMPT_ORIGINS, FileContext
from agent_history.parse_claude import ClaudeParser
from agent_history.parse_codex import CodexParser
from agent_history.parse_pi import PiParser

FIX = Path(__file__).parent / "fixtures"
CLAUDE = FIX / "claude/projects/-home-tester-repo/11111111-1111-4111-8111-111111111111.jsonl"
CODEX = FIX / "codex/main_v155.jsonl"
PI = next((FIX / "pi/sessions/--example-project--").glob("2026-09-01T09-30-00-000Z_*.jsonl"))


@pytest.fixture
def prefixes():
    common.set_automation_prefixes(())
    yield common.set_automation_prefixes
    common.set_automation_prefixes(())


def test_origin_is_in_the_contract_list():
    assert "automation" in PROMPT_ORIGINS


def test_default_is_empty_and_changes_nothing(prefixes):
    assert common.automation_prefixes() == ()
    assert common.prompt_origin("[auto] do the thing") == "typed"


def test_prefix_after_leading_whitespace_and_precedence(prefixes):
    prefixes(["[auto]", ""])
    assert common.automation_prefixes() == ("[auto]",)
    assert common.prompt_origin("[auto] do the thing") == "automation"
    assert common.prompt_origin("  \n\t[auto] do the thing") == "automation"
    assert common.prompt_origin("do [auto] the thing") == "typed"
    # pasted markers lose to automation; a launch message beats automation
    assert common.prompt_origin("[auto] [Pasted text #1 +3 lines]") == "automation"
    assert common.prompt_origin("[auto] You are the loop root for this run") == "launch_message"
    assert common.prompt_origin("[Pasted text #1 +3 lines] later") == "pasted"


def test_config_key():
    assert parse_config({}).classification.automation_prefixes == ()
    cfg = parse_config({"classification": {"automation_prefixes": ["a", "b"]}})
    assert cfg.classification.automation_prefixes == ("a", "b")
    for bad in (
        {"automation_prefixes": "a"},
        {"automation_prefixes": [""]},
        {"automation_prefixes": [1]},
        {"other": []},
    ):
        with pytest.raises(ConfigError):
            parse_config({"classification": bad})


def _parse(parser, path, rel, agent, role="main"):
    store = MemStore()
    run_file(parser, FileContext(str(path), rel, f"{agent}-t", agent, "t", None, role), store)
    return store


def _stores():
    return {
        "claude": lambda: _parse(ClaudeParser, CLAUDE, "claude-t/projects/p/s.jsonl", "claude"),
        "codex": lambda: _parse(CodexParser, CODEX, "codex-t/sessions/s.jsonl", "codex"),
        "pi": lambda: _parse(PiParser, PI, "pi-t/sessions/--p--/s.jsonl", "pi"),
    }


@pytest.mark.parametrize("agent", ["claude", "codex", "pi"])
def test_parsers_mark_automation_and_skip_human_time(prefixes, agent):
    plain = _stores()[agent]()
    prompts = [
        r for r in plain.rows("message") if r["message_class"] in ("human_prompt", "queued_prompt")
    ]
    assert prompts and not any(r["prompt_origin"] == "automation" for r in prompts)
    assert plain.rows("session")[0]["first_human_at"] is not None
    first = prompts[0]["text"].strip()
    prefixes([first[:12]])
    marked = _stores()[agent]()
    origins = [
        r["prompt_origin"]
        for r in marked.rows("message")
        if r["message_class"] in ("human_prompt", "queued_prompt")
    ]
    assert "automation" in origins
    session = marked.rows("session")[0]
    plain_first = plain.rows("session")[0]["first_human_at"]
    assert session["first_human_at"] is None or session["first_human_at"] > plain_first
    if origins == ["automation"] * len(origins):
        assert session["first_human_at"] is None


@pytest.mark.parametrize("mode", [None, "include", "exclude", "only"])
@pytest.mark.parametrize("command", ["search", "resume"])
def test_reader_cli_automation_flag(monkeypatch, tmp_path, capsys, command, mode):
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", "dbname=synthetic")
    config = tmp_path / "config.toml"
    config.write_text("")
    seen = []

    def process(argv, **kwargs):
        seen.append(kwargs["input"])
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="agent,namespace,session_uid,agent_id,is_subagent,last_event_at,title,cwd,machine\n",
        )

    monkeypatch.setattr(subprocess, "run", process)
    args = ["--config", str(config), command, "synthetic", "--ns", "claude-lab"]
    if command == "search":
        args += ["--mode", "bm25"]
    if mode:
        args += ["--automation", mode]
    try:
        cli.main(args)
    except SystemExit:
        pass  # resume exits when the empty result has no match; only the SQL matters here
    sql = " ".join(seen)
    expected = f", '{mode}'" if mode in ("exclude", "only") else ""
    assert (
        (f"{expected});" in sql)
        if expected
        else ("'include'" not in sql and "'exclude'" not in sql and "'only'" not in sql)
    )


def test_mcp_automation_sql_only_when_filtering():
    pytest.importorskip("mcp")
    from agent_history import mcp_server

    assert mcp_server._automation_sql("include") == ""
    assert mcp_server._automation_sql("exclude") == ", %s"
    with pytest.raises(ValueError):
        mcp_server._automation_sql("bogus")

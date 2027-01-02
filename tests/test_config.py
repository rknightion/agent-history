"""Configuration parsing (config.py) and the source-map inventory (load.inventory_map)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from agent_history.config import ConfigError, load_config, parse_config

FIXTURES = Path(__file__).parent / "fixtures"


def test_defaults_are_the_three_local_homes(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = parse_config({})
    assert sorted(config.sources) == ["claude-local", "codex-local", "pi-local"]
    assert config.sources["pi-local"] == (tmp_path / ".pi" / "agent").resolve()
    assert config.namespaces() == ["claude-local", "codex-local", "pi-local"]
    assert not config.embedding.enabled and config.dsn is None


def test_missing_implicit_config_means_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_HISTORY_CONFIG", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    config = load_config()
    assert config.default_context == "default"
    assert config.path is None
    assert config.namespaces() == ["claude-local", "codex-local", "pi-local"]


@pytest.mark.parametrize("source", ["argument", "environment"])
def test_explicit_config_required(tmp_path, monkeypatch, capsys, source):
    from agent_history import cli, mcp_server, reader

    path = tmp_path / "fixture.toml"
    options = ["--config", str(path)]
    if source == "environment":
        path.touch()
        path = path / "child.toml"
        monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(path))
        options = []
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", "dbname=synthetic")
    monkeypatch.setattr(reader, "_psql", lambda *a, **kw: pytest.fail("unexpected query"))
    assert cli.main([*options, "search", "hello", "--mode", "bm25"]) == 2
    assert capsys.readouterr() == ("", "agent-history: config: cannot read the config file\n")
    with pytest.raises(ConfigError) as error:
        load_config(path if options else None)
    assert error.value.key == "config_file"
    if not options:
        with pytest.raises(mcp_server.ToolError, match="^config: cannot read the config file$"):
            mcp_server._config()


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "cannot read the config file"),
        ("bogus_key = 1\n", None),
        ("not toml [\n", None),
    ],
    ids=["missing", "unknown-key", "invalid-toml"],
)
def test_standalone_collector_reports_config_errors(tmp_path, capsys, content, reason):
    from agent_history import cli, collect_git

    path = tmp_path / "fixture.toml"
    if content is not None:
        path.write_text(content)
    assert cli.main(["--config", str(path), "collect", "--dry-run"]) == 2
    expected = capsys.readouterr()
    assert expected.out == "" and expected.err.startswith("agent-history: config: ")
    if reason:
        assert expected.err == f"agent-history: config: {reason}\n"

    assert collect_git.run(["--config", str(path), "--dry-run"]) == 2
    assert capsys.readouterr() == expected


def test_config_file_read_diagnostic(tmp_path, capsys):
    from agent_history.cli import main

    path = tmp_path / "fixture.toml"
    path.mkdir()
    with pytest.raises(ConfigError) as error:
        load_config(path)
    assert error.value.key == "config_file"

    assert main(["--config", str(path), "stats"]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "config" in captured.err and "read" in captured.err
    assert str(path) not in captured.err and "Traceback" not in captured.err


def test_contexts_identities_and_secrets_from_files(tmp_path, monkeypatch):
    (tmp_path / "dsn").write_text("postgresql://ah_writer@localhost/agent_history\n")
    (tmp_path / "key").write_text("not-a-real-key\n")
    config_file = tmp_path / "config.toml"
    config_file.write_text(f"""
dsn_file = "{tmp_path / "dsn"}"
default_context = "home"

[sources]
claude-home = "{tmp_path}"
pi-lab = "{tmp_path}"

[contexts]
home = ["claude-home"]
lab = ["pi-lab"]

[identities]
owner_emails = ["Owner@Example.com"]
git_owners = ["github.com/example-org/"]

[embedding]
enabled = true
api_key_env = "NO_SUCH_VARIABLE"
api_key_file = "{tmp_path / "key"}"
""")
    monkeypatch.delenv("NO_SUCH_VARIABLE", raising=False)
    config = load_config(config_file)
    assert config.dsn == "postgresql://ah_writer@localhost/agent_history"
    assert config.namespaces() == ["claude-home"] and config.namespaces("lab") == ["pi-lab"]
    assert config.identities.is_owner(" owner@example.com") and not config.identities.is_owner(
        "someone@example.com"
    )
    assert config.identities.git_owners == {"github.com/example-org"}
    assert config.embedding.enabled and config.embedding.token() == "not-a-real-key"


@pytest.mark.parametrize(
    "data, message",
    [
        ({"sources": {"claude": "/tmp"}}, "must look like"),
        ({"sources": {"gemini-x": "/tmp"}}, "must look like"),
        ({"contexts": {"a": ["nope"]}}, "list of namespaces"),
        ({"default_context": "missing"}, "is not a context"),
        ({"embedding": {"dimensions": 1536}}, "must be 1024"),
        ({"surprise": 1}, "unknown top-level keys"),
        # journal-sync is retired; the strict collector table refuses its old key.
        ({"collector": {"journal_db": "/tmp/app.db"}}, "unknown collector keys: journal_db"),
        ({"enrich": {"model": "x"}}, "unknown enrich keys: model"),
        ({"enrich": {"enabled": "yes"}}, "enrich.enabled must be true or false"),
        ({"enrich": {"base_url": ""}}, "enrich.base_url must be a non-empty string"),
        ({"enrich": {"headers": {"x": 1}}}, "enrich.headers must be a table of strings"),
        ({"enrich": {"namespaces": ["nope"]}}, "enrich.namespaces must be a list of namespaces"),
        ({"enrich": {"daily_budget_usd": -1}}, "daily_budget_usd must be a finite non-negative"),
        ({"enrich": {"daily_budget_usd": float("inf")}}, "daily_budget_usd must be a finite"),
        ({"enrich": {"concurrency": 0}}, "enrich.concurrency must be 1 to 32"),
        ({"enrich": {"min_probability": 1.5}}, "enrich.min_probability must be 0 to 1"),
    ],
)
def test_invalid_config_is_refused(data, message):
    with pytest.raises(ConfigError, match=message):
        parse_config(data)


@pytest.mark.parametrize("boundary", ["config", "cli"])
def test_invalid_namespace_diagnostics_do_not_echo_configured_value(tmp_path, capsys, boundary):
    from agent_history.cli import main

    marker = "private-looking-namespace-marker"
    namespace = f"invalid/{marker}"
    config_file = tmp_path / "config.toml"
    config_file.write_text(f'[sources]\n"{namespace}" = "/tmp"\n')

    if boundary == "config":
        with pytest.raises(ConfigError) as error:
            load_config(config_file)
        diagnostic = str(error.value)
    else:
        assert main(["--config", str(config_file), "stats"]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        diagnostic = captured.out + captured.err
    assert marker not in diagnostic
    assert "sources" in diagnostic and "namespace" in diagnostic
    assert (
        "must look like claude-<name>, codex-<name>, pi-<name>, opencode-<name> or antigravity-<name>"
        in diagnostic
    )


# loop_live is retired, but a deployed config may still carry its table, in any shape it once had.
# Loading must ignore the table, not stop the indexer on upgrade.
@pytest.mark.parametrize(
    "table",
    [
        "enabled = false\n",
        'enabled = true\napi_key_env = "SYNTHETIC_LOOP_TOKEN"\n',
        'enabled = true\njev_url = "http://example.invalid/jev"\nreasoning = "medium"\ndaily_cap = 50\n',
    ],
    ids=["disabled", "enabled-without-routes", "keys-it-once-refused"],
)
def test_retired_loop_live_table_is_ignored(tmp_path, table):
    config_file = tmp_path / "config.toml"
    config_file.write_text('[sources]\n"pi-test" = "/tmp"\n[loop_live]\n' + table)
    config = load_config(config_file)
    assert config.namespaces() == ["pi-test"]
    assert not hasattr(config, "loop_live")


def test_unknown_context_is_refused():
    with pytest.raises(ConfigError, match="unknown context"):
        parse_config({}).namespaces("elsewhere")


def test_inventory_map_reads_only_parser_subtrees_and_skips_symlinks(tmp_path):
    pytest.importorskip("psycopg")
    from agent_history import load

    claude = tmp_path / "claude-home"
    shutil.copytree(FIXTURES / "claude" / "projects", claude / "projects")
    (claude / "todos").mkdir()
    (claude / "todos" / "stray.jsonl").write_text("{}\n")  # outside projects/: never a transcript
    link = claude / "projects" / "-home-tester-repo" / "linked.jsonl"
    link.symlink_to(claude / "todos" / "stray.jsonl")
    codex = tmp_path / "codex-home"
    (codex / "sessions" / "2026" / "09" / "01").mkdir(parents=True)
    shutil.copy(
        FIXTURES / "codex" / "main_v155.jsonl",
        codex / "sessions" / "2026" / "09" / "01" / "rollout-a.jsonl",
    )
    (codex / "history.jsonl").write_text("{}\n")  # Codex prompt history: not a session
    entries = load.inventory_map(
        {"claude-home": claude, "codex-home": codex, "pi-none": tmp_path / "absent"}
    )
    assert all(
        not e.rel_path.endswith(("stray.jsonl", "linked.jsonl", "history.jsonl"))
        for e in entries.values()
    )
    assert {e.namespace for e in entries.values()} == {"claude-home", "codex-home"}
    assert "codex-home/sessions/2026/09/01/rollout-a.jsonl" in entries
    assert {e.role for e in entries.values() if e.agent == "claude"} >= {"main", "subagent"}
    assert all(e.hot is not None and e.profile == "home" for e in entries.values())


def test_enrich_defaults_and_settings(monkeypatch, tmp_path):
    from agent_history import enrich

    default = parse_config({})
    assert not default.enrich.enabled and default.enrich.daily_budget_usd == 2.0
    with pytest.raises(LookupError):
        enrich.from_config(default)
    key = tmp_path / "enrich.key"
    key.write_text("synthetic-key\n")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = parse_config(
        {
            "sources": {"claude-b": str(tmp_path), "claude-a": str(tmp_path)},
            "enrich": {
                "enabled": True,
                "base_url": "https://gateway.example/v1",
                "api_key_file": str(key),
                "headers": {"cf-aig-byok-alias": "synthetic"},
                "daily_budget_usd": 25,
                "concurrency": 2,
            },
        }
    )
    settings, client = enrich.from_config(config)
    # No namespaces listed: every [sources] namespace.
    assert settings.namespaces == ["claude-a", "claude-b"]
    assert (settings.summary_model, settings.summary_effort) == ("gpt-6-luna", "max")
    assert settings.daily_budget_usd == 25.0 and settings.concurrency == 2
    assert client.token == "synthetic-key" and client.headers == {"cf-aig-byok-alias": "synthetic"}
    listed = parse_config({"enrich": {"enabled": True, "namespaces": ["codex-x", "codex-x"]}})
    assert enrich.from_config(listed)[0].namespaces == ["codex-x"]


def test_unreadable_enrich_key_file_names_only_the_key(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = parse_config({"enrich": {"enabled": True, "api_key_file": str(tmp_path / "missing")}})
    with pytest.raises(ConfigError) as caught:
        config.enrich.token()
    assert caught.value.key == "enrich.api_key_file" and str(tmp_path) not in str(caught.value)


@pytest.mark.parametrize("command", [["stats"], ["vocab", "version"]])
@pytest.mark.parametrize("other", ['dsn = "dbname=synthetic"\n', "not toml ["])
@pytest.mark.parametrize("location", ["default", "environment"])
def test_chosen_config_without_dsn_reads_no_second_file(
    tmp_path, monkeypatch, location, other, command
):
    from agent_history import cli, telemetry

    for name in ("AGENT_HISTORY_CONFIG", "AGENT_HISTORY_DSN", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    second = tmp_path / ".config" / "agent-history" / "config.toml"
    if location == "environment":
        second = tmp_path / "other.toml"
        monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(second))
    second.parent.mkdir(parents=True, exist_ok=True)
    second.write_text(other)
    chosen = tmp_path / "chosen.toml"
    chosen.touch()
    monkeypatch.setattr(
        telemetry, "db_connect", lambda *a, **kw: pytest.fail("unexpected connection")
    )

    with pytest.raises(SystemExit) as error:
        cli.main(["--config", str(chosen), *command])
    assert str(error.value) == (
        "agent-history: no database DSN (set AGENT_HISTORY_DSN or dsn in the config)"
    )

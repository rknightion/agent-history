"""The direct-connection readers print tab-separated text or JSON, and refuse other formats."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_history import cli, tagging

COMMANDS = [
    ["bm25-search", "hello"],
    ["efficiency"],
    ["efficiency", "--session", "one"],
    ["efficiency", "--calls"],
    ["tag", "ls"],
]


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("fmt", ["csv", "expanded"])
def test_direct_reader_formats_are_refused(monkeypatch, capsys, fmt, command):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected database work")

    monkeypatch.setattr(cli, "_reader", forbidden)
    monkeypatch.setattr(tagging, "connect", forbidden)

    with pytest.raises(SystemExit) as error:
        cli.main(["--config", "/dev/null", "--format", fmt, *command])

    assert error.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.splitlines()[-1] == (
        "agent-history: error: bm25-search, efficiency and tag ls support only "
        "--format aligned or json"
    )


@pytest.mark.parametrize(
    "options,json_flag,expected",
    [
        ([], [], "one\ttwo words\n"),
        (["--format", "json"], [], '[{"k": "one", "v": "two\\nwords"}]\n'),
        # --json already takes precedence over --format.
        (["--format", "csv"], ["--json"], '[{"k": "one", "v": "two\\nwords"}]\n'),
    ],
)
def test_direct_reader_formats_keep_tsv_and_json(monkeypatch, capsys, options, json_flag, expected):
    cursor = SimpleNamespace(
        description=[SimpleNamespace(name="k"), SimpleNamespace(name="v")],
        fetchall=lambda: [("one", "two\nwords")],
    )
    connection = SimpleNamespace(execute=lambda *a: cursor, close=lambda: None)
    monkeypatch.setattr(cli, "_reader", lambda args, config: connection)

    assert cli.main(["--config", "/dev/null", *options, "bm25-search", "hello", *json_flag]) == 0
    assert capsys.readouterr().out == expected

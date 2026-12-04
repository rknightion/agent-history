"""Unlisted exceptions must not bypass the worker and reader diagnostic boundaries."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from psycopg import pq

from agent_history import cli, reader
from agent_history.metrics import collection, otlp


class OpaqueFailure(Exception):
    pass


def test_periodic_index_survives_opaque_collection_and_pass_failures(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(otlp.Bridge, "create", object)
    monkeypatch.setattr(
        collection, "State", Mock(side_effect=OpaqueFailure("opaque collection payload"))
    )
    emit = Mock()
    monkeypatch.setattr(cli.telemetry, "emit", emit)

    conn = SimpleNamespace(close=Mock())
    attempts = iter([OpaqueFailure("opaque pass payload"), conn])

    def connect(dsn):
        attempt = next(attempts)
        if isinstance(attempt, OpaqueFailure):
            print("nested output")
            print("nested diagnostic", file=sys.stderr)
            raise attempt
        return attempt

    monkeypatch.setattr(cli.load, "connect", connect)
    monkeypatch.setattr(
        cli.load, "refresh", Mock(return_value=SimpleNamespace(lock_held=True, errors=0))
    )
    waits = []

    def wait(drain, seconds, sleep):
        waits.append(seconds)
        drain.requested = len(waits) >= 2

    monkeypatch.setattr(cli.Drain, "wait", wait)
    assert (
        cli.main(
            [
                "--config",
                str(tmp_path / "absent.toml"),
                "index",
                "--archive-root",
                str(tmp_path),
                "--every",
                "1",
            ]
        )
        == 0
    )
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == (
        "agent-history: metric collection disabled (config)\n"
        "agent-history: index failed (error); retrying\n"
        "agent-history: index succeeded\n"
        "agent-history: index drained\n"
    )
    assert waits == [1, 1]
    assert [
        call.args
        for call in emit.call_args_list
        if call.args[0] == "telemetry.configuration.invalid"
    ] == [
        ("telemetry.configuration.invalid", {}),
    ]


def test_reader_dsn_opaque_parse_failure_exits_before_running_psql(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(tmp_path / "absent.toml"))
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", "synthetic")
    parse = Mock(side_effect=OpaqueFailure("opaque reader payload"))
    monkeypatch.setattr(pq, "Conninfo", SimpleNamespace(parse=parse))
    run = Mock(side_effect=AssertionError("unexpected process"))
    monkeypatch.setattr(reader.subprocess, "run", run)

    with pytest.raises(SystemExit) as caught:
        reader.main(["sql", "SELECT 1"])
    assert caught.value.code == "agent-history: invalid reader DSN"
    assert capsys.readouterr() == ("", "")
    run.assert_not_called()

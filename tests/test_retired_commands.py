"""Retired worker commands stay gone: no parser entry, no periodic loop, no module."""

from __future__ import annotations

import importlib.util

import pytest

from agent_history import cli


def test_journal_sync_is_retired(capsys):
    assert "journal-sync" not in cli.WORKER_COMMANDS
    assert "journal-sync" not in cli.PERIODIC
    assert importlib.util.find_spec("agent_history.journal_sync") is None
    with pytest.raises(SystemExit) as error:
        cli.main(["journal-sync", "--source-db", "absent.db"])
    assert error.value.code == 2
    assert "invalid choice: 'journal-sync'" in capsys.readouterr().err

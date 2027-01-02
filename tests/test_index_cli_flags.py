"""`index` refuses scope flags that it would otherwise drop, before any database work."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_history import cli, load

NEEDS_ARCHIVE = "--namespace requires --archive-root"
EXCLUSIVE = "--source cannot be used with --archive-root"


@pytest.mark.parametrize("every", [[], ["--every", "1"]])
@pytest.mark.parametrize(
    "flags,message",
    [
        (["--namespace", "claude-local"], NEEDS_ARCHIVE),
        (["--namespace", "claude-local", "--source", "claude-local=here"], NEEDS_ARCHIVE),
        (["--archive-root", "archive", "--source", "claude-local=here"], EXCLUSIVE),
        (["--archive-root", "archive", "--source", "not-a-spec"], EXCLUSIVE),
    ],
)
def test_incompatible_index_scope_flags_are_refused(monkeypatch, capsys, flags, message, every):
    def forbidden(*args, **kwargs):
        # Not an Exception, so a periodic worker cannot swallow it and retry for ever.
        pytest.fail("unexpected database work")

    monkeypatch.setattr(load, "connect", forbidden)
    monkeypatch.setattr(load, "refresh", forbidden)

    with pytest.raises(SystemExit) as error:
        cli.main(["--config", "/dev/null", "index", *flags, *every])

    assert error.value.code == 2
    assert capsys.readouterr().err.splitlines()[-1] == f"agent-history: error: {message}"


@pytest.mark.parametrize(
    "flags,hot,namespaces,sources",
    [
        ([], None, None, ["claude-local", "codex-local", "pi-local"]),
        (["--source", "claude-local=here"], None, None, ["claude-local"]),
        (["--archive-root", "archive"], "archive", None, None),
        (
            ["--archive-root", "archive", "--namespace", "one", "--namespace", "two"],
            "archive",
            ["one", "two"],
            None,
        ),
    ],
)
def test_valid_index_scope_flags_dispatch(monkeypatch, tmp_path, flags, hot, namespaces, sources):
    monkeypatch.setenv("HOME", str(tmp_path))
    calls = []

    def refresh(conn, root, cold, names, limit, progress, **kwargs):
        calls.append((root and str(root), names, kwargs.get("sources")))
        return SimpleNamespace(lock_held=True, errors=0, usage_fill_failed=False)

    monkeypatch.setattr(load, "connect", lambda dsn: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(load, "refresh", refresh)

    assert cli.main(["--config", "/dev/null", "index", *flags]) == 0

    [(root, names, mapped)] = calls
    assert (root, names) == (hot, namespaces)
    assert (mapped and sorted(mapped)) == sources

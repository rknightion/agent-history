"""Reader search scope through the CLI with a local stand-in for psql."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    ("configured", "explicit", "home_var", "suffix", "scope"),
    [
        pytest.param(True, "other", "CODEX_HOME", "work", None, id="explicit-name-diagnostic"),
        pytest.param(True, "zone", "CODEX_HOME", "work", "'pi-zone'", id="explicit-precedence"),
        pytest.param(True, None, "CLAUDE_CONFIG_DIR", "work", "'pi-side'", id="known-home"),
        pytest.param(True, None, "CODEX_HOME", "personal", "'pi-zone'", id="default-scope"),
        pytest.param(
            False,
            "other",
            "CODEX_HOME",
            "work",
            "'claude-other','codex-other'",
            id="legacy-explicit",
        ),
        pytest.param(
            False,
            None,
            "CODEX_HOME",
            "work",
            "'claude-{0}','codex-{0}'".format("work"),
            id="legacy-home",
        ),
        pytest.param(False, None, None, None, "'claude-zone'", id="implicit-default"),
    ],
)
def test_reader_context_selection(tmp_path, configured, explicit, home_var, suffix, scope):
    config = tmp_path / "config.toml"
    config.write_text(
        'reader_dsn="dbname=synthetic"\n'
        + (
            'default_context="zone"\n[contexts]\nzone=["pi-zone"]\nwork=["pi-side"]\n'
            if configured
            else '[sources]\nclaude-zone="."\n'
        )
    )
    psql = tmp_path / "psql"
    psql.write_text("#!/bin/sh\n/bin/cat\n")
    psql.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": str(tmp_path)}
    if explicit:
        env["AGENT_HISTORY_CONTEXT"] = explicit
    if home_var:
        env[home_var] = str(tmp_path / f"profile-{suffix}")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "agent_history.cli",
            "--config",
            str(config),
            "search",
            "sample",
            "--mode",
            "bm25",
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    if scope is None:
        assert result.returncode != 0
        assert not result.stdout
        assert all(
            word in result.stderr for word in ("AGENT_HISTORY_CONTEXT", "other", "work", "zone")
        )
        assert "Traceback" not in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert f"ARRAY[{scope}]::text[]" in result.stdout
        assert not result.stderr

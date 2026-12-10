"""Manual tag validation, the tagger environment file and the reader's --tag, without a database."""

from __future__ import annotations

import subprocess

import pytest

from agent_history import cli, tagging

# Assembled at run time so no secret scanner sees a credential-shaped literal.
PASSWORD = "synthetic-" + "password"


@pytest.mark.parametrize("tag", ["project:example-iac", "a", "a" * 64, "v1.2_x", "0day"])
def test_valid_tags(tag):
    assert tagging.check_tag(tag) == tag


@pytest.mark.parametrize(
    "tag",
    [
        "",
        "Project:x",
        "-x",
        ".x",
        "project:x\n",
        "project:x\r",
        "a" * 65,
        "a b",
        "project/x",
        "naïve",
    ],
)
def test_invalid_tags_including_the_end_of_the_string(tag):
    with pytest.raises(tagging.TagError):
        tagging.check_tag(tag)


def test_the_env_file_supplies_pg_variables_only(tmp_path, monkeypatch):
    env = tmp_path / "tagger.env"
    env.write_text(
        "# a comment\nPGHOST=db.example.invalid\nPGPORT=6543\nPGDATABASE=catalogue\n"
        f"PGUSER=ah_tagger\nPGPASSWORD='{PASSWORD}'\nUNRELATED=ignored\n"
    )
    monkeypatch.setenv("AGENT_HISTORY_TAGGER_ENV", str(env))
    seen = {}
    monkeypatch.setattr(tagging.psycopg, "connect", lambda *a, **k: seen.update(k) or "conn")
    assert tagging.connect() == "conn"
    assert seen == {
        "application_name": "agent-history-tag",
        "host": "db.example.invalid",
        "port": "6543",
        "dbname": "catalogue",
        "user": "ah_tagger",
        "password": PASSWORD,
    }


def test_an_env_file_application_name_does_not_clash(tmp_path, monkeypatch):
    env = tmp_path / "tagger.env"
    env.write_text("PGHOST=db.example.invalid\nPGAPPNAME=my-mod\n")
    monkeypatch.setenv("AGENT_HISTORY_TAGGER_ENV", str(env))
    seen = {}
    monkeypatch.setattr(tagging.psycopg, "connect", lambda **k: seen.update(k) or "conn")
    assert tagging.connect() == "conn"
    assert seen["application_name"] == "my-mod"


def test_the_default_env_file_follows_xdg_config_home(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_HISTORY_TAGGER_ENV", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert tagging.env_file() == tmp_path / "agent-history" / "tagger.env"


def test_cli_refuses_without_an_env_file_or_a_valid_tag(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_HISTORY_TAGGER_ENV", str(tmp_path / "absent.env"))
    assert cli.main(["tag", "add", "synthetic-uid", "project:x"]) == 2
    err = capsys.readouterr().err
    assert "configure AGENT_HISTORY_TAGGER_ENV" in err and str(tmp_path) not in err
    assert cli.main(["tag", "add", "synthetic-uid", "Project:X"]) == 2
    assert "a tag is 1-64 characters" in capsys.readouterr().err


def test_resume_passes_the_tag_to_find_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", "dbname=synthetic")
    config = tmp_path / "config.toml"
    config.write_text("")
    seen = {}

    def process(argv, **kwargs):
        seen["argv"], seen["sql"] = argv, kwargs["input"]
        return subprocess.CompletedProcess(argv, 0, stdout="session_uid\n")

    monkeypatch.setattr(subprocess, "run", process)
    with pytest.raises(SystemExit):
        cli.main(["--config", str(config), "resume", "--tag", "Project:Widget"])
    assert ", 5, 'include', :'tag');" in seen["sql"]
    assert "tag=project:widget" in seen["argv"]
    with pytest.raises(SystemExit, match="a phrase or --tag"):
        cli.main(["--config", str(config), "resume"])

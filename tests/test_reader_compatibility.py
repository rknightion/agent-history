"""Public-boundary compatibility for the moved reader and MCP tools."""

import asyncio
import json
import os
import subprocess
import sys
from decimal import Decimal

from agent_history import cli, mcp_server


def test_reader_search_keeps_arguments_and_psql_output(monkeypatch, capsys, tmp_path):
    for name in ("AGENT_HISTORY_READER_DSN", "AGENT_HISTORY_CONTEXT", "AGENT_HISTORY_EMBED_ENV"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "config.toml"
    config.write_text('reader_dsn="dbname=synthetic"\n[contexts]\nlab=["claude-lab"]\n')
    observed = []

    def process(argv, **kwargs):
        observed.append((argv, kwargs))
        print("message_id,score,snippet\n1,0.25,synthetic")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", process)
    status = cli.main(
        [
            "--config",
            str(config),
            "--format",
            "csv",
            "search",
            "parser",
            "--mode",
            "bm25",
            "--since",
            "7d",
            "--limit",
            "3",
            "--class",
            "human_prompt",
            "--ns",
            "claude-lab",
        ]
    )
    assert status == 0
    assert capsys.readouterr().out == "message_id,score,snippet\n1,0.25,synthetic\n"
    argv, kwargs = observed[0]
    assert "--csv" in argv and "q=parser" in argv
    assert "ah.hybrid_search" in kwargs["input"]
    assert "human_prompt" in kwargs["input"] and "claude-lab" in kwargs["input"]
    assert kwargs["env"]["PGDATABASE"] == "synthetic"


def test_missing_psql_explains_container_options(monkeypatch, tmp_path):
    import pytest

    from agent_history import reader

    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", "dbname=synthetic")
    monkeypatch.delenv("PGSERVICE", raising=False)
    monkeypatch.setattr(reader, "PSQL", str(tmp_path / "missing-psql"))
    for execute in (reader.run, reader.query):
        with pytest.raises(SystemExit) as error:
            execute("SELECT 1", {})
        message = str(error.value)
        assert len(message.splitlines()) == 1
        assert all(word in message for word in ("psql", "bm25-search", "efficiency"))


def test_reader_dsn_uses_libpq_environment_not_process_arguments(monkeypatch):
    from psycopg.conninfo import make_conninfo

    from agent_history import reader

    password = "synthetic-" + "password"
    monkeypatch.setenv(
        "AGENT_HISTORY_READER_DSN",
        make_conninfo(
            host="localhost",
            port="55601",
            dbname="catalogue",
            user="reader",
            password=password,
            sslmode="disable",
        ),
    )
    observed = []

    def process(argv, **kwargs):
        observed.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="title\nSynthetic\n")

    monkeypatch.setattr(subprocess, "run", process)
    assert reader.run("SELECT 1", {}) == 0
    assert reader.query("SELECT 'Synthetic' AS title", {}) == [{"title": "Synthetic"}]
    for argv, kwargs in observed:
        assert password not in " ".join(argv)
        env = kwargs["env"]
        assert env["PGHOST"] == "localhost"
        assert env["PGPORT"] == "55601"
        assert env["PGDATABASE"] == "catalogue"
        assert env["PGUSER"] == "reader"
        assert env["PGPASSWORD"] == password
        assert env["PGSSLMODE"] == "disable"
        assert "default_transaction_read_only=on" in env["PGOPTIONS"]


def test_legacy_reader_configuration_forces_real_read_only_connection(monkeypatch, tmp_path):
    import os

    import pytest
    from psycopg import pq

    from agent_history import reader

    dsn = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
    if "agent_history_test" not in dsn:
        pytest.skip("AGENT_HISTORY_TEST_DSN (a *_test database) not set")
    config = tmp_path / "config.toml"
    config.write_text("")
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(config))
    monkeypatch.delenv("AGENT_HISTORY_READER_DSN", raising=False)
    env_file = tmp_path / "reader.env"
    lines = [
        f"{option.envvar.decode()}={option.val.decode()}"
        for option in pq.Conninfo.parse(dsn.encode())
        if option.val is not None and option.envvar is not None
    ]
    lines.append("PGOPTIONS=-c default_transaction_read_only=off -c statement_timeout=0")
    env_file.write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(reader, "ENV_FILE", env_file)
    assert reader.query("SHOW default_transaction_read_only", {}) == [
        {"default_transaction_read_only": "on"}
    ]
    assert reader.query("SHOW statement_timeout", {}) == [{"statement_timeout": "1min"}]


def test_reader_explicit_dsn_overrides_service_defaults_in_real_psql(monkeypatch, tmp_path):
    import os

    import pytest
    from psycopg.conninfo import make_conninfo

    from agent_history import reader

    dsn = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
    if "agent_history_test" not in dsn:
        pytest.skip("AGENT_HISTORY_TEST_DSN (a *_test database) not set")
    config = tmp_path / "config.toml"
    config.write_text("")
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(config))
    service_file = tmp_path / "service.conf"
    service_file.write_text(
        "[synthetic-service]\nhost=localhost\nport=1\ndbname=unused\nuser=unused\n"
        "password=unused\noptions=-c default_transaction_read_only=off\n"
    )
    monkeypatch.setenv("PGSERVICEFILE", str(service_file))
    monkeypatch.setenv("PGSERVICE", "synthetic-service")
    for connection, work_mem in (
        (dsn, None),
        (make_conninfo(dsn, service="synthetic-service"), None),
        (
            make_conninfo(
                dsn,
                service="synthetic-service",
                options="-c work_mem=17MB -c default_transaction_read_only=off",
            ),
            "17MB",
        ),
    ):
        monkeypatch.setenv("AGENT_HISTORY_READER_DSN", connection)
        assert reader.query("SELECT current_database() AS database, current_user AS role", {}) == [
            {"database": "agent_history_test", "role": "ah_writer"}
        ]
        assert reader.query("SHOW default_transaction_read_only", {}) == [
            {"default_transaction_read_only": "on"}
        ]
        if work_mem is not None:
            assert reader.query("SHOW work_mem", {}) == [{"work_mem": work_mem}]


def test_reader_service_keeps_explicit_default_port_over_inherited_port(monkeypatch, capsys):
    from types import SimpleNamespace

    from psycopg import pq

    from agent_history import reader

    monkeypatch.setenv("PGSERVICE", "synthetic-service")
    monkeypatch.setenv("PGPORT", "1")
    monkeypatch.setenv(
        "AGENT_HISTORY_READER_DSN",
        "service=synthetic-service port=5432 dbname=synthetic user=reader",
    )
    # Model the database connection edge: get_parameters omits the compiled default
    # port, whereas pgconn.info retains the effective value chosen by libpq.
    connection = SimpleNamespace(
        status=pq.ConnStatus.OK,
        info=pq.Conninfo.parse(b"port=5432 dbname=synthetic user=reader password=synthetic"),
        password=b"synthetic",
        finish=lambda: None,
    )
    monkeypatch.setattr(pq, "PGconn", SimpleNamespace(connect=lambda *args: connection))
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO(os.environ["AGENT_HISTORY_READER_DSN"]))
    captured = []

    def process(argv, **kwargs):
        if argv[0] == sys.executable:
            # Model subprocess descriptor inheritance without closing the parent's FD.
            reader._service_connection_child(os.dup(kwargs["pass_fds"][0]))
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        captured.append(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", process)
    assert reader.run("SELECT 1", {}) == 0
    assert captured[0]["PGPORT"] == "5432"
    assert "PGSERVICE" not in captured[0]


def test_reader_has_no_implicit_home_environment_file(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("")
    hidden = tmp_path / ".config" / "agent-history"
    hidden.mkdir(parents=True)
    (hidden / "reader.env").write_text("PGDATABASE=hidden-synthetic-catalogue\n")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PG", "AGENT_HISTORY_"))
    }
    env.update(HOME=str(tmp_path), AGENT_HISTORY_CONFIG=str(config))
    result = subprocess.run(
        [sys.executable, "-c", "from agent_history.reader import load_env; load_env()"],
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode != 0
    assert "configure AGENT_HISTORY_ENV or a reader DSN" in result.stderr
    assert str(tmp_path) not in result.stderr
    assert "hidden-synthetic-catalogue" not in result.stdout + result.stderr


def test_reader_sql_refuses_leading_backslash_without_starting_psql(monkeypatch, capsys, tmp_path):
    for name in ("AGENT_HISTORY_READER_DSN", "AGENT_HISTORY_CONTEXT", "AGENT_HISTORY_EMBED_ENV"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "config.toml"
    config.write_text('reader_dsn="dbname=synthetic"\n')
    observed = []

    def process(argv, **kwargs):
        observed.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", process)
    for fmt, statement in (
        ("aligned", "\\echo hello"),
        ("aligned", " \\echo hello"),
        ("aligned", "\n\\echo hello"),
        ("json", "\\echo hello"),
    ):
        status = cli.main(["--config", str(config), "--format", fmt, "sql", statement])
        captured = capsys.readouterr()
        assert status != 0
        assert captured.out == ""
        assert "agent-history schema" in captured.err
        assert observed == []


def test_json_sql_queries(monkeypatch, capsys):
    from agent_history import reader

    def psql(cmd, **options):
        sql = cmd[cmd.index("-c") + 1]
        assert options["stdin"] == subprocess.DEVNULL
        assert "SELECT 1 -- note\n)" in sql
        assert "1 -- note\n;" not in sql
        rows = ['[{"?column?":1}]']
        if "SELECT 'a;b'" in sql:
            assert sql.count("json_agg(") == 2
            assert "SELECT 'a;b', $tag$;--$tag$\n)" in sql
            rows.append('[{"value":"a;b"}]')
        else:
            assert sql.count("json_agg(") == 1
        return subprocess.CompletedProcess(cmd, 0, "\0".join(rows) + "\0")

    monkeypatch.setattr(reader, "_psql", psql)
    for suffix in ("", "\n; -- end", "\n; /* ; */ SELECT 'a;b', $tag$;--$tag$; -- end"):
        assert reader.main(["--format", "json", "sql", "SELECT 1 -- note" + suffix]) == 0
        first = [{"?column?": 1}]
        expected = [first, [{"value": "a;b"}]] if "a;b" in suffix else first
        assert json.loads(capsys.readouterr().out) == expected


def test_json_loop_summary_and_lanes(monkeypatch, capsys):
    from agent_history import reader

    def psql(cmd, *, input, **options):
        if "report_path" in input:
            result = "id\n42\n43\n"
        elif "v_loop_summary" in input:
            result = '[{"loop_run_id":42}]'
        else:
            assert "loop_lanes" in input
            result = '[{"lane":"sample"}]'
        if not options.get("stdout") and not options.get("capture_output"):
            print(result)
        return subprocess.CompletedProcess(cmd, 0, result)

    monkeypatch.setattr(reader, "_psql", psql)
    for value in ("42", "/tmp/sample.md"):
        assert reader.main(["--format", "json", "loop", value]) == 0
        output = capsys.readouterr()
        assert json.loads(output.out) == {
            "summary": [{"loop_run_id": 42}],
            "lanes": [{"lane": "sample"}],
        }
        assert ("2 launches" in output.err) == (value != "42")


def test_json_loop_exact_numbers(monkeypatch, capsys, tmp_path):
    from agent_history import reader

    config = tmp_path / "config.toml"
    config.write_text('reader_dsn="dbname=synthetic"\n')
    summary = '[{"priced_cost_usd":0.12345678901234567890,"status":null}]'
    lanes = '[{"priced_cost_usd":9999999999999999.00100,"lane":"sample"}]'

    def psql(cmd, *, input, stdout):
        assert stdout == subprocess.PIPE
        result = summary if "v_loop_summary" in input else lanes
        return subprocess.CompletedProcess(cmd, 0, result + "\n")

    monkeypatch.setattr(reader, "_psql", psql)
    assert cli.main(["--config", str(config), "--format", "json", "loop", "42"]) == 0
    output = capsys.readouterr().out
    assert json.loads(output, parse_float=Decimal) == {
        "summary": [{"priced_cost_usd": Decimal("0.12345678901234567890"), "status": None}],
        "lanes": [{"priced_cost_usd": Decimal("9999999999999999.00100"), "lane": "sample"}],
    }
    assert "0.12345678901234567890" in output
    assert "9999999999999999.00100" in output


def test_json_loop_empty_and_failed_queries(monkeypatch, capsys):
    from agent_history import reader

    def psql(cmd, *, input, stdout):
        assert stdout == subprocess.PIPE
        if failure and failure in input:
            return subprocess.CompletedProcess(cmd, 3, "partial")
        return subprocess.CompletedProcess(cmd, 0, "[]\n")

    monkeypatch.setattr(reader, "_psql", psql)
    for failure in (None, "v_loop_summary", "loop_lanes"):
        status = reader.main(["--format", "json", "loop", "42"])
        output = capsys.readouterr().out
        if failure:
            assert status == 3
            assert output == ""
        else:
            assert status == 0
            assert json.loads(output) == {"summary": [], "lanes": []}


def test_reader_sql_uses_command_mode_and_formats_in_real_psql(capfd, tmp_path):
    import pytest

    dsn = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
    if "agent_history_test" not in dsn:
        pytest.skip("AGENT_HISTORY_TEST_DSN (a *_test database) not set")
    config = tmp_path / "config.toml"
    config.write_text("")

    expected_formats = {
        "aligned": " ?column? \n----------\n        1\n(1 row)\n\n",
        "csv": "?column?\n1\n",
        "json": '[{"?column?":1}]\n',
        "expanded": "-[ RECORD 1 ]\n?column? | 1\n\n",
    }
    for fmt, expected in expected_formats.items():
        status = cli.main(
            ["--config", str(config), "--dsn", dsn, "--format", fmt, "sql", "select 1"]
        )
        captured = capfd.readouterr()
        assert status == 0, (fmt, captured.err)
        assert captured.out == expected, fmt

    status = cli.main(["--config", str(config), "--dsn", dsn, "sql", "select 1;\n\\echo hello"])
    captured = capfd.readouterr()
    assert status != 0
    assert "hello" not in captured.out
    assert "syntax error" in captured.err.lower()


def test_tools_list_contains_every_private_tool_and_public_efficiency():
    tools = asyncio.run(mcp_server.mcp.list_tools())
    names = {tool.name for tool in tools}
    assert names >= {
        "active_sessions",
        "find_sessions",
        "infra_actions",
        "loops",
        "schema",
        "search",
        "search_summaries",
        "session",
        "sql",
        "task",
        "touched",
        "why",
        "efficiency",
    }
    schemas = {t.name: t.input_schema for t in tools}
    for name in ("search", "search_summaries", "find_sessions", "active_sessions", "infra_actions"):
        assert "namespaces" in schemas[name]["properties"]


def test_legacy_provenance_tools_keep_unscoped_default_output(monkeypatch):
    monkeypatch.setattr(mcp_server, "_ns", lambda *a: (["claude-lab"], "lab"))
    row = {"namespace": "codex-other", "session_uid": "synthetic"}
    timeline_row = {"ts": None, "kind": "human_prompt", "detail": "synthetic"}
    observed: list[str] = []

    def run(statement, params=()):
        observed.append(statement)
        if "ah.session_timeline" in statement:
            return [{**timeline_row, "total": 1, "_ord": 1}]
        return [row]

    monkeypatch.setattr(mcp_server, "_run", run)
    session_result = mcp_server.session("synthetic")
    session_header, session_body = session_result.split("\n", 1)
    assert json.loads(session_body) == [timeline_row]
    assert "namespaces=" not in session_header
    assert "rows 1-1 of 1" in session_header
    assert len(observed) == 1 and "FROM ah.session " not in observed[0]
    for result in (
        mcp_server.why("abcdef1"),
        mcp_server.touched("%/example.py"),
        mcp_server.loops(),
    ):
        assert json.loads(result.split("\n", 1)[1]) == [row]
        assert "namespaces=" not in result.split("\n", 1)[0]


def test_summary_and_task_tools_bind_arguments_and_preserve_columns(monkeypatch, tmp_path):
    observed = []
    (tmp_path / "config.toml").touch()
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setattr(mcp_server, "_ns", lambda *a: (["claude-lab"], "lab"))
    monkeypatch.setattr(mcp_server, "query_vector", lambda *a, **kw: None)

    def run(statement, params=()):
        observed.append((statement, params))
        return [{"session_uid": "synthetic", "tokens": 12}]

    monkeypatch.setattr(mcp_server, "_run", run)
    summary = mcp_server.search_summaries("parser", namespaces=["claude-lab"])
    task = mcp_server.task("LAB-1")
    assert json.loads(summary.split("\n", 1)[1]) == [{"session_uid": "synthetic", "tokens": 12}]
    assert json.loads(task.split("\n", 1)[1]) == [{"session_uid": "synthetic", "tokens": 12}]
    assert observed[0][1][:3] == ("parser", None, ["claude-lab"])
    assert "ah.hybrid_search_summaries" in observed[0][0]
    assert observed[1][1] == ("LAB-1",)
    assert "ah.task_effort" in observed[1][0]

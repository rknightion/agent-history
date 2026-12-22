"""Only the shared harness starts a database server.

The harness is `just pg-test`: it starts one disposable server per test session (one per CI shard)
and hands the tests its DSNs. A test gets a clean database state on that server, for instance with
`CREATE DATABASE` or by truncating; it never starts a server of its own.

This reads the test sources, so it sees a server started by a literal command or a library that
starts one. A command assembled at run time is not seen.
"""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# A file that really needs a server of its own, with the reason.
EXEMPT = {
    "tests/container_writer.py": (
        "smoke test of a built image: run by hand with an image name, not collected by pytest; "
        "its server has no network and is reached only through a throwaway socket volume"
    ),
}

# Libraries that start a server for the test that imports them.
SERVER_LIBRARIES = (
    "testcontainers",
    "pytest_docker",
    "pytest_postgresql",
    "testing.postgresql",
    "postgresql_proc",
    "pgserver",
)
# Programs whose name alone, anywhere in a test, means it means to run them.
SERVER_PROGRAMS = {"pg_ctl", "pg_ctlcluster", "initdb", "postmaster", "mysqld", "redis-server"}
# Words that are also ordinary data, so only the head of a command counts.
CONTAINER_PROGRAMS = {"docker", "podman", "nerdctl"}
PROCESS_CALLS = {
    "run",
    "Popen",
    "call",
    "check_call",
    "check_output",
    "system",
    "popen",
    "create_subprocess_exec",
    "create_subprocess_shell",
}
SHELL_COMMAND = re.compile(
    r"(?:^|[;&|]\s*)(?:sudo\s+)?(?:\S*/)?"
    r"(?:docker|podman|nerdctl|pg_ctl|pg_ctlcluster|initdb|postgres|just\s+pg-test)(?:\s|$)"
)


def _text(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _program(node):
    return (_text(node) or "").rsplit("/", 1)[-1]


def _imports(node):
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module:
        return [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
    return []


def server_starts(source):
    """Line numbers and reasons for everything in `source` that would start a server."""
    forbidden = (*SERVER_LIBRARIES, *(Path(name).stem for name in EXEMPT))
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.stmt, ast.expr)):
            continue
        for name in _imports(node):
            if any(name == library or name.startswith(library + ".") for library in forbidden):
                found.append((node.lineno, f"imports {name}"))
        if _program(node) in SERVER_PROGRAMS:
            found.append((node.lineno, f"names {_program(node)}"))
        if (
            isinstance(node, (ast.List, ast.Tuple))
            and node.elts
            and _program(node.elts[0]) in CONTAINER_PROGRAMS
        ):
            found.append((node.lineno, f"builds a {_program(node.elts[0])} command"))
        if isinstance(node, ast.Call) and node.args:
            function = node.func
            called = getattr(function, "attr", getattr(function, "id", None))
            if called not in PROCESS_CALLS:
                continue
            command = node.args[0]
            if isinstance(command, (ast.List, ast.Tuple)) and command.elts:
                if _program(command.elts[0]) == "postgres":
                    found.append((node.lineno, "runs postgres"))
            elif SHELL_COMMAND.search(_text(command) or ""):
                found.append((node.lineno, "runs a shell command that starts a server"))
    return sorted(set(found))


def _sources():
    paths = sorted((ROOT / "tests").rglob("*.py")) + sorted((ROOT / "bin").glob("test_*.py"))
    return {path.relative_to(ROOT).as_posix(): path for path in paths}


def test_only_the_shared_harness_starts_a_database_server():
    offenders = [
        f"{name}:{line}: {reason}"
        for name, path in _sources().items()
        # This file holds the planted cases as text.
        if name not in EXEMPT and path != Path(__file__).resolve()
        for line, reason in server_starts(path.read_text())
    ]
    assert not offenders, (
        "use the server that `just pg-test` starts, or add the file to EXEMPT with a reason:\n"
        + "\n".join(offenders)
    )


def test_every_exemption_is_still_needed_and_has_a_reason():
    sources = _sources()
    for name, reason in EXEMPT.items():
        assert reason.strip(), name
        assert name in sources and server_starts(sources[name].read_text()), f"stale: {name}"


@pytest.mark.parametrize(
    "planted",
    [
        'import subprocess\nsubprocess.run(["docker", "run", "-d", "paradedb/paradedb"])',
        'def docker(*args):\n    return run(["docker", *args])',
        'import subprocess\nsubprocess.Popen(["/usr/lib/postgresql/18/bin/postgres", "-D", d])',
        'import shutil\npg_ctl = shutil.which("pg_ctl")',
        'import subprocess\nsubprocess.check_call("initdb -D data", shell=True)',
        'import os\nos.system("cd x && docker compose up -d")',
        "from testcontainers.postgres import PostgresContainer",
        "from testing import postgresql",
        "import container_writer",
    ],
)
def test_guard_fails_on_a_planted_server_start(planted):
    assert server_starts(planted)


@pytest.mark.parametrize(
    "harmless",
    [
        'CASE = ("ssh buildhost \'docker compose up -d\'", ("buildhost", "docker"))',
        'ROLES = ("ah_writer", "ah_reader", "postgres")',
        'import subprocess\nsubprocess.run(["git", "init", path])',
        'admin.execute(sql.SQL("CREATE DATABASE {}").format(name))',
    ],
)
def test_guard_allows_a_database_on_the_shared_server(harmless):
    assert not server_starts(harmless)

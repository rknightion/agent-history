"""Offline query embedding through the CLI and the registered MCP tools."""

import io
import json
import re
import subprocess
import sys
import urllib.request

import pytest

from agent_history import cli

QUERY = "look for long-range values"
DIMENSIONS = 1024  # The catalogue's halfvec width.
VECTOR = "[0.6,0.8" + ",0" * (DIMENSIONS - 2) + "]"
CONFIGURED = "https://configured.invalid/v1/embeddings"
LEGACY = "https://legacy.invalid/v1/embeddings"


@pytest.fixture
def search_boundary(monkeypatch, tmp_path):
    config = tmp_path / "config.toml"
    settings = (
        'reader_dsn="dbname=synthetic"\n[contexts]\nlab=["claude-lab"]\n'
        '[embedding]\nbase_url="https://configured.invalid/v1"\n'
        'model="configured-model"\napi_key_env=""\n'
        f"dimensions={DIMENSIONS}\n"
    )
    config.write_text(settings + "enabled=true\n")
    legacy = tmp_path / "embed.env"
    legacy.write_text(
        'EMBED_BASE_URL=https://legacy.invalid/v1\nEMBED_MODEL=legacy-model\nCF_AIG_TOKEN=""\n'
    )
    for key in ("AGENT_HISTORY_READER_DSN", "AGENT_HISTORY_CONTEXT", "AGENT_HISTORY_EMBED_ENV"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(config))
    monkeypatch.setenv("HOME", str(tmp_path))

    class Boundary:
        request = None
        failure = None

        def open(self, request, *, timeout):
            self.request = request.full_url, json.loads(request.data), timeout
            if self.failure == "timeout":
                raise TimeoutError
            vector = [3, 4, *([0] * (DIMENSIONS - 2))]
            if self.failure == "short":
                vector.pop()
            if self.failure == "nonfinite":
                vector[0] = float("nan")
            return io.BytesIO(json.dumps({"data": [{"embedding": vector}]}).encode())

        def use_legacy(self, *, configured_enabled, invalid_utf8=False):
            if invalid_utf8:
                legacy.write_bytes(legacy.read_bytes() + b"# \xff\n")
            monkeypatch.setenv("AGENT_HISTORY_EMBED_ENV", str(legacy))
            enabled = "true" if configured_enabled else "false"
            config.write_text(settings + f"enabled={enabled}\n")

        def search(self, caller, *options, query=QUERY):
            self.request = None
            if caller.startswith("mcp-"):
                from agent_history import mcp_server

                calls = []
                monkeypatch.setattr(
                    mcp_server, "_run", lambda sql, params: calls.append(params) or []
                )
                if caller == "mcp-search":
                    result = mcp_server.search(
                        query, namespaces=["claude-lab"], mode="bm25" if options else "hybrid"
                    )
                else:
                    result = mcp_server.search_summaries(query, namespaces=["claude-lab"])
                ((_, vector, _, _, _, weight),) = calls
                return vector, weight, result

            def psql(argv, *, input, **kwargs):
                vector = next(
                    (arg.removeprefix("qvec=") for arg in argv if arg.startswith("qvec=")), None
                )
                assert ("NULL::halfvec" in input) == (vector is None)
                calls.append((vector, input))
                return subprocess.CompletedProcess(argv, 0)

            calls = []
            monkeypatch.setattr(subprocess, "run", psql)
            args = ["--format", "csv", caller, query, "--ns", "claude-lab", "--limit", "7"]
            assert cli.main([*args, *options]) == 0
            ((vector, statement),) = calls
            weight = re.search(r", 7, ([\d.]+)[,)]", statement)
            assert weight is not None
            return vector, float(weight[1]), statement

    boundary = Boundary()
    monkeypatch.setattr(urllib.request, "urlopen", boundary.open)
    return boundary


def test_cli_search_without_mcp(search_boundary, monkeypatch):
    # Collection in dev CI may have imported the optional extra already.
    monkeypatch.setitem(sys.modules, "mcp", None)
    monkeypatch.setitem(sys.modules, "agent_history.mcp_server", None)
    vector, _, _ = search_boundary.search("search")
    assert vector == VECTOR
    assert search_boundary.request == (
        CONFIGURED,
        {"model": "configured-model", "input": [QUERY], "dimensions": DIMENSIONS},
        3.0,
    )


@pytest.mark.parametrize("caller", ["search", "summaries", "mcp-search", "mcp-summaries"])
def test_query_search_provider_precedence_and_weights(search_boundary, caller):
    is_mcp = caller.startswith("mcp-")
    search_boundary.use_legacy(configured_enabled=True)
    assert search_boundary.search(caller)[:2] == (VECTOR, 0.7)
    url, body, timeout = search_boundary.request
    assert url == (CONFIGURED if is_mcp else LEGACY)
    assert body == {
        "model": "configured-model" if is_mcp else "legacy-model",
        "input": [QUERY],
        "dimensions": DIMENSIONS,
    }
    assert timeout == 3.0

    search_boundary.use_legacy(configured_enabled=False)
    options = () if is_mcp else ("--w-vec", "0.92")
    assert search_boundary.search(caller, *options)[:2] == (VECTOR, 0.7 if is_mcp else 0.92)
    assert search_boundary.request[0] == LEGACY


@pytest.mark.parametrize("caller", ["search", "summaries", "mcp-search", "mcp-summaries"])
@pytest.mark.parametrize(
    ("query", "expected_weight"),
    [
        ("why did the read-only check fail", 0.7),
        ("load.py", 0.35),
        ("where is load.py used in indexing", 0.35),
        ("a1b2c3d", 0.35),
        ("what changed in commit a1b2c3d", 0.35),
        ("HTTPServer2", 0.35),
        ("how does HTTPServer2 handle keepalive connections", 0.35),
        ("plain three words", 0.35),
    ],
)
def test_default_vector_weight_matches_between_cli_and_mcp(
    search_boundary, caller, query, expected_weight
):
    vector, weight, _ = search_boundary.search(caller, query=query)
    assert vector == VECTOR
    assert weight == expected_weight


@pytest.mark.parametrize("caller", ["search", "mcp-search"])
@pytest.mark.parametrize("failure", ["timeout", "short", "nonfinite", "legacy-short"])
def test_query_search_falls_back_to_bm25(search_boundary, caller, failure, capsys):
    if failure == "legacy-short":
        search_boundary.use_legacy(configured_enabled=False)
    search_boundary.failure = failure.removeprefix("legacy-")
    vector, _, result = search_boundary.search(caller)
    assert vector is None
    assert search_boundary.request[0] == (LEGACY if failure == "legacy-short" else CONFIGURED)
    note = result if caller == "mcp-search" else capsys.readouterr().err
    assert "BM25" in note
    assert search_boundary.search(caller, "--mode", "bm25")[0] is None
    assert search_boundary.request is None


@pytest.mark.parametrize("caller", ["search", "summaries", "mcp-search", "mcp-summaries"])
def test_query_search_falls_back_with_invalid_legacy_config(search_boundary, caller, capsys):
    is_mcp = caller.startswith("mcp-")
    # The explicit file overrides even enabled TOML settings in the CLI, but not in MCP.
    search_boundary.use_legacy(configured_enabled=not is_mcp, invalid_utf8=True)
    vector, _, result = search_boundary.search(caller)
    assert vector is None
    assert search_boundary.request is None
    note = result if is_mcp else capsys.readouterr().err
    assert "BM25" in note


def test_reader_query_vector_passes_timeout_to_configured_provider(search_boundary):
    from agent_history import reader

    assert reader.query_vector(QUERY, timeout=0.25) == VECTOR
    assert search_boundary.request == (
        CONFIGURED,
        {"model": "configured-model", "input": [QUERY], "dimensions": DIMENSIONS},
        0.25,
    )

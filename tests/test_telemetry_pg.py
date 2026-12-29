"""Owned worker and driver contracts, decoded at the real local OTLP HTTP boundary."""

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest
from psycopg.errors import InvalidTextRepresentation

from agent_history import cli, collect_git, embed, load, telemetry
from agent_history.config import ConfigError

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
pytestmark = pytest.mark.skipif(
    "agent_history_test" not in DSN, reason="disposable catalogue required"
)


@pytest.fixture
def capture(monkeypatch):
    telemetry.shutdown()
    requests = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("localhost", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://localhost:{server.server_port}")
    try:
        yield requests
    finally:
        telemetry.shutdown()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def decode(requests):
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    traces = [
        ExportTraceServiceRequest.FromString(body)
        for path, body in requests
        if path == "/v1/traces"
    ]
    logs = [
        ExportLogsServiceRequest.FromString(body) for path, body in requests if path == "/v1/logs"
    ]
    spans = [
        s
        for r in traces
        for resource in r.resource_spans
        for scope in resource.scope_spans
        for s in scope.spans
    ]
    records = [
        r
        for request in logs
        for resource in request.resource_logs
        for scope in resource.scope_logs
        for r in scope.log_records
    ]
    return spans, records, "".join(str(r) for r in traces + logs)


def test_real_driver_contract_and_failure(capture):
    telemetry.setup("agent-history-index")
    marker = "synthetic-private-" + "payload"
    with telemetry.db_connect(DSN) as conn:
        conn.execute("CREATE TEMP TABLE telemetry_fixture (body text)")
        with conn.cursor() as cursor:
            cursor.executemany("INSERT INTO telemetry_fixture VALUES (%s)", [(marker,), (marker,)])
            with cursor.copy("COPY telemetry_fixture (body) FROM STDIN") as copy:
                copy.write_row((marker,))
        conn.commit()
        with conn.cursor(name="fixture") as cursor:
            cursor.execute("SELECT body FROM telemetry_fixture")
            assert cursor.fetchall() == [(marker,)] * 3
        conn.rollback()
        with pytest.raises(InvalidTextRepresentation):
            conn.execute("SELECT %s::integer", (marker,))
        conn.rollback()
    telemetry.shutdown()
    spans, records, decoded = decode(capture)
    assert {"db.connect", "db.query", "db.copy", "db.commit", "db.rollback"} <= {
        s.name for s in spans
    }
    assert marker not in decoded
    assert all(not s.events and not s.status.message for s in spans)
    assert any(r.body.string_value == "outbound.call.failed" for r in records)


def test_actual_owned_worker_paths(capture, tmp_path, monkeypatch):
    marker = "synthetic-private-" + "transcript"
    secret = "gh" + "p_" + "Q" * 36
    with load.connect(DSN) as conn:
        load.apply_schema(conn, force=True)
        conn.execute(
            "TRUNCATE "
            + ",".join(f"ah.{t}" for t in load.DATA_TABLES)
            + " RESTART IDENTITY CASCADE"
        )
        conn.execute(
            "DELETE FROM ah.meta WHERE key IN ('embedding_model', 'rebuild_in_progress') OR key LIKE 'embed_tokens_%'"
        )
        conn.execute("DELETE FROM ah.embedding WHERE model = 'fixture'")
        conn.commit()
    source = tmp_path / "source"
    projects = source / "projects" / "fixture"
    projects.mkdir(parents=True)
    (projects / "fixture.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "user-1",
                "sessionId": "fixture",
                "timestamp": "2026-09-20T10:00:00Z",
                "message": {"role": "user", "content": marker + secret},
            },
            separators=(",", ":"),
        )
        + "\n"
    )
    repo = tmp_path / "repository"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "content.txt").write_text(marker)
    subprocess.run(["git", "-C", str(repo), "add", "content.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=export",
            "-c",
            "user.email=export@example.com",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    config = tmp_path / "config.toml"
    config.write_text(
        f'dsn = "{DSN}"\n[git]\nrepos = ["{repo}"]\n[sources]\nclaude-fixture = "{source}"\n[collector]\nlock_file = "{tmp_path / "collect.lock"}"\n'
    )
    base = ["--config", str(config)]
    assert cli.main(base + ["index"]) == 0
    with load.connect(DSN) as conn:
        assert any(
            marker in row[0] and secret in row[0]
            for row in conn.execute("SELECT text FROM ah.message")
        )
    assert cli.main(base + ["postpass"]) == 0

    class Provider:
        model = "fixture"
        dimensions = 1024
        batch = 64
        usage: ClassVar[dict[str, int]] = {"tokens": 0}

        def embed(self, inputs):
            assert any(marker in text for text in inputs)
            self.usage["tokens"] += len(inputs)
            return [[0.1] * self.dimensions for _ in inputs]

    monkeypatch.setattr(embed, "provider_from_config", lambda _: Provider())
    assert cli.main(base + ["embed"]) == 0
    assert cli.main(base + ["collect-git"]) == 0
    monkeypatch.setattr(collect_git, "machine_name", lambda: ("fixture", "fixture"))
    try:
        assert cli.main(base + ["collect", "--dry-run"]) == 0
    finally:
        __import__("signal").alarm(0)
    spans, records, decoded = decode(capture)
    names = [s.name for s in spans]
    for name in (
        "index.pass",
        "embed.pass",
        "collect_git.pass",
        "collect.pass",
    ):
        assert names.count(name) == 1
    assert names.count("postpass.pass") == 2
    index = next(s for s in spans if s.name == "index.pass")
    assert any(s.name == "postpass.pass" and s.parent_span_id == index.span_id for s in spans)
    for span in spans:
        if span.name.endswith(".pass"):
            assert any(r.span_id == span.span_id and r.trace_id == span.trace_id for r in records)
    assert marker not in decoded and secret not in decoded
    assert "git.read" in names


def test_subprocess_edges_content_and_status(capture, monkeypatch):
    marker = "synthetic-private-" + "process-output"
    telemetry.setup("agent-history-collect")
    monkeypatch.setattr(collect_git, "GITHUB_OWNERS", ["export"])
    responses = iter(
        [
            subprocess.CompletedProcess([], 0, "[]", marker),
            subprocess.CompletedProcess([], 0, "[]", marker),
            subprocess.CompletedProcess([], 7, marker, marker),
            subprocess.CompletedProcess([], 7, marker, marker),
        ]
    )
    monkeypatch.setattr(collect_git.subprocess, "run", lambda *args, **kwargs: next(responses))
    assert collect_git.github_forks() == set()
    assert collect_git.ci_runs("github.com/export/fixture") == []
    assert collect_git.github_forks() is None
    with pytest.raises(collect_git.CICollectionError):
        collect_git.ci_runs("github.com/export/fixture")
    telemetry.shutdown()
    spans, records, decoded = decode(capture)
    assert [s.name for s in spans].count("github.list_repositories") == 2
    assert [s.name for s in spans].count("github.list_runs") == 2
    assert len(records) == 2
    assert marker not in decoded


def test_periodic_real_index_two_passes(capture, tmp_path, monkeypatch):
    from pathlib import Path

    from opentelemetry import trace

    config = tmp_path / "config.toml"
    config.write_text(f'dsn = "{DSN}"\n')
    with load.connect(DSN) as conn:
        load.apply_schema(conn, force=True)
        conn.commit()
    monkeypatch.setattr(
        cli,
        "Path",
        lambda value: (
            tmp_path / "textfiles"
            if value == "/var/lib/alloy/textfile-agent-history"
            else Path(value)
        ),
    )
    iterations = []

    def sleep(_):
        assert not trace.get_current_span().is_recording()
        iterations.append(telemetry._active)
        if len(iterations) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        cli.main(
            [
                "--config",
                str(config),
                "index",
                "--archive-root",
                str(tmp_path / "empty"),
                "--every",
                "1",
            ]
        )
    assert iterations[0] is iterations[1]
    spans, records, _ = decode(capture)
    passes = [span for span in spans if span.name == "index.pass"]
    assert len(passes) == 2
    assert all(span.end_time_unix_nano > span.start_time_unix_nano for span in passes)
    assert (
        len(
            [
                record
                for record in records
                if record.body.string_value == "worker.pass.completed"
                and record.span_id in {span.span_id for span in passes}
            ]
        )
        == 2
    )


def test_command_failures_are_correlated_without_content(capture, tmp_path):
    marker = "synthetic-private-" + "configuration"
    config = tmp_path / "config.toml"
    config.write_text(f'unknown = "{marker}"\n')
    for command in ("index", "postpass", "embed", "collect-git"):
        assert cli.main(["--config", str(config), command]) == 2
    with pytest.raises(ConfigError):
        collect_git.main(["--config", str(config)])
    spans, records, decoded = decode(capture)
    passes = [span for span in spans if span.name.endswith(".pass")]
    assert len(passes) == 5
    assert all(span.status.code == 2 for span in passes)
    assert all(
        any(
            record.span_id == span.span_id
            and record.trace_id == span.trace_id
            and record.body.string_value == "worker.pass.failed"
            for record in records
        )
        for span in passes
    )
    assert marker not in decoded


def test_postpass_and_embed_step_spans_are_named_without_sql_or_content(
    capture, tmp_path, monkeypatch
):
    from collections import Counter

    marker = "synthetic-private-" + "postpass-content"
    with load.connect(DSN) as conn:
        load.apply_schema(conn, force=True)
        conn.execute(
            "TRUNCATE "
            + ",".join(f"ah.{t}" for t in load.DATA_TABLES)
            + " RESTART IDENTITY CASCADE"
        )
        conn.execute(
            "DELETE FROM ah.meta WHERE key IN ('embedding_model', 'rebuild_in_progress') "
            "OR key LIKE 'embed_tokens_%'"
        )
        conn.execute("DELETE FROM ah.embedding WHERE model = 'fixture'")
        conn.commit()
    source = tmp_path / "source"
    projects = source / "projects" / "fixture"
    projects.mkdir(parents=True)
    records_jsonl = [
        {
            "type": "user",
            "uuid": "u-1",
            "sessionId": "fixture-steps",
            "timestamp": "2026-09-20T10:00:00Z",
            "message": {"role": "user", "content": f"Prompt text carrying {marker} for indexing."},
        },
        {
            "type": "assistant",
            "uuid": "a-1",
            "sessionId": "fixture-steps",
            "timestamp": "2026-09-20T10:00:01Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_err1",
                        "name": "Bash",
                        "input": {"command": "false"},
                    }
                ],
            },
        },
        {
            "type": "user",
            "uuid": "u-2",
            "sessionId": "fixture-steps",
            "timestamp": "2026-09-20T10:00:02Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_err1",
                        "content": f"Exit code 1\nerror: failure detail {marker}",
                        "is_error": True,
                    }
                ],
            },
        },
    ]
    (projects / "fixture-steps.jsonl").write_text(
        "\n".join(json.dumps(item, separators=(",", ":")) for item in records_jsonl) + "\n"
    )
    config = tmp_path / "config.toml"
    config.write_text(f'dsn = "{DSN}"\n[sources]\nclaude-fixture = "{source}"\n')
    base = ["--config", str(config)]

    # Dirty post-pass runs inside index; second call runs a quiet (zero-dirty) post-pass.
    assert cli.main(base + ["index"]) == 0
    with load.connect(DSN) as conn:
        assert any(
            row[0] and marker in row[0]
            for row in conn.execute("SELECT error_excerpt FROM ah.tool_call")
        )
    assert cli.main(base + ["postpass"]) == 0

    class Provider:
        model = "fixture"
        dimensions = 1024
        batch = 64
        usage: ClassVar[dict[str, int]] = {"tokens": 0}

        def embed(self, inputs):
            assert any(marker in text for text in inputs)
            self.usage["tokens"] += len(inputs)
            return [[0.1] * self.dimensions for _ in inputs]

    monkeypatch.setattr(embed, "provider_from_config", lambda _: Provider())
    assert cli.main(base + ["embed"]) == 0

    spans, _records, decoded = decode(capture)

    def int_attrs(span):
        return {
            attr.key: attr.value.int_value
            for attr in span.attributes
            if attr.value.HasField("int_value")
        }

    def subtree(root):
        by_parent: dict[bytes, list] = {}
        for span in spans:
            if span.trace_id == root.trace_id:
                by_parent.setdefault(span.parent_span_id, []).append(span)
        out = []
        stack = list(by_parent.get(root.span_id, ()))
        while stack:
            node = stack.pop()
            out.append(node)
            stack.extend(by_parent.get(node.span_id, ()))
        return out

    postpasses = [s for s in spans if s.name == "postpass.pass"]
    assert len(postpasses) == 2
    index_span = next(s for s in spans if s.name == "index.pass")
    dirty_pass = next(s for s in postpasses if s.parent_span_id == index_span.span_id)
    quiet_pass = next(s for s in postpasses if s.span_id != dirty_pass.span_id)

    common_top = {
        "postpass.dirty_queue",
        "postpass.prepare_errors",
        "postpass.repl_context_backfill",
        "postpass.pi_run_response_enqueue",
        "postpass.loops_prepared_enqueue",
        "postpass.loops_backfill",
        "postpass.loops_retract_relaunches",
        "postpass.link_pi_lineage",
        "postpass.sync_repos",
        "postpass.loops_refresh_live",
        "postpass.loops_refresh_orca_lanes",
        "postpass.task_refs",
        "postpass.session_embeddings",
    }
    dirty_only_top = {
        "postpass.loops_repair_pi_spawns",
        "postpass.link_native_lineage",
        "postpass.link_sessions",
        "postpass.queue_pi_lane_usage_owners",
        "postpass.prepare_rollup",
        "postpass.session_rollup",
        "postpass.loops_run",
        "postpass.guard_codes",
        "postpass.continuations",
        "postpass.sequence_order",
        "postpass.first_prompt",
        "postpass.classify_errors",
        "postpass.orchestration",
        "postpass.orca_ids",
        "postpass.change_feed",
        "postpass.clear_dirty",
    }
    refresh_live_children = {
        "postpass.loops_v3_projections",
        "postpass.loops_run_projections",
        "postpass.loops_lifecycle",
        "postpass.loops_identity",
        "postpass.loops_progress",
        "postpass.loops_state_counts",
    }

    for pass_span, expected_top in (
        (dirty_pass, common_top | dirty_only_top),
        (quiet_pass, common_top),
    ):
        step_spans = [s for s in subtree(pass_span) if s.name.startswith("postpass.")]
        counts = Counter(s.name for s in step_spans)
        expected_all = expected_top | refresh_live_children | {"postpass.loops_trailer_lands"}
        assert counts == {name: 1 for name in expected_all}
        by_name = {s.name: s for s in step_spans}
        assert all(s.kind == 1 for s in step_spans)
        for name in expected_top:
            assert by_name[name].parent_span_id == pass_span.span_id
        for name in refresh_live_children:
            assert by_name[name].parent_span_id == by_name["postpass.loops_refresh_live"].span_id
        assert (
            by_name["postpass.loops_trailer_lands"].parent_span_id
            == by_name["postpass.loops_state_counts"].span_id
        )

    assert int_attrs(dirty_pass).get("dirty_sessions", 0) >= 1
    assert int_attrs(quiet_pass).get("dirty_sessions") == 0

    embed_pass = next(s for s in spans if s.name == "embed.pass")
    candidate_spans = [s for s in subtree(embed_pass) if s.name.startswith("embed.candidates.")]
    assert {s.name for s in candidate_spans} == {
        "embed.candidates.message",
        "embed.candidates.summary",
        "embed.candidates.tool_call",
        "embed.candidates.tool_op",
    }
    assert all(s.parent_span_id == embed_pass.span_id and s.kind == 1 for s in candidate_spans)

    assert marker not in decoded
    for forbidden in (
        "SELECT ",
        "INSERT INTO",
        "UPDATE ",
        "DELETE FROM",
        "ah.session",
        "ah.pi_run_response",
        "ah.tool_call",
        "ah.chunk",
        "dirty_now",
        "error_excerpt",
        "db.statement",
        "db.query.text",
    ):
        assert forbidden not in decoded
    assert all(not s.events and not s.status.message for s in spans)

"""Concurrent git fetch / CI polling, per-step timings, discovery order and deadline cleanup."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from agent_history import collect_git as C

OWNER = "owner@example.com"


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "A",
        "GIT_AUTHOR_EMAIL": OWNER,
        "GIT_COMMITTER_NAME": "A",
        "GIT_COMMITTER_EMAIL": OWNER,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    return res.stdout


def _make_repo(path: Path, remote: str, *, prefix: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "remote", "add", "origin", remote)
    (path / "readme.txt").write_text("hello\n")
    _git(path, "add", "readme.txt")
    _git(path, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "initial")
    if prefix:
        backlog = path / "backlog"
        tasks = backlog / "tasks"
        tasks.mkdir(parents=True)
        (backlog / "config.yml").write_text(f"task_prefix: {prefix}\n")
        (tasks / f"{prefix.lower()}-1 - First.md").write_text(
            f"---\nid: {prefix}-1\ntitle: First\nstatus: To Do\n---\n"
        )
        _git(path, "add", "-A")
        _git(path, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "add task")
    return path


def _write_config(tmp_path: Path, repos: list[Path], owners: list[str]) -> Path:
    cfg = tmp_path / "config.toml"
    repos_toml = ", ".join(json.dumps(str(r)) for r in repos)
    owners_toml = ", ".join(json.dumps(o) for o in owners)
    cfg.write_text(
        f"[identities]\ngit_owners = [{owners_toml}]\n"
        f"[git]\nrepos = [{repos_toml}]\n"
        f'[collector]\nhomes = {{}}\nlock_file = "{tmp_path / "collect.lock"}"\n'
    )
    return cfg


def test_summary_json_reports_per_step_seconds(tmp_path, monkeypatch, capsys):
    repo = _make_repo(tmp_path / "widget", "https://github.com/example-org/widget.git", prefix="EX")
    cfg = _write_config(tmp_path, [repo], ["github.com/example-org"])
    real_outbound = C._outbound_run

    def fake_outbound(name, argv, **kwargs):
        if name == "git.fetch":
            time.sleep(0.05)
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if name == "github.list_runs":
            time.sleep(0.05)
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        return real_outbound(name, argv, **kwargs)

    monkeypatch.setattr(C, "github_forks", set)
    monkeypatch.setattr(C, "_outbound_run", fake_outbound)

    rc = C.main(["--dry-run", "--config", str(cfg)])
    assert rc == 0

    summary = json.loads(capsys.readouterr().out)
    assert "step_s" in summary
    step_s = summary["step_s"]
    assert set(step_s) == {"fetch", "git_log", "ci_query", "backlog", "off_branch"}
    assert all(isinstance(v, (int, float)) and v >= 0 for v in step_s.values())
    assert step_s["fetch"] >= 0.04
    assert step_s["ci_query"] >= 0.04


def test_collect_skips_ci_only_for_retired_repo(tmp_path, monkeypatch, capsys):
    from agent_history.cli import main

    retired = _make_repo(tmp_path / "old", "https://github.com/example-org/old-widget.git")
    unlisted = _make_repo(tmp_path / "new", "https://github.com/example-org/new-widget.git")
    cfg = _write_config(tmp_path, [retired, unlisted], ["github.com/example-org"])
    cfg.write_text(
        cfg.read_text().replace(
            "[git]\n", '[git]\nci_retired = ["GitHub.com/Example-Org/Old-Widget"]\n'
        )
    )
    ci_calls: list[str] = []

    def fake_outbound(name, argv, **kwargs):
        if argv[:3] == ["gh", "repo", "list"]:
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        if argv[:3] == ["gh", "run", "list"]:
            ci_calls.append(argv[argv.index("-R") + 1])
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 404: Not Found")
        assert name == "git.fetch", argv
        return subprocess.CompletedProcess(argv, 1, b"", b"")

    monkeypatch.setattr(C, "_outbound_run", fake_outbound)

    assert main(["--config", str(cfg), "collect", "--dry-run"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["repos"] == 2
    assert summary["tables"]["git_commit"]["rows"] == 2
    assert sorted(ci_calls) == ["example-org/new-widget"]
    assert summary["errors"] == [
        {
            "repo": "github.com/example-org/new-widget",
            "step": "ci_run",
            "error": "CICollectionError",
            "reason": "http_404",
            "exit": 1,
        }
    ]


def test_fetch_and_ci_calls_overlap_up_to_pool_limit(tmp_path, monkeypatch):
    repos = [
        _make_repo(tmp_path / f"repo{i}", f"https://github.com/example-org/repo{i}.git")
        for i in range(8)
    ]
    monkeypatch.setattr(C, "ALLOWED_OWNERS", {("github.com", "example-org")})
    monkeypatch.setattr(C, "ALLOWED_REPOS", set())
    monkeypatch.setattr(C, "GITHUB_OWNERS", ["example-org"])
    monkeypatch.setattr(C, "repo_roots", lambda: repos)
    monkeypatch.setattr(C, "github_forks", set)

    lock = threading.Lock()
    state = {
        "fetch": 0,
        "ci": 0,
        "total": 0,
        "max_fetch": 0,
        "max_ci": 0,
        "max_total": 0,
    }

    def fake_outbound(name, argv, **kwargs):
        kind = "fetch" if name == "git.fetch" else "ci" if name == "github.list_runs" else None
        if kind is None:
            return subprocess.CompletedProcess(argv, 0, "", "")
        with lock:
            state[kind] += 1
            state["total"] += 1
            state[f"max_{kind}"] = max(state[f"max_{kind}"], state[kind])
            state["max_total"] = max(state["max_total"], state["total"])
        try:
            time.sleep(0.12)
        finally:
            with lock:
                state[kind] -= 1
                state["total"] -= 1
        return subprocess.CompletedProcess(
            argv, 0, b"" if kind == "fetch" else "[]", b"" if kind == "fetch" else ""
        )

    monkeypatch.setattr(C, "_outbound_run", fake_outbound)

    collector = C.Collector(None, True, time.monotonic() + 30)
    collector.repositories()

    assert collector.repos == 8
    assert collector.errors == []
    assert 2 <= state["max_fetch"] <= 6
    assert 2 <= state["max_ci"] <= 6
    assert 2 <= state["max_total"] <= 6


def test_pool_preserves_discovery_order_skipped_and_errors_with_out_of_order_fetches(
    tmp_path, monkeypatch
):
    alpha = _make_repo(tmp_path / "alpha", "https://github.com/example-org/alpha.git", prefix="EX")
    alpha_dup = _make_repo(
        tmp_path / "alpha-dup", "https://github.com/example-org/alpha.git", prefix="EX"
    )
    beta = _make_repo(tmp_path / "beta", "https://github.com/example-org/beta.git", prefix="EX")
    gamma = _make_repo(tmp_path / "gamma", "https://github.com/example-org/gamma.git", prefix="GM")
    other = _make_repo(tmp_path / "other", "https://github.com/someone-else/other.git")
    forked = _make_repo(tmp_path / "forked", "https://github.com/example-org/forked.git")
    linked = tmp_path / "linked"
    _git(gamma, "worktree", "add", "-q", str(linked), "-b", "side")

    repos = [alpha, alpha_dup, beta, gamma, other, forked, linked]
    monkeypatch.setattr(C, "ALLOWED_OWNERS", {("github.com", "example-org")})
    monkeypatch.setattr(C, "ALLOWED_REPOS", set())
    monkeypatch.setattr(C, "GITHUB_OWNERS", ["example-org"])
    monkeypatch.setattr(C, "repo_roots", lambda: repos)
    monkeypatch.setattr(C, "github_forks", lambda: {"github.com/example-org/forked"})

    ci_calls: list[str] = []
    ci_lock = threading.Lock()

    def fake_outbound(name, argv, **kwargs):
        if name == "git.fetch":
            # Make alpha finish slower than alpha-dup, beta, and gamma to test discovery order.
            if str(alpha) in argv and str(alpha_dup) not in argv:
                time.sleep(0.12)
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if name == "github.list_runs":
            owner_name = argv[argv.index("-R") + 1]
            with ci_lock:
                ci_calls.append(owner_name)
            if owner_name == "example-org/beta":
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 404: Not Found")
            return subprocess.CompletedProcess(
                argv,
                0,
                '[{"databaseId":1,"headSha":"abc","workflowName":"ci","event":"push",'
                '"status":"completed","conclusion":"success","attempt":1,'
                '"createdAt":"2026-01-01T00:00:00Z","updatedAt":"2026-01-01T00:00:01Z"}]',
                "",
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(C, "_outbound_run", fake_outbound)

    collector = C.Collector(None, True, time.monotonic() + 30)
    collector.repositories()

    assert collector.repos == 3
    assert sorted(ci_calls) == ["example-org/alpha", "example-org/beta", "example-org/gamma"]
    assert collector.skipped == [
        {"repo": "alpha-dup", "reason": "duplicate_slug"},
        {"repo": "github.com/example-org/beta", "reason": "prefix_conflict:EX"},
        {"repo": "other", "reason": "not_allowlisted"},
        {"repo": "forked", "reason": "fork"},
        {"repo": "linked", "reason": "worktree"},
    ]
    assert collector.errors == [
        {
            "repo": "github.com/example-org/beta",
            "step": "ci_run",
            "error": "CICollectionError",
            "reason": "http_404",
            "exit": 1,
        }
    ]


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    ps = subprocess.run(
        ["ps", "-p", str(pid), "-o", "stat="],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    stat_val = ps.stdout.strip()
    return bool(stat_val) and not stat_val.startswith("Z")


def test_deadline_stops_run_and_leaves_no_running_subprocess(tmp_path, monkeypatch, capsys):
    repo = _make_repo(tmp_path / "widget", "ssh://git@github.com/example-org/widget.git")
    cfg = _write_config(tmp_path, [repo], ["github.com/example-org"])
    pid_file = tmp_path / "pids.txt"
    ssh_helper = tmp_path / "slow_ssh.py"
    ssh_helper.write_text(
        f"""#!{sys.executable}
import os, subprocess, sys, time
child = subprocess.Popen([{sys.executable!r}, "-c", "import time; time.sleep(10)"])
with open({str(pid_file)!r}, "a") as fh:
    fh.write(f"{{os.getppid()}}\\n{{os.getpid()}}\\n{{child.pid}}\\n")
    fh.flush()
time.sleep(6)
"""
    )
    ssh_helper.chmod(ssh_helper.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(C, "RUNTIME_LIMIT_S", 1)
    monkeypatch.setattr(C, "github_forks", set)
    monkeypatch.setattr(C, "GIT_ENV", {**C.GIT_ENV, "GIT_SSH_COMMAND": str(ssh_helper)})

    started = time.monotonic()
    rc = C.main(["--dry-run", "--config", str(cfg)])
    elapsed = time.monotonic() - started

    assert rc == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["ok"] is False
    assert summary["error"] == "deadline"
    assert elapsed < 3.0

    recorded = [int(line) for line in pid_file.read_text().splitlines() if line.strip()]
    assert len(recorded) == 3
    for pid in recorded:
        assert not _pid_alive(pid), f"subprocess {pid} survived deadline"


def test_pool_workers_propagate_caller_tracing_context(tmp_path, monkeypatch):
    import pytest

    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from agent_history import telemetry

    repo = _make_repo(tmp_path / "widget", "https://github.com/example-org/widget.git")
    monkeypatch.setattr(C, "ALLOWED_OWNERS", {("github.com", "example-org")})
    monkeypatch.setattr(C, "ALLOWED_REPOS", set())
    monkeypatch.setattr(C, "GITHUB_OWNERS", ["example-org"])
    monkeypatch.setattr(C, "repo_roots", lambda: [repo])
    monkeypatch.setattr(C, "github_forks", set)

    real_run = subprocess.run

    def fake_run(argv, **kwargs):
        if "fetch" in argv:
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        if argv[:3] == ["gh", "run", "list"]:
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 500: Internal Server Error")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(C.subprocess, "run", fake_run)

    span_exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider(shutdown_on_exit=False)
    tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))

    log_exporter = InMemoryLogRecordExporter()
    logger_provider = LoggerProvider(shutdown_on_exit=False)
    logger_provider.add_log_record_processor(SimpleLogRecordProcessor(log_exporter))

    telemetry.shutdown()
    telemetry._active = telemetry.Telemetry(
        "agent-history-collect",
        [tracer_provider, logger_provider],
        trace=tracer_provider.get_tracer("agent_history"),
        logger=logger_provider.get_logger("agent_history"),
    )
    try:
        collector = C.Collector(None, True, time.monotonic() + 30)
        with telemetry.pass_span("collect.pass") as pass_result:
            root_ctx = pass_result.span.get_span_context()
            collector.repositories()
    finally:
        telemetry.shutdown()

    spans = span_exporter.get_finished_spans()
    worker_spans = [s for s in spans if s.name in {"git.fetch", "github.list_runs"}]
    assert {s.name for s in worker_spans} == {"git.fetch", "github.list_runs"}
    for span in worker_spans:
        assert span.context is not None
        assert span.context.trace_id == root_ctx.trace_id
        assert span.parent is not None
        assert span.parent.span_id == root_ctx.span_id

    git_read_spans = [s for s in spans if s.name == "git.read"]
    assert git_read_spans
    for span in git_read_spans:
        assert span.context is not None
        assert span.context.trace_id == root_ctx.trace_id
        assert span.parent is not None
        assert span.parent.span_id == root_ctx.span_id

    ci_span = next(s for s in worker_spans if s.name == "github.list_runs")
    ci_logs = [
        r.log_record
        for r in log_exporter.get_finished_logs()
        if r.log_record.body == "outbound.call.failed"
    ]
    assert len(ci_logs) == 1
    assert ci_logs[0].trace_id == root_ctx.trace_id
    assert ci_logs[0].span_id == ci_span.context.span_id


def test_sigterm_ignoring_descendant_is_killed_after_leader_exits(tmp_path, monkeypatch, capsys):
    import pytest

    descendant_code = (
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(10)"
    )

    # 1. Timeout path: leader exits on SIGTERM while a descendant ignores SIGTERM (both kept-open and closed pipes).
    for close_pipes in (False, True):
        pid_file = tmp_path / f"timeout-pids-{int(close_pipes)}.txt"
        leader_script = tmp_path / f"leader-{int(close_pipes)}.py"
        stdio = (
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"
            if close_pipes
            else ""
        )
        leader_script.write_text(
            f"""import os, subprocess, sys, time
child = subprocess.Popen([{sys.executable!r}, "-c", {descendant_code!r}], {stdio})
with open({str(pid_file)!r}, "w") as fh:
    fh.write(f"{{os.getpid()}}\\n{{child.pid}}\\n")
    fh.flush()
time.sleep(10)
"""
        )
        with pytest.raises(subprocess.TimeoutExpired):
            C._run_subprocess(
                [sys.executable, str(leader_script)], capture_output=True, timeout=0.2
            )
        pids = [int(line) for line in pid_file.read_text().splitlines() if line.strip()]
        assert len(pids) == 2
        for pid in pids:
            assert not _pid_alive(pid), f"timeout descendant {pid} survived leader exit"

    # 2. Deadline cancellation path: GIT_SSH_COMMAND leader exits on SIGTERM while descendant ignores SIGTERM.
    repo = _make_repo(tmp_path / "widget", "ssh://github.com/example-org/widget.git")
    cfg = _write_config(tmp_path, [repo], ["github.com/example-org"])
    dl_pids = tmp_path / "deadline-pids.txt"
    ssh_helper = tmp_path / "ssh_sigterm_leader.py"
    ssh_helper.write_text(
        f"""#!{sys.executable}
import os, subprocess, sys, time
child = subprocess.Popen(
    [{sys.executable!r}, "-c", {descendant_code!r}],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
with open({str(dl_pids)!r}, "w") as fh:
    fh.write(f"{{os.getppid()}}\\n{{os.getpid()}}\\n{{child.pid}}\\n")
    fh.flush()
time.sleep(10)
"""
    )
    ssh_helper.chmod(ssh_helper.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(C, "RUNTIME_LIMIT_S", 1)
    monkeypatch.setattr(C, "github_forks", set)
    monkeypatch.setattr(C, "GIT_ENV", {**C.GIT_ENV, "GIT_SSH_COMMAND": str(ssh_helper)})

    started = time.monotonic()
    rc = C.main(["--dry-run", "--config", str(cfg)])
    elapsed = time.monotonic() - started

    assert rc == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["ok"] is False
    assert summary["error"] == "deadline"
    assert elapsed < 3.0

    recorded = [int(line) for line in dl_pids.read_text().splitlines() if line.strip()]
    assert len(recorded) == 3
    for pid in recorded:
        assert not _pid_alive(pid), f"deadline descendant {pid} survived leader exit"

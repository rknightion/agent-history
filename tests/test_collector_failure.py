"""A failed Actions query is a collection failure, never a CI observation."""

import json
import os
import subprocess
import time
from contextlib import nullcontext

import pytest

from agent_history import cli, collect_receipts, config
from agent_history import collect_git as C
from agent_history.metrics import checkout as checkout_metrics


@pytest.mark.parametrize(
    "slug", [None, "", "local/repo", "example.com/operator", "example.com/operator/repo/extra"]
)
def test_malformed_slugs_are_not_allowlisted(slug, monkeypatch):
    monkeypatch.setattr(C, "ALLOWED_OWNERS", {("example.com", "operator")})
    assert C.allowlisted(slug) is False


OWNERS = {("github.com", "example-org"), ("git.example.net", "team")}
# Userinfo with a password is assembled at run time so no scanner sees a credential-shaped literal.
WITH_PASSWORD = "https://" + "user" + ":" + "synthetic" + "@github.com/example-org/widget.git"
ENCODED_PASSWORD = "https://" + "user" + ":" + "synth%40etic" + "@github.com/example-org/widget.git"
SSH_FAMILY = ("ssh", "git+ssh", "ssh+git")
# git percent-decodes an ssh-family or git:// URL before it splits host from path, and takes a
# leading [...] as the host: each of these userinfo values makes git dial example.net.
DECODED_ELSEWHERE = (
    "git%40example.net%2fx",
    "example.net%2fx",
    "[example.net]",
    "[example.net]:22",
)


@pytest.mark.parametrize(
    "remote, slug",
    [
        ("https://github.com/example-org/widget", "github.com/example-org/widget"),
        ("https://GitHub.com/Example-Org/Widget.git", "github.com/example-org/widget"),
        ("https://github.com/example-org/widget.git/", "github.com/example-org/widget"),
        ("https://github.com/example-org/.github", "github.com/example-org/.github"),
        (WITH_PASSWORD, "github.com/example-org/widget"),
        ("http://git.example.net:3000/team/tools", "git.example.net/team/tools"),
        ("ssh://git@github.com/example-org/widget.git", "github.com/example-org/widget"),
        ("ssh://git@git.example.net:2222/team/tools.git", "git.example.net/team/tools"),
        ("git@github.com:example-org/widget.git", "github.com/example-org/widget"),
        ("github.com:example-org/widget", "github.com/example-org/widget"),
        ("git@github.com:example-org/widget.git\n", "github.com/example-org/widget"),
        (ENCODED_PASSWORD, "github.com/example-org/widget"),
        *(
            (f"{scheme}://git@github.com/example-org/widget.git", "github.com/example-org/widget")
            for scheme in SSH_FAMILY
        ),
        ("git://git.example.net/team/tools.git", "git.example.net/team/tools"),
        ("git://git.example.net:9418/team/tools", "git.example.net/team/tools"),
    ],
)
def test_owner_remote_of_each_url_form_is_accepted(remote, slug, monkeypatch):
    monkeypatch.setattr(C, "ALLOWED_OWNERS", OWNERS)
    assert C.repo_slug(remote) == slug
    assert C.allowlisted(C.repo_slug(remote)) is True


@pytest.mark.parametrize(
    "remote",
    [
        # look-alike host
        "https://github.com.example.net/example-org/widget",
        "https://notgithub.com/example-org/widget",
        "ssh://git@github.com.example.net/example-org/widget",
        "git@github.com.example.net:example-org/widget",
        "git@"
        + "notgithub.com:example-org/widget",  # assembled: the literal has the shape of an email address
        "https://github.com./example-org/widget",
        # look-alike path
        "https://example.net/github.com/example-org/widget",
        "ssh://git@example.net/github.com/example-org/widget",
        "example.net:github.com/example-org/widget",
        # userinfo trick: the host is what follows the userinfo
        "https://github.com@example.net/example-org/widget",
        "https://github.com:443@example.net/example-org/widget",
        "ssh://github.com@example.net/example-org/widget",
        "github.com@example.net:example-org/widget",
        # authority confusion: a client ends the authority at '#', '?' or a backslash
        "https://example.net#@github.com/example-org/widget",
        "https://example.net?@github.com/example-org/widget",
        "https://example.net\\@github.com/example-org/widget",
        "https://example.net/@github.com/example-org/widget",
        "https://a@example.net@github.com/example-org/widget",
        "a@example.net@github.com:example-org/widget",
        # transport confusion: git dials the host inside the userinfo, not the one after the '@'
        *(
            f"{scheme}://{userinfo}@github.com/example-org/widget{suffix}"
            for scheme in (*SSH_FAMILY, "git")
            for userinfo in DECODED_ELSEWHERE
            for suffix in ("", ".git")
        ),
        *(f"{scheme}://user:word@github.com/example-org/widget" for scheme in SSH_FAMILY),
        # git:// carries no userinfo: git would look up the whole 'x@github.com' as a host name
        "git://" + "x" + "@github.com/example-org/widget",
        # http(s) userinfo is user[:password] in URL characters, never a bracketed host
        "https://[example.net]@github.com/example-org/widget",
        "http://[example.net]@github.com/example-org/widget",
        # not a network remote, or not exactly host/owner/name
        "file://github.com/example-org/widget",
        "ftp://github.com/example-org/widget",
        "https://github.com/example-org/widget?ref=x",
        "https://github.com/example-org/widget#x",
        "https://github.com/example-org/..",
        "https://github.com/example-org/widget/extra",
        "https://github.com//example-org/widget",
        "https://github.com/example-org%2Fwidget/x",
        "https://github.com/example-org/wid get",
        "https://github.com:port/example-org/widget",
        "git@github.com:/example-org/widget",
        # a different owner on the right host
        "https://github.com/other-org/widget",
        "git@github.com:example-org-evil/widget",
    ],
)
def test_lookalike_remote_is_rejected(remote, monkeypatch):
    monkeypatch.setattr(C, "ALLOWED_OWNERS", OWNERS)
    assert C.allowlisted(C.repo_slug(remote)) is False


def test_non_ascii_owner_is_not_folded_onto_an_allowlisted_one(monkeypatch):
    monkeypatch.setattr(C, "ALLOWED_OWNERS", {("github.com", "kit")})
    assert C.allowlisted(C.repo_slug("https://github.com/kit/widget")) is True
    # U+212A KELVIN SIGN lower-cases to an ASCII k; the forge would see a different owner.
    assert C.repo_slug("https://github.com/\u212ait/widget") is None
    assert C.repo_slug("git@github.com:\u212ait/widget") is None


def checkout(path, remote):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    identity = [
        "-c",
        "user.name=A",
        "-c",
        "user.email=owner@example.com",
        "-c",
        "commit.gpgsign=false",
    ]
    path.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["remote", "add", "origin", remote],
        [*identity, "commit", "-q", "--allow-empty", "-m", "first"],
    ):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, env=env)
    return path


@pytest.fixture
def offline(monkeypatch):
    """Owner allowlist in place, and no network: `git fetch` fails at once, as it does offline."""
    monkeypatch.setattr(C, "ALLOWED_OWNERS", OWNERS)
    real = subprocess.run

    def run(argv, **kwargs):
        if "fetch" in argv:
            return subprocess.CompletedProcess(argv, 128, b"", b"")
        return real(argv, **kwargs)

    monkeypatch.setattr(C.subprocess, "run", run)


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/example-org/widget.git",
        "ssh://git@github.com/example-org/widget.git",
        "git@github.com:example-org/widget.git",
    ],
)
def test_repository_with_owner_remote_is_collected(tmp_path, offline, remote):
    info, reason = C.classify_repo(checkout(tmp_path / "widget", remote), set())
    assert reason is None and info is not None
    assert (info["slug"], info["branch"]) == ("github.com/example-org/widget", "main")


@pytest.mark.parametrize(
    "remote, reason",
    [
        ("https://github.com.example.net/example-org/widget", "not_allowlisted"),
        ("https://notgithub.com/example-org/widget", "not_allowlisted"),
        ("https://github.com@example.net/example-org/widget", "not_allowlisted"),
        ("https://example.net/github.com/example-org/widget", "no_origin"),
        ("https://example.net#@github.com/example-org/widget", "no_origin"),
        ("file://github.com/example-org/widget", "no_origin"),
        ("ssh://git%40example.net%2fx@github.com/example-org/widget", "no_origin"),
        ("ssh://[example.net]@github.com/example-org/widget.git", "no_origin"),
    ],
)
def test_repository_with_lookalike_remote_is_skipped(tmp_path, offline, remote, reason):
    assert C.classify_repo(checkout(tmp_path / "widget", remote), set()) == (None, reason)


def test_fork_and_worktree_rules_are_unchanged(tmp_path, offline):
    github = checkout(tmp_path / "widget", "git@github.com:example-org/widget.git")
    assert C.classify_repo(github, {"github.com/example-org/widget"}) == (None, "fork")
    assert C.classify_repo(github, None) == (None, "fork_status_unknown")
    # Fork status is a GitHub question: another allowlisted host is collected without it.
    other = checkout(tmp_path / "tools", "ssh://git@git.example.net:2222/team/tools.git")
    info, reason = C.classify_repo(other, None)
    assert reason is None and info is not None and info["slug"] == "git.example.net/team/tools"
    subprocess.run(
        ["git", "-C", str(github), "worktree", "add", "-q", str(tmp_path / "linked"), "-b", "side"],
        check=True,
        capture_output=True,
    )
    assert C.classify_repo(tmp_path / "linked", set()) == (None, "worktree")
    assert C.classify_repo(tmp_path, set()) == (None, "not_git")


def test_repository_probe_timeout_is_skipped_without_stopping_collection(tmp_path, monkeypatch):
    repo = tmp_path / "slow"
    (repo / ".git").mkdir(parents=True)
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").touch()

    def timed_out(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(C, "repo_roots", lambda: [repo, tmp_path / "missing", linked])
    monkeypatch.setattr(C, "github_forks", set)
    monkeypatch.setattr(C.subprocess, "run", timed_out)
    collector = C.Collector(None, True, time.monotonic() + 30)
    collector.repositories()
    assert collector.skipped == [
        {"repo": "slow", "reason": "git_error"},
        {"repo": "linked", "reason": "worktree"},
    ]
    assert collector.repos == 0 and collector.errors == []


class Connection:
    def rollback(self):
        pass


@pytest.mark.parametrize("connection", [Connection(), None])
def test_actions_failure_is_attributable_and_does_not_stop_other_repositories(
    monkeypatch, connection
):
    bad = "github.com/example/missing"
    good = "github.com/example/available"
    writes = []
    collector = C.Collector(connection, True, time.monotonic() + 30)
    monkeypatch.setattr(C, "git_commits", lambda *a: [])
    monkeypatch.setattr(collector, "_git_commit_files", lambda *a: None)
    monkeypatch.setattr(collector, "_backlog", lambda *a: None)
    monkeypatch.setattr(
        collector, "write", lambda table, cols, keys, rows, *a: writes.append((table, rows))
    )

    def run(argv, **kwargs):
        if "example/missing" in argv:
            return subprocess.CompletedProcess(
                argv, 1, "", "HTTP 404: Not Found (private request details)"
            )
        return subprocess.CompletedProcess(
            argv,
            0,
            '[{"databaseId":7,"headSha":"abc","workflowName":"test","status":"completed",'
            '"conclusion":"success","createdAt":"2026-01-01T00:00:00Z"}]',
            "",
        )

    monkeypatch.setattr(C.subprocess, "run", run)
    for slug in (bad, good):
        collector.one_repo({"slug": slug}, {})
    assert collector.errors == [
        {
            "repo": bad,
            "step": "ci_run",
            "error": "CICollectionError",
            "reason": "http_404",
            "exit": 1,
        }
    ]
    ci = [rows for table, rows in writes if table == "ci_run"]
    assert len(ci) == 1
    assert ci[0][0]["repo_slug"] == good
    assert ci[0][0]["conclusion"] == "success"


class OpaqueCollectorError(Exception):
    """An unrelated edge error whose details must not be rendered."""


def fail_opaque(*args, **kwargs):
    raise OpaqueCollectorError("synthetic details must stay out of diagnostics")


def test_opaque_repo_step_errors_roll_back_before_continuing(monkeypatch, tmp_path):
    import threading

    roots = [tmp_path / name for name in ("broken", "healthy")]
    bad, good = (f"github.com/example/{root.name}" for root in roots)
    steps = ("git_commit", "git_commit_file", "ci_run", "backlog")
    events = []
    event_lock = threading.Lock()
    main_thread = threading.current_thread()
    conn = Connection()
    collector = C.Collector(conn, True, time.monotonic() + 30)

    def rollback():
        assert threading.current_thread() is main_thread
        with event_lock:
            events.append(("rollback", len(collector.errors)))

    def step(slug, name):
        with event_lock:
            events.append((slug, name))
        if slug == bad:
            fail_opaque()
        return []

    monkeypatch.setattr(conn, "rollback", rollback)
    monkeypatch.setattr(C, "repo_roots", lambda: roots)
    monkeypatch.setattr(C, "github_forks", set)
    monkeypatch.setattr(
        C, "classify_repo", lambda repo, forks: ({"slug": f"github.com/example/{repo.name}"}, None)
    )
    monkeypatch.setattr(C, "git_commits", lambda info, days: step(info["slug"], "git_commit"))
    monkeypatch.setattr(
        collector, "_git_commit_files", lambda info, days: step(info["slug"], "git_commit_file")
    )
    monkeypatch.setattr(C, "ci_runs", lambda slug: step(slug, "ci_run"))
    monkeypatch.setattr(collector, "_backlog", lambda info, prefixes: step(info["slug"], "backlog"))

    collector.repositories()

    assert collector.repos == 2
    assert collector.counts == {"git_commit": {"rows": 0}, "ci_run": {"rows": 0}}
    assert collector.errors == [
        {"repo": bad, "step": name, "error": "OpaqueCollectorError"} for name in steps
    ]
    assert [e for e in events if e[1] != "ci_run"] == [
        (bad, "git_commit"),
        ("rollback", 0),
        (bad, "git_commit_file"),
        ("rollback", 1),
        ("rollback", 2),
        (bad, "backlog"),
        ("rollback", 3),
        (good, "git_commit"),
        (good, "git_commit_file"),
        (good, "backlog"),
    ]
    assert {(bad, "ci_run"), (good, "ci_run")} <= set(events)


def test_opaque_home_errors_skip_failed_snapshot_and_continue(monkeypatch, tmp_path):
    read_bad, write_bad, good = (
        tmp_path / name for name in (".claude-read", ".claude-write", ".claude-good")
    )
    homes = tuple(map(str, (read_bad, write_bad, good)))
    for path in (read_bad, write_bad, good):
        path.mkdir()
    events = []
    conn = Connection()
    collector = C.Collector(conn, True, time.monotonic() + 30)

    def rollback():
        events.append(("rollback", len(collector.errors)))

    def features(home):
        if home == read_bad:
            fail_opaque()
        return [{"name": "synthetic-feature"}]

    def snapshot(machine, home, rows):
        events.append(("snapshot", home))
        if home == str(write_bad):
            fail_opaque()
        assert rows == [
            {
                "name": "synthetic-feature",
                "machine": "fixture",
                "home": home,
                "namespace": "fixture",
            }
        ]

    def write(table, cols, keys, rows):
        home = rows[0]["home"]
        events.append((table, home))
        if home == str(write_bad):
            fail_opaque()

    monkeypatch.setattr(conn, "rollback", rollback)
    monkeypatch.setattr(C, "HOMES", homes)
    monkeypatch.setattr(C, "HOME_NAMESPACES", dict.fromkeys(homes, "fixture"))
    monkeypatch.setattr(C, "features", features)
    monkeypatch.setattr(collector, "snapshot", snapshot)
    monkeypatch.setattr(C, "permission_rows", lambda home: [{"line_hash": "synthetic"}])
    monkeypatch.setattr(collector, "write", write)

    collector.homes("fixture", "fixture")

    assert collector.errors == [
        {"home": str(read_bad), "step": "installed_feature", "error": "OpaqueCollectorError"},
        {"home": str(write_bad), "step": "installed_feature", "error": "OpaqueCollectorError"},
        {"home": str(write_bad), "step": "permission_log", "error": "OpaqueCollectorError"},
    ]
    assert events == [
        ("permission_log", str(read_bad)),
        ("snapshot", str(write_bad)),
        ("rollback", 1),
        ("permission_log", str(write_bad)),
        ("rollback", 2),
        ("snapshot", str(good)),
        ("permission_log", str(good)),
    ]


@pytest.mark.parametrize("fatal", [False, True])
def test_opaque_observation_and_run_failures_have_bounded_summaries(
    monkeypatch, tmp_path, capsys, fatal
):
    closed = []

    class RunConnection:
        def close(self):
            closed.append(True)

    monkeypatch.setattr(config, "load_config", lambda path: config.Config())
    monkeypatch.setattr(C, "configure", lambda settings: None)
    monkeypatch.setattr(C, "LOCK_FILE", tmp_path / "collect.lock")
    monkeypatch.setattr(C, "MACHINE", "fixture")
    monkeypatch.setattr(C, "machine_name", lambda: ("fixture", "fixture"))
    monkeypatch.setattr(C, "_collector_alarm", nullcontext)
    monkeypatch.setattr(C, "connect", lambda *args: RunConnection())
    monkeypatch.setattr(checkout_metrics, "collect", fail_opaque)
    monkeypatch.setattr(collect_receipts, "collect", fail_opaque if fatal else lambda *args: None)
    monkeypatch.setattr(C, "repo_roots", list)
    monkeypatch.setattr(C, "github_forks", set)
    monkeypatch.setattr(C, "HOMES", ())

    assert C.main([]) == int(fatal)

    output = capsys.readouterr()
    assert output.err == ""
    assert len(output.out.splitlines()) == 1
    summary = json.loads(output.out)
    assert isinstance(summary.pop("duration_s"), (float, int))
    assert summary.pop("ts")
    expected = {
        "ok": not fatal,
        "machine": "fixture",
        "dry_run": False,
        "loop_checkout_observation": "unavailable",
        "warnings": [],
        "step_s": {
            "fetch": 0.0,
            "git_log": 0.0,
            "ci_query": 0.0,
            "backlog": 0.0,
            "off_branch": 0.0,
        },
    }
    if fatal:
        expected.update(error="OpaqueCollectorError")
    else:
        expected.update(
            repos=0,
            tables={},
            skipped=[],
            errors=[{"step": "loop_checkout", "error": "OpaqueCollectorError"}],
        )
    assert summary == expected
    assert closed == [True]


def test_opaque_failure_before_run_summary_has_one_safe_console_line(monkeypatch, capsys):
    monkeypatch.setattr(config, "load_config", fail_opaque)
    monkeypatch.setattr(cli, "bound_diagnostics", lambda: None)

    assert C.run([]) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "agent-history: collect failed (error: OpaqueCollectorError)\n"

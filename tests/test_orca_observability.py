"""Unit tests for workspace/worktree discovery, fanout root rules and Orca run grouping."""

from __future__ import annotations

import json
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from agent_history import collect_git, collect_loop_metadata, collect_receipts, structure
from agent_history.config import ConfigError, parse_config
from agent_history.loop_identity_run import closeout_write, project
from agent_history.loop_identity_v3 import TOOLS_SQL
from agent_history.model import FileContext, LinePos, MessageRow
from agent_history.parse_antigravity import AntigravityParser


def _init_git(path: Path, remote: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Dev"], check=True)
    (path / "README.md").write_text("example\n")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True)
    if remote:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path


def _write_v5_run(checkout: Path, run: str = "run-20261208-1") -> tuple[Path, Path]:
    folder = checkout / "codex" / run
    folder.mkdir(parents=True, exist_ok=True)
    authority = folder / "AUTHORITY.md"
    closeout = folder / "CLOSEOUT.md"
    authority.write_text(f"# Authority: widget {run}\nprotocol: v5\n\nScope.\n")
    closeout.write_text(
        f"# Closeout: widget {run}\nprotocol: v5\n\n## Landed\n- #101 Change\n\n## Parked\n- #102 Deferred\n"
    )
    return authority, closeout


def test_config_parses_and_validates_collector_workspace_roots(tmp_path):
    cfg = parse_config({"collector": {"workspace_roots": [str(tmp_path / "ws"), "~/alt-ws"]}})
    assert cfg.collector.workspace_roots == [
        tmp_path / "ws",
        Path("~/alt-ws").expanduser(),
    ]
    for bad in ("not-a-list", [""], [123], ["   "]):
        with pytest.raises(ConfigError) as exc:
            parse_config({"collector": {"workspace_roots": bad}})
        assert exc.value.key == "collector.workspace_roots"


def test_workspace_roots_discovers_worktrees_and_clones_for_metadata_only(tmp_path, monkeypatch):
    # Main repo (not directly under workspace_roots), plus a linked worktree under workspace_roots
    # at depth 2, a full clone under workspace_roots at depth 2 (under a dot-named parent),
    # a non-allowlisted clone at depth 2, and a depth-3 checkout that must stay out of scope.
    main_repo = _init_git(
        tmp_path / "repos" / "widget", "https://github.com/example-org/widget.git"
    )
    workspaces = tmp_path / "workspaces"
    linked_wt = workspaces / "widget" / "wt-feature"
    linked_wt.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", "feature", str(linked_wt)],
        check=True,
    )
    _write_v5_run(linked_wt, "run-20261208-1")

    full_clone = _init_git(
        workspaces / ".agents" / "wt-clone",
        "https://github.com/example-org/agent-config.git",
    )
    _write_v5_run(full_clone, "run-20261208-2")

    unlisted = _init_git(
        workspaces / "other" / "wt-unlisted",
        "https://github.com/untrusted-org/other.git",
    )
    _write_v5_run(unlisted, "run-20261208-3")

    too_deep = _init_git(
        workspaces / "a" / "b" / "c",
        "https://github.com/example-org/deep.git",
    )
    _write_v5_run(too_deep, "run-20261208-4")

    # Linked worktree outside workspace_roots, discovered via `git worktree list --porcelain`.
    external_wt = tmp_path / "external-wt"
    subprocess.run(
        ["git", "-C", str(main_repo), "worktree", "add", "-q", "-b", "external", str(external_wt)],
        check=True,
    )
    _write_v5_run(external_wt, "run-20261208-5")

    cfg = parse_config(
        {
            "identities": {"git_owners": ["github.com/example-org"]},
            "git": {"repos": [str(main_repo)]},
            "collector": {
                "machine": "test-host",
                "workspace_roots": [str(workspaces)],
                "lock_file": str(tmp_path / "collect.lock"),
            },
        }
    )
    collect_git.configure(cfg)

    discovered = collect_git.metadata_roots()
    resolved = {p.resolve() for p in discovered}
    assert main_repo.resolve() in resolved
    assert linked_wt.resolve() in resolved
    assert full_clone.resolve() in resolved
    assert external_wt.resolve() in resolved
    assert unlisted.resolve() not in resolved
    assert too_deep.resolve() not in resolved

    # Both linked worktrees (.git file) and full clones (.git dir) yield loop_run_metadata rows.
    assert (linked_wt / ".git").is_file()
    assert (full_clone / ".git").is_dir()
    collected_paths: set[str] = set()
    for checkout in discovered:
        for row in collect_loop_metadata.metadata(checkout, "test-host"):
            collected_paths.add(row["path"])
    assert str((linked_wt / "codex/run-20261208-1/AUTHORITY.md").resolve()) in collected_paths
    assert str((linked_wt / "codex/run-20261208-1/CLOSEOUT.md").resolve()) in collected_paths
    assert str((full_clone / "codex/run-20261208-2/CLOSEOUT.md").resolve()) in collected_paths
    assert str((external_wt / "codex/run-20261208-5/CLOSEOUT.md").resolve()) in collected_paths
    assert not any("wt-unlisted" in p or "/a/b/c/" in p for p in collected_paths)

    # CRITICAL INVARIANT: linked worktrees remain skipped as "worktree" by collector.repositories()
    # and workspace_roots checkouts are never passed to collector.repositories().
    assert collect_git.classify_repo(linked_wt, set()) == (None, "worktree")
    assert collect_git.classify_repo(external_wt, set()) == (None, "worktree")

    collected_git_repos: list[Path] = []
    monkeypatch.setattr(collect_git, "github_forks", set)
    monkeypatch.setattr(
        collect_git,
        "classify_repo",
        lambda repo, forks: (
            (None, "worktree")
            if (repo / ".git").is_file()
            else (
                collected_git_repos.append(repo.resolve())
                or {"slug": "github.com/example-org/widget"},
                None,
            )
        ),
    )
    collector = collect_git.Collector(None, True, 1e18)
    monkeypatch.setattr(collector, "one_repo", lambda info, prefixes: None)
    # Include a linked worktree explicitly in repo_roots too: repositories() must still skip it.
    monkeypatch.setattr(collect_git, "repo_roots", lambda: [main_repo, linked_wt])
    collector.repositories()
    assert collected_git_repos == [main_repo.resolve()]
    assert collector.skipped == [{"repo": linked_wt.name, "reason": "worktree"}]

    # Dry-run collect_receipts writes loop_run_metadata for all discovered checkouts.
    collect_receipts.collect(collector, discovered, "test-host")
    assert collector.counts["loop_run_metadata"]["rows"] == 6


def test_edit_based_closeout_finishes_with_collected_workspace_metadata(tmp_path):
    wt = _init_git(tmp_path / "wt", "https://github.com/example-org/widget.git")
    authority, closeout = _write_v5_run(wt, "run-20261208-1")
    rows = list(collect_loop_metadata.metadata(wt, "test-host"))
    closeout_row = next(r for r in rows if r["kind"] == "run_closeout")
    started = closeout_row["file_mtime"] - timedelta(minutes=10)
    edit = closeout_write(
        "edit_file",
        json.dumps({"Path": str(closeout.resolve()), "Target": "a", "Replacement": "b"}),
        str(closeout.resolve()),
        str(wt.resolve()),
        closeout_row["file_mtime"] - timedelta(seconds=1),
        closeout_row["file_mtime"],
    )
    assert edit is not None and edit.sha256 is None
    projected = project(str(authority.resolve()), started, rows, [edit], protocol="v5")
    assert projected.repo == "example-org/widget"
    assert projected.end == closeout_row["file_mtime"]
    assert "edit_file" in TOOLS_SQL.split("output_truncated", 1)[1]


def test_fanout_unprefixed_roles_scoped_to_antigravity_and_opencode():
    pattern = structure.FANOUT_UNPREFIXED_TYPES
    import re

    for role in ("worker", "senior", "senior-escalation", "scout", "reviewer", "composer"):
        assert re.search(pattern, role, re.IGNORECASE), role
    for non_role in ("explorer", "Explore", "networker", "general"):
        assert not re.search(pattern, non_role, re.IGNORECASE), non_role
    sql = "\n".join(structure.ORCH_SQL)
    assert "antigravity" in sql and "opencode" in sql


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "You are a dispatched Orca worker.\nRun ID: run_aabbccddeeff\nTask ID: task_112233445566\n",
            ("run_aabbccddeeff", "task_112233445566"),
        ),
        (
            "- **Run ID:** `RUN_AABBCCDDEEFF`\n- **Task ID:** `TASK_112233445566`\n",
            ("run_aabbccddeeff", "task_112233445566"),
        ),
        (
            "When done run: orca orchestration worker-done --run run_aabbccddeeff --task task_112233445566",
            ("run_aabbccddeeff", "task_112233445566"),
        ),
        (
            "Check inbox: orca orchestration inbox --terminal run:run_001122334455",
            ("run_001122334455", None),
        ),
        (
            '{"runId": "run_deadbeef0102", "taskId": "task_cafebabe0304"}',
            ("run_deadbeef0102", "task_cafebabe0304"),
        ),
        (
            (
                "You are working inside Orca, a multi-agent IDE. You are a dispatched worker.\n"
                "Your coordinator's address here is: peer:peerconv_84196ea0a01b\n"
                "Your task ID is: task_7277b68f623a\n"
            ),
            (None, "task_7277b68f623a"),
        ),
        (
            "Your run ID is: run_4a1990bc3e85\nYour task ID is task_3ec23e863282\n",
            ("run_4a1990bc3e85", "task_3ec23e863282"),
        ),
        (
            "Ordinary prompt mentioning def run_deadbeef01() and task_11223344 without Orca prefix.",
            (None, None),
        ),
        (
            "Run ID: run_1234\nTask ID: task_abcd\n",  # too short (< 8 hex chars)
            (None, None),
        ),
    ],
)
def test_extract_orca_ids_from_prompts(text, expected):
    assert structure.extract_orca_ids(text) == expected


def test_extract_orca_ids_from_synthetic_antigravity_transcript():
    import antigravity_raw as ag

    ctx = FileContext(
        path=f"/tmp/antigravity-local/{ag.ROOT}.agy.jsonl",
        rel_path=f"antigravity-local/{ag.ROOT}.agy.jsonl",
        namespace="antigravity-local",
        agent="antigravity",
        profile="local",
        machine="test-host",
        file_role="antigravity_raw",
    )
    parser = AntigravityParser(ctx, {})
    rows = []
    records = [
        ag.capture(ag.ROOT),
        ag.workspace(ag.ROOT, "hook", "/home/alice/orca/workspaces/widget/wt1"),
        ag.step(
            ag.ROOT,
            0,
            "USER_INPUT",
            "USER_EXPLICIT",
            content="<USER_REQUEST>\nRun ID: run_aabbccddeeff\nTask ID: task_112233445566\nImplement the task.\n</USER_REQUEST>",
        ),
    ]
    for idx, rec in enumerate(records):
        rows.extend(parser.line(rec, LinePos(idx * 100, 100, idx + 1)))
    rows.extend(parser.flush())
    messages = [r for r in rows if isinstance(r, MessageRow)]
    assert structure.extract_session_orca_ids((m.message_class, m.text) for m in messages) == (
        "run_aabbccddeeff",
        "task_112233445566",
    )


def test_extract_orca_ids_admits_child_dispatch_brief_and_rejects_parent_spawn_brief():
    import antigravity_raw as ag

    # Child-side Antigravity transcript: step 0 SYSTEM_MESSAGE from parent emits subagent_brief
    # with role="user", detail={"source": "subagent_task"}, event_uid="<cid>:0".
    child_ctx = FileContext(
        path=f"/tmp/antigravity-local/{ag.CHILD}.agy.jsonl",
        rel_path=f"antigravity-local/{ag.CHILD}.agy.jsonl",
        namespace="antigravity-local",
        agent="antigravity",
        profile="local",
        machine="test-host",
        file_role="antigravity_raw",
    )
    child_parser = AntigravityParser(child_ctx, {})
    child_rows = []
    for idx, rec in enumerate(
        [
            ag.capture(ag.CHILD),
            ag.step(
                ag.CHILD,
                0,
                "SYSTEM_MESSAGE",
                "SYSTEM",
                content=ag.message(
                    ag.ROOT,
                    "Run ID: run_aabbccddeeff\nTask ID: task_998877665544\nChild work.",
                ),
            ),
        ]
    ):
        child_rows.extend(child_parser.line(rec, LinePos(idx * 100, 100, idx + 1)))
    child_rows.extend(child_parser.flush())
    child_msgs = [r for r in child_rows if isinstance(r, MessageRow)]
    assert any(m.message_class == "subagent_brief" for m in child_msgs)
    # By default (root mode), subagent_brief is excluded.
    assert structure.extract_session_orca_ids((m.message_class, m.text) for m in child_msgs) == (
        None,
        None,
    )
    # For a child session, filtered child-side subagent_brief yields the child's own Orca IDs.
    child_filtered = [
        (m.message_class, m.text)
        for m in child_msgs
        if structure.is_orca_source_message(
            m.message_class,
            is_child=True,
            role=m.role,
            detail_source=(m.detail or {}).get("source"),
            event_uid=m.event_uid,
        )
    ]
    assert structure.extract_session_orca_ids(child_filtered, allow_subagent_brief=True) == (
        "run_aabbccddeeff",
        "task_998877665544",
    )

    # Parent-side spawn brief (even if emitted by a child spawning a grandchild) must be rejected.
    for is_child in (False, True):
        assert not structure.is_orca_source_message(
            "subagent_brief",
            is_child=is_child,
            role="user",
            detail_source="subagent_tool",
            event_uid="call1:brief",
        )
        assert not structure.is_orca_source_message(
            "subagent_brief",
            is_child=is_child,
            role="assistant",
            detail_source=None,
            event_uid="codex:1",
        )
        assert not structure.is_orca_source_message(
            "subagent_brief",
            is_child=is_child,
            role="user",
            detail_source=None,
            event_uid="toolu_1:brief",
        )
    # Root session never admits subagent_brief at all.
    assert not structure.is_orca_source_message(
        "subagent_brief",
        is_child=False,
        role="user",
        detail_source="subagent_task",
        event_uid="msg-1",
    )


def test_config_parses_and_validates_git_repo_roots(tmp_path):
    cfg = parse_config({"git": {"repo_roots": [str(tmp_path / "repos"), "~/more-repos"]}})
    assert cfg.git_repo_roots == [
        tmp_path / "repos",
        Path("~/more-repos").expanduser(),
    ]
    for bad in ("not-a-list", [""], [123], ["   "]):
        with pytest.raises(ConfigError) as exc:
            parse_config({"git": {"repo_roots": bad}})
        assert exc.value.key == "git.repo_roots"


def test_git_repo_roots_discovers_full_clones_and_skips_worktrees_symlinks_and_deep(tmp_path):
    explicit = _init_git(tmp_path / "outside" / "cfg", "https://github.com/example-org/cfg.git")
    root = tmp_path / "repos"
    depth1 = _init_git(root / "widget", "https://github.com/example-org/widget.git")
    depth2 = _init_git(root / "group" / "nested", "https://github.com/example-org/nested.git")
    too_deep = _init_git(root / "a" / "b" / "c", "https://github.com/example-org/deep.git")

    linked_wt = root / "widget-wt"
    subprocess.run(
        ["git", "-C", str(depth1), "worktree", "add", "-q", "-b", "wt", str(linked_wt)],
        check=True,
    )
    symlinked = root / "linked-widget"
    symlinked.symlink_to(depth1)

    cfg = parse_config(
        {
            "identities": {"git_owners": ["github.com/example-org"]},
            "git": {"repos": [str(explicit)], "repo_roots": [str(root)]},
        }
    )
    collect_git.configure(cfg)
    discovered = collect_git.repo_roots()
    resolved = [p.resolve() for p in discovered]

    assert resolved[0] == explicit.resolve()
    assert depth1.resolve() in resolved
    assert depth2.resolve() in resolved
    assert linked_wt.resolve() not in resolved
    assert too_deep.resolve() not in resolved
    assert len(resolved) == 3

    # Duplicate explicit entry under a scanned root stays single and preserves explicit precedence.
    cfg_dup = parse_config(
        {
            "identities": {"git_owners": ["github.com/example-org"]},
            "git": {"repos": [str(depth1)], "repo_roots": [str(root)]},
        }
    )
    collect_git.configure(cfg_dup)
    dup_resolved = [p.resolve() for p in collect_git.repo_roots()]
    assert dup_resolved == [depth1.resolve(), depth2.resolve()]


def test_metadata_roots_filters_git_repo_roots_through_allowlist(tmp_path):
    root = tmp_path / "repos"
    allowed = _init_git(root / "widget", "https://github.com/example-org/widget.git")
    _write_v5_run(allowed, "run-20261208-1")
    unlisted = _init_git(root / "third-party", "https://github.com/untrusted-org/other.git")
    _write_v5_run(unlisted, "run-20261208-2")
    allowed_wt = tmp_path / "wt-allowed"
    subprocess.run(
        ["git", "-C", str(allowed), "worktree", "add", "-q", "-b", "wt", str(allowed_wt)],
        check=True,
    )
    _write_v5_run(allowed_wt, "run-20261208-3")

    cfg = parse_config(
        {
            "identities": {"git_owners": ["github.com/example-org"]},
            "git": {"repo_roots": [str(root)]},
        }
    )
    collect_git.configure(cfg)
    meta = {p.resolve() for p in collect_git.metadata_roots()}
    assert allowed.resolve() in meta
    assert allowed_wt.resolve() in meta
    assert unlisted.resolve() not in meta


def test_collect_writer_enforces_allowlist_for_scanned_repo_roots_when_identities_empty(tmp_path):
    root = tmp_path / "repos"
    _init_git(root / "third-party", "https://github.com/untrusted-org/other.git")
    cfg = parse_config({"git": {"repo_roots": [str(root)]}})
    result = collect_git.collect(None, cfg)
    assert result["repos"] == 0
    assert result["skipped"] == ["third-party: owner not in [identities] git_owners"]


def test_find_local_checkout_uses_git_repo_roots(tmp_path, monkeypatch):
    from agent_history import reader

    root = tmp_path / "repos"
    repo = _init_git(root / "widget", "https://github.com/example-org/widget.git")
    cfg = parse_config({"git": {"repo_roots": [str(root)]}})
    monkeypatch.setattr("agent_history.config.load_config", lambda *a, **kw: cfg)
    assert reader.find_local_checkout("github.com/example-org/widget") == repo


def test_extract_orca_task_run_links():
    # worker-start JSON carries both taskId and runId directly (even with CLI wrapper lines).
    worker_start_out = (
        "Command exited with code 0.\n\nCommand output:\n"
        '{"ok":true,"result":{"dispatchId":"ctx_112233445566","taskId":"task_aaaa11112222",'
        '"runId":"run_deadbeef0102","state":"ready"}}'
    )
    assert structure.extract_orca_task_run_links(
        '{"command":"orca orchestration worker-start --task task_aaaa11112222 --json"}',
        worker_start_out,
    ) == [("task_aaaa11112222", "run_deadbeef0102")]

    # task-create names --run in input_text and returns taskId in stdout_text.
    assert structure.extract_orca_task_run_links(
        '{"command":"orca orchestration task-create --run run_deadbeef0102 --json"}',
        "",
        '{"ok":true,"result":{"taskId":"task_bbbb33334444","status":"ready"}}',
    ) == [("task_bbbb33334444", "run_deadbeef0102")]

    # worker-list carries scope.run alongside workers[].taskId.
    worker_list_out = (
        '{"ok":true,"result":{"workers":[{"taskId":"task_cccc55556666"},'
        '{"taskId":"task_dddd77778888"}],"scope":{"run":"run_cafebabe9900","source":"flag"}}}'
    )
    assert structure.extract_orca_task_run_links(None, worker_list_out) == [
        ("task_cccc55556666", "run_cafebabe9900"),
        ("task_dddd77778888", "run_cafebabe9900"),
    ]

    # Ambiguous multi-run command must not guess a run for bare taskId output.
    assert (
        structure.extract_orca_task_run_links(
            "orca orchestration check --run run_111122223333 && orca orchestration check --run run_444455556666",
            '{"ok":true,"result":{"taskId":"task_eeee99990000"}}',
        )
        == []
    )

    # Non-orchestration output with only taskId is ignored.
    assert (
        structure.extract_orca_task_run_links(
            '{"command":"echo test"}',
            '{"taskId":"task_ffff00001111"}',
        )
        == []
    )

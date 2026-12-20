"""Synthetic collector parser, git and database contracts, ported from the standalone collector."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_history import collect_git as C


def test_git_commits_collects_only_exact_task_trailers(tmp_path):
    """Body mentions and operational aliases are not landed tracker-task evidence."""
    repo = tmp_path / "trailers"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    messages = [
        "plain subject\n\nTask: TASK-9999\n\nThis is body text, not a trailer.",
        "land changes\n\nTask: TASK-1001\nTask: TASK-1001\nTask: A2-1002.3\nTask: operational-alias\nTask: TASK-1003 extra\nTask: TASK-1004\n pending review",
        "no trailers",
    ]
    for message in messages:
        _git(repo, "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-q", "-m", message)
    rows = C.git_commits(
        {"path": repo, "ref": "main", "slug": "github.com/example/widget", "emails": set()}, 1
    )
    by_subject = {row["subject"]: row["task_ids"] for row in rows}
    assert by_subject == {
        "plain subject": [],
        "land changes": ["A2-1002.3", "TASK-1001"],
        "no trailers": [],
    }


def test_git_commits_drop_neutral_loop_alias_trailers(tmp_path):
    """A public trailer carries a neutral `loop<N>-<lane>` alias; only the consuming private
    commit names tracker tasks. An alias whose lane is numeric still has the tracker shape."""
    repo = tmp_path / "aliases"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    message = "land lanes\n\nTask: loop36-7\nTask: LOOP12-3\nTask: loop36-roles\nTask: TASK-1001"
    _git(repo, "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-q", "-m", message)
    [row] = C.git_commits(
        {"path": repo, "ref": "main", "slug": "github.com/example/widget", "emails": set()}, 1
    )
    assert row["task_ids"] == ["TASK-1001"]


def test_repo_context_is_the_same_whatever_the_host_default(monkeypatch):
    monkeypatch.setattr(
        C, "REPO_CONTEXTS", {"github.com/own": "home", "github.com/own/client": "office"}
    )
    for default in ("home", "office"):
        monkeypatch.setattr(C, "CONTEXT", default)
        assert C.repo_context("github.com/Own/widget") == "home"
        assert C.repo_context("github.com/own/client") == "office"
        assert C.repo_context("github.com/owner-two/widget") == default


def test_revert_detection():
    body = 'Revert "x"\n\nThis reverts commit 0123456789abcdef0123456789abcdef01234567.\n'
    assert C.reverts_sha(body) == "0123456789abcdef0123456789abcdef01234567"
    assert C.reverts_sha("This reverts commit abc1234") == "abc1234"
    assert C.reverts_sha("reverts nothing in particular") is None


def test_numstat_keeps_sha_markers_and_counts_binary_files():
    text = (
        "\x1eaaa\n\n3\t1\tsrc/a.py\n-\t-\timg.png\n10\t0\told => new\n"
        "\x1ebbb\n"  # merge / empty commit: no numstat
        "\x1eccc\n\n0\t7\tgone.txt\n"
    )
    assert C.parse_numstat(text) == {"aaa": [3, 13, 1], "bbb": [0, 0, 0], "ccc": [1, 0, 7]}


# --------------------------------------------------------------------------------------------
# git_commit_file
# --------------------------------------------------------------------------------------------


def test_parse_commit_files_pins_the_raw_plus_numstat_z_grammar():
    """`-z` terminates each commit's %H with NUL, not the usual blank line: a diff-less commit
    (here 'aaa', an empty/merge-with-no-first-parent-diff commit) is just `<sha>\\0` with the next
    record's \\x1e following immediately; a commit with entries is `<sha>\\0\\n<raw><numstat>`.
    """
    text = (
        "\x1eaaa\0"
        "\x1ebbb\0\n"
        ":100644 100644 111 222 M\0keep.txt\0"
        ":000000 100644 000 333 A\0img.bin\0"
        ":100644 100644 444 555 R100\0old.txt\0new.txt\0"
        ":100644 000000 666 000 D\0gone.txt\0"
        "1\t0\tkeep.txt\0"
        "-\t-\timg.bin\0"
        "0\t0\t\0old.txt\0new.txt\0"
        "0\t3\tgone.txt\0"
    )
    assert C.parse_commit_files("repo", text) == [
        {
            "repo_slug": "repo",
            "sha": "bbb",
            "path": "keep.txt",
            "change": "M",
            "old_path": None,
            "insertions": 1,
            "deletions": 0,
        },
        {
            "repo_slug": "repo",
            "sha": "bbb",
            "path": "img.bin",
            "change": "A",
            "old_path": None,
            "insertions": None,
            "deletions": None,
        },
        {
            "repo_slug": "repo",
            "sha": "bbb",
            "path": "new.txt",
            "change": "R",
            "old_path": "old.txt",
            "insertions": 0,
            "deletions": 0,
        },
        {
            "repo_slug": "repo",
            "sha": "bbb",
            "path": "gone.txt",
            "change": "D",
            "old_path": None,
            "insertions": 0,
            "deletions": 3,
        },
    ]


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "" + "test" + "@" + "example.com" + "",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "" + "test" + "@" + "example.com" + "",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {args} failed: {result.stderr}")
    return result.stdout


def _init_repo(path: Path) -> None:
    path.mkdir(exist_ok=True)
    _git(path, "init", "-q", "-b", "main")


def _commit(path: Path, message: str, allow_empty: bool = False) -> str:
    args = ["-c", "commit.gpgsign=false", "commit", "-q", "-m", message]
    if allow_empty:
        args.append("--allow-empty")
    _git(path, *args)
    return _git(path, "rev-parse", "HEAD").strip()


def _name_status(repo: Path) -> dict[str, list[tuple[str, str | None, str]]]:
    """`git log -M --name-status -z` parsed to the same (change, old_path, path) shape, for comparison."""
    out = _git(repo, "log", "main", "-M", "--name-status", "-z", "--format=%x1e%H")
    result: dict[str, list[tuple[str, str | None, str]]] = {}
    for record in out.split("\x1e")[1:]:
        nul = record.find("\0")
        sha, rest = record[:nul], record[nul + 1 :]
        rest = rest.removeprefix("\n")
        tokens = [t for t in rest.split("\0") if t]
        entries: list[tuple[str, str | None, str]] = []
        i = 0
        while i < len(tokens):
            change = tokens[i][:1]
            i += 1
            if change in ("R", "C"):
                entries.append((change, tokens[i], tokens[i + 1]))
                i += 2
            else:
                entries.append((change, None, tokens[i]))
                i += 1
        result[sha] = entries
    return result


def test_git_commit_files_matches_git_log_name_status(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "keep.txt").write_text("a\nb\nc\n")
    (repo / "torename.txt").write_text("x\ny\n")
    (repo / "todelete.txt").write_text("z\n")
    _git(repo, "add", "keep.txt", "torename.txt", "todelete.txt")
    _commit(repo, "init")

    (repo / "keep.txt").write_text("a\nb\nc\nd\n")
    _git(repo, "mv", "torename.txt", "renamed.txt")
    _git(repo, "rm", "-q", "todelete.txt")
    (repo / "img.bin").write_bytes(b"\x00\x01\x02binary")
    (repo / "newfile.txt").write_text("new content\n")
    _git(repo, "add", "keep.txt", "renamed.txt", "img.bin", "newfile.txt")
    sha2 = _commit(repo, "multi change")

    info = {"path": repo, "ref": "main", "slug": "test/repo"}
    rows = C.git_commit_files(info, 30)

    expected = _name_status(repo)
    got = {(r["sha"], r["change"], r["old_path"], r["path"]) for r in rows}
    want = {
        (sha, change, old, path)
        for sha, entries in expected.items()
        for change, old, path in entries
    }
    assert got == want

    by_path = {r["path"]: r for r in rows if r["sha"] == sha2}
    assert by_path["img.bin"]["insertions"] is None and by_path["img.bin"]["deletions"] is None
    assert by_path["keep.txt"] == {
        "repo_slug": "test/repo",
        "sha": sha2,
        "path": "keep.txt",
        "change": "M",
        "old_path": None,
        "insertions": 1,
        "deletions": 0,
    }
    assert (
        by_path["renamed.txt"]["old_path"] == "torename.txt"
        and by_path["renamed.txt"]["change"] == "R"
    )
    assert by_path["todelete.txt"] == {
        "repo_slug": "test/repo",
        "sha": sha2,
        "path": "todelete.txt",
        "change": "D",
        "old_path": None,
        "insertions": 0,
        "deletions": 1,
    }


def test_git_commit_files_merge_uses_first_parent_only_and_never_duplicates(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "f.txt").write_text("base\n")
    _git(repo, "add", "f.txt")
    _commit(repo, "base")
    _commit(repo, "empty", allow_empty=True)  # a diff-less commit must not crash the parser
    _git(repo, "checkout", "-qb", "feature")
    (repo / "f.txt").write_text("base\nfeature-change\n")
    _git(repo, "add", "f.txt")
    _commit(repo, "feature")
    _git(repo, "checkout", "-q", "main")
    (repo / "other.txt").write_text("base\nmain-change\n")
    _git(repo, "add", "other.txt")
    _commit(repo, "main-change")
    _git(
        repo,
        "-c",
        "commit.gpgsign=false",
        "merge",
        "-q",
        "--no-ff",
        "feature",
        "-m",
        "merge feature",
    )
    merge_sha = _git(repo, "rev-parse", "HEAD").strip()

    info = {"path": repo, "ref": "main", "slug": "test/merge-repo"}
    rows = C.git_commit_files(info, 30)

    merge_rows = [r for r in rows if r["sha"] == merge_sha]
    assert merge_rows == [
        {
            "repo_slug": "test/merge-repo",
            "sha": merge_sha,
            "path": "f.txt",
            "change": "M",
            "old_path": None,
            "insertions": 1,
            "deletions": 0,
        }
    ]
    keys = [(r["sha"], r["path"]) for r in rows]
    assert len(keys) == len(set(keys))  # no file duplicated across the merge's two parents


def test_git_commit_files_keeps_repos_isolated(tmp_path):
    repo_a, repo_b = tmp_path / "a", tmp_path / "b"
    _init_repo(repo_a)
    (repo_a / "a.txt").write_text("hello\n")
    _git(repo_a, "add", "a.txt")
    sha_a = _commit(repo_a, "commit a")
    _init_repo(repo_b)
    (repo_b / "b.txt").write_text("world\n")
    _git(repo_b, "add", "b.txt")
    sha_b = _commit(repo_b, "commit b")

    rows_a = C.git_commit_files(
        {"path": repo_a, "ref": "main", "slug": "github.com/example/repo-a"}, 30
    )
    rows_b = C.git_commit_files(
        {"path": repo_b, "ref": "main", "slug": "github.com/example/repo-b"}, 30
    )

    assert {(r["repo_slug"], r["sha"], r["path"]) for r in rows_a} == {
        ("github.com/example/repo-a", sha_a, "a.txt")
    }
    assert {(r["repo_slug"], r["sha"], r["path"]) for r in rows_b} == {
        ("github.com/example/repo-b", sha_b, "b.txt")
    }


DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")


@pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)
def test_git_commit_file_upsert_is_idempotent():
    """The exact upsert the collector runs: an unchanged second run must write 0 rows (migration 003)."""
    pytest.importorskip("psycopg")
    from agent_history import load

    conn = load.connect(DSN)
    load.apply_schema(conn, force=True)
    conn.commit()
    slug = "test/idempotent-repo"
    rows = [
        {
            "repo_slug": slug,
            "sha": "a" * 40,
            "path": "keep.txt",
            "change": "M",
            "old_path": None,
            "insertions": 1,
            "deletions": 0,
        },
        {
            "repo_slug": slug,
            "sha": "a" * 40,
            "path": "renamed.txt",
            "change": "R",
            "old_path": "old.txt",
            "insertions": 0,
            "deletions": 0,
        },
        {
            "repo_slug": slug,
            "sha": "a" * 40,
            "path": "img.bin",
            "change": "A",
            "old_path": None,
            "insertions": None,
            "deletions": None,
        },
    ]
    try:
        conn.execute("DELETE FROM ah.git_commit_file WHERE repo_slug = %s", (slug,))
        conn.commit()
        with conn.transaction(), conn.cursor() as cur:
            first = C.upsert(
                cur,
                "git_commit_file",
                C.GIT_FILE_COLS,
                ["repo_slug", "sha", "path"],
                rows,
                touch=False,
            )
        assert first == (3, 0)
        with conn.transaction(), conn.cursor() as cur:
            second = C.upsert(
                cur,
                "git_commit_file",
                C.GIT_FILE_COLS,
                ["repo_slug", "sha", "path"],
                rows,
                touch=False,
            )
        assert second == (0, 0)  # unchanged rows: the second run writes nothing
    finally:
        conn.execute("DELETE FROM ah.git_commit_file WHERE repo_slug = %s", (slug,))
        conn.commit()
        conn.close()


TASK = """---
id: SYN-91
title: 'Close the ''gap'' in the parser'
status: In Progress
assignee: []
created_date: '2026-09-25 15:02'
updated_date: '2026-07-01'
labels:
  - agent-history
  - "parser"
priority: high
project: camden
references:
  - >-
    /opt/example/long/path.md
dependencies: [SYN-0090, 'SYN-0089']
description: >-
  folded text
  continues here
---

## Description
id: not-frontmatter
"""


def test_frontmatter_parsing():
    fm = C.parse_frontmatter(TASK)
    assert fm is not None
    assert fm["id"] == "SYN-91"
    assert fm["title"] == "Close the 'gap' in the parser"
    assert fm["labels"] == ["agent-history", "parser"]
    assert fm["assignee"] == []
    assert fm["dependencies"] == ["SYN-0090", "SYN-0089"]
    assert fm["description"] == "folded text continues here"
    assert "## Description" not in json.dumps(fm)
    assert C.parse_frontmatter("no fence here") is None
    assert C.parse_frontmatter("---\nid: X-1\n") is None  # unterminated


def test_task_row_normalises_key_and_london_dates():
    fm = C.parse_frontmatter(TASK)
    assert fm is not None
    row = C.task_row(fm, pad=4, archived=False)
    assert row is not None
    assert row["task_key"] == "SYN-0091"
    assert (
        row["status"] == "In Progress" and row["priority"] == "high" and row["project"] == "camden"
    )
    # Naive dates are Europe/London: 15:02 BST is 14:02 UTC; a bare date is local midnight.
    assert row["created_at"].astimezone(UTC) == datetime(2026, 9, 25, 14, 2, tzinfo=UTC)
    assert row["updated_at"].astimezone(UTC) == datetime(2026, 6, 30, 23, 0, tzinfo=UTC)
    winter = C.london_ts("2026-01-10 09:30")
    assert winter is not None
    assert winter.astimezone(UTC) == datetime(2026, 1, 10, 9, 30, tzinfo=UTC)
    assert C.london_ts("2026-09-25T10:00:00Z") == datetime(2026, 9, 25, 10, 0, tzinfo=UTC)
    archived = C.task_row(fm, pad=4, archived=True)
    assert archived is not None and archived["status"] == "Archived"


def test_updated_falls_back_to_created():
    fm = C.parse_frontmatter(
        "---\nid: lab-7\ntitle: t\nstatus: To Do\ncreated_date: '2026-09-01 10:00'\n---\n"
    )
    assert fm is not None
    row = C.task_row(fm, pad=None, archived=False)
    assert row is not None
    assert (
        row["task_key"] == "LAB-7"
        and row["updated_at"] == row["created_at"]
        and row["labels"] == []
    )


@pytest.mark.parametrize(
    "config,pad",
    [
        ('project_name: "x"\nzero_padded_ids: 4\ntask_prefix: "lab"\n', 4),
        ('project_name: "Backlog.md"\ntask_prefix: "back"\n', None),  # no padding configured
        ("zero_padded_ids: 0\n", None),
        ("zero_padded_ids: nonsense\n", None),
    ],
)
def test_zero_pad_detection(config, pad):
    assert C.zero_pad(C.parse_config(config)) == pad


@pytest.mark.parametrize(
    "raw,pad,key",
    [
        ("syn-0091", 4, "SYN-0091"),
        ("SYN-91", 4, "SYN-0091"),
        ("BACK-42", None, "BACK-42"),
        ("SYN-12.01", 4, "SYN-0012.01"),
        ("SYN-12345", 4, "SYN-12345"),
        ("not a task id", 4, None),
        (None, 4, None),
    ],
)
def test_task_key(raw, pad, key):
    assert C.task_key(raw, pad) == key


def test_skill_and_namespace_names(monkeypatch):
    assert C.plugin_skill_name("plugin@market", "read") == "plugin:read"
    assert C.normalise_skill(" example/ ") == "example"
    monkeypatch.setattr(C, "HOME_NAMESPACES", {"~/.claude": "claude-lab"})
    assert C.home_namespace("~/.claude", "camden") == "claude-lab"
    assert C.home_namespace("~/.codex-lab", "camden") == "codex-lab"


def test_permission_line_keeps_structure_never_text():
    secret = "curl -H 'Authorization: Bearer synthetic-value' https://example.test"
    line = json.dumps(
        {
            "ts": "2026-09-19T22:02:44+00:00",
            "tool": "Bash",
            "cwd": "/opt/example",
            "session": "s",
            "mode": "auto",
            "subagent": True,
            "agent_type": "general-purpose",
            "description": "fetch the thing",
            "target": f"cd /tmp && FOO=1 timeout 30 {secret}",
        }
    )
    row = C.permission_row(line + "\n")
    without_newline = C.permission_row(line)
    assert row is not None and without_newline is not None
    assert row["ts"] == datetime(2026, 9, 19, 22, 2, 44, tzinfo=UTC)
    assert row["tool_name"] == "Bash" and row["cmd_verb"] == "curl"
    assert row["reason"] == "classifier:auto" and row["is_subagent"] is True
    assert len(row["line_hash"]) == 64 and row["line_hash"] == without_newline["line_hash"]
    assert "Bearer" not in json.dumps(row, default=str) and "example.test" not in json.dumps(
        row, default=str
    )
    web = C.permission_row(
        json.dumps(
            {
                "ts": "2026-09-20T10:00:00Z",
                "tool": "WebFetch",
                "mode": "auto",
                "subagent": False,
                "target": "https://example.test",
            }
        )
    )
    assert web is not None and web["cmd_verb"] is None and web["is_subagent"] is False
    assert C.permission_row("not json") is None and C.permission_row("\n") is None


def test_permission_line_rejects_z_as_date_time_separator():
    assert C.permission_row(json.dumps({"ts": "2026-09-20Z10:00:00", "tool": "WebFetch"})) is None


def test_permission_line_captures_redacted_repl_context_and_validates_preextracted():
    gh_tok = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz012345"
    # Fallback extraction from REPL target when inner_tools/cmd_verbs are absent
    row = C.permission_row(
        json.dumps(
            {
                "ts": "2026-10-01T12:00:00Z",
                "tool": "REPL",
                "session": "sess-123/main",
                "mode": "auto",
                "subagent": True,
                "agent_type": "  Explore  ",
                "description": f"Run tests\nwith token {gh_tok} " + ("x " * 120),
                "target": 'await tools.Read({ file_path: "a.py" }); await tools.Bash({ command: "FOO=1 pytest -q" });',
            }
        )
    )
    assert row is not None
    assert row["tool_name"] == "REPL"
    assert row["inner_tools"] == ["Read", "Bash"]
    assert row["cmd_verbs"] == ["pytest"]
    assert row["cmd_verb"] == "pytest"
    assert row["agent_type"] == "Explore"
    assert row["session_uid"] == "sess-123/main"
    assert row["description"] is not None
    assert len(row["description"]) <= 200
    assert "[REDACTED]" in row["description"]
    assert gh_tok[:10] not in row["description"]
    assert "a.py" not in json.dumps(row, default=str)

    # Pre-extracted lists are re-validated (unsafe/secret/bad items dropped)
    pre = C.permission_row(
        json.dumps(
            {
                "ts": "2026-10-01T12:05:00Z",
                "tool": "REPL",
                "session": "bad\nid",
                "agent_type": "bad\x00type",
                "inner_tools": ["Bash", "bad tool", "1bad", gh_tok, "Bash", "Grep"],
                "cmd_verbs": ["FOO=bar", "$CMD", gh_tok, "git", "git", "rg"],
                "target": "tools.Write({ file_path: 'ignored.py' })",
            }
        )
    )
    assert pre is not None
    assert pre["session_uid"] is None and pre["agent_type"] is None
    assert pre["inner_tools"] == ["Bash", "Grep"]
    assert pre["cmd_verbs"] == ["git", "rg"]
    assert pre["cmd_verb"] == "git"

    # Non-REPL rows keep inner_tools/cmd_verbs None
    bash = C.permission_row(
        json.dumps(
            {
                "ts": "2026-10-01T12:06:00Z",
                "tool": "Bash",
                "description": "list files",
                "target": "ls -la",
            }
        )
    )
    assert bash is not None
    assert bash["cmd_verb"] == "ls"
    assert bash["inner_tools"] is None and bash["cmd_verbs"] is None
    assert bash["description"] == "list files"


def test_permission_line_sanitizes_nul_surrogates_and_rejects_secret_verbs():
    repl_row = C.permission_row(
        json.dumps(
            {
                "ts": "2026-10-01T12:10:00Z",
                "tool": "REPL",
                "mode": "auto\x00\ud800",
                "description": "Run \x00 checks \ud800 cleanly",
                "inner_tools": ["Bash", "token:abc", "API_KEY:1234"],
                "cmd_verbs": ["password:pw12", "secret:xyz", "https://example.test", "pytest"],
            }
        )
    )
    assert repl_row is not None
    assert repl_row["inner_tools"] == ["Bash"]
    assert repl_row["cmd_verbs"] == ["pytest"]
    assert repl_row["cmd_verb"] == "pytest"
    assert repl_row["description"] == "Run checks cleanly"
    for val in (repl_row["tool_name"], repl_row["reason"], repl_row["description"]):
        assert isinstance(val, str)
        assert "\x00" not in val
        assert not any(0xD800 <= ord(ch) <= 0xDFFF for ch in val)

    bash_row = C.permission_row(
        json.dumps(
            {
                "ts": "2026-10-01T12:11:00Z",
                "tool": "Bash",
                "mode": "ask\x00",
                "description": "Check\x00\ud800 status",
                "target": "git\x00 status",
            }
        )
    )
    assert bash_row is not None
    for val in (
        bash_row["tool_name"],
        bash_row["cmd_verb"],
        bash_row["reason"],
        bash_row["description"],
    ):
        assert isinstance(val, str)
        assert "\x00" not in val
        assert not any(0xD800 <= ord(ch) <= 0xDFFF for ch in val)


def _task(repo: Path, name: str, status: str, where: str = "backlog/tasks") -> None:
    (repo / where).mkdir(parents=True, exist_ok=True)
    (repo / where / name).write_text(
        f"---\nid: {name.split(' - ')[0].upper()}\ntitle: t\nstatus: {status}\n---\n\nbody\n"
    )


def test_done_transitions_come_from_status_changes_in_task_files(tmp_path):
    repo = tmp_path / "tracker"
    _init_repo(repo)
    one, two, three = "ex-0001 - First.md", "ex-0002 - Second.md", "ex-0003.01 - Third.md"
    _task(repo, one, "To Do")
    _task(repo, two, "Done")  # created Done: not a flip
    _task(repo, three, "In Progress")
    _git(repo, "add", "-A")
    _commit(repo, "add tasks")
    _task(repo, one, "Done")
    _git(repo, "add", "-A")
    flipped = _commit(repo, "close first")
    _task(repo, one, "In Progress")
    _git(repo, "add", "-A")
    _commit(repo, "reopen first")
    _task(repo, one, "Done")
    _task(repo, three, "Done")
    _git(repo, "add", "-A")
    again = _commit(repo, "close first and third")
    (repo / "backlog/completed").mkdir()
    _git(repo, "mv", f"backlog/tasks/{two}", f"backlog/completed/{two}")
    _commit(repo, "archive second")  # a move of an already Done file: not a flip
    (repo / "README.md").write_text("status: Done\n")
    _git(repo, "add", "-A")
    _commit(repo, "unrelated file mentioning status")
    info = {"path": repo, "ref": "main", "slug": "github.com/example/tracker"}
    events = C.backlog_done_events(info, 30, 4)
    assert sorted((e["task_key"], e["sha"], e["from_status"]) for e in events) == sorted(
        [
            ("EX-0001", flipped, "To Do"),
            ("EX-0001", again, "In Progress"),
            ("EX-0003.01", again, "In Progress"),
        ]
    )
    assert {e["repo_slug"] for e in events} == {"github.com/example/tracker"}
    assert all(e["done_at"].tzinfo is not None for e in events)


def test_done_transition_ignores_body_lines_and_reads_unicode_names(tmp_path):
    repo = tmp_path / "tracker"
    _init_repo(repo)
    plain, unicode_name = "ex-0001 - Notes.md", 'ex-0002 - Café "quoted".md'
    for name in (plain, unicode_name):
        _task(repo, name, "To Do")
    _git(repo, "add", "-A")
    _commit(repo, "add")
    # a `status: Done` line in the body of a task that stays To Do is not a transition
    (repo / "backlog/tasks" / plain).write_text(
        "---\nid: EX-0001\ntitle: t\nstatus: To Do\n---\n\nbody\nstatus: In Progress\n"
    )
    _git(repo, "add", "-A")
    _commit(repo, "edit body")
    (repo / "backlog/tasks" / plain).write_text(
        "---\nid: EX-0001\ntitle: t\nstatus: To Do\n---\n\nbody\nstatus: Done\n"
    )
    _git(repo, "add", "-A")
    _commit(repo, "body says done")
    _task(repo, unicode_name, "Done")
    _git(repo, "add", "-A")
    closed = _commit(repo, "close the unicode-named task")
    info = {"path": repo, "ref": "main", "slug": "github.com/example/tracker"}
    assert [(e["task_key"], e["sha"]) for e in C.backlog_done_events(info, 30, 4)] == [
        ("EX-0002", closed)
    ]


def test_done_transition_on_a_merged_branch_counts_once_at_the_merge(tmp_path):
    repo = tmp_path / "tracker"
    _init_repo(repo)
    name = "ex-0001 - First.md"
    _task(repo, name, "To Do")
    _git(repo, "add", "-A")
    _commit(repo, "add")
    _git(repo, "checkout", "-q", "-b", "feature")
    _task(repo, name, "Done")
    _git(repo, "add", "-A")
    branch_commit = _commit(repo, "close on branch")
    _git(repo, "checkout", "-q", "main")
    (repo / "other.txt").write_text("x\n")
    _git(repo, "add", "-A")
    _commit(repo, "main moves on")
    _git(
        repo,
        "-c",
        "commit.gpgsign=false",
        "merge",
        "-q",
        "--no-ff",
        "-m",
        "merge feature",
        "feature",
    )
    merge = _git(repo, "rev-parse", "HEAD").strip()
    info = {"path": repo, "ref": "main", "slug": "github.com/example/tracker"}
    events = C.backlog_done_events(info, 30, 4)
    assert [(e["task_key"], e["sha"]) for e in events] == [
        ("EX-0001", merge)
    ] and merge != branch_commit

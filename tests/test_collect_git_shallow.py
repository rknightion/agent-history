"""A shallow clone's boundary commit is not a root commit, and cut history proves nothing off-branch."""

from __future__ import annotations

import subprocess

import pytest
from test_collect_git_snapshot import SLUG, _info, _repo, _run

from agent_history import collect_git as C


@pytest.fixture
def history(tmp_path):
    """A complete clone of four commits, the shas in order, and a depth-2 clone of it."""
    full = _repo(tmp_path)
    shas = []
    for n in range(4):
        (full / f"file{n}.md").write_text(f"{n}\n")
        _run(full, "add", ".")
        _run(full, "-c", "commit.gpgsign=false", "commit", "-q", "-m", f"commit {n}")
        shas.append(_run(full, "rev-parse", "HEAD").strip())
    shallow = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth=2", full.as_uri(), str(shallow)],
        check=True,
        timeout=30,
        capture_output=True,
    )
    return full, shallow, shas


def test_boundary_commit_supplies_no_commit_or_file_rows(history):
    full, shallow, shas = history
    assert C.shallow_boundary(full) == set()
    assert C.shallow_boundary(shallow) == {shas[2]}
    assert {r["sha"] for r in C.git_commits(_info(full), 30)} == set(shas)
    assert {r["sha"] for r in C.git_commits(_info(shallow), 30)} == {shas[3]}
    assert [(r["sha"], r["path"]) for r in C.git_commit_files(_info(shallow), 30)] == [
        (shas[3], "file3.md")
    ]


def test_a_real_root_commit_still_lists_its_files(history):
    full, _, shas = history
    rows = [r for r in C.git_commit_files(_info(full), 30) if r["sha"] == shas[0]]
    assert [(r["path"], r["change"], r["repo_slug"]) for r in rows] == [("file0.md", "A", SLUG)]


def test_cut_history_is_never_proof_of_leaving_the_branch(history):
    _, shallow, shas = history
    # The object is present but its path from main is cut: what a truncating fetch leaves behind.
    _run(shallow, "fetch", "-q", "--depth=1", "origin", shas[1])
    reachable = subprocess.run(
        ["git", "-C", str(shallow), "merge-base", "--is-ancestor", shas[1], "main"],
        timeout=30,
        check=False,
    )
    assert reachable.returncode == 1, "fixture: git must call the commit unreachable"
    assert C.off_branch(shallow, shas[1], "main") is False


def test_a_complete_clone_still_proves_a_commit_left_the_branch(history):
    full, _, shas = history
    _run(full, "checkout", "-q", "-b", "side", shas[0])
    _run(full, "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-q", "-m", "side")
    side = _run(full, "rev-parse", "HEAD").strip()
    assert C.off_branch(full, side, "main") is True
    assert C.off_branch(full, shas[1], "main") is False


def test_a_linked_worktree_reads_the_shared_boundary(history, tmp_path):
    _, shallow, shas = history
    linked = tmp_path / "linked"
    _run(shallow, "worktree", "add", "-q", str(linked), "-b", "linked")
    assert C.shallow_boundary(linked) == {shas[2]}

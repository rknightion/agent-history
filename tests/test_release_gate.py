"""Release and image publishing wait for a successful CI run of the commit they publish.

The workflow scripts run as written, with gh and docker replaced by canned answers.
"""

import json
import os
import re
import subprocess
import textwrap
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
from urllib.parse import parse_qs, urlsplit
url = urlsplit(sys.argv[2])
query = {key: value[0] for key, value in parse_qs(url.query).items()}
state = json.loads(os.environ["FAKE_STATE"])
if url.path.endswith("/pulls"):
    print(json.dumps(state["pulls"]))
else:
    assert url.path.endswith("/actions/workflows/ci.yml/runs"), url.path
    assert query["event"] == "push" and query["branch"] == "main"
    runs = [r for r in state["runs"] if query.get("head_sha", r["head_sha"]) == r["head_sha"]]
    print(json.dumps({"workflow_runs": runs}))
"""
FAKE_DOCKER = """#!/usr/bin/env python3
import json, os, sys
revision = json.loads(os.environ["FAKE_STATE"])["published"]
if not revision:
    sys.exit("not found")
image = {"config": {"Labels": {"org.opencontainers.image.revision": revision}}}
print(json.dumps({"linux/amd64": image, "linux/arm64": image}))
"""


def script(workflow: str, step: str) -> str:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    found = re.search(
        rf"^( +)- id: {step}\n(?:\1  .*\n)*?\1  run: \|\n((?:\1    .*\n|\n)+)", text, re.MULTILINE
    )
    assert found, f"{workflow} has no {step} step: nothing checks CI before it publishes"
    return textwrap.dedent(found[2])


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root / "repo"
        self.root.mkdir()
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, body in {"gh": FAKE_GH, "docker": FAKE_DOCKER}.items():
            (self.bin / name).write_text(body, encoding="utf-8")
            (self.bin / name).chmod(0o755)
        self.runs: list[dict[str, object]] = []
        self.pulls: list[dict[str, object]] = []
        self.published = ""
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        identity = (
            "-c",
            "user.name=t",
            "-c",
            "user.email=t",
            "-c",
            "commit.gpgsign=false",
        )
        command = ("git", *identity, "-c", "core.hooksPath=/dev/null", *args)
        return subprocess.run(
            command, cwd=self.root, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, path: str, conclusion: str | None, *, release: bool = False) -> str:
        """Land a commit on main whose CI finished as conclusion (None: still running)."""
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{len(self.runs)}\n", encoding="utf-8")
        self.git("add", "--", path)
        self.git("commit", "-qm", path)
        sha = self.git("rev-parse", "HEAD")
        status = "completed" if conclusion else "in_progress"
        run: dict[str, object] = {
            "head_sha": sha,
            "run_number": len(self.runs),
            "status": status,
            "conclusion": conclusion,
        }
        self.runs.insert(0, run)
        if release:
            labels = [{"name": "autorelease: pending"}]
            self.pulls.append(
                {"merged_at": "2026-01-01T00:00:00Z", "merge_commit_sha": sha, "labels": labels}
            )
        return sha

    def run(self, workflow: str, step: str, **extra: str) -> tuple[int, dict[str, str]]:
        output = self.root.parent / "output"
        output.write_text("", encoding="utf-8")
        state = {"runs": self.runs, "pulls": self.pulls, "published": self.published}
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.root.parent),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_SHA": self.git("rev-parse", "HEAD"),
            "REPO": "example/project",
            "OWNER": "example",
            "FAKE_STATE": json.dumps(state),
            **extra,
        }
        done = subprocess.run(
            ["bash", "-e", "-c", script(workflow, step)], cwd=self.root, env=env, check=False
        )
        lines = output.read_text(encoding="utf-8").splitlines()
        return done.returncode, dict(line.split("=", 1) for line in lines)

    def gate(self) -> tuple[str, str, bool]:
        code, out = self.run("release-please.yml", "gate")
        assert code == 0
        return out["release"], out["edge"], bool(out["held"])


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path)


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", None])
def test_publish_refuses_a_commit_without_successful_ci(repo: Repo, conclusion: str | None) -> None:
    repo.commit("src/a.py", conclusion)
    code, out = repo.run("publish.yml", "build", EXPECTED="")
    assert (code != 0, out.get("commit", "")) == (True, "")


def test_publish_accepts_only_the_commit_it_was_asked_for(repo: Repo) -> None:
    sha = repo.commit("src/a.py", "success")
    assert repo.run("publish.yml", "build", EXPECTED=sha) == (0, {"commit": sha})
    assert repo.run("publish.yml", "build", EXPECTED="") == (0, {"commit": sha})
    code, out = repo.run("publish.yml", "build", EXPECTED="0" * 40)
    assert (code != 0, out) == (True, {})


def test_release_commit_is_published_once_its_ci_succeeds(repo: Repo) -> None:
    repo.published = repo.commit("src/a.py", "success")
    release = repo.commit("CHANGELOG.md", "success", release=True)
    # The release run also moves the branch image, so the same commit needs no edge build.
    assert repo.gate() == (release, "", False)


@pytest.mark.parametrize("conclusion", ["failure", "cancelled"])
def test_release_without_successful_ci_is_held_loudly_until_a_rerun_passes(
    repo: Repo, conclusion: str
) -> None:
    repo.published = repo.commit("src/a.py", "success")
    release = repo.commit("CHANGELOG.md", conclusion, release=True)
    run = repo.runs[0]
    newer = repo.commit("src/a.py", "success")
    assert repo.gate() == ("", newer, True)
    run["conclusion"] = "success"
    assert repo.gate() == (release, "", False)


def test_one_run_never_builds_two_images_and_a_follow_up_builds_the_newer(repo: Repo) -> None:
    repo.published = repo.commit("src/a.py", "success")
    release = repo.commit("CHANGELOG.md", "success", release=True)
    newer = repo.commit("src/a.py", "success")
    # Both builds would upload artifacts of the same name, which one workflow run cannot hold.
    _, out = repo.run("release-please.yml", "gate")
    assert (out["release"], out["edge"], out.get("follow_up")) == (release, "", "true")
    repo.pulls.clear()
    repo.published = release
    _, out = repo.run("release-please.yml", "gate")
    assert (out["release"], out["edge"], out["follow_up"]) == ("", newer, "")


def test_running_ci_holds_a_release_that_an_older_commit_would_trigger(repo: Repo) -> None:
    older = repo.commit("src/a.py", "success")
    repo.commit("CHANGELOG.md", None, release=True)
    assert repo.gate() == ("", older, False)


def test_release_with_no_ci_run_is_held_loudly(repo: Repo) -> None:
    repo.published = repo.commit("src/a.py", "success")
    repo.commit("CHANGELOG.md", None, release=True)
    del repo.runs[0]
    assert repo.gate() == ("", "", True)


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", None])
def test_edge_ignores_a_newer_commit_without_successful_ci(
    repo: Repo, conclusion: str | None
) -> None:
    good = repo.commit("src/a.py", "success")
    repo.commit("src/a.py", conclusion)
    assert repo.gate() == ("", good, False)
    repo.published = good
    assert repo.gate() == ("", "", False)


def test_workflow_only_commit_builds_no_edge_but_loses_none_either(repo: Repo) -> None:
    repo.published = repo.commit("src/a.py", "success")
    repo.commit(".github/workflows/x.yml", "success")
    assert repo.gate() == ("", "", False)
    repo.commit("src/a.py", "cancelled")
    tip = repo.commit("renovate.json", "success")
    assert repo.gate() == ("", tip, False)

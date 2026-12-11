"""Repository scripts start on Python 3.15, never on whatever python3 an older host has first.

bin/leak-scan, bin/leak-terms-hash, bin/test_leak_scan.py and hooks/ are shared verbatim with another
repository and stay version-agnostic on purpose: the git hooks must keep scanning where 3.15 is absent.
The hooks prefer 3.15 and fall back to python3.
The contributor kit's portable privacy sweep keeps its upstream shebang only if its bytes match.
"""

import os
import subprocess
import tomllib
from hashlib import sha256
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SHARED = {"bin/leak-scan", "bin/leak-terms-hash", "bin/test_leak_scan.py"}
HOOKS = ("pre-commit", "commit-msg", "pre-push")
MANAGED_SWEEP = ".github/privacy/sweep"
# rknightion/.github vended/privacy/sweep at a1f7d7cae68c8097aa01888f296438f46b607605.
MANAGED_SWEEP_SHA256 = "d4959d1b52bb479d7008afbda1f95f2c494c7f128e91b52d67c04a1b27839341"


def tracked_shebangs():
    names = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO, check=True, capture_output=True, text=True
    ).stdout.split("\0")
    for name in filter(None, names):
        path = REPO / name
        if name == MANAGED_SWEEP:
            assert (
                path.is_file()
                and not path.is_symlink()
                and sha256(path.read_bytes()).hexdigest() == MANAGED_SWEEP_SHA256
            ), f"{name} must match the pinned managed privacy sweep bytes"
            continue
        if not path.is_file() or name in SHARED:
            continue
        with path.open("rb") as handle:
            first = handle.readline().decode("utf-8", "replace").rstrip("\n")
        if first.startswith("#!") and ("python" in first or "uv run" in first):
            yield name, first


def test_python_scripts_name_python_3_15():
    for name, first in tracked_shebangs():
        assert first == "#!/usr/bin/env -S uv run --script", name
        lines = (REPO / name).read_text().splitlines()
        assert lines[1] == "# /// script", name
        metadata = tomllib.loads("\n".join(line.removeprefix("# ") for line in lines[2 : lines.index("# ///")]))
        assert metadata["requires-python"] == ">=3.15", name


def test_justfile_never_runs_the_bare_python3_except_for_the_shared_scan():
    bare = [
        line.strip()
        for line in (REPO / "justfile").read_text().splitlines()
        if "python3" in line and "leak" not in line and not line.lstrip().startswith("#")
    ]
    assert not bare, f"the justfile must call {{{{ python }}}}, not python3: {bare}"


def test_justfile_python_is_3_15():
    out = subprocess.run(
        ["just", "--evaluate", "python"],
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "PYTHON": "python3"},
    ).stdout
    assert out.strip() == "uv run --locked python"
    assert (REPO / ".python-version").read_text().strip() == "3.15"
    project = tomllib.loads((REPO / "pyproject.toml").read_text())
    assert project["project"]["requires-python"] == ">=3.15"


def test_git_hooks_prefer_python_3_15_and_fall_back():
    for name in HOOKS:
        text = (REPO / "hooks" / name).read_text()
        assert "python3.15" in text and "/opt/homebrew/bin/python3.15" in text, name
        assert "py=$(on_path python3 || true)" in text, f"{name} must still fall back to python3"

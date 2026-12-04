"""Run one static check on the tracked Python inventory, using worktree bytes."""

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELD = {
    # The loader's bytes feed the reader/rebuild code digest.
    "src/agent_history/load.py",
    # Shared layout and historical protocol; release needs a source-owner comparison.
    "src/agent_history/loops.py",
    "src/agent_history/loop_launch.py",
    # Shared verbatim with their upstream owner.
    "bin/leak-scan",
    "bin/leak-terms-hash",
    "bin/test_leak_scan.py",
    # Managed standalone privacy tool with its own exact-byte guard.
    ".github/privacy/sweep",
}


def python_script(path: Path) -> bool:
    with path.open("rb") as handle:
        first = handle.readline(4096)
    if not first.startswith(b"#!"):
        return False
    words = first[2:].split()
    if words and words[0].rsplit(b"/", 1)[-1] == b"env":
        words = words[1:]
        if words[:1] in ([b"-S"], [b"--split-string"]):
            words = words[1:]
    if not words:
        return False
    command = words[0].rsplit(b"/", 1)[-1]
    return bool(re.fullmatch(rb"(?:python|pypy)(?:\d+(?:\.\d+)*t?)?", command)) or (
        command == b"uv" and words[1:3] == [b"run", b"--script"]
    )


def inventory() -> list[str]:
    if not (ROOT / ".git").exists():
        raise ValueError("expected a Git checkout at the project root")
    data = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=ROOT)
    if not data.endswith(b"\0"):
        raise ValueError("empty or invalid Git index listing")
    seen = set()
    selected = []
    for row in data[:-1].split(b"\0"):
        header, name = row.split(b"\t", 1)
        mode, _, stage = header.split(b" ")
        rel = name.decode("utf-8")
        if stage != b"0":
            raise ValueError(f"unmerged index entry: {rel!r}")
        if rel in seen or any(part in {"", ".", "..", ".git"} for part in rel.split("/")):
            raise ValueError(f"invalid index path: {rel!r}")
        seen.add(rel)
        if mode in {b"120000", b"160000"}:
            continue
        if mode not in {b"100644", b"100755"}:
            raise ValueError(f"invalid index mode for {rel!r}: {mode!r}")
        if rel in HELD:
            continue
        path = ROOT / rel
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f"expected a regular worktree file: {rel!r}")
        if rel.endswith((".py", ".pyi")) or python_script(path):
            selected.append(f"./{rel}")
    if not selected:
        raise ValueError("empty tracked Python inventory")
    return sorted(selected)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tool", choices=("ruff", "ty"))
    tool = parser.parse_args().tool
    # Use the tool binaries and Python environment selected by the locked uv invocation.
    executable = str(Path(sys.executable).with_name(tool))
    if tool == "ruff":
        options = [
            "--config=.github/python/ruff.toml",
            "--target-version=py315",
            "--extend-select=E4,E7,E9,F",
            "--ignore=E731,E741",
            f"--cache-dir={Path(sys.prefix) / 'ruff-cache'}",
            "--no-respect-gitignore",
            "--no-force-exclude",
        ]
    else:
        options = [
            f"--python={sys.prefix}",
            "--python-version=3.15",
            "--no-respect-ignore-files",
            "--no-force-exclude",
        ]
    try:
        return subprocess.run(
            [executable, "check", *options, "--", *inventory()], check=False, cwd=ROOT
        ).returncode
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Python gate: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

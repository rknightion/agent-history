"""Disposable fixture for the Agent History shebang guard's exact managed exception.

Local: python3 -B /path/to/proof_fixture.py matrix
Hosted red: copy this file to tests/test_sweep_shebang_red_proof.py on a disposable proof branch
whose tree contains both the managed sweep and the prerequisite. Do not merge the proof branch.
"""

import subprocess
import sys
from pathlib import Path
from runpy import run_path
from tempfile import TemporaryDirectory

SWEEP = ".github/privacy/sweep"
BOT_HEAD = "437aef7295a77c81971e6ad6edab45fca31e8ace"


def check_copy(root: Path, test_root: Path, name: str, content: bytes) -> None:
    assert root != test_root
    path = test_root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    subprocess.run(["git", "init", "-q", str(test_root)], check=True)
    subprocess.run(["git", "-C", str(test_root), "add", "--", name], check=True)
    guard = run_path(str(root / "tests/test_python_floor.py"))["test_python_scripts_name_python_3_15"]
    guard.__globals__["REPO"] = test_root
    guard()


def changed(data: bytes) -> bytes:
    # Change one byte without touching the shebang or changing the file size.
    newline = data.index(b"\n")
    return data[: newline + 1] + bytes([data[newline + 1] ^ 1]) + data[newline + 2 :]


def test_changed_managed_sweep_red_proof(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    check_copy(root, tmp_path, SWEEP, changed((root / SWEEP).read_bytes()))


def main(mode: str) -> None:
    root = Path.cwd()
    sweep = subprocess.check_output(["git", "show", f"{BOT_HEAD}:{SWEEP}"])
    pinned = b"#!/usr/bin/env python3.15\n"
    name, content = {
        "clean": (SWEEP, sweep),
        "changed": (SWEEP, changed(sweep)),
        "other": (".github/privacy/other", sweep),
        "pinned": (".github/privacy/other", pinned),
        "absent": (".github/privacy/other", b"not a Python script\n"),
        "changed-pinned": (SWEEP, pinned + sweep.split(b"\n", 1)[1]),
        "changed-no-shebang": (SWEEP, b"# no shebang\n" + sweep.split(b"\n", 1)[1]),
    }[mode]
    with TemporaryDirectory() as directory:
        check_copy(root, Path(directory), name, content)
    print(f"{mode}: accepted")


def matrix() -> None:
    for mode in ("clean", "pinned", "absent"):
        main(mode)
    drift = f"{SWEEP} must match the pinned managed privacy sweep bytes"
    for mode, diagnostic in {
        "changed": drift,
        "changed-pinned": drift,
        "changed-no-shebang": drift,
        "other": "these must start with #!/usr/bin/env python3.15: {'.github/privacy/other': '#!/usr/bin/env python3'}",
    }.items():
        try:
            main(mode)
        except AssertionError as error:
            assert str(error) == diagnostic
            print(f"{mode}: rejected as expected")
        else:
            raise AssertionError(f"{mode}: unexpectedly accepted")


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "matrix":
        matrix()
    else:
        main(mode)

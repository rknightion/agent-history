"""Origin and timestamp handling shared by the loop file collectors."""

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .collect_git import GIT_ENV, parse_remote


def repo_origin(repo: Path) -> str | None:
    """Return owner/repo from a parsable origin, never from the checkout name."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "remote", "get-url", "origin"],
            check=False,
            capture_output=True,
            text=True,
            env=GIT_ENV,
            timeout=30,
            errors="replace",
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    remote = parse_remote(result.stdout) if result.returncode == 0 else None
    return f"{remote[1]}/{remote[2]}" if remote else None


def utc_from_ns(ns: int) -> datetime:
    """Return UTC time from integer nanoseconds, rounded down to database microseconds."""
    seconds, nanoseconds = divmod(ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, UTC) + timedelta(microseconds=nanoseconds // 1000)

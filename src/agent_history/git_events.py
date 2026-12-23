"""Git event rows from successful OpenCode and Antigravity shell calls."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime

from .common import git_event_extras, git_from_output
from .model import GitEventRow, SessionKey


def shell_git_event_rows(
    *,
    session: SessionKey,
    call_uid: str,
    ts: datetime,
    byte_offset: int,
    turn_key: str | None,
    cwd: str | None,
    output: str,
    ops: list[str],
    output_commit_op: str,
) -> Iterator[GitEventRow]:
    """Emit output matches first, then successful operations not accounted for by output."""

    def event(
        suffix: str, op: str, evidence: str, branch: str | None = None, sha: str | None = None
    ) -> GitEventRow:
        return GitEventRow(
            session.agent,
            f"{call_uid}:{suffix}",
            session,
            ts,
            op,
            evidence,
            byte_offset,
            turn_key,
            call_uid,
            cwd,
            branch,
            sha[:12] if sha is not None else None,
        )

    commits, pushes = git_from_output(output)
    for branch, sha in commits:
        yield event(f"commit:{sha[:7]}", output_commit_op, "output_regex", branch, sha)
    for _old, new, _src, dst in pushes:
        branch = dst.removeprefix("refs/heads/")
        yield event(f"push:{branch}", "push", "output_regex", branch, new)
    for op, n in git_event_extras(ops, len(commits), len(pushes)):
        yield event(f"{'push' if op == 'push' else 'commit'}:cmd{n}", op, "command")

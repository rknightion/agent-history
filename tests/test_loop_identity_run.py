"""Run-folder dialect: recognition and closeout evidence, without a local file lookup."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from agent_history.loop_identity_run import (
    CloseoutWrite,
    apply_authority_edit,
    authority_heredoc,
    authority_targets,
    closeout_path,
    closeout_write,
    document,
    heredoc_names,
    project,
    truncated_authority_target,
)

AT = datetime(2026, 11, 23, 9, tzinfo=UTC)
CWD = "/tmp/synthetic-project"
RUN = "run-20261123-1"
AUTHORITY = f"{CWD}/codex/{RUN}/AUTHORITY.md"
CLOSEOUT = f"{CWD}/codex/{RUN}/CLOSEOUT.md"
AUTHORITY_BODY = f"# Authority: project {RUN}\n\nprotocol: v5\n\nScope.\n"
CLOSEOUT_HEADER = f"# Closeout: project {RUN}"
CLOSEOUT_BODY = CLOSEOUT_HEADER + "\nprotocol: v5\n\n## Landed\n- #1 A change\n\n## Parked\n"


def write(path, content):
    return json.dumps({"file_path": path, "content": content})


@pytest.mark.parametrize(
    ("tool", "raw"),
    [
        ("Write", write(AUTHORITY, AUTHORITY_BODY)),
        ("write", json.dumps({"path": f"codex/{RUN}/AUTHORITY.md", "content": AUTHORITY_BODY})),
        (
            "apply_patch",
            f"*** Begin Patch\n*** Add File: codex/{RUN}/AUTHORITY.md\n"
            + "".join("+" + line + "\n" for line in AUTHORITY_BODY.splitlines())
            + "*** End Patch",
        ),
        ("FileChange", json.dumps({AUTHORITY: {"type": "add", "content": AUTHORITY_BODY}})),
        # Antigravity's write_file capitalises its arguments.
        ("write_file", json.dumps({"Path": AUTHORITY, "Content": AUTHORITY_BODY})),
        (
            "write_file",
            json.dumps({"Path": f"codex/{RUN}/AUTHORITY.md", "Content": AUTHORITY_BODY}),
        ),
    ],
)
def test_a_complete_qualified_authority_write_starts_a_run(tool, raw):
    assert authority_targets(tool, raw, CWD) == [(AUTHORITY, "v5")]


@pytest.mark.parametrize(
    ("tool", "raw"),
    [
        # A string replacement cannot show byte zero.
        (
            "Edit",
            json.dumps({"file_path": AUTHORITY, "old_string": "a", "new_string": AUTHORITY_BODY}),
        ),
        # The header must name this folder's run, and the next non-empty line must declare a supported protocol.
        (
            "Write",
            write(AUTHORITY, AUTHORITY_BODY.replace(f"project {RUN}", "project run-20261123-2")),
        ),
        ("Write", write(AUTHORITY, AUTHORITY_BODY.replace("protocol: v5", "protocol: v4"))),
        (
            "Write",
            write(AUTHORITY, AUTHORITY_BODY.replace("\nprotocol: v5", "Preface.\nprotocol: v5")),
        ),
        ("Write", write(AUTHORITY, AUTHORITY_BODY.replace("# Authority:", "# Closeout:"))),
        ("Write", write(AUTHORITY, " " + AUTHORITY_BODY)),
        # Only a dated run folder directly below codex/ is a run folder.
        (
            "Write",
            write(
                AUTHORITY.replace(RUN, "run-20261131-1"),
                AUTHORITY_BODY.replace(RUN, "run-20261131-1"),
            ),
        ),
        ("Write", write(f"{CWD}/codex/archive/{RUN}/AUTHORITY.md", AUTHORITY_BODY)),
        ("Write", write(f"{CWD}/{RUN}/AUTHORITY.md", AUTHORITY_BODY)),
        ("Write", write(f"{CWD}/codex/{RUN}/../{RUN}/AUTHORITY.md", AUTHORITY_BODY)),
        # Shell text is never interpreted, and another file is not the authority.
        ("Bash", json.dumps({"command": f"cat > {AUTHORITY} <<EOF\n{AUTHORITY_BODY}EOF"})),
        ("Write", write(CLOSEOUT, AUTHORITY_BODY)),
        # write_file reads Path and Content, not Claude's names; an edit_file cannot show byte zero.
        ("write_file", json.dumps({"file_path": AUTHORITY, "content": AUTHORITY_BODY})),
        (
            "write_file",
            json.dumps({"Path": AUTHORITY, "Content": AUTHORITY_BODY.replace("v5", "v4")}),
        ),
        ("edit_file", json.dumps({"Path": AUTHORITY, "Content": AUTHORITY_BODY})),
    ],
)
def test_anything_else_is_not_a_run_start(tool, raw):
    assert authority_targets(tool, raw, CWD) == []


def test_run_write_query_selects_antigravity_write_file():
    import re

    from agent_history.loops import RUN_WRITES_SQL

    found = re.search(r"lower\(i\.tool_name\) ~ '([^']+)'", RUN_WRITES_SQL)
    assert found
    names = found[1]
    for tool in ("Write", "write", "functions.apply_patch", "FileChange", "write_file"):
        assert re.search(names, tool.lower()), tool
    for tool in ("edit_file", "rewrite_file", "run_command"):
        assert not re.search(names, tool.lower()), tool


def test_one_input_creating_two_authorities_starts_no_run():
    other = AUTHORITY.replace(RUN, "run-20261123-2")
    two = {
        AUTHORITY: {"type": "add", "content": AUTHORITY_BODY},
        other: {"type": "add", "content": AUTHORITY_BODY.replace(RUN, "run-20261123-2")},
    }
    assert authority_targets("FileChange", json.dumps(two), CWD) == []
    patch = "*** Begin Patch\n"
    for path, change in two.items():
        patch += f"*** Add File: {path}\n" + "".join(
            "+" + line + "\n" for line in change["content"].splitlines()
        )
    assert authority_targets("apply_patch", patch + "*** End Patch", CWD) == []


SPACED = "/tmp/synthetic project/codex/" + RUN + "/AUTHORITY.md"
ESCAPED = '/tmp/synthétique "quoted"/codex/' + RUN + "/AUTHORITY.md"


@pytest.mark.parametrize("target", [SPACED, ESCAPED])
@pytest.mark.parametrize(
    "shape",
    [
        lambda path: ("Write", json.dumps({"file_path": path, "content": AUTHORITY_BODY})),
        # JSON may escape the solidus and every non-ASCII character.
        lambda path: (
            "Write",
            json.dumps({"file_path": path, "content": AUTHORITY_BODY}).replace("/", "\\/"),
        ),
        lambda path: ("FileChange", json.dumps({path: {"type": "add", "content": AUTHORITY_BODY}})),
        lambda path: (
            "apply_patch",
            f"*** Begin Patch\n*** Add File: {path}\n"
            + "".join("+" + line + "\n" for line in AUTHORITY_BODY.splitlines())
            + "*** End Patch",
        ),
        lambda path: (
            "apply_patch",
            json.dumps(
                {
                    "input": f"*** Begin Patch\n*** Add File: {path}\n"
                    + "".join("+" + line + "\n" for line in AUTHORITY_BODY.splitlines())
                    + "*** End Patch"
                }
            ),
        ),
    ],
)
def test_authority_paths_come_from_the_decoded_arguments(target, shape):
    tool, raw = shape(target)
    assert authority_targets(tool, raw, CWD) == [(target, "v5")]


def test_relative_paths_need_an_absolute_cwd():
    raw = json.dumps({"path": f"codex/{RUN}/AUTHORITY.md", "content": AUTHORITY_BODY})
    assert authority_targets("write", raw, None) == []
    assert document(AUTHORITY) == (CWD, RUN, "authority")
    assert closeout_path(AUTHORITY) == CLOSEOUT


def collected(**changes):
    row = {
        "path": CLOSEOUT,
        "kind": "run_closeout",
        "sha256": "b" * 64,
        "line1": CLOSEOUT_HEADER,
        "file_mtime": AT + timedelta(hours=2),
        "repo_origin": "example/project",
        "protocol": "v5",
    }
    row.update(changes)
    return row


def authority_row(**changes):
    row = {
        "path": AUTHORITY,
        "kind": "authority",
        "sha256": "a" * 64,
        "line1": f"# Authority: project {RUN}",
        "file_mtime": AT,
        "repo_origin": "example/project",
        "protocol": "v5",
    }
    row.update(changes)
    return row


def check(rows=(), writes=(), *, protocol="v5", **kwargs):
    return project(AUTHORITY, AT, rows, writes, protocol=protocol, **kwargs)


def test_collected_closeout_ends_the_run_and_names_the_repository():
    result = check([authority_row(), collected()])
    assert (result.repo, result.end) == ("example/project", AT + timedelta(hours=2))
    assert check([authority_row()]).end is None
    assert check([authority_row()]).repo == "example/project"
    # Without collected documents a captured remote names the repository; a header never does.
    assert check(origins=["Example/Project"]).repo == "example/project"
    assert check().repo is None


@pytest.mark.parametrize(
    "bad",
    [
        {"line1": None},
        {"line1": CLOSEOUT_HEADER.replace(RUN, "run-20261123-2")},
        {"protocol": None},
        {"protocol": "v4"},
        {"protocol": "v5.5"},
    ],
)
def test_unqualified_collected_closeout_does_not_end_the_run(bad):
    assert check([collected(**bad)]).end is None


@pytest.mark.parametrize("case", ["hash", "origin", "malformed_origin", "missing_hash"])
def test_conflicting_or_malformed_copies_fail_closed(case):
    other = {
        "hash": {"machine": "b", "sha256": "c" * 64},
        "origin": {"repo_origin": "example/other"},
        "malformed_origin": {"repo_origin": "not an origin"},
        "missing_hash": {"sha256": None},
    }[case]
    result = check([collected(), collected(**other)])
    assert result.end is None
    if case != "hash":
        assert result.repo is None


def test_closeout_outside_the_window_is_ignored():
    assert check([collected(file_mtime=AT - timedelta(seconds=1))]).end is None
    following = AT + timedelta(hours=1)
    bounded = check([collected()], following=following)
    assert (bounded.end, bounded.following) == (None, following)
    assert check([collected()], tied=True).end is None


def test_collected_authority_cannot_change_the_protocol_of_the_run():
    assert check([authority_row(protocol="v5.5"), collected()]).end is None


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        ("## Landed\n- 4 pull requests merged.", 4),
        ("## Landed\n- 0 PRs merged.", 0),
        ("## Landed\n- #1 task\n## Other\n- 2 PRs merged.", None),
        ("## Landed\n- 1 PRs merged.\n- 2 PRs merged.", None),
        ("## Landed\n- 9 proposed pull requests.", None),
    ],
)
def test_merge_count_requires_a_unique_explicit_landed_total(report, expected):
    body = CLOSEOUT_BODY.split("## Landed")[0] + report
    observed = closeout_write(
        "Write", write(CLOSEOUT, body), CLOSEOUT, CWD, AT, AT + timedelta(seconds=1)
    )
    assert observed is not None
    assert check(writes=[observed]).merged_prs == expected


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        (
            (
                "## Landed\n- #1 First\n\n## Measures\n\n"
                "| Metric | Target | Whole run | Busiest three hours |\n"
                "| --- | --- | --- | --- |\n"
                "| Merges | - | 85 (3.826/h) | 36 (12/h) |\n"
            ),
            85,
        ),
        (
            (
                "## Measures\n\n"
                "| Metric | Target | Whole run | Busiest three hours |\n"
                "| --- | --- | ---: | ---: |\n"
                "| Merges | - | 0 (0/h) | 0 (0/h) |\n"
            ),
            0,
        ),
        (
            (
                "## Measures\n\n"
                "| Metric | Whole run | Busiest three hours |\n"
                "| --- | --- | --- |\n"
                "| Merges | 14 | 6 |\n"
            ),
            14,
        ),
        (
            (
                "## Measures\n\n"
                "| Metric | Target | Whole run | Busiest three hours |\n"
                "| --- | --- | --- | --- |\n"
                "| **Merges** | - | **19** (3.1/h) | 8 (2.7/h) |\n"
            ),
            19,
        ),
        # Agreement between Landed bullet and Measures table succeeds; conflict fails closed.
        (
            (
                "## Landed\n- 85 PRs merged.\n\n## Measures\n\n"
                "| Metric | Target | Whole run | Busiest three hours |\n"
                "| --- | --- | --- | --- |\n"
                "| Merges | - | 85 (3.826/h) | 36 (12/h) |\n"
            ),
            85,
        ),
        (
            (
                "## Landed\n- 84 PRs merged.\n\n## Measures\n\n"
                "| Metric | Target | Whole run | Busiest three hours |\n"
                "| --- | --- | --- | --- |\n"
                "| Merges | - | 85 (3.826/h) | 36 (12/h) |\n"
            ),
            None,
        ),
        # Malformed Measures Merges cell must fail closed rather than falling back to Landed.
        (
            (
                "## Landed\n- 85 PRs merged.\n\n## Measures\n\n"
                "| Metric | Target | Whole run | Busiest three hours |\n"
                "| --- | --- | --- | --- |\n"
                "| Merges | - | 84? | 36 (12/h) |\n"
            ),
            None,
        ),
        (
            (
                "## Landed\n- 85 PRs merged.\n\n## Measures\n\n"
                "| Metric | Target | Whole run | Busiest three hours |\n"
                "| --- | --- | --- | --- |\n"
                "| Merges | - | 3.826/h | 36 (12/h) |\n"
            ),
            None,
        ),
        (
            (
                "## Landed\n- 85 PRs merged.\n\n## Measures\n\n"
                "| Metric | Target | Whole run | Busiest three hours |\n"
                "| --- | --- | --- | --- |\n"
                "| Merges | - | unknown | 36 (12/h) |\n"
            ),
            None,
        ),
        (
            (
                "## Landed\n- 85 PRs merged.\n\n## Measures\n\n"
                "| Metric | Target | Whole run | Busiest three hours |\n"
                "| --- | --- | --- | --- |\n"
                "| Merges | - | - | 36 (12/h) |\n"
            ),
            None,
        ),
        # Mismatched emphasis/code delimiters must be rejected.
        (
            (
                "## Measures\n\n"
                "| Metric | Target | Whole run | Busiest three hours |\n"
                "| --- | --- | --- | --- |\n"
                "| Merges | - | **19__ | 8 (2.7/h) |\n"
            ),
            None,
        ),
        # Missing Whole run column, rate-only cell, dash, duplicate row, other metric or wrong section fail closed.
        (
            "## Measures\n\n| Metric | Busiest three hours |\n| --- | --- |\n| Merges | 36 (12/h) |\n",
            None,
        ),
        (
            "## Measures\n\n| Metric | Target | Whole run |\n| --- | --- | --- |\n| Merges | - | 3.826/h |\n",
            None,
        ),
        (
            "## Measures\n\n| Metric | Target | Whole run |\n| --- | --- | --- |\n| Merges | - | - |\n",
            None,
        ),
        (
            (
                "## Measures\n\n| Metric | Target | Whole run |\n| --- | --- | --- |\n"
                "| Merges | - | 12 (2/h) |\n| Merges | - | 12 (2/h) |\n"
            ),
            None,
        ),
        (
            (
                "## Measures\n\n| Metric | Target | Whole run |\n| --- | --- | --- |\n"
                "| Lanes per merge | <2 | 1.5 |\n"
            ),
            None,
        ),
        (
            "## Other\n\n| Metric | Target | Whole run |\n| --- | --- | --- |\n| Merges | - | 5 |\n",
            None,
        ),
        (
            "## Notes\n\n```markdown\n## Measures\n| Metric | Whole run |\n| --- | --- |\n| Merges | 5 |\n```\n",
            None,
        ),
        # A 4-backtick block is not closed by a 3-backtick inner fence.
        (
            (
                "## Notes\n\n````markdown\n```\n## Measures\n"
                "| Metric | Whole run |\n| --- | --- |\n| Merges | 5 |\n````\n"
            ),
            None,
        ),
        # A fence line with an info string does not close an open fenced block.
        (
            (
                "## Notes\n\n```markdown\n```notclose\n## Measures\n"
                "| Metric | Whole run |\n| --- | --- |\n| Merges | 5 |\n```\n"
            ),
            None,
        ),
    ],
)
def test_measures_table_supplies_v55_merge_count_fail_closed(report, expected):
    body = f"{CLOSEOUT_HEADER}\nprotocol: v5.5\n\n{report}"
    observed = closeout_write(
        "Write", write(CLOSEOUT, body), CLOSEOUT, CWD, AT, AT + timedelta(seconds=1)
    )
    assert observed is not None
    assert check(writes=[observed], protocol="v5.5").merged_prs == expected


def test_transcript_write_alone_ends_the_run():
    observed = closeout_write(
        "Write",
        write(CLOSEOUT, CLOSEOUT_BODY),
        CLOSEOUT,
        CWD,
        AT + timedelta(hours=3),
        AT + timedelta(hours=3, seconds=1),
    )
    assert observed is not None and observed.protocol == "v5" and observed.sha256
    assert check(writes=[observed]).end == observed.ended
    # The collected copy of the same bytes keeps the earliest evidence; different bytes fail closed.
    same = collected(sha256=observed.sha256, file_mtime=AT + timedelta(hours=3, seconds=2))
    assert check([same], [observed]).end == observed.ended
    assert check([collected()], [observed]).end is None


@pytest.mark.parametrize(
    "body",
    [
        CLOSEOUT_BODY.replace("protocol: v5", "protocol: v4"),
        CLOSEOUT_BODY.replace(RUN, "run-20261123-2"),
        CLOSEOUT_BODY.replace("# Closeout:", "# Authority:"),
    ],
)
def test_unqualified_closeout_write_does_not_end_the_run(body):
    observed = closeout_write(
        "Write",
        write(CLOSEOUT, body),
        CLOSEOUT,
        CWD,
        AT + timedelta(hours=1),
        AT + timedelta(hours=1),
    )
    assert observed is not None and observed.protocol is None
    assert check(writes=[observed]).end is None


def test_an_edit_needs_a_later_collected_copy():
    edit = closeout_write(
        "Edit",
        json.dumps({"file_path": CLOSEOUT, "old_string": "a", "new_string": "b"}),
        CLOSEOUT,
        CWD,
        AT + timedelta(hours=2, microseconds=500),
        AT + timedelta(hours=2, seconds=1),
    )
    assert edit is not None and edit == CloseoutWrite(edit.started, edit.ended, None, None)
    assert check(writes=[edit]).end is None
    assert check([collected(file_mtime=AT + timedelta(hours=1))], [edit]).end is None
    # A copy saved in the same whole second as the edit's start stands in for it.
    assert check([collected(file_mtime=AT + timedelta(hours=2))], [edit]).end == AT + timedelta(
        hours=2
    )


def test_latest_write_must_be_unique_and_other_paths_are_untouched():
    first = CloseoutWrite(AT + timedelta(hours=1), AT + timedelta(hours=2), "d" * 64, "v5")
    second = CloseoutWrite(
        AT + timedelta(hours=1, minutes=1), AT + timedelta(hours=2), "e" * 64, "v5"
    )
    assert check(writes=[first, second]).end is None
    assert closeout_write("Write", write(AUTHORITY, CLOSEOUT_BODY), CLOSEOUT, CWD, AT, AT) is None
    assert closeout_write("Write", write(CLOSEOUT, CLOSEOUT_BODY), AUTHORITY, CWD, AT, AT) is None


@pytest.mark.parametrize(
    ("path", "queued"),
    [
        (AUTHORITY, True),
        (f"codex/{RUN}/AUTHORITY.md", True),  # a relative path, as the Codex parser keeps it
        (f"xcodex/{RUN}/AUTHORITY.md", False),
        (f"{CWD}/codex/{RUN}/PLAN.md", False),
        (f"{CWD}/codex/archive/AUTHORITY.md", False),
    ],
)
def test_migration_queues_roots_of_absolute_and_relative_authority_writes(path, queued):
    """The 053 backfill's path pattern, read from the migration (the same POSIX regex in Python)."""
    import re
    from pathlib import Path

    import agent_history

    sql = (
        Path(agent_history.__file__).parent / "sql" / "migrations" / "053_loop_protocol.sql"
    ).read_text()
    (pattern,) = re.findall(r"WHERE f\.path ~ '([^']+)'", sql)
    assert bool(re.search(pattern, path)) is queued


def test_aliased_collected_and_captured_origins_agree_while_distinct_fail_closed():
    aliases = {"old-org/project": "new-org/project"}
    result = check(
        [
            authority_row(repo_origin="old-org/project"),
            collected(repo_origin="new-org/project"),
        ],
        aliases=aliases,
    )
    assert (result.repo, result.end) == ("new-org/project", AT + timedelta(hours=2))
    by_remote = check(origins=["old-org/project", "new-org/project"], aliases=aliases)
    assert by_remote.repo == "new-org/project"
    # Distinct repositories still fail closed even when aliases are present.
    conflict = check(
        [
            authority_row(repo_origin="old-org/project"),
            collected(repo_origin="other/project"),
        ],
        aliases=aliases,
    )
    assert (conflict.repo, conflict.end) == (None, None)
    malformed = check(
        [authority_row(repo_origin="old-org/project"), collected(repo_origin="not an origin")],
        aliases=aliases,
    )
    assert (malformed.repo, malformed.end) == (None, None)


def test_census_fills_a_merge_total_the_closeout_does_not_state():
    stated = CLOSEOUT_BODY.replace("## Landed\n", "## Landed\n- 3 pull requests merged.\n", 1)
    assert stated != CLOSEOUT_BODY

    def written(body):
        return [closeout_write("Write", write(CLOSEOUT, body), CLOSEOUT, CWD, AT, AT)]

    def total(rows, writes=(), **kwargs):
        return check(rows, writes, **kwargs).merged_prs

    sha = hashlib.sha256(stated.encode()).hexdigest()
    assert total([collected(merged_count=9, sha256=sha)], written(stated)) == 3
    sha = hashlib.sha256(CLOSEOUT_BODY.encode()).hexdigest()
    assert total([collected(merged_count=9, sha256=sha)], written(CLOSEOUT_BODY)) == 9
    assert total([collected(merged_count=9)]) == 9
    # An unqualified closeout does not end the run, but its folder's census still belongs to it.
    bad = check([collected(merged_count=9, line1=None)])
    assert (bad.end, bad.merged_prs) == (None, 9)
    # Copies that disagree, a closeout outside the window and a reused folder supply nothing.
    copies = [collected(merged_count=9), collected(merged_count=8, machine="other")]
    assert total(copies) is None
    assert total([collected(merged_count=9), collected(machine="other")]) == 9
    assert total([collected(merged_count=9, file_mtime=AT - timedelta(days=1))]) is None
    assert total([collected(merged_count=9)], shared=True) is None


HEREDOC_BODY = (
    f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: Claude Code\n\nIt's `quoted` $text.\n"
)


def heredoc(command, key="command"):
    return json.dumps({key: command})


@pytest.mark.parametrize(
    ("tool", "key", "command"),
    [
        ("Bash", "command", "cat > $R/AUTHORITY.md <<'EOF'\n{}EOF"),
        ("bash", "command", 'cat <<"EOF" > "$R"/AUTHORITY.md\n{}EOF\n'),
        ("functions.exec_command", "cmd", "cat >'codex/x/AUTHORITY.md' <<'E O'\n{}E O\n"),
        (
            "bash",
            "command",
            "cd x || exit 1\ncat > $R/AUTHORITY.md <<'EOF' && echo ok || true\n{}EOF",
        ),
        (
            "bash",
            "command",
            "make 2>&1 | tail; cat > $R/AUTHORITY.md <<'EOF'\n{}EOF\nif x; then y; fi",
        ),
        ("shell", "command", "(cat > $R/AUTHORITY.md <<'EOF'\n{}EOF\n)"),
        (
            "run_command",
            "CommandLine",
            (
                'set -e; R=codex/x; test ! -e $R && mkdir -p "$R/a b" # don\'t\n'
                "cat > $R/AUTHORITY.md <<'A'; cat > $R/PLAN.md <<B\n{}A\nplan $R\nB\necho done | cat"
            ),
        ),
    ],
)
def test_a_quoted_heredoc_yields_its_literal_authority_body(tool, key, command):
    found = authority_heredoc(tool, heredoc(command.replace("{}", HEREDOC_BODY), key))
    assert found is not None
    assert (found.line1, found.protocol, found.body) == (
        f"# Authority: project {RUN}",
        "v5.5",
        HEREDOC_BODY,
    )


def test_a_tab_stripping_heredoc_loses_only_its_leading_tabs():
    command = "cat > $R/AUTHORITY.md <<-'EOF'\n\t" + HEREDOC_BODY + "\tEOF\n"
    found = authority_heredoc("Bash", heredoc(command))
    assert found is not None and found.body == HEREDOC_BODY


def test_v56_authority_heredoc_and_closeout_require_matching_protocol():
    body = AUTHORITY_BODY.replace("v5", "v5.6")
    assert authority_targets("Write", write(AUTHORITY, body), CWD) == [(AUTHORITY, "v5.6")]
    found = authority_heredoc("Bash", heredoc(GOOD.replace("v5.5", "v5.6")))
    assert found is not None and found.protocol == "v5.6"
    v56_closeout = closeout_write(
        "Write",
        write(CLOSEOUT, CLOSEOUT_BODY.replace("v5", "v5.6")),
        CLOSEOUT,
        CWD,
        AT + timedelta(hours=1),
        AT + timedelta(hours=1, seconds=1),
    )
    assert v56_closeout is not None and v56_closeout.protocol == "v5.6"
    assert check(writes=[v56_closeout], protocol="v5.6").end == v56_closeout.ended
    assert check([collected(protocol="v5.5")], protocol="v5.6").end is None
    assert check([collected(protocol="v5.6")], protocol="v5.5").end is None


GOOD = "cat > $R/AUTHORITY.md <<'EOF'\n" + HEREDOC_BODY + "EOF\n"


@pytest.mark.parametrize(
    "command",
    [
        GOOD.replace("'EOF'", "EOF"),
        GOOD.replace("'EOF'", "\\EOF"),
        GOOD.replace(" > ", " >> "),
        GOOD.replace("AUTHORITY.md", "NOTES.md"),
        GOOD.replace("AUTHORITY.md", "OLD-AUTHORITY.md"),
        GOOD.replace("cat >", "sed s/a/b/ >"),
        GOOD.replace("<<'EOF'\n", "<<'EOF' | cat\n").replace("> $R/AUTHORITY.md ", ""),
        GOOD.removesuffix("EOF\n"),
        GOOD + GOOD,
        GOOD.replace("# Authority", "Note\n# Authority"),
        GOOD.replace("v5.5", "v4"),
        GOOD.replace(RUN, "run-20261332-1"),
        "printf '%s' '" + HEREDOC_BODY.replace("'", "") + "' > $R/AUTHORITY.md",
        # The same command as text: inside another heredoc, a string, a comment or a substitution.
        "cat > review.md <<'OUTER'\n" + GOOD + "OUTER\n",
        'echo "' + GOOD.replace('"', "").replace("`", "") + '"',
        "x=$(cat <<'Q'\nit's\nQ\n)\n" + GOOD,
        "# cat > $R/AUTHORITY.md <<'EOF'\n" + HEREDOC_BODY.replace("`", "").replace("'", ""),
        "write() { " + GOOD + "}",
        # The call succeeds although the command may never have run.
        "false && " + GOOD + "true",
        "true || " + GOOD,
        "false &&\n" + GOOD + "true",
        "false && x 2>&1 | " + GOOD + "true",
        "false && (\n" + GOOD + ")\ntrue",
        "write() {\n" + GOOD + "}\ntrue",
        "function write {\n" + GOOD + "}\ntrue",
        "if false; then\n" + GOOD + "fi",
        "for x in $none; do\n" + GOOD + "done",
        "case x in y)\n" + GOOD + ";; esac",
        "test -e $R && exit 0\n" + GOOD,
        "exit\n" + GOOD,
    ],
)
def test_other_shell_text_yields_no_authority(command):
    assert authority_heredoc("Bash", heredoc(command)) is None
    assert authority_heredoc("Bash", heredoc(GOOD)) is not None
    assert authority_heredoc("Read", heredoc(GOOD)) is None


@pytest.mark.parametrize(
    ("target", "fits"),
    [
        (AUTHORITY, True),
        ("$R/AUTHORITY.md", True),
        ("AUTHORITY.md", True),
        (f"./codex/{RUN}/AUTHORITY.md", True),
        (f"$ROOT/codex/{RUN}/AUTHORITY.md", True),
        (f"{CWD}/codex/${{RUN}}/AUTHORITY.md", True),
        (f"~/codex/{RUN}/AUTHORITY.md", True),
        (f"/scratch/codex/{RUN}/AUTHORITY.md", False),
        ("/scratch/$X/AUTHORITY.md", False),
        ("$ROOT/fixture/AUTHORITY.md", False),
        ("fixture/AUTHORITY.md", False),
        ("$R/../AUTHORITY.md", False),
        ("$ROOT/wrong/${RUN}/AUTHORITY.md", False),
        ("$ROOT/codex/${RUN}/AUTHORITY.md", True),
        ("$ROOT/codex/run-$DAY-$N/AUTHORITY.md", True),
        ("$ROOT/codex/other-$DAY/AUTHORITY.md", False),
        ("${X%/*}/codex/$RUN/AUTHORITY.md", True),
        (f"$A/{RUN}/codex/$B/AUTHORITY.md", False),
    ],
)
def test_a_heredoc_target_fits_a_path_only_by_its_literal_parts(target, fits):
    assert heredoc_names(target, AUTHORITY) is fits


@pytest.mark.parametrize(
    ("tool", "raw"),
    [
        (
            "Edit",
            json.dumps(
                {"file_path": AUTHORITY, "old_string": "Root: Codex\n", "new_string": "Root: pi\n"}
            ),
        ),
        (
            "MultiEdit",
            json.dumps(
                {
                    "file_path": AUTHORITY,
                    "edits": [
                        {"old_string": "Root: Codex\n", "new_string": "Root: pi\n"},
                        {"old_string": "Scope.\n", "new_string": "Updated.\n"},
                    ],
                }
            ),
        ),
        (
            "edit",
            json.dumps(
                {"path": AUTHORITY, "edits": [{"oldText": "Root: Codex", "newText": "Root: pi"}]}
            ),
        ),
        (
            "edit_file",
            json.dumps({"Path": AUTHORITY, "Target": "Root: Codex", "Replacement": "Root: pi"}),
        ),
        (
            "Write",
            json.dumps(
                {
                    "file_path": AUTHORITY,
                    "content": f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: pi\n\nScope.\n",
                }
            ),
        ),
        (
            "apply_patch",
            (
                "*** Begin Patch\n"
                f"*** Update File: {AUTHORITY}\n"
                "@@\n"
                " protocol: v5.5\n"
                "-Root: Codex\n"
                "+Root: pi\n"
                "*** End Patch\n"
            ),
        ),
        (
            "FileChange",
            json.dumps(
                {
                    AUTHORITY: {
                        "type": "update",
                        "unified_diff": "@@ -2,3 +2,3 @@\n protocol: v5.5\n-Root: Codex\n+Root: pi\n",
                    }
                }
            ),
        ),
    ],
)
def test_apply_authority_edit_reconstructs_structured_updates(tool, raw):
    initial = f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: Codex\n\nScope.\n"
    touched, updated = apply_authority_edit(initial, tool, raw, AUTHORITY, CWD)
    assert touched is True
    assert updated is not None
    assert "Root: pi\n" in updated and "Root: Codex" not in updated


def test_apply_authority_edit_ignores_other_paths_and_fails_closed():
    initial = f"# Authority: project {RUN}\nprotocol: v5.5\nRoot: Codex\n\nScope.\n"
    other = json.dumps(
        {"file_path": f"{CWD}/codex/{RUN}/PLAN.md", "old_string": "a", "new_string": "b"}
    )
    assert apply_authority_edit(initial, "Edit", other, AUTHORITY, CWD) == (False, initial)
    missing = json.dumps(
        {"file_path": AUTHORITY, "old_string": "Root: Absent\n", "new_string": "Root: pi\n"}
    )
    assert apply_authority_edit(initial, "Edit", missing, AUTHORITY, CWD) == (True, None)
    delete_patch = f"*** Begin Patch\n*** Delete File: {AUTHORITY}\n*** End Patch\n"
    assert apply_authority_edit(initial, "apply_patch", delete_patch, AUTHORITY, CWD) == (
        True,
        None,
    )
    move_onto = json.dumps(
        {
            f"{CWD}/codex/{RUN}/DRAFT.md": {
                "type": "update",
                "move_path": AUTHORITY,
                "unified_diff": "@@ -1 +1 @@\n-old\n+new\n",
            }
        }
    )
    assert apply_authority_edit(initial, "FileChange", move_onto, AUTHORITY, CWD) == (True, None)
    rel_move_onto = json.dumps(
        {
            "DRAFT.md": {
                "type": "update",
                "move_path": "AUTHORITY.md",
                "unified_diff": "@@ -1 +1 @@\n-old\n+new\n",
            }
        }
    )
    assert apply_authority_edit(
        initial, "FileChange", rel_move_onto, AUTHORITY, f"{CWD}/codex/{RUN}"
    ) == (True, None)
    update_and_move_onto = json.dumps(
        {
            AUTHORITY: {
                "type": "update",
                "unified_diff": "@@ -2,3 +2,3 @@\n protocol: v5.5\n-Root: Codex\n+Root: pi\n",
            },
            f"{CWD}/codex/{RUN}/DRAFT.md": {
                "type": "update",
                "move_path": AUTHORITY,
                "unified_diff": "@@ -1 +1 @@\n-a\n+b\n",
            },
        }
    )
    assert apply_authority_edit(initial, "FileChange", update_and_move_onto, AUTHORITY, CWD) == (
        True,
        None,
    )


def test_truncated_authority_target_resolves_relative_paths():
    run_dir = f"{CWD}/codex/{RUN}"
    cut_auth = '{"file_path": "AUTHORITY.md", "old_string": "Root: pi", "new_string": "cut'
    full_auth = json.dumps(
        {"file_path": "AUTHORITY.md", "old_string": "Root: pi", "new_string": "Root: Codex"}
    )
    cut_plan = '{"file_path": "PLAN.md", "old_string": "See AUTHORITY.md", "new_string": "cut'
    full_plan = json.dumps(
        {"file_path": "PLAN.md", "old_string": "See AUTHORITY.md", "new_string": "Done"}
    )
    assert truncated_authority_target("Edit", cut_auth, AUTHORITY, run_dir, input_truncated=True)
    assert truncated_authority_target("Edit", full_auth, AUTHORITY, run_dir, input_truncated=False)
    assert not truncated_authority_target(
        "Edit", cut_plan, AUTHORITY, run_dir, input_truncated=True
    )
    assert not truncated_authority_target(
        "Edit", full_plan, AUTHORITY, run_dir, input_truncated=False
    )
    sibling_dir = f"{CWD}/codex/other"
    cut_patch = (
        f'{{"input": "*** Begin Patch\\n*** Update File: ../{RUN}/AUTHORITY.md\\n@@\\n-Root: pi'
    )
    assert truncated_authority_target(
        "apply_patch", cut_patch, AUTHORITY, sibling_dir, input_truncated=True
    )
    full_fc_move = json.dumps(
        {
            "DRAFT.md": {
                "type": "update",
                "move_path": "AUTHORITY.md",
                "unified_diff": "@@ -1 +1 @@\n-old\n+new\n",
            }
        }
    )
    assert truncated_authority_target(
        "FileChange", full_fc_move, AUTHORITY, run_dir, input_truncated=False
    )
    cut_fc_move = '{"DRAFT.md": {"type": "update", "move_path": "AUTHORITY.md", "unified_diff": "'
    assert truncated_authority_target(
        "FileChange", cut_fc_move, AUTHORITY, run_dir, input_truncated=True
    )
    cut_fc_other = '{"PLAN.md": {"type": "update", "move_path": null, "unified_diff": "+See '
    assert not truncated_authority_target(
        "FileChange", cut_fc_other, AUTHORITY, CWD, input_truncated=True
    )
    assert truncated_authority_target("edit", None, AUTHORITY, CWD, input_truncated=True)

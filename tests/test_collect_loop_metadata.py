"""Metadata collection crosses the filesystem and explicit git-origin boundary."""

import hashlib
import json
import os
import subprocess

import pytest

from agent_history import collect_loop_metadata as cm


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "unrelated-checkout-name"
    root.mkdir()
    subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "add",
            "origin",
            "https://example.org/sample/project.git",
        ],
        check=True,
    )
    (root / "codex").mkdir()
    return root


def write(repo, name, data):
    path = repo / "codex" / name
    path.write_bytes(data)
    return path


def test_metadata_only_stream_hash_and_origin(repo):
    header = "# Closeout: sample/project loop12 · Charter: " + "a" * 64
    closeout = (header + "\n").encode() + b"private body\n" * 200_000
    charter = b"x" * (3 * 1024 * 1024)  # no newline: first-line retention must remain bounded
    write(repo, "closeout-project-loop12.md", closeout)
    write(repo, "charter-project-loop12.md", charter)
    write(repo, "closeout-project-loop12.md.tmp", b"not a source")
    rows = list(cm.metadata(repo, "test-machine"))
    assert len(rows) == 2
    expected = {
        "machine",
        "path",
        "kind",
        "sha256",
        "line1",
        "file_mtime",
        "repo_origin",
        "landed_count",
        "parked_count",
        "task_ids",
        "protocol",
        "merged_count",
    }
    assert {name for name, _ in cm.COLS} == expected
    assert cm.KEY == ["machine", "kind", "path"]
    for row in rows:
        assert set(row) == expected
        assert row["repo_origin"] == "sample/project"
        assert row["file_mtime"].tzinfo is not None
        raw = charter if row["kind"] == "charter" else closeout
        assert row["sha256"] == hashlib.sha256(raw).hexdigest()
        assert row["line1"] == (None if row["kind"] == "charter" else header)
        # The oversize charter is not read for task IDs; a closeout never carries them.
        assert row["task_ids"] is None
    match = cm.CLOSEOUT_HEADER.fullmatch(header)
    assert match is not None
    assert match.groups() == ("sample/project", "loop12", "a" * 64)
    subprocess.run(["git", "-C", str(repo), "remote", "remove", "origin"], check=True)
    assert all(row["repo_origin"] is None for row in cm.metadata(repo, "test-machine"))


@pytest.mark.parametrize(
    "header",
    [
        "# Closeout: project loop12 · Charter: " + "a" * 64,
        "# Closeout: sample/project loop12 · Charter: " + "A" * 64,
        "# Closeout: sample/project loop12 · Charter: " + "a" * 64 + " extra",
        "arbitrary private first line",
        "# Loop: sample/project loop12 · Goal: " + "a" * 64,
        "# Closeout: project loop12 · Charter: " + "a" * 64 + "x" * 5000,
    ],
)
def test_only_qualified_header_retained(repo, header):
    write(repo, "closeout-project-loop12.md", (header + "\nbody").encode())
    row = next(cm.metadata(repo, "test-machine"))
    valid = header == "# Closeout: project loop12 · Charter: " + "a" * 64
    assert row["line1"] == (header if valid else None)


@pytest.mark.parametrize("kind", ["file", "directory", "fifo"])
def test_refuses_links_and_special_files(repo, tmp_path, kind):
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "charter-project-loop12.md"
    target.write_bytes(b"outside")
    if kind == "directory":
        (repo / "codex").rmdir()
        (repo / "codex").symlink_to(outside, target_is_directory=True)
    elif kind == "file":
        (repo / "codex" / target.name).symlink_to(target)
    else:
        os.mkfifo(repo / "codex" / target.name)
    errors = []
    assert list(cm.metadata(repo, "test-machine", errors)) == []
    assert errors and all(e["step"] == "loop_run_metadata" for e in errors)


@pytest.mark.parametrize("race", ["rewrite", "replace", "symlink", "parent", "root"])
def test_rejects_changed_snapshots(repo, monkeypatch, race):
    path = write(repo, "charter-project-loop12.md", b"before")
    original = cm.hashlib.sha256

    def raced(*args, **kwargs):
        if race == "rewrite":
            path.write_bytes(b"after!")
        elif race == "replace":
            path.unlink()
            path.write_bytes(b"before")
        elif race == "symlink":
            replacement = repo / "outside.md"
            replacement.write_bytes(b"before")
            path.unlink()
            path.symlink_to(replacement)
        elif race == "parent":
            (repo / "codex").rename(repo / "old-codex")
            (repo / "codex").mkdir()
            write(repo, path.name, b"before")
        else:
            repo.rename(repo.with_name("old-root"))
            repo.mkdir()
            (repo / "codex").mkdir()
            write(repo, path.name, b"before")
        return original(*args, **kwargs)

    monkeypatch.setattr(cm.hashlib, "sha256", raced)
    errors = []
    assert list(cm.metadata(repo, "test-machine", errors)) == []
    assert errors and errors[0]["step"] == "loop_run_metadata"


def test_stream_reads_are_bounded(repo, monkeypatch):
    data = b"x" * (4 * 1024 * 1024 + 17)
    write(repo, "charter-project-loop12.md", data)
    original = cm.os.fdopen
    reads = []

    class Bounded:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.handle.close()

        def fileno(self):
            return self.handle.fileno()

        def readline(self, size):
            assert 0 < size <= 4096
            return self.handle.readline(size)

        def read(self, size=-1):
            assert 0 < size <= 1024 * 1024
            reads.append(size)
            return self.handle.read(size)

    monkeypatch.setattr(cm.os, "fdopen", lambda *a, **kw: Bounded(original(*a, **kw)))
    assert next(cm.metadata(repo, "test-machine"))["sha256"] == hashlib.sha256(data).hexdigest()
    # Reads are bounded by the initial snapshot size, not an ever-moving EOF.
    assert sum(reads) == len(data) - cm.MAX_LINE1_BYTES


HEADER = "# Closeout: sample/project loop12 · Charter: " + "a" * 64


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # Bullets, with a duplicate, a subtask, a second ID inside an entry (a reference, not an
        # entry) and a mention outside both sections.
        (
            (
                "Preamble ABC-0009.\n## Landed\n- ABC-0001 (first): 1a2b3c.\n- ABC-0002, ABC-0001 again.\n"
                "- XY2-0003.1.2 (subtask) and DEF-0004\n## Parked\n- ABC-0005: needs the owner.\n"
                "## For ratification\n- ABC-0006 is not landed or parked.\n## Notes\nABC-0007.\n"
            ),
            (3, 1),
        ),
        # A table and level-3 sub-headings stay inside their section; trailing heading text is allowed.
        (
            (
                "## Landed (about 40 tasks)\n| Task | SHA |\n| --- | --- |\n| ABC-0001 (x) | `abc` |\n"
                "| ABC-0002 (y) | `def` |\n### Release\n- ABC-0003 released.\n## PARKED and waiting\n"
                "| ABC-0004 | owner |\n"
            ),
            (3, 1),
        ),
        # Missing sections are unknown; an empty one is a known zero.
        ("## Landed\nNothing shipped.\n## Notes\nABC-0001\n", (0, None)),
        ("## Notes\nABC-0001\n", (None, None)),
        ("## Parked\n\n## Landed\n- ABC-0001\n", (1, 0)),
        # Lower case, embedded and partial shapes do not open an entry; bold, code and numbered
        # entries do; repeated sections are combined.
        (
            (
                "## Landed\n- abc-0001\n- xABC-0002\n- ABC-0003x\n- ABC-\n- -0004\n- ABC-0005-6\n"
                "- loop12-lane\n- (ABC-0010) in brackets\n## Notes\n## Landed again\n- **ABC-0008** bold\n"
                "* `ABC-0007` code\n1. ABC-0009 numbered\n- ABC-0007 again\n"
            ),
            (3, None),
        ),
        # A task named in prose is a reference, not a landed entry.
        ("## Landed\nNone. Only one commit changes source: ABC-0290 (repin).\n", (0, None)),
        # A heading inside a fenced block does not open or close a section, and a list item inside
        # one is code, not an entry.
        (
            "## Notes\n```\n## Landed\n- ABC-0001\n```\n## Landed\n```\n## Parked\n- ABC-0002\n```\n",
            (0, None),
        ),
        ("## Landed\n- ABC-0001\n~~~\n- ABC-0002\n~~~\n- ABC-0003\n", (2, None)),
        # Level 1 and level 3 headings are not section boundaries.
        ("### Landed\nABC-0001\n# Landed\nABC-0002\n", (None, None)),
    ],
)
def test_closeout_counts(body, expected):
    assert cm.closeout_counts(body) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # Issue-number rows in a list and in a table count, in bold and code too; the second
        # column of a row is a reference and a repeat is one entry.
        (
            (
                "## Landed\n- #101 (first)\n- **#102** bold\n* `#103` code\n1. #104 numbered\n- #101 again\n"
                "| #105 (table) | see #106 |\n## Parked\n- #201: needs the owner\n| #202 | owner |\n"
            ),
            (5, 2),
        ),
        # Task IDs and issue numbers are counted together, as distinct entries.
        ("## Landed\n- ABC-0001\n- #1\n- #1 repeated\n## Parked\n- ABC-0002\n- #2\n", (2, 2)),
        # Prose, headings, links, longer digit runs and embedded hashes are not entries.
        (
            (
                "## Landed\n#301 starts a line\n# 302\nNothing but #303 in prose.\n- see #304\n- [#305](u)\n"
                "- #12345678 too long\n- #306x\n- ##307\n- a#308\n- #309.5\n- #\n- #-1\n"
            ),
            (0, None),
        ),
        # A fenced block holds code, and a heading in another section ends the section.
        ("## Landed\n```\n- #401\n```\n- #402\n## Notes\n- #403\n", (1, None)),
    ],
)
def test_closeout_counts_issue_number_rows(body, expected):
    assert cm.closeout_counts(body) == expected


def test_charter_first_wave_ignores_issue_number_rows():
    assert cm.charter_task_ids("## First wave\n- #11 (row)\n- APP-0001\n| #12 | x |\n") == [
        "APP-0001"
    ]


def test_collected_issue_number_counts_leave_only_as_integers(repo):
    body = "## Landed\n- #101 (confidential title)\n- #102\n## Parked\n- #103\n"
    write(repo, "closeout-project-loop12.md", f"{HEADER}\n{body}".encode())
    row = next(cm.metadata(repo, "test-machine"))
    assert (row["landed_count"], row["parked_count"]) == (2, 1)
    assert row["task_ids"] is None
    assert not any("confidential" in str(value) or "#10" in str(value) for value in row.values())


def test_collected_closeout_counts_only_leave_as_integers(repo):
    body = "## Landed\n- ABC-0001 (confidential title)\n- ABC-0002\n## Parked\n- ABC-0003\n"
    write(repo, "closeout-project-loop12.md", f"{HEADER}\n{body}".encode())
    write(repo, "charter-project-loop12.md", body.encode())
    rows = {row["kind"]: row for row in cm.metadata(repo, "test-machine")}
    assert (rows["closeout"]["landed_count"], rows["closeout"]["parked_count"]) == (2, 1)
    # Charters and unqualified closeouts are never counted.
    assert (rows["charter"]["landed_count"], rows["charter"]["parked_count"]) == (None, None)
    assert not any(
        "confidential" in str(value) or "ABC-" in str(value)
        for row in rows.values()
        for value in row.values()
    )
    write(repo, "closeout-project-loop12.md", f"# Closeout: draft\n{body}".encode())
    row = next(r for r in cm.metadata(repo, "test-machine") if r["kind"] == "closeout")
    assert (row["line1"], row["landed_count"], row["parked_count"]) == (None, None, None)


def test_oversize_or_undecodable_closeout_is_not_counted(repo):
    body = "## Landed\n- ABC-0001\n## Parked\n"
    padding = "x" * (cm.MAX_COUNT_BYTES + 1)
    write(repo, "closeout-project-loop12.md", f"{HEADER}\n{body}{padding}\n".encode())
    row = next(cm.metadata(repo, "test-machine"))
    assert row["line1"] == HEADER
    assert (row["landed_count"], row["parked_count"]) == (None, None)
    write(repo, "closeout-project-loop12.md", f"{HEADER}\n{body}".encode() + b"\xff\n")
    row = next(cm.metadata(repo, "test-machine"))
    assert (row["landed_count"], row["parked_count"]) == (None, None)
    write(repo, "closeout-project-loop12.md", f"{HEADER}\n{body}".encode())
    row = next(cm.metadata(repo, "test-machine"))
    assert (row["landed_count"], row["parked_count"]) == (1, 0)


CHARTER = """# Charter: sample/project loop12

## Goal

Land APP-0001 and the rest of the first wave.

## First wave

Ordered as dispatched; every row names its task first.

| Task | Scope | Route | Note |
|---|---|---|---|
| APP-2433 (short title) | paths | worker | depends on APP-0002 |
| APP-1895.19 (dotted id) | paths | worker | |
| **APP-0003** | paths | senior | bold |
| `APP-0004` | paths | worker | code |
| APP-2433 (repeated) | paths | worker | |
| not-an-id | paths | worker | |
| see APP-0005 | paths | worker | id later in the row |

- APP-0006 as a list item
1. APP-0007 numbered
Prose naming APP-0008 is a reference.

### Sub-heading stays inside the section

- APP-0009.1.2.3 (three dot parts)
- APP-0010.1.2.3.4 (four dot parts: too many)
- APP-1234567 (seven digits: too long)
- ABCDEFGHIJKLMNOPQ-1 (seventeen-character prefix: too long)
- app-0011 (lower case)

```
| APP-0012 | inside a fence |
```

## Next heading

| APP-0013 (after the section) | paths | worker | |
- APP-0014 outside the first wave

## First wave (continued)

- APP-0015 joins the earlier section
- APP-0003 repeated
"""


def test_charter_first_wave_ids_in_order():
    assert cm.charter_task_ids(CHARTER) == [
        "APP-2433",
        "APP-1895.19",
        "APP-0003",
        "APP-0004",
        "APP-0006",
        "APP-0007",
        "APP-0009.1.2.3",
        "APP-0015",
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("# Charter\n\n## Goal\n\n- APP-0001\n", []),
        ("## First wave\n\nNo rows yet.\n", []),
        ("### First wave\n- APP-0001\n", []),
        ("## first WAVE\n- APP-0001\n", ["APP-0001"]),
        ("## Notes\n```\n## First wave\n- APP-0001\n```\n- APP-0002\n", []),
    ],
)
def test_charter_task_ids_only_from_first_wave_rows(body, expected):
    assert cm.charter_task_ids(body) == expected


def test_charter_task_ids_are_capped_after_dedupe():
    rows = "".join(
        f"- APP-{n} (row)\n- APP-{n} (again)\n" for n in range(1, cm.MAX_CHARTER_TASK_IDS + 50)
    )
    ids = cm.charter_task_ids("## First wave\n" + rows)
    assert len(ids) == cm.MAX_CHARTER_TASK_IDS == 200
    assert ids[:2] == ["APP-1", "APP-2"] and ids[-1] == f"APP-{cm.MAX_CHARTER_TASK_IDS}"


def test_collected_charter_keeps_only_first_wave_ids(repo):
    write(repo, "charter-project-loop12.md", CHARTER.encode())
    write(repo, "closeout-project-loop12.md", f"{HEADER}\n{CHARTER}".encode())
    rows = {row["kind"]: row for row in cm.metadata(repo, "test-machine")}
    assert rows["charter"]["task_ids"] == cm.charter_task_ids(CHARTER)
    assert rows["closeout"]["task_ids"] is None
    # Nothing else from the body leaves the module.
    assert not any(
        "short title" in str(value) or "Goal" in str(value) for value in rows["charter"].values()
    )
    write(repo, "charter-project-loop12.md", b"# Charter\n\nNo first wave.\n")
    assert next(cm.metadata(repo, "test-machine"))["task_ids"] == []
    write(repo, "charter-project-loop12.md", CHARTER.encode() + b"\xff\n")
    assert next(cm.metadata(repo, "test-machine"))["task_ids"] is None
    write(repo, "charter-project-loop12.md", CHARTER.encode() + b"x" * cm.MAX_COUNT_BYTES)
    assert next(cm.metadata(repo, "test-machine"))["task_ids"] is None


# ---- protocol line and the run-folder dialect --------------------------------------------------

RUN = "run-20261123-1"
AUTHORITY_HEADER = f"# Authority: sample/project {RUN}"
RUN_CLOSEOUT_HEADER = f"# Closeout: sample/project {RUN}"


def run_file(repo, folder, name, data):
    path = repo / "codex" / folder / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("# Title\nprotocol: v5\nbody\n", "v5"),
        ("# Title\n\n  \nprotocol: v4.1  \r\nbody\n", "v4.1"),
        ("# Title\r\nprotocol: v5\r\n", "v5"),
        # Anywhere but the first non-empty line after line 1 is not a declaration.
        ("# Title\nIntro.\nprotocol: v5\n", None),
        ("protocol: v5\n", None),
        # The token and its spelling are strict.
        ("# Title\nProtocol: v5\n", None),
        ("# Title\nprotocol:v5\n", None),
        ("# Title\nprotocol: V5\n", None),
        ("# Title\nprotocol: v5 (draft)\n", None),
        ("# Title\nprotocol: v05\n", None),
        ("# Title\nprotocol: five\n", None),
        ("# Title\nprotocol: v1234\n", None),
        ("# Title\n- protocol: v5\n", None),
        ("# Title\n", None),
    ],
)
def test_declared_protocol_line_is_strict(body, expected):
    from agent_history.loop_identity_run import declared_protocol

    assert declared_protocol(body) == expected


def test_charter_and_closeout_carry_their_declared_protocol(repo):
    write(
        repo, "charter-project-loop12.md", b"# Charter\nprotocol: v4\n## First wave\n- ABC-0001\n"
    )
    write(repo, "closeout-project-loop12.md", (HEADER + "\n\n## Landed\n- ABC-0001\n").encode())
    rows = {row["kind"]: row for row in cm.metadata(repo, "test-machine")}
    assert (rows["charter"]["protocol"], rows["charter"]["task_ids"], rows["charter"]["line1"]) == (
        "v4",
        ["ABC-0001"],
        None,
    )
    # A closeout without the line declares nothing; its counts are unchanged.
    assert (rows["closeout"]["protocol"], rows["closeout"]["landed_count"]) == (None, 1)


@pytest.mark.parametrize("protocol", ["v5", "v5.5", "v5.6"])
def test_run_folder_documents_are_collected_with_counts_and_protocol(repo, protocol):
    authority = (AUTHORITY_HEADER + f"\n\nprotocol: {protocol}\n\nPrivate scope.\n").encode()
    closeout = (
        RUN_CLOSEOUT_HEADER
        + f"\nprotocol: {protocol}\n\n## Landed\n- #12 First change\n- #13 Second change\n\n## Parked\n- #14 Waits\n\n"
        "## Decisions needed\n- #15 is only a reference.\n\n## Spend by role\n| role | calls |\n"
    ).encode()
    run_file(repo, RUN, "AUTHORITY.md", authority)
    run_file(repo, RUN, "CLOSEOUT.md", closeout)
    run_file(repo, RUN, "PLAN.md", b"not collected")
    errors = []
    rows = sorted(cm.metadata(repo, "test-machine", errors), key=lambda row: row["kind"])
    assert errors == []
    assert [
        (r["kind"], r["path"], r["line1"], r["protocol"], r["landed_count"], r["parked_count"])
        for r in rows
    ] == [
        (
            "authority",
            str(repo / "codex" / RUN / "AUTHORITY.md"),
            AUTHORITY_HEADER,
            protocol,
            None,
            None,
        ),
        (
            "run_closeout",
            str(repo / "codex" / RUN / "CLOSEOUT.md"),
            RUN_CLOSEOUT_HEADER,
            protocol,
            2,
            1,
        ),
    ]
    assert [r["sha256"] for r in rows] == [
        hashlib.sha256(authority).hexdigest(),
        hashlib.sha256(closeout).hexdigest(),
    ]
    assert all(r["repo_origin"] == "sample/project" and r["task_ids"] is None for r in rows)


@pytest.mark.parametrize(
    "suffix",
    [
        "sample/project run-20261123-2",  # another run's name
        "sample/project run-20261123-1 extra",
        "sample/project loop12",
        "sample/project run-20261123-1 · Charter: " + "a" * 64,
        None,  # each document carries the other document's header
    ],
)
def test_run_folder_header_must_name_its_folder(repo, suffix):
    authority = f"# Authority: {suffix}" if suffix else RUN_CLOSEOUT_HEADER
    closeout = f"# Closeout: {suffix}" if suffix else AUTHORITY_HEADER
    run_file(repo, RUN, "AUTHORITY.md", (authority + "\nprotocol: v5\n").encode())
    run_file(repo, RUN, "CLOSEOUT.md", (closeout + "\nprotocol: v5\n## Landed\n- #1 x\n").encode())
    rows = list(cm.metadata(repo, "test-machine"))
    assert len(rows) == 2
    assert all(
        r["line1"] is None and r["landed_count"] is None and r["protocol"] == "v5" for r in rows
    )


@pytest.mark.parametrize(
    "folder",
    [
        "run-20261332-1",
        "run-20261123-0",
        "run-2026112-1",
        "run-20261123-01",
        "run-20261123-1x",
        "runs",
    ],
)
def test_only_dated_run_folders_are_read(repo, folder):
    run_file(
        repo,
        folder,
        "AUTHORITY.md",
        (f"# Authority: sample/project {folder}\nprotocol: v5\n").encode(),
    )
    errors = []
    assert list(cm.metadata(repo, "test-machine", errors)) == []
    assert errors == []


def test_linked_run_folder_and_documents_are_refused(repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "AUTHORITY.md").write_bytes((AUTHORITY_HEADER + "\nprotocol: v5\n").encode())
    (repo / "codex" / RUN).symlink_to(outside, target_is_directory=True)
    errors = []
    assert list(cm.metadata(repo, "test-machine", errors)) == []
    assert errors and all(e["step"] == "loop_run_metadata" for e in errors)
    (repo / "codex" / RUN).unlink()
    (repo / "codex" / RUN).mkdir()
    (repo / "codex" / RUN / "AUTHORITY.md").symlink_to(outside / "AUTHORITY.md")
    errors = []
    assert list(cm.metadata(repo, "test-machine", errors)) == []
    assert errors


def test_run_folder_changed_during_read_is_rejected(repo, monkeypatch):
    run_file(repo, RUN, "AUTHORITY.md", (AUTHORITY_HEADER + "\nprotocol: v5\n").encode())
    original = cm.hashlib.sha256

    def raced(*args, **kwargs):
        folder = repo / "codex" / RUN
        folder.rename(repo / "codex" / "old-run")
        run_file(repo, RUN, "AUTHORITY.md", (AUTHORITY_HEADER + "\nprotocol: v5\n").encode())
        return original(*args, **kwargs)

    monkeypatch.setattr(cm.hashlib, "sha256", raced)
    errors = []
    assert list(cm.metadata(repo, "test-machine", errors)) == []
    assert errors and errors[0]["step"] == "loop_run_metadata"


def test_absent_checkout_is_skipped_without_error(tmp_path):
    missing = tmp_path / "absent-checkout"
    errors = []
    assert list(cm.metadata(missing, "test-machine", errors)) == []
    assert errors == []


def test_broken_symlink_and_non_directory_checkout_still_report_errors(tmp_path):
    dangling = tmp_path / "dangling-checkout"
    dangling.symlink_to(tmp_path / "missing-target")
    errors = []
    assert list(cm.metadata(dangling, "test-machine", errors)) == []
    assert errors == [
        {"repo": "dangling-checkout", "step": "loop_run_metadata", "error": "FileNotFoundError"}
    ]

    plain_file = tmp_path / "not-a-dir"
    plain_file.write_text("x", encoding="utf-8")
    errors = []
    assert list(cm.metadata(plain_file, "test-machine", errors)) == []
    assert errors == [
        {"repo": "not-a-dir", "step": "loop_run_metadata", "error": "NotADirectoryError"}
    ]


CENSUS_HEADER = (
    "repo,kind,number,lane,ledger,github,reason,returned_at,opened_at,merged_at,closed_at"
)
CENSUS = (
    CENSUS_HEADER
    + """
sample/project,pr,7,lane-a,merged,merged,,,2026-11-23T09:00:00Z,2026-11-23T10:00:00Z,2026-11-23T10:00:00Z
Sample/Project,pr,7,lane-b,merged,merged,listed twice,,,,
sample/other,pr,7,,merged,merged,"a quoted, reason",,,,
sample/project,pr,8,,closed,closed,red proof,,,,
sample/project,pr,9,,open,open,,,,,
sample/project,issue,10,,closed,merged,,,,,
"""
)


def census_rows(repo, census, *, closeout=RUN_CLOSEOUT_HEADER + "\nprotocol: v5.5\n"):
    run_file(repo, RUN, "AUTHORITY.md", (AUTHORITY_HEADER + "\nprotocol: v5.5\n").encode())
    run_file(repo, RUN, "CLOSEOUT.md", closeout.encode())
    if census is not None:
        run_file(repo, RUN, "census.csv", census)
    errors = []
    rows = {row["kind"]: row for row in cm.metadata(repo, "test-machine", errors)}
    assert rows["authority"]["merged_count"] is None
    return rows["run_closeout"], errors


@pytest.mark.parametrize("closeout", [RUN_CLOSEOUT_HEADER + "\nprotocol: v5.5\n", "Closed.\n"])
def test_census_leaves_only_the_number_of_distinct_merged_pull_requests(repo, closeout):
    row, errors = census_rows(repo, CENSUS.encode(), closeout=closeout)
    assert (row["merged_count"], errors) == (2, [])
    assert not any("reason" in str(value) or "lane-a" in str(value) for value in row.values())
    assert census_rows(repo, (CENSUS_HEADER + "\n").encode())[0]["merged_count"] == 0


@pytest.mark.parametrize(
    "census",
    [
        None,
        b"",
        CENSUS.replace("merged_at,closed_at", "closed_at,merged_at", 1).encode(),
        (CENSUS + "sample/project,pr,11\n").encode(),
        (CENSUS + "sample/project,pr,eleven,,merged,merged,,,,,\n").encode(),
        (CENSUS + "sample/project,commit,11,,merged,merged,,,,,\n").encode(),
        (CENSUS + ",pr,11,,merged,merged,,,,,\n").encode(),
        (CENSUS + 'sample/project,pr,11,,merged,merged,"cut off').encode(),
        CENSUS.encode() + b"\xff",
        (CENSUS + "sample/project,issue,10,,closed,closed,,,,,\n" * 30_000).encode(),
    ],
    ids=[
        "missing",
        "empty",
        "header",
        "short",
        "number",
        "kind",
        "repo",
        "quote",
        "utf8",
        "oversized",
    ],
)
def test_a_census_that_is_not_whole_and_well_formed_counts_nothing(repo, census):
    row, _ = census_rows(repo, census)
    assert row["merged_count"] is None and row["line1"] == RUN_CLOSEOUT_HEADER


def test_a_linked_or_changing_census_counts_nothing(repo, tmp_path, monkeypatch):
    outside = tmp_path / "outside.csv"
    outside.write_text(CENSUS)
    (repo / "codex" / RUN).mkdir()
    link = repo / "codex" / RUN / "census.csv"
    link.symlink_to(outside)
    row, errors = census_rows(repo, None)
    assert row["merged_count"] is None and errors
    link.unlink()
    run_file(repo, RUN, "census.csv", CENSUS.encode())
    original = cm.hashlib.sha256

    def raced(data):
        if data.startswith(b"repo,kind"):
            link.write_text(CENSUS + "sample/project,pr,12,,merged,merged,,,,,\n")
        return original(data)

    monkeypatch.setattr(cm.hashlib, "sha256", raced)
    row, errors = census_rows(repo, None)
    assert row["merged_count"] is None and row["line1"] == RUN_CLOSEOUT_HEADER
    assert [e["error"] for e in errors] == ["Changed"]


def make_receipt(
    merges=4,
    *,
    run=RUN,
    version=1,
    reconciled=True,
    whole_merges="same",
    digest="auto",
    extra=None,
):
    payload = {
        "version": version,
        "run": {
            "name": run,
            "id": "run-secret-id",
            "prefix": run,
            "repositories": [{"repo_id": 101, "repo": "sample/project", "aliases": []}],
        },
        "times": {
            "launched_at": "2026-11-23T09:00:00Z",
            "delivery_end_at": "2026-11-23T10:00:00Z",
            "final_close_at": "2026-11-23T10:30:00Z",
            "elapsed_s": 5400,
            "delivery_elapsed_s": 3600,
        },
        "counts": {
            "merges": merges,
            "merges_per_hour": 2.667,
            "delivery_merges_per_hour": 4.0,
            "pr_opened_here_merged": merges,
            "pr_inherited_merged": 1,
            "pr_inherited_total": 1,
            "pr_unmatched_merged": 1,
            "pr_unmatched_total": 1,
            "pr_closed_unmerged": 0,
            "pr_comparison": 0,
            "pr_release": 0,
            "pr_open": 0,
            "issue_closed": 3,
            "issue_released": 0,
            "issue_open": 0,
        },
        "speed": {
            "whole": {
                "start": "2026-11-23T09:00:00Z",
                "end": "2026-11-23T10:30:00Z",
                "delivery_end": "2026-11-23T10:00:00Z",
                "elapsed_s": 5400,
                "delivery_elapsed_s": 3600,
                "merges": merges if whole_merges == "same" else whole_merges,
                "merges_per_hour": 2.667,
                "delivery_merges_per_hour": 4.0,
                "return_samples": 4,
                "return_to_pr_median_s": 30,
                "return_to_pr_max_s": 60,
                "open_to_merge_median_s": 300,
                "root_gaps": [],
                "root_gaps_status": "ok",
                "root_gaps_unknown_intervals": 0,
                "lanes": 4,
                "lanes_total": 6,
                "lanes_by_kind": {"build": 4, "scout": 1, "proof": 1, "resumed": 0, "other": 0},
                "lanes_per_merge": 1.0,
                "missed": [],
            },
            "busiest": {},
        },
        "inherited_prs": [{"repo": "sample/project", "number": 1, "reason": "carried"}],
        "unmatched_rows": [{"repo": "sample/project", "number": 2, "reason": "unmatched"}],
        "ci": {"summary": {"merged_prs": merges}, "entries": []},
        "coverage": {
            "sessions_source": "sessions.json",
            "sessions_complete": True,
            "refill_observations": 2,
            "activity_events": 10,
            "github_ci_queried": True,
            "repo_ids_complete": True,
            "reconciled": reconciled,
        },
        "findings": [] if reconciled is True else ["unmatched state"],
        "notes": ["private note text"],
        "missed_causes": [],
    }
    if extra:
        payload.update(extra)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    computed = "sha256:" + hashlib.sha256(canonical).hexdigest()
    receipt = {**payload, "generated_at": "2026-11-23T10:31:00Z"}
    if digest == "auto":
        receipt["digest"] = computed
    elif digest is not None:
        receipt["digest"] = digest
    return (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode("utf-8")


CENSUS_BYTES = CENSUS.encode()


def receipt_rows(
    repo, receipt, *, csv_bytes=CENSUS_BYTES, closeout=RUN_CLOSEOUT_HEADER + "\nprotocol: v5.5\n"
):
    run_file(repo, RUN, "AUTHORITY.md", (AUTHORITY_HEADER + "\nprotocol: v5.5\n").encode())
    run_file(repo, RUN, "CLOSEOUT.md", closeout.encode())
    if csv_bytes is not None:
        run_file(repo, RUN, "census.csv", csv_bytes)
    if receipt is not None:
        run_file(repo, RUN, "census.json", receipt)
    errors = []
    rows = {row["kind"]: row for row in cm.metadata(repo, "test-machine", errors)}
    assert rows["authority"]["merged_count"] is None
    return rows["run_closeout"], errors


@pytest.mark.parametrize("closeout", [RUN_CLOSEOUT_HEADER + "\nprotocol: v5.5\n", "Closed.\n"])
def test_census_receipt_yields_reconciled_merge_count_and_keeps_legacy_csv_fallback(repo, closeout):
    # Receipt wins over legacy census.csv (which has 2 merged rows) and leaks no receipt body.
    row, errors = receipt_rows(repo, make_receipt(4), closeout=closeout)
    assert (row["merged_count"], errors) == (4, [])
    assert not any(
        token in str(value)
        for value in row.values()
        for token in ("private note", "run-secret-id", "carried", "unmatched")
    )
    assert receipt_rows(repo, make_receipt(0))[0]["merged_count"] == 0
    # Removing census.json restores the legacy census.csv fallback for old runs.
    (repo / "codex" / RUN / "census.json").unlink()
    assert receipt_rows(repo, None)[0]["merged_count"] == 2


def _tampered_receipt():
    raw = json.loads(make_receipt(4).decode("utf-8"))
    raw["counts"]["merges"] = 99
    return json.dumps(raw).encode("utf-8")


@pytest.mark.parametrize(
    "receipt",
    [
        b"",
        b"{not json",
        make_receipt(4, version=2),
        make_receipt(4, version=True),
        make_receipt(4, reconciled=False),
        make_receipt(4, reconciled="true"),
        _tampered_receipt(),
        make_receipt(4, digest=None),
        make_receipt(4, digest="sha256:" + "0" * 64),
        make_receipt(4, run="run-20261124-1"),
        make_receipt(4, whole_merges=5),
        make_receipt(-1),
        make_receipt(True),
        make_receipt(4.0),
        make_receipt(2**31),
        b'{"version": 1, "version": 1}',
        b'{"version": 1, "counts": {"merges": NaN}}',
        make_receipt(4) + b"\xff",
        make_receipt(4, extra={"notes": ["x" * (1024 * 1024)]}),
    ],
    ids=[
        "empty",
        "syntax",
        "version_2",
        "version_bool",
        "unreconciled",
        "reconciled_str",
        "tampered_digest",
        "missing_digest",
        "wrong_digest",
        "wrong_run",
        "speed_mismatch",
        "negative",
        "merges_bool",
        "merges_float",
        "int32_overflow",
        "duplicate_key",
        "nan_constant",
        "bad_utf8",
        "oversized",
    ],
)
def test_unverified_or_malformed_census_receipt_counts_nothing(repo, receipt):
    # A valid legacy census.csv sits beside census.json; refusal must never fall back to it.
    row, _ = receipt_rows(repo, receipt, csv_bytes=CENSUS.encode())
    assert row["merged_count"] is None and row["line1"] == RUN_CLOSEOUT_HEADER


def test_linked_or_changing_census_receipt_counts_nothing(repo, tmp_path, monkeypatch):
    outside = tmp_path / "outside.json"
    outside.write_bytes(make_receipt(4))
    (repo / "codex" / RUN).mkdir()
    link = repo / "codex" / RUN / "census.json"
    link.symlink_to(outside)
    row, errors = receipt_rows(repo, None, csv_bytes=CENSUS.encode())
    assert row["merged_count"] is None and errors
    link.unlink()
    run_file(repo, RUN, "census.json", make_receipt(4))
    replacement = make_receipt(9)
    original = cm.hashlib.sha256

    def raced(data):
        if data.startswith(b"{"):
            link.write_bytes(replacement)
        return original(data)

    monkeypatch.setattr(cm.hashlib, "sha256", raced)
    row, errors = receipt_rows(repo, None, csv_bytes=CENSUS.encode())
    assert row["merged_count"] is None and row["line1"] == RUN_CLOSEOUT_HEADER
    assert [e["error"] for e in errors] == ["Changed"]

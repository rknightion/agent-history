"""Run-tool refusal attribution for compound commands, without a database."""

import json

import pytest

from agent_history.run_refusals import refusal_code

BIN = "/opt/tools/"
BUSY = "refused: lock-held: synthetic reason with /tmp/example and --sample"
FINDINGS = "refused: folder-findings: 1 finding(s)\nrun folder: NOTES.md is over the limit"
NEED_SIGNOFF = "refused: needs-signed-off: 2 hit(s); a merge needs --signed-off"
CLOSED = "Exit code 1\nrefused: closed: the run is closed"

PI = ("pi", "bash")
CLAUDE = ("claude", "Bash")

# (id, harness, exit code, failed, command, combined output, expected code)
CASES = [
    # The single-command path is unchanged: it still needs a failed result.
    ("single-failed", PI, None, True, f'"{BIN}run-drive" status --run "x" 2>&1', BUSY, "lock-held"),
    ("single-exit-zero", PI, None, False, "run-drive status", BUSY, None),
    ("substitution", PI, None, True, 'run-drive status "$(printf something)"', BUSY, None),
    ("unrelated-command", PI, None, True, "printf run-drive", BUSY, None),
    ("later-line", PI, None, True, "run-drive status", "diagnostic\n" + BUSY, None),
    # A sequence: the first line is the evidence, because the call's status belongs to another command.
    (
        "tool-then-command-failed",
        PI,
        None,
        True,
        "run-drive status; printf something",
        BUSY,
        "lock-held",
    ),
    (
        "tail-succeeds-pi",
        PI,
        None,
        False,
        f'd=/x; {BIN}run-check folder --run "$d"; wc -c "$d/NOTES.md"; date -u',
        FINDINGS + "\n12185 /x/NOTES.md\n2026-12-02T21:57:00Z",
        "folder-findings",
    ),
    (
        "tail-succeeds-claude",
        CLAUDE,
        0,
        False,
        f"{BIN}run-check folder --run '/x'; wc -c /x/A.md; date -u",
        FINDINGS,
        "folder-findings",
    ),
    (
        "tilde-path",
        CLAUDE,
        1,
        True,
        "~/tools/run-coordinator renew --run '/x' --json",
        CLOSED,
        "closed",
    ),
    (
        "home-variable-quoted",
        PI,
        None,
        False,
        'set -eu; p=/x; "$HOME/tools/run-check" folder --run "$p" --json; date -u',
        FINDINGS,
        "folder-findings",
    ),
    (
        "timeout-wrapper",
        CLAUDE,
        1,
        True,
        f"timeout 60 '{BIN}run-coordinator' renew --run '/x'",
        CLOSED,
        "closed",
    ),
    (
        "cd-then-tool",
        CLAUDE,
        1,
        True,
        "cd '/tmp/s' && ~/tools/run-coordinator renew --run '/x'",
        CLOSED,
        "closed",
    ),
    (
        "tool-first-in-pipeline",
        CLAUDE,
        0,
        False,
        f"{BIN}run-coordinator decision --run '/x' --id D7 --json | head -4",
        "refused: decision-missing: D7 is recorded 0 times",
        "decision-missing",
    ),
    (
        "silent-redirect-prefix",
        PI,
        None,
        False,
        f"ls /x > /tmp/listing.txt; {BIN}run-check folder --run /x; date -u",
        FINDINGS,
        "folder-findings",
    ),
    # The tool owns the status only as the last unpiped command: a zero there is not a refusal.
    (
        "last-command-exit-zero",
        CLAUDE,
        0,
        False,
        "cd /x && ~/tools/run-coordinator renew --run '/x'",
        "refused: closed: the run is closed",
        None,
    ),
    (
        "last-command-no-error-pi",
        PI,
        None,
        False,
        "cd /x && run-drive status",
        BUSY,
        None,
    ),
    # Sequences that must stay NULL.
    (
        "two-tools",
        PI,
        None,
        True,
        f"{BIN}run-check folder --run /x; {BIN}run-drive status --run /x",
        FINDINGS,
        None,
    ),
    (
        "tool-name-as-argument",
        CLAUDE,
        0,
        False,
        f"{BIN}run-check folder --run /x 2>&1 | head -20; grep -n LEDGER {BIN}run-check",
        FINDINGS,
        None,
    ),
    ("prose-mention", PI, None, True, "printf 'ran run-check land'; ls", BUSY, None),
    (
        "later-line-after-output",
        PI,
        None,
        False,
        f"wc -c /x/NOTES.md; {BIN}run-check folder --run /x",
        "12185 /x/NOTES.md\n" + FINDINGS,
        None,
    ),
    (
        "log-tail-first",
        PI,
        None,
        False,
        f"tail -3 /x/old.log; {BIN}run-check folder --run /x",
        NEED_SIGNOFF + "\nclear: run folder",
        None,
    ),
    # A quoted > is text, not a redirection, so the printing command is not silent.
    (
        "quoted-redirect-char",
        PI,
        None,
        True,
        f"printf 'refused: lock-held: > old\\n'; {BIN}run-drive status; true",
        BUSY,
        None,
    ),
    (
        "double-quoted-redirect-char",
        PI,
        None,
        True,
        f'echo "x >> y"; {BIN}run-drive status; true',
        BUSY,
        None,
    ),
    (
        "real-redirect-still-silent",
        PI,
        None,
        True,
        f"printf x > /tmp/f; echo 'a > b' >> /tmp/g; {BIN}run-drive status; true",
        BUSY,
        "lock-held",
    ),
    # The tool must have run: a conditional before it may skip it, so a later line is not its output.
    (
        "tool-skipped-by-or",
        PI,
        None,
        True,
        f"true || {BIN}run-drive status; printf 'refused: lock-held: old\\n'",
        BUSY,
        None,
    ),
    (
        "tool-skipped-by-and",
        PI,
        None,
        True,
        f"test -f /x && {BIN}run-drive status; printf 'refused: lock-held: old\\n'",
        BUSY,
        None,
    ),
    (
        "later-command-prints-refusal-text",
        PI,
        None,
        True,
        f"{BIN}run-drive status; printf 'refused: lock-held: old\\n'",
        BUSY,
        None,
    ),
    (
        "conditional-before-last-tool",
        PI,
        None,
        True,
        f"cd /x && {BIN}run-drive status",
        BUSY,
        "lock-held",
    ),
    ("pipeline-sink", PI, None, True, f"printf x | {BIN}run-drive status", BUSY, None),
    (
        "loop",
        CLAUDE,
        0,
        False,
        f"for i in D1 D2; do {BIN}run-coordinator decision --run /x --id $i; done",
        "refused: decision-missing: D1 is recorded 0 times",
        None,
    ),
    ("background-job", PI, None, True, f"{BIN}run-drive status & wait", BUSY, None),
    (
        "code-of-another-tool",
        PI,
        None,
        True,
        "run-check folder; date",
        "refused: lock-held: x",
        None,
    ),
    ("unknown-code", PI, None, True, "run-check folder; date", "refused: future-code: x", None),
    # Not silent: stderr or a substitution can print, and an appended stream is not a file.
    (
        "stderr-merge-is-not-silent",
        PI,
        None,
        False,
        f"wc -c /x/NOTES.md 2>&1; {BIN}run-check folder --run /x; date -u",
        FINDINGS,
        None,
    ),
    (
        "substitution-prefix",
        PI,
        None,
        False,
        f"sha=$(git rev-parse HEAD); {BIN}run-check folder --run /x; date -u",
        FINDINGS,
        None,
    ),
    (
        "substitution-in-tool-segment",
        PI,
        None,
        False,
        f'{BIN}run-check folder --run "$(pwd)"; date -u',
        FINDINGS,
        None,
    ),
    (
        "unterminated-quote",
        PI,
        None,
        False,
        f"echo 'x; {BIN}run-check folder; date -u",
        FINDINGS,
        None,
    ),
    (
        "backtick",
        PI,
        None,
        False,
        f"x=\x60pwd\x60; {BIN}run-check folder --run $x; date -u",
        FINDINGS,
        None,
    ),
    ("subshell", PI, None, False, f"({BIN}run-check folder --run /x); date -u", FINDINGS, None),
    (
        "heredoc-prefix-prints",
        PI,
        None,
        False,
        f"cat <<'EOF'\nrun folder\nEOF\n{BIN}run-check folder --run /x; date -u",
        FINDINGS,
        None,
    ),
    (
        "mention-inside-heredoc",
        PI,
        None,
        False,
        f"{BIN}run-check folder --run /x; cat <<'EOF'\nrun-check\nEOF\n",
        FINDINGS,
        None,
    ),
    # A later command that could print an older line is not silent, so the tool's silence is unproven.
    (
        "later-cat-prints-old-line",
        PI,
        None,
        False,
        f"{BIN}run-drive status; cat old.log",
        BUSY,
        None,
    ),
    (
        "later-grep-prints-old-line",
        PI,
        None,
        False,
        f"{BIN}run-drive status; grep -m1 refused old.log",
        BUSY,
        None,
    ),
    (
        "later-tail-after-silent",
        PI,
        None,
        False,
        f"{BIN}run-drive status; date -u; tail -n1 old.log",
        BUSY,
        None,
    ),
    (
        "pipe-sink-head-with-file-operand",
        PI,
        None,
        False,
        f"{BIN}run-drive status | head -4 old.log",
        BUSY,
        None,
    ),
    (
        "head-after-separator-is-not-the-pipe-sink",
        PI,
        None,
        False,
        f"{BIN}run-drive status; head -4 old.log",
        BUSY,
        None,
    ),
    (
        "later-substitution-prints",
        PI,
        None,
        False,
        f'{BIN}run-drive status; date -u "$(cat old.log >&2)"',
        BUSY,
        None,
    ),
    (
        "later-harmless-commands",
        PI,
        None,
        False,
        f"{BIN}run-drive status; pwd; sleep 1; true; :; echo done; printf ok; wc -c /x; date -u",
        BUSY,
        "lock-held",
    ),
    (
        "later-silent-redirect",
        PI,
        None,
        False,
        f"{BIN}run-drive status; cat old.log > /tmp/copy.txt; rm -f /tmp/copy.txt",
        BUSY,
        "lock-held",
    ),
    (
        "preceding-substitution-prints-to-stderr",
        PI,
        None,
        True,
        f': "$(cat old.log >&2)"; {BIN}run-drive status',
        BUSY,
        None,
    ),
    (
        "preceding-backtick-prints",
        PI,
        None,
        True,
        f": \x60cat old.log >&2\x60; {BIN}run-drive status",
        BUSY,
        None,
    ),
    (
        "preceding-process-substitution-prints",
        PI,
        None,
        True,
        f": <(cat old.log >&2); {BIN}run-drive status",
        BUSY,
        None,
    ),
    (
        "preceding-output-process-substitution-prints",
        PI,
        None,
        True,
        f"true >(cat old.log >&2); {BIN}run-drive status",
        BUSY,
        None,
    ),
    (
        "preceding-single-quoted-substitution-text-is-literal",
        PI,
        None,
        True,
        f": '$(cat old.log)' '\x60x\x60' '<(y)'; {BIN}run-drive status",
        BUSY,
        "lock-held",
    ),
    (
        "deeply-nested-quotes",
        PI,
        None,
        False,
        '"$(' * 5000 + f"; {BIN}run-check folder",
        FINDINGS,
        None,
    ),
]


def code(harness, exit_code, failed, command, combined, *, stdout="", stderr=""):
    agent, tool = harness
    field = "cmd" if agent == "codex" else "command"
    return refusal_code(
        agent, tool, exit_code, failed, json.dumps({field: command}), combined, stdout, stderr, None
    )


@pytest.mark.parametrize(
    ("harness", "exit_code", "failed", "command", "combined", "expected"),
    [case[1:] for case in CASES],
    ids=[case[0] for case in CASES],
)
def test_refusal_attribution(harness, exit_code, failed, command, combined, expected):
    assert code(harness, exit_code, failed, command, combined) == expected


AGY_RUN_COMMAND = ("antigravity", "run_command")


def agy_code(arguments, exit_code=1, failed=True, combined=BUSY):
    return refusal_code(
        *AGY_RUN_COMMAND, exit_code, failed, json.dumps(arguments), combined, "", "", None
    )


def test_antigravity_run_command_is_read_through_its_CommandLine_argument():
    assert agy_code({"CommandLine": f"{BIN}run-drive status"}) == "lock-held"
    assert agy_code({"CommandLine": "printf run-drive"}) is None
    # Never two spellings of the command at once.
    assert agy_code({"CommandLine": f"{BIN}run-drive status", "command": "true"}) is None
    assert agy_code({"CommandLine": ["run-drive", "status"]}) is None
    # A succeeded command is not a refusal.
    assert agy_code({"CommandLine": f"{BIN}run-drive status"}, exit_code=0, failed=False) is None


def test_antigravity_legacy_bash_keeps_its_command_argument():
    assert (
        refusal_code(
            "antigravity",
            "Bash",
            1,
            True,
            json.dumps({"command": f"{BIN}run-drive status"}),
            BUSY,
            "",
            "",
            None,
        )
        == "lock-held"
    )
    # CommandLine means nothing to another harness.
    assert (
        refusal_code(
            "claude",
            "Bash",
            1,
            True,
            json.dumps({"CommandLine": f"{BIN}run-drive status"}),
            BUSY,
            "",
            "",
            None,
        )
        is None
    )


def test_claude_frame_is_removed_before_the_first_line_is_read():
    command = f"{BIN}run-check folder --run /x; date -u"
    assert code(CLAUDE, 1, True, command, "Exit code 1\n" + FINDINGS) == "folder-findings"
    assert code(CLAUDE, 1, True, command, "Exit code 1\n\n" + FINDINGS) == "folder-findings"


def test_sequence_reads_each_captured_stream_and_rejects_disagreement():
    command = f"{BIN}run-check land; date -u"
    assert code(CLAUDE, 0, False, command, "", stderr=NEED_SIGNOFF) == "needs-signed-off"
    assert (
        code(
            CLAUDE,
            0,
            False,
            command,
            "",
            stdout="refused: head-mismatch: moved",
            stderr=NEED_SIGNOFF,
        )
        is None
    )


def test_sequence_with_conflicting_exit_statuses_is_not_attributed():
    command = f"{BIN}run-drive status; date -u"
    frame = "Chunk ID: ab12\nWall time: 0.1 seconds\nProcess exited with code 0\nOriginal token count: 1\nOutput:\n"
    result = json.dumps({"exit_code": 3})
    args = json.dumps({"cmd": command})
    assert (
        refusal_code("codex", "exec_command", None, False, args, frame + BUSY, "", "", result)
        is None
    )


def test_codex_sequence_still_needs_a_recorded_process_status():
    args = json.dumps({"cmd": f"{BIN}run-drive status; date -u"})
    assert refusal_code("codex", "exec_command", None, False, args, BUSY, "", "", None) is None
    framed = (
        "Chunk ID: ab12\nWall time: 0.1 seconds\nProcess exited with code 0\nOriginal token count: 1\nOutput:\n"
        + BUSY
    )
    assert (
        refusal_code("codex", "exec_command", None, False, args, framed, "", "", None)
        == "lock-held"
    )


NEW_CODES = [
    ("run-check", "return-invalid"),
    ("run-check", "invalid-loop-md"),
    ("run-check", "invalid-state"),
    ("run-coordinator", "no-runnable"),
    ("run-coordinator", "at-ceiling"),
]


@pytest.mark.parametrize(("program", "expected"), NEW_CODES)
@pytest.mark.parametrize(
    "harness",
    ["claude", "codex", "pi", "opencode", "antigravity", "antigravity-legacy"],
)
def test_newly_admitted_codes_across_all_harnesses(program, expected, harness):
    line = f"refused: {expected}: synthetic reason"
    command = f"{BIN}{program} status --run /x"
    if harness == "claude":
        got = refusal_code(
            "claude",
            "Bash",
            1,
            True,
            json.dumps({"command": command}),
            f"Exit code 1\n{line}",
            "",
            "",
            None,
        )
    elif harness == "codex":
        framed = (
            "Chunk ID: ab12\nWall time: 0.1 seconds\nProcess exited with code 1\n"
            f"Original token count: 1\nOutput:\n{line}"
        )
        got = refusal_code(
            "codex",
            "exec_command",
            None,
            False,
            json.dumps({"cmd": command}),
            framed,
            "",
            "",
            None,
        )
    elif harness == "pi":
        got = refusal_code(
            "pi",
            "bash",
            1,
            True,
            json.dumps({"command": command}),
            f"{line}\n\nCommand exited with code 1",
            "",
            "",
            None,
        )
    elif harness == "opencode":
        got = refusal_code(
            "opencode",
            "shell",
            1,
            True,
            json.dumps({"command": command}),
            line,
            "",
            "",
            None,
        )
    elif harness == "antigravity":
        got = refusal_code(
            "antigravity",
            "run_command",
            1,
            True,
            json.dumps({"CommandLine": command}),
            line,
            "",
            "",
            None,
        )
    else:
        got = refusal_code(
            "antigravity",
            "Bash",
            1,
            True,
            json.dumps({"command": command}),
            f"Exit code 1\n{line}",
            "",
            "",
            None,
        )
    assert got == expected


@pytest.mark.parametrize(
    ("program", "code_name"),
    [
        ("run-coordinator", "return-invalid"),
        ("run-coordinator", "invalid-loop-md"),
        ("run-coordinator", "invalid-state"),
        ("run-drive", "return-invalid"),
        ("run-drive", "invalid-loop-md"),
        ("run-drive", "no-runnable"),
        ("run-drive", "at-ceiling"),
        ("run-check", "no-runnable"),
        ("run-check", "at-ceiling"),
    ],
)
def test_newly_admitted_codes_stay_scoped_to_their_own_tool(program, code_name):
    assert (
        code(PI, 1, True, f"{BIN}{program} status", f"refused: {code_name}: synthetic reason")
        is None
    )

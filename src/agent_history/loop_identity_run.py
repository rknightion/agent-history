"""Run-folder dialect (protocols v5, v5.5 and v5.6): recognition, metadata-only completion and collected counts.

A run of this dialect has no charter and no pasted launch. Its folder is
`codex/run-<YYYYMMDD>-<n>/` inside a repository. Its root is the top-level session whose complete,
successful structured write creates that folder's `AUTHORITY.md` with the qualified first line
`# Authority: <repo> run-<YYYYMMDD>-<n>` (the run name equal to the folder name) and a supported
protocol on the next non-empty line. The run starts at that write. It ends when the sibling `CLOSEOUT.md`
is written with `# Closeout: <repo> run-<YYYYMMDD>-<n>` and the same protocol. Its landed and parked
counts are the collected integers of that closeout's `## Landed` and `## Parked` headings. Its merge
total is the closeout's own, else the collected integer of the folder's census.

Rows of this dialect have `mode = 'run'` and the protocol from the authority write. Each dialect
uses only its own evidence. This one reads collected metadata and complete successful structured
transcript writes. It never opens a file or infers the repository from a header or checkout name.
Shell text is read for one shape only: `authority_heredoc`, a quoted heredoc that creates an
`AUTHORITY.md`. It is the last resort for a run's start and needs a matching collected copy.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import _loop_identity_store
from .loop_identity_v3 import (
    EMPTY_ALIASES_SHA,
    ORIGIN,
    PATCH_FILE,
    SHA256,
    TOOLS_SQL,
    _canonical_origin,
    _path,
    _remote,
    _unique,
    aliases_digest,
    load_repo_aliases,
    structured_content,
)
from .run_refusals import _skip_paren, _skip_quote

MODE = "run"
RUN_PROTOCOLS = frozenset({"v5", "v5.5", "v5.6"})
AUTHORITY = "AUTHORITY.md"
CLOSEOUT = "CLOSEOUT.md"
KINDS = {"AUTHORITY": "authority", "CLOSEOUT": "run_closeout"}
_NAME = r"run-[0-9]{8}-[1-9][0-9]{0,3}"
_REPO = r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?"
RUN_NAME = re.compile(_NAME)
AUTHORITY_HEADER = re.compile(r"# Authority: (" + _REPO + r") (" + _NAME + r")")
RUN_CLOSEOUT_HEADER = re.compile(r"# Closeout: (" + _REPO + r") (" + _NAME + r")")
# One declared protocol token on a line of its own: `protocol: v5`, `protocol: v4.1`.
PROTOCOL_LINE = re.compile(r"protocol: (v[1-9][0-9]{0,2}(?:\.[0-9]{1,3})?)[ \t]*")
DOCUMENT = re.compile(r"(/.+)/codex/(" + _NAME + r")/(AUTHORITY|CLOSEOUT)\.md")


def run_name(name: str) -> str | None:
    """The name when it is `run-<YYYYMMDD>-<n>` with a real calendar date and n from 1, else None."""
    if not RUN_NAME.fullmatch(name):
        return None
    try:
        datetime.strptime(name[4:12], "%Y%m%d")
    except ValueError:
        return None
    return name


def declared_protocol(text: str) -> str | None:
    """The token of a `protocol: <token>` line that is the first non-empty line after line 1.

    A protocol line anywhere else, a malformed token or a missing line is None.
    """
    for line in re.split(r"\r?\n", text)[1:]:
        if line.strip():
            match = PROTOCOL_LINE.fullmatch(line)
            return match[1] if match else None
    return None


def document(path: Any) -> tuple[str, str, str] | None:
    """(checkout, run name, kind) for an exact normalised absolute run-document path, else None."""
    if not isinstance(path, str) or os.path.normpath(path) != path:
        return None
    match = DOCUMENT.fullmatch(path)
    if not match or run_name(match[2]) is None:
        return None
    return match[1], match[2], KINDS[match[3]]


def qualified(kind: str, run: str, first_line: str | None) -> bool:
    """True when a first line is the exact header of `kind` for this run folder's name."""
    pattern = AUTHORITY_HEADER if kind == "authority" else RUN_CLOSEOUT_HEADER
    header = pattern.fullmatch(first_line or "")
    return bool(header) and header[2] == run


def _document_protocol(kind: str, run: str, content: Any) -> str | None:
    if not isinstance(content, str) or "\x00" in content:
        return None
    first = content.partition("\n")[0].removesuffix("\r")
    if not qualified(kind, run, first):
        return None
    protocol = declared_protocol(content)
    return protocol if protocol in RUN_PROTOCOLS else None


def _named_paths(tool: str, raw: str | None) -> list[Any]:
    """The paths one structured input names, decoded: never a pattern over the raw text.

    A Write's path argument, an Antigravity write_file's `Path`, a FileChange's keys, or an
    apply_patch's file and move headers (the patch given whole or as the JSON `input`/`patch`
    argument). Which of them it creates whole is for `structured_content` to decide.
    """
    if not raw:
        return []
    tool = tool.rsplit(".", 1)[-1].lower()
    try:
        args = json.loads(raw, object_pairs_hook=_unique)
    except ValueError, RecursionError:
        args = None
    if tool == "write" and isinstance(args, dict):
        return [args.get("file_path", args.get("path"))]
    if tool == "write_file" and isinstance(args, dict):
        # Antigravity's write_file names its target in `Path`, its bytes in `Content`.
        return [args.get("Path")]
    if tool == "filechange" and isinstance(args, dict):
        return list(args)
    if tool == "apply_patch":
        patch = args.get("input", args.get("patch")) if isinstance(args, dict) else raw
        if not isinstance(patch, str):
            return []
        paths = []
        for line in re.split(r"\r?\n", patch):
            if match := PATCH_FILE.fullmatch(line):
                paths.append(match[2])
            elif line.startswith("*** Move to: "):
                paths.append(line[13:])
        return paths
    return []


def authority_targets(tool: str, raw: str | None, cwd: str | None) -> list[tuple[str, str]]:
    """Exact AUTHORITY.md path and protocol from one complete, qualified structured write.

    Only a complete `Write`/`write`, `apply_patch` Add File or executed FileChange add counts:
    an edit cannot show byte zero, and shell text is never interpreted. One input that creates
    several is ambiguous and starts no run, so each run has its own write.
    """
    found = []
    for candidate in dict.fromkeys(_named_paths(tool, raw)):
        target = _path(candidate, cwd)
        if target is None or os.path.join(cwd or "", candidate) != target:
            continue  # only a path written in normal form names a run folder
        place = document(target)
        if not place or place[2] != "authority":
            continue
        _, content = structured_content(tool, raw, target, cwd)
        if protocol := _document_protocol("authority", place[1], content):
            found.append((target, protocol))
    return found if len(found) == 1 else []


_SHELL_TOOLS = frozenset({"bash", "exec_command", "shell", "run_command"})
_COMMAND_KEYS = ("command", "cmd", "CommandLine")
_HEREDOC = re.compile(r"""<<(-?)[ \t]*(?:'([^'\n]+)'|"([^"$`\\\n]+)"|([^\s'"|&;<>()]+))""")
_SHELL_WORD = r"""((?:"[^"`]*"|'[^'$]*'|[^\s"'`;|&<>()\\])+)"""
# `cat` with one heredoc (its position in the command kept between NULs) and one `>`, in either order.
_CAT_HEREDOC = re.compile(
    rf"\s*cat\s*(?:>\s*{_SHELL_WORD}\s*\x00(\d+)\x00|\x00(\d+)\x00\s*>\s*{_SHELL_WORD})\s*"
)


# After one of these, later text may never run although the call succeeds.
_BRANCH = re.compile(
    r"\s*(?:(?:if|then|elif|else|while|until|for|select|do|case|function|return|exec|[{])(?!\S)"
    r"|exit(?!\S)(?!\s+0*[1-9][0-9]*\s*$))"
)


@dataclass(frozen=True)
class AuthorityHeredoc:
    target: str  # as written, quotes removed: a variable in it is never expanded
    line1: str
    protocol: str
    body: str


def _heredoc_files(command: str) -> list[tuple[str, str | None]]:
    """(target, literal body) of each `cat > target <<'X'`; the body is None for an unquoted delimiter.

    A linear scan that skips quotes, comments, substitutions and heredoc bodies, so a command quoted
    inside any of them is never taken for one that ran. A shape it cannot follow yields nothing. A
    command after `&&` or `||`, or anywhere after a group, a function, a branch, a loop or an exit that
    can succeed, may not have run and is left out.
    """
    if "\x00" in command:
        return []
    commands: list[str] = []
    bodies: list[str | None] = []
    waiting: list[tuple[str, bool, bool]] = []
    current, i, conditional, branched = "", 0, False, False

    def close() -> None:
        nonlocal current, branched
        branched = branched or bool(_BRANCH.match(current))
        if not (conditional or branched):
            commands.append(current)
        current = ""

    while i < len(command):
        char = command[i]
        if char in "'\"" or command.startswith("$(", i):
            end = _skip_quote(command, i, 0) if char != "$" else _skip_paren(command, i + 2, 0)
            # A heredoc inside a substitution hides where the substitution ends.
            if end < 0 or ("$(" in command[i:end] and "<<" in command[i:end]):
                return []
            current += command[i:end]
            i = end
        elif char == "`":
            return []
        elif char == "\\":
            current += command[i : i + 2]
            i += 2
        elif char == "#" and (not current or current[-1].isspace()):
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
        elif command.startswith("<<<", i):
            current += "<<<"
            i += 3
        elif command.startswith("<<", i):
            if not (opened := _HEREDOC.match(command, i)):
                return []
            dash, single, double, bare = opened.groups()
            current += f"\x00{len(bodies) + len(waiting)}\x00"
            waiting.append((single or double or bare, bool(dash), bare is None))
            i = opened.end()
        elif char == "\n":
            i += 1
            for delimiter, dash, quoted in waiting:
                lines: list[str] = []
                while True:
                    if i >= len(command):
                        return []  # no closing delimiter: the body is not known to be whole
                    end = command.find("\n", i)
                    end = len(command) if end < 0 else end
                    line = command[i:end].lstrip("\t") if dash else command[i:end]
                    i = end + 1
                    if line == delimiter:
                        break
                    lines.append(line + "\n")
                bodies.append("".join(lines) if quoted else None)
            waiting = []
            goes_on = conditional and not current.strip()  # the line ended in an operator
            close()
            conditional = goes_on
        elif command.startswith(("&&", "||"), i):
            close()
            conditional = True
            i += 2
        elif char == "&" and (current.endswith(">") or command.startswith("&>", i)):
            current += char  # a redirection
            i += 1
        elif char in ";|&":
            close()
            conditional = conditional and char == "|"
            i += 2 if command.startswith("|&", i) else 1
        elif char in "()":
            # Only a plain subshell surely runs: not a function, a pattern or one behind an operator.
            opens = char == "("
            branched = branched or (opens and (conditional or bool(current.strip())))
            close()
            conditional = False
            i += 1
        else:
            current += char
            i += 1
    if waiting:
        return []
    close()
    return [
        (re.sub("[\"']", "", match[1] or match[4]), bodies[int(match[2] or match[3])])
        for text in commands
        if (match := _CAT_HEREDOC.fullmatch(text))
    ]


def authority_heredoc(tool: str, raw: str | None) -> AuthorityHeredoc | None:
    """The one AUTHORITY.md a shell call creates whole from a quoted heredoc, else None.

    Its literal body must open with the qualified header and a supported protocol. This is the only
    shell text any rule reads. It names no folder by itself: see `heredoc_names`.
    """
    if not raw or tool.rsplit(".", 1)[-1].lower() not in _SHELL_TOOLS:
        return None
    try:
        args = json.loads(raw, object_pairs_hook=_unique)
    except ValueError, RecursionError:
        return None
    commands = [args[k] for k in _COMMAND_KEYS if k in args] if isinstance(args, dict) else []
    if len(commands) != 1 or not isinstance(commands[0], str):
        return None
    files = [f for f in _heredoc_files(commands[0]) if f[0].rsplit("/", 1)[-1] == AUTHORITY]
    if len(files) != 1:
        return None
    target, body = files[0]
    line1 = (body or "").partition("\n")[0]
    header = AUTHORITY_HEADER.fullmatch(line1)
    if body is None or not header or not run_name(header[2]):
        return None
    protocol = _document_protocol("authority", header[2], body)
    return AuthorityHeredoc(target, line1, protocol, body) if protocol else None


def heredoc_names(target: str, authority: str) -> bool:
    """Whether a heredoc's target, as written, can be this exact path.

    Every literal part must appear in order. A variable may stand for any text, so it is no evidence.
    """
    literal = re.sub(r"\$(?:\w+|\{[^{}]*\}|\([^()]*\))|^~[^/]*", "\x00", target)
    literal = re.sub(r"/(?:\.?/)+", "/", literal.removeprefix("./"))
    if "$" in literal or ".." in literal.split("/"):
        return False
    if not literal.startswith(("/", "\x00")):
        literal = "\x00/" + literal
    first, *rest = literal.split("\x00")
    if not rest:
        return literal == authority
    last = rest.pop()
    if not authority.startswith(first) or not authority.endswith(last):
        return False
    position, end = len(first), len(authority) - len(last)
    for part in rest:
        if (found := authority.find(part, position, max(end, 0))) < 0:
            return False
        position = found + len(part)
    return position <= end


def authority_body(tool: str, raw: str | None, target: str, cwd: str | None) -> str | None:
    """The whole AUTHORITY.md the launch call of a run created, by structured write or heredoc."""
    _, body = structured_content(tool, raw, target, cwd)
    if not body and (heredoc := authority_heredoc(tool, raw)):
        body = heredoc.body
    return body


def _apply_replacements(body: str, ops: list[tuple[Any, Any, bool]]) -> str | None:
    """Apply ordered (old, new, replace_all) edits, failing closed on any missing or ambiguous match."""
    current = body
    for old, new, replace_all in ops:
        if not isinstance(old, str) or not isinstance(new, str) or not old or "\x00" in new:
            return None
        if replace_all:
            if old not in current:
                return None
            current = current.replace(old, new)
        else:
            if current.count(old) != 1:
                return None
            current = current.replace(old, new, 1)
    return current


def _apply_hunks(body: str, diff_lines: list[str]) -> str | None:
    """Apply unified/apply_patch hunks to `body`, requiring a unique match for every hunk."""
    if any("\x00" in line for line in diff_lines):
        return None
    eol = "\r\n" if "\r\n" in body else "\n"
    trailing = body.endswith(("\n", "\r\n"))
    lines = re.split(r"\r?\n", body)
    if trailing:
        lines.pop()
    hunks: list[list[str]] = []
    for line in diff_lines:
        if line == "*** End of File" or line.startswith("\\ "):
            continue
        if line == "@@" or line.startswith("@@ "):
            hunks.append([])
            continue
        if not hunks or (line and line[0] not in " +-"):
            return None
        hunks[-1].append(line if line else " ")
    if not hunks:
        return None
    for hunk in hunks:
        old_lines = [line[1:] for line in hunk if line[0] in " -"]
        new_lines = [line[1:] for line in hunk if line[0] in " +"]
        if not old_lines:
            return None
        span = len(old_lines)
        matches = [
            idx for idx in range(len(lines) - span + 1) if lines[idx : idx + span] == old_lines
        ]
        if len(matches) != 1:
            return None
        idx = matches[0]
        lines[idx : idx + span] = new_lines
    return eol.join(lines) + (eol if trailing and lines else "")


def _patch_update_lines(patch: str, target: str, cwd: str | None) -> list[str] | None:
    """Diff lines of the single in-place Update File section for `target`, else None."""
    lines = re.split(r"\r?\n", patch)
    if lines and lines[-1] == "":
        lines.pop()
    if not lines or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        return None
    updates: list[list[str]] = []
    index = 1
    while index < len(lines) - 1:
        match = PATCH_FILE.fullmatch(lines[index])
        if not match:
            return None
        index += 1
        section: list[str] = []
        while index < len(lines) - 1 and not PATCH_FILE.fullmatch(lines[index]):
            section.append(lines[index])
            index += 1
        move = None
        if match[1] == "Update" and section and section[0].startswith("*** Move to: "):
            move = section.pop(0)[13:]
        is_target = _path(match[2], cwd) == target or (
            move is not None and _path(move, cwd) == target
        )
        if not is_target:
            continue
        if match[1] != "Update" or move is not None:
            return None
        updates.append(section)
    return updates[0] if len(updates) == 1 else None


def apply_authority_edit(
    body: str, tool: str, raw: str | None, target: str, cwd: str | None
) -> tuple[bool, str | None]:
    """Apply one completed structured mutation to `target`, failing closed when unreconstructable.

    Returns `(False, body)` when the call did not touch `target`, `(True, updated)` when the
    resulting bytes are deterministically known, and `(True, None)` when `target` was touched in a
    way this function cannot reconstruct.
    """
    if not raw:
        return False, body
    touched, content = structured_content(tool, raw, target, cwd)
    if not touched:
        return False, body
    if isinstance(content, str):
        return True, (None if "\x00" in content else content)
    short = tool.rsplit(".", 1)[-1].lower()
    try:
        args = json.loads(raw, object_pairs_hook=_unique)
    except ValueError, RecursionError:
        args = None
    if short in {"edit", "multiedit"} and isinstance(args, dict):
        ops: list[tuple[Any, Any, bool]] = []
        if "edits" in args:
            edits = args["edits"]
            if not isinstance(edits, list) or not edits:
                return True, None
            for item in edits:
                if not isinstance(item, dict):
                    return True, None
                if "old_string" in item and "new_string" in item:
                    ops.append(
                        (item["old_string"], item["new_string"], bool(item.get("replace_all")))
                    )
                elif "oldText" in item and "newText" in item:
                    ops.append((item["oldText"], item["newText"], False))
                else:
                    return True, None
        elif "old_string" in args and "new_string" in args:
            ops.append((args["old_string"], args["new_string"], bool(args.get("replace_all"))))
        elif "oldText" in args and "newText" in args:
            ops.append((args["oldText"], args["newText"], False))
        else:
            return True, None
        return True, _apply_replacements(body, ops)
    if short == "edit_file" and isinstance(args, dict):
        ops = []
        if "Edits" in args:
            edits = args["Edits"]
            if not isinstance(edits, list) or not edits:
                return True, None
            for item in edits:
                if not isinstance(item, dict) or "Target" not in item or "Replacement" not in item:
                    return True, None
                ops.append((item["Target"], item["Replacement"], True))
        elif "Target" in args and "Replacement" in args:
            ops.append((args["Target"], args["Replacement"], True))
        else:
            return True, None
        return True, _apply_replacements(body, ops)
    if short == "apply_patch":
        patch = args.get("input", args.get("patch")) if isinstance(args, dict) else raw
        if not isinstance(patch, str):
            return True, None
        diff_lines = _patch_update_lines(patch, target, cwd)
        return True, (_apply_hunks(body, diff_lines) if diff_lines is not None else None)
    if short == "filechange" and isinstance(args, dict):
        if any(
            isinstance(v, dict) and v.get("move_path") and _path(v["move_path"], cwd) == target
            for v in args.values()
        ):
            return True, None
        matches = [v for p, v in args.items() if _path(p, cwd) == target]
        if len(matches) != 1 or not isinstance(matches[0], dict):
            return True, None
        change = matches[0]
        diff = change.get("unified_diff")
        if change.get("type") != "update" or change.get("move_path") or not isinstance(diff, str):
            return True, None
        return True, _apply_hunks(body, re.split(r"\r?\n", diff.rstrip("\r\n")))
    return True, None


_JSON_PATH_KEYS: dict[str, tuple[str, ...]] = {
    "write": ("file_path", "path"),
    "edit": ("file_path", "path"),
    "multiedit": ("file_path", "path"),
    "write_file": ("Path",),
    "edit_file": ("Path",),
}


def _extract_json_string_fields(
    raw: str, key: str, *, allow_null: bool = False
) -> tuple[bool, list[str] | None]:
    """Decode every unescaped JSON property `key` from a possibly truncated object prefix.

    Returns `(found, values)`. `(True, None)` means the key appeared with an undecodable or
    non-string value (for example, truncated mid-string). When `allow_null` is true, explicit JSON
    `null` values are ignored.
    """
    decoder = json.JSONDecoder()
    values: list[str] = []
    found = False
    for match in re.finditer(rf'(?<!\\)"{re.escape(key)}"\s*:\s*', raw):
        found = True
        pos = match.end()
        if allow_null and re.match(r"null(?=$|[\s,}\]])", raw[pos:]):
            continue
        if pos >= len(raw) or raw[pos] != '"':
            return True, None
        try:
            value, _ = decoder.raw_decode(raw, pos)
        except ValueError:
            return True, None
        if not isinstance(value, str):
            return True, None
        values.append(value)
    return found, values


def truncated_authority_target(
    tool: str,
    raw: str | None,
    target: str,
    cwd: str | None,
    *,
    input_truncated: bool,
) -> bool:
    """Whether a truncated structured mutation targets, or may target, `target`.

    When only output was truncated, `raw` is complete and exact path resolution decides. When input
    was truncated, relative paths are resolved against `cwd` and any ambiguity fails closed.
    """
    if not raw:
        return True
    touched, _ = structured_content(tool, raw, target, cwd)
    if touched:
        return True
    if not input_truncated:
        return False
    short = tool.rsplit(".", 1)[-1].lower()
    if keys := _JSON_PATH_KEYS.get(short):
        candidates: list[str] = []
        for key in keys:
            found, values = _extract_json_string_fields(raw, key)
            if not found:
                continue
            if values is None:
                return True
            candidates.extend(values)
        if not candidates:
            return True
        return any(
            (resolved := _path(candidate, cwd)) is None or resolved == target
            for candidate in candidates
        )
    candidates = []
    if short == "apply_patch":
        for line in re.split(r"\r?\n|\\r\\n|\\n", raw):
            if match := PATCH_FILE.fullmatch(line):
                candidates.append(match[2])
            elif line.startswith("*** Move to: "):
                candidates.append(line[13:])
    elif short == "filechange":
        for match in re.finditer(r'(?<!\\)"([^"\\]*(?:\\.[^"\\]*)*)"\s*:\s*\{', raw):
            try:
                key_text = json.loads(f'"{match[1]}"')
            except ValueError:
                return True
            if isinstance(key_text, str):
                candidates.append(key_text)
        found_move, move_values = _extract_json_string_fields(raw, "move_path", allow_null=True)
        if found_move:
            if move_values is None:
                return True
            candidates.extend(move_values)
    if any(
        (resolved := _path(candidate, cwd)) is None or resolved == target
        for candidate in candidates
    ):
        return True
    folder = os.path.basename(os.path.dirname(target))
    if target in raw or f"{folder}/{AUTHORITY}" in raw:
        return True
    if cwd and os.path.normpath(cwd) == os.path.dirname(target) and AUTHORITY in raw:
        return True
    return not candidates


def closeout_path(authority: str) -> str:
    return os.path.join(os.path.dirname(authority), CLOSEOUT)


@dataclass(frozen=True)
class CloseoutWrite:
    started: datetime
    ended: datetime
    sha256: str | None  # None: the mutation hides the final bytes (an edit)
    protocol: str | None  # Only a complete document with a qualified header can declare a version.
    merged_prs: int | None = None


_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_HEADING2 = re.compile(r"^ {0,3}##(?!#)[ \t]+(.+?)[ \t]*$")
_TABLE_SEP = re.compile(r":?-{1,}:?")
_WHOLE_RUN_COL = re.compile(r"whole[ \t]+run(?:\s*\([^)]*\))?", re.IGNORECASE)
_MERGES_VALUE = re.compile(
    r"(?:(?P<mark>\*\*|__|`)([0-9]{1,7})(?P=mark)|([0-9]{1,7}))"
    r"(?:[ \t]+(?:merges?|PRs?|pull requests?))?(?:[ \t]*\([^)\r\n]*\))?",
    re.IGNORECASE,
)


def _strip_emphasis(text: str) -> str:
    value = text.strip()
    for marker in ("**", "__", "`"):
        if len(value) >= 2 * len(marker) and value.startswith(marker) and value.endswith(marker):
            return value[len(marker) : -len(marker)].strip()
    return value


def _markdown_sections(content: str) -> list[tuple[str, list[str]]]:
    """Level-2 markdown sections as (heading, non-fenced body lines), ignoring fenced code blocks."""
    sections: list[tuple[str, list[str]]] = []
    current: list[str] | None = None
    fence: tuple[str, int] | None = None
    for line in re.split(r"\r?\n", content):
        if fence is not None:
            char, length = fence
            stripped = line.lstrip(" ")
            if len(line) - len(stripped) <= 3:
                run = len(stripped) - len(stripped.lstrip(char))
                if run >= length and not stripped[run:].strip(" \t"):
                    fence = None
            continue
        if opened := _FENCE_OPEN.match(line):
            marker, info = opened[1], opened[2]
            if marker[0] != "`" or "`" not in info:
                fence = (marker[0], len(marker))
                continue
        if heading := _HEADING2.fullmatch(line):
            current = []
            sections.append((heading[1].strip().casefold(), current))
        elif current is not None:
            current.append(line)
    return sections


def _table_cells(line: str) -> list[str] | None:
    stripped = line.strip()
    if "|" not in stripped:
        return None
    stripped = stripped.removeprefix("|").removesuffix("|")
    return [cell.strip() for cell in stripped.split("|")]


def _measures_merges(lines: list[str]) -> tuple[bool, int | None]:
    """(ok, count) from a unique `| Merges |` row's Whole run column inside `## Measures`.

    Returns (False, None) on ambiguity or malformed Merges rows so callers fail closed.
    """
    found: list[int] = []
    index = 0
    while index < len(lines):
        header = _table_cells(lines[index])
        separator = _table_cells(lines[index + 1]) if index + 1 < len(lines) else None
        if (
            header is None
            or separator is None
            or len(header) < 2
            or len(separator) != len(header)
            or not all(_TABLE_SEP.fullmatch(cell) for cell in separator)
        ):
            index += 1
            continue
        whole_cols = [
            col
            for col, cell in enumerate(header)
            if _WHOLE_RUN_COL.fullmatch(_strip_emphasis(cell))
        ]
        whole_col = whole_cols[0] if len(whole_cols) == 1 else None
        index += 2
        while index < len(lines):
            row = _table_cells(lines[index])
            if row is None:
                break
            index += 1
            if row and _strip_emphasis(row[0]).casefold() == "merges":
                if whole_col is None or len(row) != len(header):
                    return False, None
                match = _MERGES_VALUE.fullmatch(_strip_emphasis(row[whole_col]))
                if match is None:
                    return False, None
                found.append(int(match[2] or match[3]))
    if len(found) > 1:
        return False, None
    return True, (found[0] if found else None)


def _landed_merges(content: str) -> int | None:
    """One explicit PR total in `## Landed` or `## Measures`. Neither tasks nor traffic supply it."""
    sections = _markdown_sections(content)
    landed = [lines for title, lines in sections if title == "landed"]
    measures = [lines for title, lines in sections if title == "measures"]
    if len(landed) > 1 or len(measures) > 1:
        return None
    landed_total = None
    if landed:
        counts = re.findall(
            r"(?im)^[ \t]*[-*][ \t]+([0-9]{1,7}) (?:[a-z0-9_.-]+ )?(?:pull requests|PRs) merged\b",
            "\n".join(landed[0]),
        )
        if len(counts) > 1:
            return None
        if len(counts) == 1:
            landed_total = int(counts[0])
    measures_total = None
    if measures:
        ok, measures_total = _measures_merges(measures[0])
        if not ok:
            return None
    if landed_total is not None and measures_total is not None:
        return landed_total if landed_total == measures_total else None
    return landed_total if landed_total is not None else measures_total


def closeout_write(
    tool: str, raw: str | None, target: str, cwd: str | None, started: datetime, ended: datetime
) -> CloseoutWrite | None:
    """Evidence one captured mutation gives about the exact CLOSEOUT.md, or None when untouched."""
    place = document(target)
    if not raw or ended < started or not place or place[2] != "run_closeout":
        return None
    touched, content = structured_content(tool, raw, target, cwd)
    if not touched:
        return None
    if not isinstance(content, str) or "\x00" in content:
        return CloseoutWrite(started, ended, None, None)
    try:
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        return None
    return CloseoutWrite(
        started,
        ended,
        digest,
        _document_protocol("run_closeout", place[1], content),
        _landed_merges(content),
    )


@dataclass(frozen=True)
class RunProjection:
    repo: str | None
    end: datetime | None
    following: datetime | None = None
    merged_prs: int | None = None


def project(
    authority: str,
    started: datetime,
    metadata: Iterable[Mapping[str, Any]],
    writes: Iterable[CloseoutWrite],
    *,
    protocol: str,
    origins: Iterable[str] = (),
    following: datetime | None = None,
    tied: bool = False,
    shared: bool = False,
    aliases: Mapping[str, str] | None = None,
) -> RunProjection:
    """Fail-closed repository and closeout end for one run of this dialect.

    The window is half-open, from the AUTHORITY.md write to the next run on the same root or exact
    folder. Collected origins win over captured remotes; any malformed collected row or two origins
    that do not canonicalise to the same repository via git_repo_aliases leave the repository
    unknown and the run without a closeout end. Every in-window collected closeout must carry this
    run's header and protocol and share one hash. The latest in-window captured write must be unique;
    complete bytes must qualify and match a collected copy when one exists, and an edit needs a
    collected copy saved at or after it. The end is the earliest of the evidence that remains.

    The census count needs no qualified closeout: GitHub is its source, and the folder names its run.
    A folder `shared` with another run cannot say whose census it holds.
    """
    place = document(authority)
    empty = RunProjection(None, None, following)
    if not place or place[2] != "authority" or protocol not in RUN_PROTOCOLS:
        return empty
    alias_map = {k.lower(): v.lower() for k, v in (aliases or {}).items()}
    run = place[1]
    closeout = closeout_path(authority)

    def inside(at):
        return started <= at and (following is None or at < following)

    rows = list(metadata)
    authorities = [
        r
        for r in rows
        if r["kind"] == "authority"
        and r["path"] == authority
        and (following is None or r["file_mtime"] < following)
    ]
    closeouts = [
        r
        for r in rows
        if r["kind"] == "run_closeout" and r["path"] == closeout and inside(r["file_mtime"])
    ]
    evidence = authorities + ([] if tied else closeouts)
    collected = []
    for row in evidence:
        origin = row.get("repo_origin")
        if (
            not isinstance(origin, str)
            or not ORIGIN.fullmatch(origin)
            or not SHA256.fullmatch(row.get("sha256") or "")
        ):
            return empty
        collected.append(_canonical_origin(origin, alias_map))
    repos = set(
        collected or (_canonical_origin(o, alias_map) for o in origins if ORIGIN.fullmatch(o))
    )
    if len(repos) > 1:
        return empty
    repo = next(iter(repos), None)
    counts = {r["merged_count"] for r in closeouts if r.get("merged_count") is not None}
    census = counts.pop() if len(counts) == 1 and not (tied or shared) else None
    unfinished = RunProjection(repo, None, following, census)
    if tied or any(inside(r["file_mtime"]) and r.get("protocol") != protocol for r in authorities):
        return unfinished
    snapshots = set()
    ends = []
    for row in closeouts:
        if not qualified("run_closeout", run, row.get("line1")) or row.get("protocol") != protocol:
            return unfinished
        snapshots.add(row["sha256"])
        ends.append(row["file_mtime"])
    if len(snapshots) > 1:
        return unfinished
    eligible = [w for w in writes if inside(w.started) and inside(w.ended)]
    merged_prs = census
    if eligible:
        latest = max(w.ended for w in eligible)
        latest_writes = {w for w in eligible if w.ended == latest}
        if len(latest_writes) != 1:
            return unfinished
        (written,) = latest_writes
        if written.sha256 is None:
            # Only a collected copy saved at or after the edit (mtimes may be whole seconds) stands in.
            if not snapshots or any(
                r["file_mtime"] < written.started.replace(microsecond=0) for r in closeouts
            ):
                return unfinished
        elif written.protocol != protocol or (snapshots and written.sha256 not in snapshots):
            return unfinished
        merged_prs = census if written.merged_prs is None else written.merged_prs
        ends.append(written.ended)
    return RunProjection(repo, min(ends) if ends else None, following, merged_prs)


MARKER = "loops_run_projection_v1"

SELECTION_SQL = """
    WITH changed AS MATERIALIZED (
        SELECT s.id,s.root_session_id,s.loop_run_id FROM dirty_now d JOIN ah.session s ON s.id=d.session_id
    ), dirty_owners AS MATERIALIZED (
        SELECT l.launch_uid FROM changed c JOIN ah.loop_run l ON l.root_session_id=COALESCE(c.root_session_id,c.id)
        UNION SELECT l.launch_uid FROM changed c JOIN ah.loop_run l ON l.id=c.loop_run_id
    ), selected AS (
        SELECT launch_uid FROM ah.loops WHERE status IN ('running','waiting','paused')
        UNION SELECT launch_uid FROM dirty_owners
        -- A late run on a folder bounds every other run of that folder, finished ones included.
        UNION SELECT n.launch_uid FROM dirty_owners d JOIN ah.loop_run l USING(launch_uid)
              JOIN ah.loop_run n ON n.report_path=l.report_path AND n.mode='run'
        UNION SELECT l.launch_uid FROM ah.loop_run_metadata r JOIN ah.loop_run l ON l.goal_path=r.path
              WHERE r.kind='authority' AND r.seen_at >= %s::timestamptz - interval '2 hours' AND r.seen_at <= %s
        UNION SELECT l.launch_uid FROM ah.loop_run_metadata r JOIN ah.loop_run l ON l.report_path=r.path
              WHERE r.kind='run_closeout' AND r.seen_at >= %s::timestamptz - interval '2 hours' AND r.seen_at <= %s
        UNION SELECT l.launch_uid FROM ah.loop_run l WHERE l.mode='run'
              AND (%s OR (%s AND (l.end_evidence IS NULL OR l.end_evidence='root_last_event')))
        UNION SELECT unnest(%s::text[])
    )
    SELECT l.launch_uid,l.root_session_id,l.id,l.launch_ts,l.goal_path,l.report_path,l.protocol,s.git_remote_url,
           least((SELECT min(n.launch_ts) FROM ah.loop_run n
                  WHERE n.report_path=l.report_path AND n.launch_ts>l.launch_ts AND n.mode='run'),
                 (SELECT min(n.launch_ts) FROM ah.loop_run n
                  WHERE n.root_session_id=l.root_session_id AND n.launch_ts>l.launch_ts AND n.mode='run')) AS following,
           EXISTS(SELECT 1 FROM ah.loop_run n WHERE n.report_path=l.report_path AND n.mode='run'
                  AND n.launch_ts=l.launch_ts AND n.launch_uid<>l.launch_uid) AS tied,
           EXISTS(SELECT 1 FROM ah.loop_run n WHERE n.report_path=l.report_path AND n.mode='run'
                  AND n.launch_uid<>l.launch_uid) AS shared
    FROM selected p JOIN ah.loop_run l USING(launch_uid) JOIN ah.session s ON s.id=l.root_session_id
    WHERE l.mode='run' AND l.launch_ts IS NOT NULL ORDER BY l.launch_uid
"""


def projections(conn, also: Iterable[str] = ()) -> dict[str, RunProjection]:
    """Project selected runs of this dialect: active, dirty, or with metadata seen since the last pass.

    Revisit retained runs without terminal evidence once to settle missed replacement ends.
    The watermark keeps the v3 projection's two-hour collector overlap.
    """
    saved, observed_at = conn.execute(
        "SELECT (SELECT value FROM ah.meta WHERE key=%s),now()", (MARKER,)
    ).fetchone()
    state = json.loads(saved) if saved else {}
    aliases = load_repo_aliases(conn)
    aliases_sha = aliases_digest(aliases)
    aliases_changed = bool(saved) and state.get("aliases_sha", EMPTY_ALIASES_SHA) != aliases_sha
    repair_successor_ends = not state.get("successor_ends")
    seen = state.get("metadata_seen") or "-infinity"
    selected_rows = conn.execute(
        SELECTION_SQL,
        (seen, observed_at, seen, observed_at, aliases_changed, repair_successor_ends, list(also)),
    ).fetchall()
    result = {}
    for (
        uid,
        root,
        loop_id,
        started,
        authority,
        closeout,
        protocol,
        remote,
        following,
        tied,
        shared,
    ) in selected_rows:
        metadata = [
            dict(
                zip(
                    (
                        "path",
                        "kind",
                        "sha256",
                        "line1",
                        "file_mtime",
                        "repo_origin",
                        "protocol",
                        "merged_count",
                    ),
                    values,
                    strict=True,
                )
            )
            for values in conn.execute(
                "SELECT path,kind,sha256,line1,file_mtime,repo_origin,protocol,merged_count FROM ah.loop_run_metadata "
                "WHERE ((kind='authority' AND path=%s) OR (kind='run_closeout' AND path=%s AND file_mtime >= %s)) "
                "AND file_mtime < COALESCE(%s::timestamptz,'infinity')",
                (authority, closeout, started, following),
            )
        ]
        writes = []
        for tool, raw, tool_cwd, at, ended, output in (
            conn.execute(TOOLS_SQL, (root, loop_id, started, following, following))
            if not tied and closeout
            else ()
        ):
            if tool.rsplit(".", 1)[-1].lower() == "apply_patch" and re.match(
                r"\s*(?:apply_patch verification failed|error|failed|invalid patch)",
                output or "",
                re.IGNORECASE,
            ):
                continue
            observed = closeout_write(tool, raw, closeout, tool_cwd, at, ended)
            if observed:
                writes.append(observed)
        urls = [remote]
        urls.extend(
            r[0]
            for r in conn.execute(
                "SELECT git_remote_url FROM ah.session WHERE loop_run_id=%s AND loop_link_method='relaunch' "
                "AND first_event_at < COALESCE(%s::timestamptz,'infinity') "
                "UNION SELECT remote_url FROM ah.git_event WHERE session_id=%s AND ts >= %s "
                "AND ts < COALESCE(%s::timestamptz,'infinity')",
                (loop_id, following, root, started, following),
            )
        )
        result[uid] = project(
            authority,
            started,
            metadata,
            writes,
            protocol=protocol,
            origins=[found for url in urls if (found := _remote(url))],
            following=following,
            tied=tied,
            shared=shared,
            aliases=aliases,
        )
    conn.execute(
        "INSERT INTO ah.meta(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
        (
            MARKER,
            json.dumps(
                {
                    "metadata_seen": observed_at.isoformat(),
                    "aliases_sha": aliases_sha,
                    "successor_ends": True,
                }
            ),
        ),
    )
    return result


def refresh_completion(conn, projected: Mapping[str, RunProjection]) -> None:
    """Set each projected run's end from its closeout or its successor, in that order.

    With neither, a revoked end returns to the root's last event.
    """
    for uid, value in projected.items():
        conn.execute(
            "UPDATE ah.loop_run SET merged_prs=%s WHERE launch_uid=%s AND mode=%s "
            "AND merged_prs IS DISTINCT FROM %s",
            (value.merged_prs, uid, MODE, value.merged_prs),
        )
        if value.end is not None:
            conn.execute(
                "UPDATE ah.loop_run SET end_ts=%s,end_evidence='closeout' WHERE launch_uid=%s AND mode=%s "
                "AND (end_evidence IS NULL OR end_evidence IN ('root_last_event','next_launch','closeout')) "
                "AND (end_ts,end_evidence) IS DISTINCT FROM (%s::timestamptz,'closeout')",
                (value.end, uid, MODE, value.end),
            )
        elif value.following is not None:
            conn.execute(
                "UPDATE ah.loop_run SET end_ts=%s,end_evidence='next_launch' "
                "WHERE launch_uid=%s AND mode=%s "
                "AND (end_evidence IS NULL OR end_evidence IN ('root_last_event','next_launch','closeout')) "
                "AND (end_ts,end_evidence) IS DISTINCT FROM (%s::timestamptz,'next_launch')",
                (value.following, uid, MODE, value.following),
            )
        else:
            conn.execute(
                "UPDATE ah.loop_run l SET end_evidence='root_last_event',end_ts=("
                "SELECT greatest(max(s.last_event_at),l.launch_ts) FROM ah.session s "
                "WHERE s.id=l.root_session_id OR (s.loop_run_id=l.id AND s.loop_link_method='relaunch')) "
                "WHERE l.launch_uid=%s AND l.mode=%s AND l.end_evidence IN ('closeout','next_launch')",
                (uid, MODE),
            )


def refresh_identity(conn, projected: Mapping[str, RunProjection]) -> None:
    """Repository and run name for projected runs; the checkout fallback fills an unknown repository."""
    for uid, value in projected.items():
        name = conn.execute(
            "SELECT goal_path FROM ah.loop_run WHERE launch_uid=%s", (uid,)
        ).fetchone()
        place = document(name[0]) if name else None
        label = place[1] if place else None
        _loop_identity_store.write_identity(
            conn, uid, repo=value.repo, loop=label, goal_sha256=None
        )


def refresh_counts(conn) -> None:
    """A run of this dialect finished by its closeout takes its counts from the collected closeout.

    Same rule as the v3 closeout counts, on every pass: the in-window exact-path snapshots with this
    run's header and protocol must share one hash; a NULL count leaves that column as the other
    projections computed it.
    """
    conn.execute(
        """
        WITH target AS (
            SELECT l.launch_uid, r.report_path, r.launch_ts, r.protocol,
                   (SELECT min(n.launch_ts) FROM ah.loop_run n
                    WHERE n.launch_ts > r.launch_ts AND n.mode = 'run'
                      AND (n.report_path = r.report_path OR n.root_session_id = r.root_session_id)) AS following
            FROM ah.loops l JOIN ah.loop_run r USING (launch_uid)
            WHERE r.mode = %s AND r.end_evidence = 'closeout' AND r.end_ts IS NOT NULL
              AND l.status = 'finished' AND r.report_path IS NOT NULL
        ), counted AS (
            SELECT t.launch_uid, max(m.landed_count) AS landed, max(m.parked_count) AS parked
            FROM target t JOIN ah.loop_run_metadata m
              ON m.kind = 'run_closeout' AND m.path = t.report_path AND m.line1 IS NOT NULL
             AND m.protocol = t.protocol
             AND m.file_mtime >= t.launch_ts AND m.file_mtime < COALESCE(t.following, 'infinity')
            GROUP BY t.launch_uid
            HAVING count(DISTINCT m.sha256) = 1
        )
        UPDATE ah.loops l SET tasks_landed = COALESCE(c.landed, l.tasks_landed),
                              tasks_done = COALESCE(c.landed, l.tasks_done),
                              parks_total = COALESCE(c.parked, l.parks_total)
        FROM counted c
        WHERE l.launch_uid = c.launch_uid
          AND (c.landed IS NOT NULL OR c.parked IS NOT NULL)
          AND (l.tasks_landed, l.tasks_done, l.parks_total) IS DISTINCT FROM
              (COALESCE(c.landed, l.tasks_landed), COALESCE(c.landed, l.tasks_done), COALESCE(c.parked, l.parks_total))
        """,
        (MODE,),
    )


def refresh_protocol(conn) -> None:
    """The declared protocol of every run of the earlier dialects, from its collected documents.

    The value is the one token declared by the exact-path charter and closeout snapshots; none,
    or two different tokens, is NULL. Run folders keep the version from the authority write.
    """
    conn.execute(
        """
        WITH declared AS (
            SELECT l.id, m.protocol FROM ah.loop_run l JOIN ah.loop_run_metadata m
              ON m.kind = 'charter' AND m.path = l.goal_path
            WHERE l.mode IS DISTINCT FROM %s AND m.protocol IS NOT NULL
            UNION ALL
            SELECT l.id, m.protocol FROM ah.loop_run l JOIN ah.loop_run_metadata m
              ON m.kind = 'closeout' AND m.path = l.report_path
            WHERE l.mode IS DISTINCT FROM %s AND m.protocol IS NOT NULL
        ), agreed AS (
            SELECT id, CASE WHEN count(DISTINCT protocol) = 1 THEN min(protocol) END AS protocol
            FROM declared GROUP BY id
        )
        UPDATE ah.loop_run l SET protocol = a.protocol
        FROM ah.loop_run x LEFT JOIN agreed a ON a.id = x.id
        WHERE l.id = x.id AND l.mode IS DISTINCT FROM %s AND l.protocol IS DISTINCT FROM a.protocol
        """,
        (MODE, MODE, MODE),
    )

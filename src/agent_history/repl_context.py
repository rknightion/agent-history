"""Pure static extraction and redaction for Claude Code Mode (REPL) context."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from . import common, embed

MAX_ENTRIES = 32
MAX_CODE_CHARS = 256 * 1024

STANDARD_TOOLS = frozenset(
    {
        "Bash",
        "Read",
        "Edit",
        "MultiEdit",
        "Write",
        "Grep",
        "Glob",
        "WebFetch",
        "WebSearch",
        "Agent",
        "NotebookEdit",
        "Skill",
        "TodoWrite",
        "TaskOutput",
        "TaskStop",
        "CronCreate",
        "CronDelete",
        "CronList",
    }
)

MCP_TOOL_RE = re.compile(r"^mcp__[A-Za-z0-9_-]+$")
TOOL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,63}$")
SAFE_VERB_RE = re.compile(r"^[A-Za-z0-9_./+:-]{1,64}$")
AGENT_TYPE_RE = re.compile(r"^[A-Za-z0-9_.:/@-]{1,64}$")
SESSION_UID_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")

_HEX_SECRET_RE = re.compile(r"\b[0-9a-fA-F]{32,}\b")
_OPAQUE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_+/-])[A-Za-z0-9_+/-]{32,}={0,2}(?![A-Za-z0-9_+/=-])")

_KNOWN_PREFIX_PATTERNS = (
    re.compile(r"\b(?:cfut|cfk|cfat)_[A-Za-z0-9]{10,}"),
    re.compile(r"\bsk-(?:proj-|ant-|or-v1-|live-|test-)?[A-Za-z0-9_-]{8,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{6,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{6,}"),
    re.compile(r"\bgl(?:c|sa)_[A-Za-z0-9+/=_-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{12,}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{6,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?:\.[A-Za-z0-9_-]*)?"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\b(?:hvs|hvb)\.[A-Za-z0-9_-]{16,}"),
    re.compile(r"\btskey-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bNRAK-[A-Z0-9]{20,}\b"),
)

_EXTRA_DESC_PATTERNS = (
    # URLs with embedded credentials (userinfo before @host) -> scheme://[REDACTED]@host
    (re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://([^/\s@]+)@[^/\s@]+"), 1),
    # Bearer / Basic tokens even shorter than embed's 20-char floor
    (re.compile(r"(?i)\b(?:bearer|basic)\s+([^\s,;\"']{4,})"), 1),
    # Authorization: <val> (preserve scheme keyword if Bearer/Basic/Token)
    (
        re.compile(r"(?i)\bauthorization\s*[:=]\s*(?:(?:bearer|basic|token)\s+)?([^\s,;\"']{4,})"),
        1,
    ),
    # Private key headers, even when truncated without an END line
    (
        re.compile(
            r"-----"
            + r"BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----"
            + r"END [A-Z0-9 ]*PRIVATE KEY-----|$)"
        ),
        0,
    ),
    *((pat, 0) for pat in _KNOWN_PREFIX_PATTERNS),
)

_KEY_EQ_RE = re.compile(
    r"(?i)\b[A-Za-z0-9_.-]*(?:TOKEN|SECRET|KEY|PASSWORD|PASSWD|PASSPHRASE|AUTH|CREDENTIAL|COOKIE|PRIVATE)"
    r"[A-Za-z0-9_.-]*[\"']?\s*[:=]\s*(?!(?:bearer|basic)\s+)"
    r"(?:\"((?:[^\"\\]|\\.)*)\"|'((?:[^'\\]|\\.)*)'|([^\s,;\"'}{)]{1,}))"
)

_REGEX_PREV_PUNC = frozenset(
    {
        "(",
        "[",
        "{",
        ",",
        ";",
        ":",
        "=",
        "?",
        "!",
        "~",
        "+",
        "-",
        "*",
        "/",
        "%",
        "&",
        "|",
        "^",
        "<",
        ">",
    }
)
_REGEX_PREV_KW = frozenset(
    {
        "return",
        "throw",
        "case",
        "in",
        "of",
        "typeof",
        "void",
        "delete",
        "await",
        "yield",
        "new",
        "else",
        "do",
    }
)


def _is_hex_secret(token: str) -> bool:
    if not _HEX_SECRET_RE.fullmatch(token):
        return False
    has_digit = any(ch.isdigit() for ch in token)
    has_alpha = any(ch.isalpha() for ch in token)
    return has_digit and has_alpha and len(set(token.lower())) >= 4


def _is_opaque_secret_shape(token: str) -> bool:
    if len(token) < 32:
        return False
    if _is_hex_secret(token):
        return True
    if "/" in token and token.startswith("/"):
        return False
    run = longest_lower = digits = uppers = lowers = 0
    for ch in token:
        if ch.islower():
            run += 1
            lowers += 1
            longest_lower = max(longest_lower, run)
        else:
            run = 0
            if ch.isupper():
                uppers += 1
            elif ch.isdigit():
                digits += 1
    if "/" in token and digits <= 1 and longest_lower >= 5:
        return False
    if digits >= 2 and longest_lower <= 6:
        return True
    return digits >= 1 and uppers >= 4 and lowers >= 4 and longest_lower <= 7


def _looks_secret_token(token: str) -> bool:
    if any(pat.fullmatch(token) for pat in _KNOWN_PREFIX_PATTERNS):
        return True
    if _is_hex_secret(token):
        return True
    return _is_opaque_secret_shape(token)


def validate_tool_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if not TOOL_NAME_RE.fullmatch(value):
        return None
    if _looks_secret_token(value) or embed.scrub_spans(value):
        return None
    return value


def validate_cmd_verb(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if not SAFE_VERB_RE.fullmatch(value):
        return None
    if _looks_secret_token(value) or embed.scrub_spans(value):
        return None
    return value


def sanitize_identifier(value: object, limit: int = 64) -> str | None:
    """Validate bounded agent_type (<=64) or session_uid (<=128), rejecting control characters."""
    if not isinstance(value, str) or limit <= 0:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return None
    cleaned = value.strip()
    if not cleaned or len(cleaned) > limit:
        return None
    pattern = AGENT_TYPE_RE if limit <= 64 else SESSION_UID_RE
    if not pattern.fullmatch(cleaned):
        return None
    return cleaned


def _extra_scrub_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for pat, grp in _EXTRA_DESC_PATTERNS:
        for m in pat.finditer(text):
            s, e = m.span(grp)
            if e > s:
                spans.append((s, e))
    for m in _KEY_EQ_RE.finditer(text):
        for grp in (1, 2, 3):
            s, e = m.span(grp)
            if s != -1 and e > s:
                spans.append((s, e))
                break
    for m in _HEX_SECRET_RE.finditer(text):
        if _is_hex_secret(m.group(0)):
            spans.append(m.span(0))
    for m in _OPAQUE_TOKEN_RE.finditer(text):
        if _is_opaque_secret_shape(m.group(0)):
            spans.append(m.span(0))
    return spans


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    merged: list[tuple[int, int]] = []
    for s, e in sorted(spans):
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(e, merged[-1][1]))
        else:
            merged.append((s, e))
    return merged


def redact_description(text: str | None, limit: int = 200) -> str | None:
    """Redact secret-shaped spans, collapse whitespace, and bound to <= limit characters."""
    if not isinstance(text, str) or not text.strip() or limit <= 0:
        return None
    spans = _merge_spans(embed.scrub_spans(text) + _extra_scrub_spans(text))
    redacted = embed.redact(text, spans) if spans else text
    collapsed = re.sub(r"\s+", " ", redacted).strip()
    if not collapsed:
        return None
    if len(collapsed) <= limit:
        return collapsed
    cut = collapsed[:limit]
    open_idx = cut.rfind("[")
    close_idx = cut.rfind("]")
    if open_idx > close_idx and collapsed[open_idx:].startswith("[REDACTED]"):
        cut = cut[:open_idx]
    cut = cut.rstrip()
    return cut if cut else "[REDACTED]"[:limit]


# --- JS static lexer and extractor ---------------------------------------------------------------


def _read_escape(code: str, idx: int) -> tuple[str, int]:
    """Decode one JS escape sequence starting after '\\' at `idx`."""
    n = len(code)
    if idx >= n:
        return "", idx
    ch = code[idx]
    idx += 1
    simple = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
    if ch in simple:
        return simple[ch], idx
    if ch == "\n":
        return "", idx
    if ch == "\r":
        if idx < n and code[idx] == "\n":
            idx += 1
        return "", idx
    if ch == "x" and idx + 2 <= n:
        hex_part = code[idx : idx + 2]
        if all(c in "0123456789abcdefABCDEF" for c in hex_part):
            return chr(int(hex_part, 16)), idx + 2
        return ch, idx
    if ch == "u":
        if idx < n and code[idx] == "{":
            end = code.find("}", idx + 1)
            if end != -1 and end - (idx + 1) <= 6:
                hex_part = code[idx + 1 : end]
                if hex_part and all(c in "0123456789abcdefABCDEF" for c in hex_part):
                    cp = int(hex_part, 16)
                    if cp <= 0x10FFFF:
                        return chr(cp), end + 1
            return ch, idx
        if idx + 4 <= n:
            hex_part = code[idx : idx + 4]
            if all(c in "0123456789abcdefABCDEF" for c in hex_part):
                return chr(int(hex_part, 16)), idx + 4
        return ch, idx
    return ch, idx


def _scan_quoted(code: str, start: int, quote: str) -> tuple[str | None, int]:
    n = len(code)
    i = start + 1
    buf: list[str] = []
    while i < n:
        ch = code[i]
        if ch == quote:
            return "".join(buf), i + 1
        if ch == "\\":
            decoded, i = _read_escape(code, i + 1)
            buf.append(decoded)
            continue
        if ch in "\r\n":
            return None, i + 1
        buf.append(ch)
        i += 1
    return None, n


def _scan_template_segment(code: str, i: int) -> tuple[str, str, int]:
    """Scan template text from `i` until closing '`' or '${'. Returns (kind, text, next_idx)."""
    n = len(code)
    buf: list[str] = []
    while i < n:
        ch = code[i]
        if ch == "`":
            return "END", "".join(buf), i + 1
        if ch == "$" and i + 1 < n and code[i + 1] == "{":
            return "INTERP", "".join(buf), i + 2
        if ch == "\\":
            decoded, i = _read_escape(code, i + 1)
            buf.append(decoded)
            continue
        buf.append(ch)
        i += 1
    return "EOF", "".join(buf), n


def _can_start_regex(prev: tuple[str, str] | None) -> bool:
    if prev is None:
        return True
    kind, val = prev
    if kind == "PUNC":
        return val in _REGEX_PREV_PUNC
    if kind == "ID":
        return val in _REGEX_PREV_KW
    return False


def _scan_regex(code: str, start: int) -> int:
    n = len(code)
    i = start + 1
    in_class = False
    while i < n:
        ch = code[i]
        if ch == "\\":
            i += 2
            continue
        if ch in "\r\n":
            return start + 1
        if ch == "[" and not in_class:
            in_class = True
        elif ch == "]" and in_class:
            in_class = False
        elif ch == "/" and not in_class:
            i += 1
            while i < n and code[i].isalpha():
                i += 1
            return i
        i += 1
    return n


def _tokenize_js(code: str) -> list[tuple[str, str]]:
    text = code[:MAX_CODE_CHARS]
    n = len(text)
    tokens: list[tuple[str, str]] = []
    tpl_stack: list[int] = []
    i = 0

    def last_tok() -> tuple[str, str] | None:
        return tokens[-1] if tokens else None

    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                nl = text.find("\n", i + 2)
                i = n if nl == -1 else nl + 1
                continue
            if nxt == "*":
                end = text.find("*/", i + 2)
                i = n if end == -1 else end + 2
                continue
            if _can_start_regex(last_tok()):
                i = _scan_regex(text, i)
                tokens.append(("REGEX", ""))
                continue
        if ch in ("'", '"'):
            val, i = _scan_quoted(text, i, ch)
            tokens.append(("STR", val) if val is not None else ("BAD_STR", ""))
            continue
        if ch == "`":
            kind, val, i = _scan_template_segment(text, i + 1)
            if kind == "END":
                tokens.append(("STR", val))
            elif kind == "INTERP":
                tokens.append(("TPL_HEAD", val))
                tpl_stack.append(0)
            else:
                tokens.append(("BAD_STR", ""))
            continue
        if ch == "}":
            if tpl_stack:
                if tpl_stack[-1] == 0:
                    tpl_stack.pop()
                    tokens.append(("TPL_CONT", ""))
                    kind, _, i = _scan_template_segment(text, i + 1)
                    if kind == "INTERP":
                        tpl_stack.append(0)
                    continue
                tpl_stack[-1] -= 1
            tokens.append(("PUNC", "}"))
            i += 1
            continue
        if ch == "{":
            if tpl_stack:
                tpl_stack[-1] += 1
            tokens.append(("PUNC", "{"))
            i += 1
            continue
        if ch.isalpha() or ch in ("_", "$"):
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in ("_", "$")):
                j += 1
            tokens.append(("ID", text[i:j]))
            i = j
            continue
        if ch in "()[],.;:=?!~+-*/%&|^<>":
            tokens.append(("PUNC", ch))
            i += 1
            continue
        tokens.append(("OTHER", ch))
        i += 1
    return tokens


# --- Shell command verb safety check -------------------------------------------------------------


def _scan_shell_prefix(cmd: str) -> list[tuple[str, bool, bool]]:
    """Tokenise `cmd` into (word_or_op, is_op, has_dynamic_or_redir) for leading safety guard."""
    text = cmd[: common.MAX_SHELL_TEXT]
    n = len(text)
    out: list[tuple[str, bool, bool]] = []
    i = 0
    while i < n:
        ch = text[i]
        if ch == "\n":
            out.append((";", True, False))
            i += 1
            continue
        if ch.isspace():
            i += 1
            continue
        if ch == "#":
            nl = text.find("\n", i + 1)
            i = n if nl == -1 else nl
            continue
        if ch in ";|&()":
            if i + 1 < n and text[i : i + 2] in {"&&", "||", "|&", ";;"}:
                out.append((text[i : i + 2], True, False))
                i += 2
            else:
                out.append((ch, True, False))
                i += 1
            continue
        buf: list[str] = []
        has_unsafe = False
        while i < n:
            c = text[i]
            if c.isspace() or c in ";|&()":
                break
            if c == "\\":
                if i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if c == "'":
                i += 1
                while i < n and text[i] != "'":
                    buf.append(text[i])
                    i += 1
                if i < n:
                    i += 1
                continue
            if c == '"':
                i += 1
                while i < n and text[i] != '"':
                    dc = text[i]
                    if dc == "\\":
                        if i + 1 < n:
                            buf.append(text[i + 1])
                            i += 2
                        else:
                            i += 1
                        continue
                    if dc in ("$", "`"):
                        has_unsafe = True
                    buf.append(dc)
                    i += 1
                if i < n:
                    i += 1
                continue
            if c in ("$", "`", "<", ">"):
                has_unsafe = True
            buf.append(c)
            i += 1
        out.append(("".join(buf), False, has_unsafe))
    return out


_DURATION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?[smhd]?$")

_WRAPPER_ARG_FLAGS: dict[str, frozenset[str]] = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-P", "-a", "--argv0"}),
    "timeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "command": frozenset(),
    "nohup": frozenset(),
    "nice": frozenset({"-n", "--adjustment"}),
    "sudo": frozenset(
        {
            "-C",
            "--close-from",
            "-D",
            "--chdir",
            "-g",
            "--group",
            "-h",
            "--host",
            "-p",
            "--prompt",
            "-r",
            "--role",
            "-R",
            "--chroot",
            "-t",
            "--type",
            "-T",
            "--command-timeout",
            "-u",
            "--user",
            "-U",
            "--other-user",
        }
    ),
}

_WRAPPER_BOOL_FLAGS: dict[str, frozenset[str]] = {
    "env": frozenset({"-i", "--ignore-environment", "-0", "--null", "-v", "--debug"}),
    "timeout": frozenset({"--preserve-status", "--foreground", "-v", "--verbose"}),
    "time": frozenset(
        {"-p", "--portability", "-v", "--verbose", "-a", "--append", "-q", "--quiet"}
    ),
    "command": frozenset({"-p", "-v", "-V"}),
    "nohup": frozenset(),
    "nice": frozenset(),
    "sudo": frozenset(
        {
            "-A",
            "--askpass",
            "-b",
            "--background",
            "-B",
            "--bell",
            "-E",
            "--preserve-env",
            "-H",
            "--set-home",
            "-k",
            "--reset-timestamp",
            "-K",
            "--remove-timestamp",
            "-n",
            "--non-interactive",
            "-P",
            "--preserve-groups",
            "-S",
            "--stdin",
        }
    ),
}


_UV_RUN_ARG_FLAGS = frozenset(
    {
        "--with",
        "--with-editable",
        "--with-requirements",
        "--python",
        "-p",
        "--project",
        "--directory",
        "--group",
        "--only-group",
        "--no-group",
        "--extra",
        "--package",
        "--env-file",
        "--index",
        "--default-index",
        "--find-links",
        "--refresh-package",
        "--python-preference",
        "--cache-dir",
    }
)
_UV_RUN_BOOL_FLAGS = frozenset(
    {
        "--locked",
        "--frozen",
        "--offline",
        "--no-sync",
        "--no-project",
        "--isolated",
        "--quiet",
        "-q",
        "--verbose",
        "-v",
        "--all-extras",
        "--all-groups",
        "--no-dev",
        "--no-default-groups",
        "--module",
        "-m",
        "--gui-script",
        "--script",
    }
)


def _extract_segment_verb_strict(words: list[tuple[str, bool]]) -> tuple[str | None, bool]:
    """Return (verb_or_none, failed_closed) for one shell segment, failing closed on dynamic or unknown wrapper flags."""
    i = 0
    n = len(words)
    while i < n:
        word, dyn = words[i]
        if dyn:
            return None, True
        if (
            "=" in word
            and not word.startswith(("=", "-"))
            and word.split("=", 1)[0].replace("_", "").isalnum()
        ):
            i += 1
            continue
        name = PurePosixPath(word).name
        if name in _WRAPPER_ARG_FLAGS or name in common.WRAPPERS:
            if name not in _WRAPPER_ARG_FLAGS:
                return None, True
            arg_flags = _WRAPPER_ARG_FLAGS[name]
            bool_flags = _WRAPPER_BOOL_FLAGS[name]
            i += 1
            while i < n:
                w, wd = words[i]
                if wd:
                    return None, True
                if w == "--":
                    i += 1
                    break
                if (
                    name == "env"
                    and "=" in w
                    and not w.startswith(("=", "-"))
                    and w.split("=", 1)[0].replace("_", "").isalnum()
                ):
                    i += 1
                    continue
                if w in arg_flags:
                    if i + 1 >= n or words[i + 1][1]:
                        return None, True
                    i += 2
                    continue
                if w in bool_flags:
                    i += 1
                    continue
                if w.startswith("--") and "=" in w:
                    opt = w.split("=", 1)[0]
                    if opt in arg_flags or opt in bool_flags:
                        i += 1
                        continue
                    return None, True
                if len(w) > 2 and w[0] == "-" and w[1] != "-":
                    if ("-" + w[1]) in arg_flags:
                        i += 1
                        continue
                    if all(("-" + ch) in bool_flags for ch in w[1:]):
                        i += 1
                        continue
                    return None, True
                if w.startswith("-"):
                    return None, True
                break
            if name == "timeout":
                if i >= n or words[i][1] or not _DURATION_RE.fullmatch(words[i][0]):
                    return None, True
                i += 1
            continue
        if name in {"bash", "sh", "zsh"} and i + 2 < n and words[i + 1][0] in {"-c", "-lc"}:
            if words[i + 1][1] or words[i + 2][1]:
                return None, True
            return _extract_safe_cmd_verb(words[i + 2][0]), True
        if name == "uv" and i + 1 < n and words[i + 1][0] == "run":
            if words[i + 1][1]:
                return None, True
            i += 2
            while i < n and words[i][0].startswith("-"):
                w, wd = words[i]
                if wd:
                    return None, True
                if w == "--":
                    i += 1
                    break
                if w in _UV_RUN_ARG_FLAGS:
                    if i + 1 >= n or words[i + 1][1]:
                        return None, True
                    i += 2
                    continue
                if w in _UV_RUN_BOOL_FLAGS:
                    i += 1
                    continue
                if w.startswith("--") and "=" in w:
                    opt = w.split("=", 1)[0]
                    if opt in _UV_RUN_ARG_FLAGS or opt in _UV_RUN_BOOL_FLAGS:
                        i += 1
                        continue
                    return None, True
                return None, True
            continue
        if name in common.SKIP_VERBS:
            if any(wd for _, wd in words[i + 1 :]):
                return None, True
            return None, False
        if not name or name.startswith("-") or "=" in name:
            return None, True
        return validate_cmd_verb(name), True
    return None, False


def _extract_safe_cmd_verb(cmd: str) -> str | None:
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    items = _scan_shell_prefix(cmd)
    segment: list[tuple[str, bool]] = []
    for word, is_op, dyn in [*items, (";", True, False)]:
        if is_op:
            if segment:
                verb, terminal = _extract_segment_verb_strict(segment)
                if terminal:
                    return verb
                segment = []
        else:
            segment.append((word, dyn))
    return None


def _extract_safe_cmd_verb_from_template_head(head: str) -> str | None:
    verb = _extract_safe_cmd_verb(head)
    if verb is None:
        return None
    if len(verb) == 64 and head.endswith(verb):
        return None
    if _extract_safe_cmd_verb(head + "z") != verb:
        return None
    return verb


def _extract_bash_command_verb(tokens: list[tuple[str, str]], open_paren_idx: int) -> str | None:
    if open_paren_idx + 1 >= len(tokens) or tokens[open_paren_idx + 1] != ("PUNC", "{"):
        return None
    depth = 1
    j = open_paren_idx + 2
    n = len(tokens)
    while j < n and depth > 0:
        kind, val = tokens[j]
        if depth == 1 and val == "command" and kind in {"ID", "STR"}:
            prev_is_sep = j == open_paren_idx + 2 or tokens[j - 1] in {("PUNC", "{"), ("PUNC", ",")}
            if prev_is_sep and j + 2 < n and tokens[j + 1] == ("PUNC", ":"):
                vk, vv = tokens[j + 2]
                if vk == "STR":
                    if j + 3 < n and tokens[j + 3] in {("PUNC", ","), ("PUNC", "}")}:
                        return _extract_safe_cmd_verb(vv)
                    return None
                if vk == "TPL_HEAD":
                    return _extract_safe_cmd_verb_from_template_head(vv)
                return None
        if kind == "PUNC" and val in {"{", "[", "("}:
            depth += 1
        elif kind == "PUNC" and val in {"}", "]", ")"}:
            depth -= 1
        j += 1
    return None


def _append_unique(out: list[str], value: str | None) -> None:
    if value is not None and value not in out and len(out) < MAX_ENTRIES:
        out.append(value)


def extract_repl_context(code: str | None) -> tuple[list[str], list[str]]:
    """Statically extract deduplicated (inner_tools, cmd_verbs) from Claude Code Mode JS."""
    if not isinstance(code, str) or not code.strip():
        return [], []
    tokens = _tokenize_js(code)
    inner_tools: list[str] = []
    cmd_verbs: list[str] = []
    n = len(tokens)
    i = 0
    while i < n:
        kind, val = tokens[i]
        prev = tokens[i - 1] if i > 0 else None
        # tools.<Name>(...)
        if (
            kind == "ID"
            and val == "tools"
            and prev != ("PUNC", ".")
            and i + 3 < n
            and tokens[i + 1] == ("PUNC", ".")
            and tokens[i + 2][0] == "ID"
            and tokens[i + 3] == ("PUNC", "(")
        ):
            name = validate_tool_name(tokens[i + 2][1])
            _append_unique(inner_tools, name)
            if name == "Bash":
                _append_unique(cmd_verbs, _extract_bash_command_verb(tokens, i + 3))
            i += 4
            continue
        # tools["<Name>"](...) or tools['<Name>'](...)
        if (
            kind == "ID"
            and val == "tools"
            and prev != ("PUNC", ".")
            and i + 4 < n
            and tokens[i + 1] == ("PUNC", "[")
            and tokens[i + 2][0] == "STR"
            and tokens[i + 3] == ("PUNC", "]")
            and tokens[i + 4] == ("PUNC", "(")
        ):
            name = validate_tool_name(tokens[i + 2][1])
            _append_unique(inner_tools, name)
            if name == "Bash":
                _append_unique(cmd_verbs, _extract_bash_command_verb(tokens, i + 4))
            i += 5
            continue
        # Bare or awaited known Code Mode tool call: Bash({...}), await Read({...}), mcp__...({...})
        if (
            kind == "ID"
            and prev != ("PUNC", ".")
            and prev != ("ID", "function")
            and (val in STANDARD_TOOLS or bool(MCP_TOOL_RE.fullmatch(val)))
            and i + 2 < n
            and tokens[i + 1] == ("PUNC", "(")
            and tokens[i + 2] == ("PUNC", "{")
        ):
            name = validate_tool_name(val)
            _append_unique(inner_tools, name)
            if name == "Bash":
                _append_unique(cmd_verbs, _extract_bash_command_verb(tokens, i + 1))
            i += 2
            continue
        i += 1
    return inner_tools, cmd_verbs

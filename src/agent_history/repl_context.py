"""Pure static extraction and redaction for Claude Code Mode (REPL) context."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from . import common, embed

MAX_ENTRIES = 32
MAX_CODE_CHARS = 256 * 1024
MAX_RAW_DESC_CHARS = 16 * 1024
_MAX_PRE_DESC_CHARS = 64 * 1024
_MAX_SHELL_DEPTH = 4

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

_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*+[ -/]*+[@-~]|\][^\x07\x1b\n]{0,256}(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HSPACE_RE = re.compile(r"[ \t]++")
_NL_RE = re.compile(r"(?:\r\n|\r|\n)++")

_HEX_SECRET_RE = re.compile(r"(?<![A-Za-z0-9_])[0-9a-fA-F]{32,}+(?![A-Za-z0-9_])")
_OPAQUE_SPAN_RE = re.compile(
    r"(?<![A-Za-z0-9_+/-])[A-Za-z0-9_+/-]{22,}+={0,2}+(?![A-Za-z0-9_+/=-])"
)

_KNOWN_PREFIX_PATTERNS = (
    re.compile(r"\b(?:cfut|cfk|cfat)_[A-Za-z0-9_-]{10,}"),
    re.compile(r"\bsk-(?:proj-|ant-|or-v1-|live-|test-)?[A-Za-z0-9_-]{8,}"),
    re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{8,}"),
    re.compile(r"\b(?:pk|rk)-(?:live-|test-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{6,}"),
    re.compile(r"\b(?:glpat|gldt|gloas)-[A-Za-z0-9_-]{6,}"),
    re.compile(r"\bgl(?:c|sa)_[A-Za-z0-9+/=_-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{12,}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{6,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}(?:\.[A-Za-z0-9_-]*)?"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\b(?:hvs|hvb)\.[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])s\.[A-Za-z0-9]{24}(?![A-Za-z0-9])"),
    re.compile(r"\btskey-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bNRAK-[A-Z0-9]{20,}\b"),
    re.compile(r"\bnbt_[A-Za-z0-9]{8,}\.[A-Za-z0-9]{20,}"),
    re.compile(r"\bdt0[a-z]\d{2}\.[A-Z0-9]{24}\.[A-Z0-9]{64}\b"),
    re.compile(r"[A-Za-z0-9_.\-]{3}\dQ~[A-Za-z0-9_~.\-]{31,34}"),
)

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----"
    + r"BEGIN [A-Z0-9 -]{0,40}PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----"
    + r"END [A-Z0-9 -]{0,40}PRIVATE KEY(?: BLOCK)?-----|$)"
)
_PGPASS_RE = re.compile(
    r"(?m)^(?:[A-Za-z][A-Za-z0-9.\-]*+|\*|\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}):"
    r"(?:\d{2,5}|\*):[A-Za-z0-9_*\-]++:[A-Za-z0-9_*\-]++:(\S{4,})$"
)

_KV_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]++)(?:\\?[\"'])?\s*+[:=]\s*+")
_AUTH_SCHEME_PREFIX_RE = re.compile(
    r"(?i)(?:bearer|basic|token|bot|ssws|api[-_]?key|key|digest|oauth|hawk|dpop|gnap|hoba|"
    r"mutual|negotiate|ntlm|vapid|mac|aws4-hmac-sha256|scram-sha-(?:1|256))\s++"
)
_BEARER_BASIC_PREFIX_RE = re.compile(r"(?i)(?<![A-Za-z0-9_.])(?:bearer|basic)\s++")
_STANDALONE_TOKEN_RE = re.compile(r"(?i)(?<![A-Za-z0-9_.])token\s++([A-Za-z0-9._\-+/=]{20,})")
_CLI_USER_FLAG_RE = re.compile(r"(?<!\S)(?:-u(?:[ \t]++)?|--user(?:=|[ \t]++))")
_PARAM_KEY_RE = re.compile(r"[A-Za-z0-9_.-]++[ \t]*+=[ \t]*+")
_COOKIE_NAME_RE = re.compile(r"[A-Za-z0-9_.!$#%`*+\-^|~]++[ \t]*+=")
_URL_SCHEME_RE = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*+://")
_NON_WS_RE = re.compile(r"\S+")
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_SHORT_KEY_SEG_RE = re.compile(r"^(?:pass|pwd|sig)\d*$")
_HOST_RE = re.compile(
    r"^(?:\[[0-9a-fA-F:]+\](?::\d{1,5})?|"
    r"(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+|localhost)(?::\d{1,5})?|"
    r"[A-Za-z0-9-]+:\d{1,5})$"
)

_SECRET_KEY_SUBSTRS = (
    "token",
    "secret",
    "key",
    "password",
    "passwd",
    "passphrase",
    "auth",
    "credential",
    "cookie",
    "private",
    "signature",
)
_PASS_SUFFIX_ALLOW = frozenset(
    {"bypass", "compass", "surpass", "trespass", "overpass", "underpass", "encompass"}
)
_BARE_CRED_NON_USERS = frozenset(
    {"mailto", "from", "to", "cc", "bcc", "email", "author", "owner", "contact", "reply-to"}
)

_REGEX_PREV_PUNC = frozenset(
    {
        "(",
        "[",
        "{",
        "}",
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
_CTRL_PAREN_KW = frozenset({"if", "while", "for", "with"})


def _is_hex_secret(token: str) -> bool:
    if not _HEX_SECRET_RE.fullmatch(token):
        return False
    has_digit = any(ch.isdigit() for ch in token)
    has_alpha = any(ch.isalpha() for ch in token)
    return has_digit and has_alpha and len(set(token.lower())) >= 4


def _is_opaque_segment(seg: str) -> bool:
    """True when one slash-free segment has a secret-like opaque shape."""
    n = len(seg)
    if n < 22:
        return False
    if _is_hex_secret(seg):
        return True
    run = longest_lower = digits = uppers = lowers = digit_groups = transitions = 0
    prev_cls = -1
    in_digit = False
    for ch in seg:
        if ch.islower():
            cls = 0
            run += 1
            lowers += 1
            longest_lower = max(longest_lower, run)
            in_digit = False
        else:
            run = 0
            if ch.isupper():
                cls = 1
                uppers += 1
                in_digit = False
            elif ch.isdigit():
                cls = 2
                digits += 1
                if not in_digit:
                    digit_groups += 1
                    in_digit = True
            else:
                cls = 3
                in_digit = False
        if prev_cls != -1 and cls != prev_cls:
            transitions += 1
        prev_cls = cls
    if n < 32:
        return (
            digits >= 3 and uppers >= 3 and lowers >= 3 and longest_lower <= 5 and transitions >= 8
        )
    if digits >= 2 and longest_lower <= 6:
        return True
    if digits >= 1 and uppers >= 4 and lowers >= 4 and longest_lower <= 7:
        return True
    return (
        "-" not in seg
        and "_" not in seg
        and digits >= 4
        and (lowers >= 4 or uppers >= 4)
        and longest_lower <= 12
        and digit_groups >= 2
    )


def _is_whole_base64_with_slash(token: str) -> bool:
    """True for standard base64 tokens containing '/' that are not readable file paths."""
    if len(token) < 32 or "-" in token or "_" in token:
        return False
    parts = [p for p in token.rstrip("=").split("/") if p]
    if not parts:
        return False
    if any(len(p) >= 4 and p.islower() and p.isalpha() for p in parts):
        return False
    return _is_opaque_segment(token.replace("/", ""))


def _is_opaque_secret_shape(token: str) -> bool:
    if "/" not in token:
        return _is_opaque_segment(token.rstrip("="))
    parts = [p for p in token.split("/") if p]
    if any(_is_opaque_segment(p.rstrip("=")) for p in parts):
        return True
    return _is_whole_base64_with_slash(token)


def _is_secret_key(key: str) -> bool:
    low = key.lower()
    if any(stem in low for stem in _SECRET_KEY_SUBSTRS):
        return True
    if low.endswith("pwd"):
        return True
    if low.endswith("pass") and low not in _PASS_SUFFIX_ALLOW:
        return True
    normalised = _CAMEL_SPLIT_RE.sub(r"\1_\2", key).lower()
    for seg in re.split(r"[_\-.]+", normalised):
        if seg and _SHORT_KEY_SEG_RE.fullmatch(seg):
            return True
    return False


def _looks_secret_token(token: str) -> bool:
    if any(pat.fullmatch(token) for pat in _KNOWN_PREFIX_PATTERNS):
        return True
    if _is_hex_secret(token):
        return True
    return _is_opaque_secret_shape(token)


def validate_tool_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if not TOOL_NAME_RE.fullmatch(value) or "://" in value:
        return None
    if _looks_secret_token(value) or _desc_scrub_spans(value) or embed.scrub_spans(value):
        return None
    return value


def validate_cmd_verb(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if not SAFE_VERB_RE.fullmatch(value) or "://" in value:
        return None
    if _looks_secret_token(value) or _desc_scrub_spans(value) or embed.scrub_spans(value):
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


def _scan_value(
    text: str, pos: int, *, allow_semicolon: bool = False, stop_at_amp: bool = True
) -> tuple[int, int, int]:
    """Scan one secret value at `pos`. Returns (span_start, span_end, next_pos) in O(len)."""
    n = len(text)
    if pos >= n or text[pos] == "\n":
        return pos, pos, pos
    # JSON-escaped quoted string: \"...\" (closed across lines or unclosed to EOF/outer quote)
    if text.startswith('\\"', pos):
        i = pos + 2
        while i < n:
            if text[i] == "\\" and i + 1 < n:
                if text[i + 1] == '"':
                    return pos + 2, i, i + 2
                if text[i + 1] == "\\" and i + 3 < n and text[i + 2] == "\\" and text[i + 3] == '"':
                    i += 4
                    continue
                i += 2
                continue
            if text[i] == '"':
                return pos + 2, i, i + 1
            i += 1
        return pos + 2, i, i
    # Standard single- or double-quoted string (closed across lines or unclosed to EOF)
    if text[pos] in ('"', "'"):
        quote = text[pos]
        i = pos + 1
        while i < n:
            if text[i] == "\\":
                i += 2 if i + 1 < n else 1
                continue
            if text[i] == quote:
                return pos + 1, i, i + 1
            i += 1
        return pos + 1, i, i
    # Unquoted token: consume embedded quoted segments and non-delimiter chars; strip only
    # trailing structural closing delimiters/quotes so `password=abc]def` and
    # `PASSWORD=abc";hunter2"` stay whole.
    trailing_delims = ",}])"
    if not allow_semicolon:
        trailing_delims += ";"
    i = pos
    while i < n and not text[i].isspace():
        ch = text[i]
        if ch == "\\" and i + 1 < n and not text[i + 1].isspace():
            if text[i + 1] == '"':
                nxt = text[i + 2] if i + 2 < n else ""
                if not nxt or nxt.isspace() or nxt in ",;)}]":
                    break
            i += 2
            continue
        if stop_at_amp and ch == "&":
            break
        if ch in ('"', "'"):
            nxt = text[i + 1] if i + 1 < n else ""
            if not nxt or nxt.isspace():
                break
            if nxt in ",;)}]":
                scan = i + 1
                found_close = False
                while scan < n and not text[scan].isspace():
                    if text[scan] == "\\":
                        scan += 2 if scan + 1 < n else 1
                        continue
                    if text[scan] == ch:
                        found_close = True
                        break
                    scan += 1
                if not found_close:
                    break
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2 if j + 1 < n else 1
                    continue
                if text[j] == ch:
                    j += 1
                    break
                j += 1
            i = j
            continue
        if ch == ";" and not allow_semicolon:
            break
        if (
            ch == ","
            and not allow_semicolon
            and (i + 1 >= n or text[i + 1].isspace() or text[i + 1] in "\"'}])")
        ):
            break
        i += 1
    val_end = i
    while val_end > pos and text[val_end - 1] in trailing_delims:
        val_end -= 1
    if (
        val_end - pos >= 2
        and text[val_end - 2 : val_end] == '\\"'
        and '\\"' not in text[pos : val_end - 2]
    ):
        val_end -= 2
    elif (
        val_end > pos
        and text[val_end - 1] in ('"', "'")
        and text[val_end - 1] not in text[pos : val_end - 1]
    ):
        val_end -= 1
    return pos, val_end, i


def _scan_auth_params(text: str, pos: int) -> tuple[int, int] | None:
    """Scan comma- or space-separated `param=value` auth header arguments starting at `pos`."""
    n = len(text)
    cur = pos
    last_end = -1
    while cur < n and text[cur] != "\n":
        pm = _PARAM_KEY_RE.match(text, cur)
        if not pm:
            break
        val_pos = pm.end()
        _, ve, nxt = _scan_value(text, val_pos, allow_semicolon=False, stop_at_amp=False)
        if nxt <= val_pos:
            break
        last_end = nxt if text[val_pos : val_pos + 1] in ('"', "'", "\\") else ve
        cur = nxt
        ws = cur
        while ws < n and text[ws] in " \t":
            ws += 1
        if ws < n and text[ws] == ",":
            ws += 1
            while ws < n and text[ws] in " \t":
                ws += 1
            cur = ws
            continue
        if ws > cur and _PARAM_KEY_RE.match(text, ws):
            cur = ws
            continue
        break
    return (pos, last_end) if last_end > pos else None


def _scan_cookie_values(text: str, pos: int) -> list[tuple[int, int]]:
    """Redact every `name=value` pair in a Cookie / Set-Cookie header starting at `pos`."""
    n = len(text)
    if pos >= n or text[pos] in ('"', "'") or text.startswith('\\"', pos):
        return []
    if not _COOKIE_NAME_RE.match(text, pos):
        return []
    out: list[tuple[int, int]] = []
    cur = pos
    after_semi = False
    while cur < n and text[cur] != "\n":
        cm = _COOKIE_NAME_RE.match(text, cur)
        if cm:
            vs, ve, nxt = _scan_value(text, cm.end(), allow_semicolon=False, stop_at_amp=False)
            if ve > vs:
                out.append((vs, ve))
            cur = nxt
        elif after_semi:
            # Attribute flag such as HttpOnly or Secure with no '='.
            flag_start = cur
            while cur < n and not text[cur].isspace() and text[cur] not in ";\"'":
                cur += 1
            if cur == flag_start:
                break
        else:
            break
        if cur < n and text[cur] == ";":
            cur += 1
            while cur < n and text[cur] in " \t":
                cur += 1
            after_semi = True
            continue
        break
    return out


def _scan_url_and_bare_creds(text: str, spans: list[tuple[int, int]]) -> None:
    """Linear single-pass scan over whitespace tokens for URL and bare `user:pass@host` credentials."""
    for m in _NON_WS_RE.finditer(text):
        tok = m.group(0)
        if "@" not in tok:
            continue
        base = m.start()
        if "://" in tok:
            scheme_matches = list(_URL_SCHEME_RE.finditer(tok))
            for idx_sm, sm in enumerate(scheme_matches):
                u_start = sm.end()
                u_end = (
                    scheme_matches[idx_sm + 1].start()
                    if idx_sm + 1 < len(scheme_matches)
                    else len(tok)
                )
                opener = tok[sm.start() - 1] if sm.start() > 0 else ""
                closer = {'"': '"', "'": "'", "`": "`", "<": ">"}.get(opener)
                if closer is not None:
                    idx = tok.find(closer, u_start, u_end)
                    if idx != -1:
                        after_c = tok[idx + 1 : u_end]
                        if not after_c or after_c[0] in ",;)}]":
                            u_end = idx
                body = tok[u_start:u_end].rstrip(",;)}]>\"'`")
                if "@" not in body:
                    continue
                auth_end = len(body)
                for delim in ("/", "?", "#"):
                    idx = body.find(delim)
                    if idx != -1 and idx < auth_end:
                        auth_end = idx
                auth = body[:auth_end]
                if "@" in auth:
                    at = auth.rfind("@")
                    if at > 0 and at + 1 < len(auth):
                        spans.append((base + u_start, base + u_start + at))
                        continue
                # Fallback for unencoded '/' inside URL password (first segment has ':non-digits').
                if ":" in auth:
                    _, after_colon = auth.split(":", 1)
                    if after_colon and not after_colon.isdigit():
                        q_end = len(body)
                        for delim in ("?", "#"):
                            idx = body.find(delim)
                            if idx != -1 and idx < q_end:
                                q_end = idx
                        pre_q = body[:q_end]
                        at = pre_q.rfind("@")
                        if at > 0:
                            host_part = pre_q[at + 1 :].split("/", 1)[0]
                            if _HOST_RE.fullmatch(host_part):
                                spans.append((base + u_start, base + u_start + at))
            continue
        # Bare user:password@host without '://' (requires ':' before '@' to avoid corrupting emails).
        left = 0
        right = len(tok)
        while left < right and tok[left] in "([{\"'<":
            left += 1
        while right > left and tok[right - 1] in ")]}\"',;>":
            right -= 1
        core = tok[left:right]
        if "=" in core:
            eq = core.find("=")
            if eq < core.rfind("@"):
                left += eq + 1
                core = tok[left:right]
        at = core.rfind("@")
        if at <= 0 or ":" not in core[:at]:
            continue
        user_part = core[: core.find(":")]
        if not user_part or user_part.lower() in _BARE_CRED_NON_USERS:
            continue
        host_part = core[at + 1 :]
        for delim in ("/", "?", "#"):
            idx = host_part.find(delim)
            if idx != -1:
                host_part = host_part[:idx]
        if _HOST_RE.fullmatch(host_part):
            spans.append((base + left, base + left + at))


def _desc_scrub_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    # 1. PEM / PGP private key blocks (with or without END line).
    for m in _PEM_PRIVATE_KEY_RE.finditer(text):
        spans.append(m.span(0))
    # 2. Known credential prefixes & structured shapes.
    for pat in _KNOWN_PREFIX_PATTERNS:
        for m in pat.finditer(text):
            spans.append(m.span(0))
    for m in _PGPASS_RE.finditer(text):
        spans.append(m.span(1))
    # 3. URL and bare user:password@host credentials.
    _scan_url_and_bare_creds(text, spans)
    # 4. Key-value secrets, auth headers, and Cookie / Set-Cookie headers.
    for m in _KV_PREFIX_RE.finditer(text):
        key = m.group(1)
        if not _is_secret_key(key):
            continue
        pos = m.end()
        low = key.lower()
        if "cookie" in low:
            cookie_spans = _scan_cookie_values(text, pos)
            if cookie_spans:
                spans.extend(cookie_spans)
                continue
        is_auth_hdr = low in {"authorization", "proxy-authorization"}
        sm = _AUTH_SCHEME_PREFIX_RE.match(text, pos)
        if sm:
            val_pos = sm.end()
            param_span = _scan_auth_params(text, val_pos)
            if param_span is not None:
                spans.append(param_span)
                continue
            vs, ve, _ = _scan_value(text, val_pos, allow_semicolon=True, stop_at_amp=False)
            if ve > vs:
                spans.append((vs, ve))
            continue
        if is_auth_hdr:
            # Unknown scheme followed by k=v params (e.g. Authorization: Custom k="v", ...).
            ws_m = re.match(r"[A-Za-z0-9_-]++[ \t]++", text[pos:])
            if ws_m and _PARAM_KEY_RE.match(text, pos + ws_m.end()):
                param_span = _scan_auth_params(text, pos + ws_m.end())
                if param_span is not None:
                    spans.append(param_span)
                    continue
        is_query_param = (
            not is_auth_hdr and "=" in m.group(0) and m.start() > 0 and text[m.start() - 1] in "?&"
        )
        vs, ve, _ = _scan_value(text, pos, allow_semicolon=is_auth_hdr, stop_at_amp=is_query_param)
        if ve > vs:
            spans.append((vs, ve))
    # 5. Standalone Bearer / Basic / Token scheme credentials (quoted or unquoted, including :, %, ;).
    for m in _BEARER_BASIC_PREFIX_RE.finditer(text):
        pos = m.end()
        is_quoted = pos < len(text) and (text[pos] in ('"', "'") or text.startswith('\\"', pos))
        vs, ve, _ = _scan_value(text, pos, allow_semicolon=True, stop_at_amp=False)
        if ve > vs and (is_quoted or ve - vs >= 4):
            spans.append((vs, ve))
    for m in _STANDALONE_TOKEN_RE.finditer(text):
        spans.append(m.span(1))
    # 6. CLI basic-auth flags: -uuser:pass, -u user:pass, --user=user:pass, --user user:pass.
    for m in _CLI_USER_FLAG_RE.finditer(text):
        vs, ve, _ = _scan_value(text, m.end(), allow_semicolon=True, stop_at_amp=False)
        if ve > vs and ":" in text[vs:ve]:
            colon = text.find(":", vs, ve)
            if colon > vs:
                spans.append((vs, ve))
    # 7. High-entropy hex secrets and opaque tokens (checking slash-delimited segments).
    for m in _HEX_SECRET_RE.finditer(text):
        if _is_hex_secret(m.group(0)):
            spans.append(m.span(0))
    for m in _OPAQUE_SPAN_RE.finditer(text):
        tok = m.group(0)
        base = m.start()
        if "/" not in tok:
            if _is_opaque_segment(tok.rstrip("=")):
                spans.append(m.span(0))
            continue
        if tok.startswith("/") and tok.count("/") == 1 and _is_opaque_segment(tok[1:].rstrip("=")):
            spans.append(m.span(0))
            continue
        if _is_whole_base64_with_slash(tok):
            parts = [p for p in tok.split("/") if p]
            if not (tok.startswith("/") and parts and len(parts[0]) <= 4 and parts[0][0].islower()):
                spans.append(m.span(0))
                continue
        seg_start = 0
        for idx, ch in enumerate(tok):
            if ch == "/":
                if idx > seg_start and _is_opaque_segment(tok[seg_start:idx].rstrip("=")):
                    spans.append((base + seg_start, base + idx))
                seg_start = idx + 1
        if len(tok) > seg_start and _is_opaque_segment(tok[seg_start:].rstrip("=")):
            spans.append((base + seg_start, base + len(tok)))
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


def _clean_description_input(text: str, raw_limit: int) -> str:
    """Strip ANSI escapes, NUL, lone surrogates and control chars, and cap raw input length."""
    s = text.lstrip()
    if not s:
        return ""
    pre_limit = max(_MAX_PRE_DESC_CHARS, raw_limit * 4)
    if len(s) > pre_limit:
        s = s[:pre_limit]
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        s = s.encode("utf-8", "ignore").decode("utf-8")
    if "\x1b" in s:
        s = _ANSI_RE.sub("", s)
    s = _CTRL_RE.sub("", s)
    s = _HSPACE_RE.sub(" ", s)
    s = _NL_RE.sub("\n", s).strip()
    if len(s) > raw_limit:
        if not s[raw_limit].isspace() and not s[raw_limit - 1].isspace():
            ws = max(s.rfind(" ", 0, raw_limit), s.rfind("\n", 0, raw_limit))
            s = s[:ws].rstrip() if ws > 0 else "[REDACTED]"
        else:
            s = s[:raw_limit].rstrip()
    return s


def redact_description(text: str | None, limit: int = 200) -> str | None:
    """Redact secret-shaped spans, collapse whitespace, and bound to <= limit characters."""
    if not isinstance(text, str) or limit <= 0:
        return None
    raw_limit = max(MAX_RAW_DESC_CHARS, limit * 4)
    cleaned = _clean_description_input(text, raw_limit)
    if not cleaned:
        return None
    spans = _merge_spans(_desc_scrub_spans(cleaned))
    redacted = embed.redact(cleaned, spans) if spans else cleaned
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


def _can_start_regex(prev: tuple[str, str] | None, *, after_ctrl_rparen: bool = False) -> bool:
    if after_ctrl_rparen:
        return True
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
    paren_stack: list[bool] = []
    last_was_ctrl_rparen = False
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
            if _can_start_regex(last_tok(), after_ctrl_rparen=last_was_ctrl_rparen):
                i = _scan_regex(text, i)
                tokens.append(("REGEX", ""))
                last_was_ctrl_rparen = False
                continue
        if ch in ("'", '"'):
            val, i = _scan_quoted(text, i, ch)
            tokens.append(("STR", val) if val is not None else ("BAD_STR", ""))
            last_was_ctrl_rparen = False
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
            last_was_ctrl_rparen = False
            continue
        if ch == "}":
            if tpl_stack:
                if tpl_stack[-1] == 0:
                    tpl_stack.pop()
                    tokens.append(("TPL_CONT", ""))
                    kind, _, i = _scan_template_segment(text, i + 1)
                    if kind == "INTERP":
                        tpl_stack.append(0)
                    last_was_ctrl_rparen = False
                    continue
                tpl_stack[-1] -= 1
            tokens.append(("PUNC", "}"))
            last_was_ctrl_rparen = False
            i += 1
            continue
        if ch == "{":
            if tpl_stack:
                tpl_stack[-1] += 1
            tokens.append(("PUNC", "{"))
            last_was_ctrl_rparen = False
            i += 1
            continue
        if ch.isalpha() or ch in ("_", "$"):
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in ("_", "$")):
                j += 1
            tokens.append(("ID", text[i:j]))
            last_was_ctrl_rparen = False
            i = j
            continue
        if ch in "()[],.;:=?!~+-*/%&|^<>":
            if ch == "(":
                prev = last_tok()
                prev_prev = tokens[-2] if len(tokens) >= 2 else None
                is_ctrl = (
                    prev is not None
                    and prev[0] == "ID"
                    and prev[1] in _CTRL_PAREN_KW
                    and prev_prev != ("PUNC", ".")
                )
                paren_stack.append(is_ctrl)
                last_was_ctrl_rparen = False
            elif ch == ")":
                last_was_ctrl_rparen = paren_stack.pop() if paren_stack else False
            else:
                last_was_ctrl_rparen = False
            tokens.append(("PUNC", ch))
            i += 1
            continue
        tokens.append(("OTHER", ch))
        last_was_ctrl_rparen = False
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
    # command -v / -V inspect rather than execute; omit them so they fail closed.
    "command": frozenset({"-p"}),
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
    }
)
_UV_RUN_OPAQUE_TARGET_FLAGS = frozenset({"--module", "-m", "--gui-script", "--script"})


def _extract_segment_verb_strict(
    words: list[tuple[str, bool]], *, depth: int = 0
) -> tuple[str | None, bool]:
    """Return (verb_or_none, failed_closed) for one shell segment, failing closed on dynamic or unknown wrapper flags."""
    if depth > _MAX_SHELL_DEPTH:
        return None, True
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
            if words[i + 1][1] or words[i + 2][1] or depth >= _MAX_SHELL_DEPTH:
                return None, True
            return _extract_safe_cmd_verb(words[i + 2][0], depth=depth + 1), True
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
                if w in _UV_RUN_OPAQUE_TARGET_FLAGS:
                    if i + 1 >= n or words[i + 1][1]:
                        return None, True
                    return "uv", True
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
                    if opt in _UV_RUN_OPAQUE_TARGET_FLAGS:
                        return "uv", True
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


def _extract_safe_cmd_verb(cmd: str, *, depth: int = 0) -> str | None:
    if depth > _MAX_SHELL_DEPTH or not isinstance(cmd, str) or not cmd.strip():
        return None
    items = _scan_shell_prefix(cmd)
    segment: list[tuple[str, bool]] = []
    for word, is_op, dyn in [*items, (";", True, False)]:
        if is_op:
            if segment:
                verb, terminal = _extract_segment_verb_strict(segment, depth=depth)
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


def _match_brackets(tokens: list[tuple[str, str]]) -> dict[int, int]:
    """Map each '(', '{', '[' token index to its matching closing token index in O(n)."""
    stack: list[tuple[str, int]] = []
    matches: dict[int, int] = {}
    pairs = {")": "(", "}": "{", "]": "["}
    for idx, (kind, val) in enumerate(tokens):
        if kind != "PUNC":
            continue
        if val in {"(", "{", "["}:
            stack.append((val, idx))
        elif val in pairs and stack and stack[-1][0] == pairs[val]:
            _, open_idx = stack.pop()
            matches[open_idx] = idx
    return matches


def _extract_bash_command_verb(
    tokens: list[tuple[str, str]], open_paren_idx: int, bracket_matches: dict[int, int]
) -> str | None:
    if open_paren_idx + 1 >= len(tokens) or tokens[open_paren_idx + 1] != ("PUNC", "{"):
        return None
    j = open_paren_idx + 2
    n = len(tokens)
    while j < n:
        kind, val = tokens[j]
        if kind == "PUNC" and val == "}":
            return None
        if val == "command" and kind in {"ID", "STR"}:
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
            close = bracket_matches.get(j)
            if close is None:
                return None
            j = close + 1
            continue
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
    bracket_matches = _match_brackets(tokens)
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
                _append_unique(
                    cmd_verbs, _extract_bash_command_verb(tokens, i + 3, bracket_matches)
                )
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
                _append_unique(
                    cmd_verbs, _extract_bash_command_verb(tokens, i + 4, bracket_matches)
                )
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
            close_idx = bracket_matches.get(i + 1)
            if (
                close_idx is not None
                and close_idx + 1 < n
                and tokens[close_idx + 1] == ("PUNC", "{")
            ):
                i += 2
                continue
            name = validate_tool_name(val)
            _append_unique(inner_tools, name)
            if name == "Bash":
                _append_unique(
                    cmd_verbs, _extract_bash_command_verb(tokens, i + 1, bracket_matches)
                )
            i += 2
            continue
        i += 1
    return inner_tools, cmd_verbs

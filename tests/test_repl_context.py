"""Unit tests for static REPL action context extraction and redaction."""

from __future__ import annotations

import time

from agent_history import repl_context as rc


def test_extract_repl_context_tools_forms_and_dedupe():
    code = """
    // tools.Bash({ command: "rm -rf /tmp/ignored" })
    /* await Read({ file_path: "/ignored" }) */
    const msg = "tools.Write({ file_path: '/ignored' })";
    const tpl = `prefix ${await tools.Read({ file_path: "a.py" })} suffix`;
    const r = /'/;
    await tools.Bash({ command: "git status" });
    tools["Bash"]({ command: 'pytest -q' });
    tools['mcp__github-ent__list_prs']({ owner: "org" });
    tools.mcp__grafana__query({ expr: "up" });
    await Grep({ pattern: "foo" });
    Bash({ command: "git diff" });
    await tools.Read({ file_path: "b.py" });
    """
    inner_tools, cmd_verbs = rc.extract_repl_context(code)
    assert inner_tools == [
        "Read",
        "Bash",
        "mcp__github-ent__list_prs",
        "mcp__grafana__query",
        "Grep",
    ]
    assert cmd_verbs == ["git", "pytest"]


def test_extract_repl_context_all_standard_tools_bare_and_awaited():
    lines = [f"await {name}({{}});" for name in sorted(rc.STANDARD_TOOLS)]
    lines.append("mcp__srv_1__do_work({ x: 1 });")
    inner_tools, cmd_verbs = rc.extract_repl_context("\n".join(lines))
    assert set(inner_tools) == set(rc.STANDARD_TOOLS) | {"mcp__srv_1__do_work"}
    assert cmd_verbs == []


def test_extract_repl_context_caps_at_max_entries():
    calls = [f"tools.mcp__s__t_{i}({{}});" for i in range(45)]
    calls += [f'tools.Bash({{ command: "cmd{i} arg" }});' for i in range(45)]
    inner_tools, cmd_verbs = rc.extract_repl_context("\n".join(calls))
    assert len(inner_tools) == rc.MAX_ENTRIES
    assert len(cmd_verbs) == rc.MAX_ENTRIES
    assert inner_tools[0] == "mcp__s__t_0"
    assert inner_tools[1] == "mcp__s__t_1"
    assert cmd_verbs[0] == "cmd0"


def test_extract_repl_context_template_literals_and_escapes():
    code = r"""
    await Bash({ command: "git commit -m \"hello \\\"world\\\"\"" });
    await Bash({ command: 'rg -n \'pattern\' src/' });
    await Bash({ command: `ruff check ${args}` });
    await Bash({ command: `cargo test --flag=${flag}` });
    await Bash({ command: `${dynCmd} status` });
    await Bash({ command: `git${suffix} status` });
    await Bash({ command: `FOO=${secret} python3 -V` });
    await Bash({ command: `cd ${dir} && npm test` });
    """
    inner_tools, cmd_verbs = rc.extract_repl_context(code)
    assert inner_tools == ["Bash"]
    assert cmd_verbs == ["git", "rg", "ruff", "cargo"]


def test_extract_repl_context_env_assignments_wrappers_and_fail_closed():
    gh_tok = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz0123456789"
    hex_tok = "a1b2c3d4" * 4
    code = f"""
    tools.Bash({{ command: "FOO=secret_value BAR='x y' timeout 30 sudo -u app pytest -q" }});
    tools.Bash({{ command: "sudo --user root git status" }});
    tools.Bash({{ command: "sudo --prompt secret_prompt_val --non-interactive rg foo" }});
    tools.Bash({{ command: "sudo --unknown-flag secret_arg_val ls" }});
    tools.Bash({{ command: "sudo -s secret_shell_arg" }});
    tools.Bash({{ command: "env -S 'printf %s' private_value" }});
    tools.Bash({{ command: "env --split-string='printf %s' private_value_2" }});
    tools.Bash({{ command: "timeout bad_duration secret_cmd" }});
    tools.Bash({{ command: "ONLY_ENV=secret_value" }});
    tools.Bash({{ command: "BAD-ENV=secret_value" }});
    tools.Bash({{ command: "cd /tmp && TOKEN=abc123 curl https://example.test" }});
    tools.Bash({{ command: "$DYNAMIC_CMD --help" }});
    tools.Bash({{ command: "$(which rm) -rf /tmp/x" }});
    tools.Bash({{ command: "VAR=$(cat /etc/passwd) ls -la" }});
    tools.Bash({{ command: "`which ls` -la" }});
    tools.Bash({{ command: "echo \\"$(cat /tmp/safe)\\"" }});
    tools.Bash({{ command: "uv run --with pkg black ." }});
    tools.Bash({{ command: "uv run --env-file /tmp/private-credential.env pytest" }});
    tools.Bash({{ command: "uv run --package private_project ruff check" }});
    tools.Bash({{ command: "uv run --unknown-flag secret_uv_arg pytest" }});
    tools.Bash({{ command: ">/tmp/private_report git status" }});
    tools.Bash({{ command: "2>/tmp/private_err ls -la" }});
    tools.Bash({{ command: "< /tmp/private_in cat" }});
    tools.Bash({{ command: "{gh_tok} status" }});
    tools.Bash({{ command: "{hex_tok} status" }});
    tools.Bash({{ command: dynamicVar }});
    tools.Bash({{ command: "git " + extra }});
    tools.Bash({{ command: buildCmd() }});
    """
    inner_tools, cmd_verbs = rc.extract_repl_context(code)
    assert inner_tools == ["Bash"]
    assert cmd_verbs == ["pytest", "git", "rg", "curl", "echo", "black", "ruff"]
    joined = " ".join(cmd_verbs)
    for leaked in (
        "secret_value",
        "root",
        "secret_prompt_val",
        "secret_arg_val",
        "secret_shell_arg",
        "private_value",
        "private_value_2",
        "bad_duration",
        "secret_cmd",
        "private-credential.env",
        "private_project",
        "secret_uv_arg",
        "private_report",
        "private_err",
        "private_in",
        gh_tok[:10],
        hex_tok[:10],
    ):
        assert leaked not in joined


def test_extract_repl_context_rejects_invalid_tool_names_and_empty_inputs():
    assert rc.extract_repl_context(None) == ([], [])
    assert rc.extract_repl_context("") == ([], [])
    assert rc.extract_repl_context("   \n\t  ") == ([], [])
    assert rc.extract_repl_context('tools["bad name"](); tools["1bad"](); tools["ok.Tool"]();') == (
        ["ok.Tool"],
        [],
    )
    # Non-tools receiver and function definitions must not count as bare tool calls.
    code = """
    function Bash({ command }) { return command; }
    fs.Read({ file_path: "x" });
    other.tools.Write({ file_path: "y" });
    """
    assert rc.extract_repl_context(code) == ([], [])


def test_redact_description_redacts_secrets_collapses_whitespace_and_bounds():
    gh = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz012345"
    gho = "gh" + "o_" + "1234567890abcdef123456"
    glpat = "gl" + "pat-" + "abcDEF123456_xyz"
    sk = "sk" + "-proj-" + "abcdefghijklmnopqrstuvwx12"
    xox = "xox" + "b-" + "1234567890-abcdef"
    akia = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
    jwt = "ey" + "JhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxIn0." + "abcdefghijk"
    opaque_b64 = "aB3dE6gH" + "9jK2mN5p" + "Q8sT1vW4" + "yZ7bC0eF"
    opaque_hex = "0123456789abcdef" * 2
    priv = (
        "-----"
        + "BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtest\n-----"
        + "END RSA PRIVATE KEY-----"
    )
    trunc_priv = "-----" + "BEGIN EC PRIVATE KEY----- MIIBase64WithoutEnd"

    samples = [
        (f"push with {gh} and {gho}", [gh[:10], gho[:10]]),
        (
            f"gitlab {glpat} openai {sk} slack {xox} aws {akia} jwt {jwt}",
            [glpat[:10], sk[:10], xox[:10], akia[:10], jwt[:10]],
        ),
        (
            "clone https://" + "alice:super_s3cret@" + "git.example.test/org/repo.git",
            ["alice", "super_s3cret"],
        ),
        ("call with Bearer shortTok123 and Basic dXNlcjpwYXNz", ["shortTok123", "dXNlcjpwYXNz"]),
        ("Authorization: CustomTok9999 to fetch data", ["CustomTok9999"]),
        (
            "env FOO_TOKEN=tok123 MY_SECRET='s3c' API_KEY=\"k9\" PASSWD=pw AUTH=a1 CREDENTIAL=c1 COOKIE=ck PRIVATE=pv",
            ["tok123", "s3c", "k9", "pw", "a1", "c1", "ck", "pv"],
        ),
        (
            'password: "alpha beta gamma" and {"password": "abc", \'api_token\': \'def ghi\'}',
            ["alpha", "beta", "gamma", "abc", "def", "ghi"],
        ),
        (
            "password=\"alpha\\\" beta gamma\" and api_key='x\\' tail_secret'",
            ["alpha", "beta", "gamma", "tail_secret"],
        ),
        (f"load {priv} now", ["MIIEowIBAAKCAQEA"]),
        (f"broken {trunc_priv}", ["MIIBase64WithoutEnd"]),
        (f"opaque {opaque_b64} and {opaque_hex}", [opaque_b64[:12], opaque_hex[:12]]),
    ]
    for raw, forbidden in samples:
        out = rc.redact_description(raw)
        assert out is not None
        assert "[REDACTED]" in out
        for secret in forbidden:
            assert secret not in out

    # Preserves normal URL host/path, paths, and CamelCase identifiers
    url_out = rc.redact_description("clone https://" + "user:pass@" + "example.test/org/repo")
    assert url_out == "clone https://[REDACTED]@example.test/org/repo"
    normal = "Check /opt/example/repos/app/HomebrewInventoryMaximumVersionUtf8Bytes.swift"
    assert rc.redact_description(normal) == normal

    # Whitespace collapse & empty handling
    assert rc.redact_description("  line 1\n\tline   2  \r\n ") == "line 1 line 2"
    assert rc.redact_description("   \n\t  ") is None
    assert rc.redact_description(None) is None

    # Clean truncation <= 200 and never splits [REDACTED]
    long_text = ("word " * 45) + gh
    bounded = rc.redact_description(long_text, limit=200)
    assert bounded is not None
    assert len(bounded) <= 200
    assert gh[:10] not in bounded
    assert not bounded.endswith("[REDAC")


def test_sanitize_identifier():
    assert rc.sanitize_identifier("  general-purpose  ", 64) == "general-purpose"
    assert rc.sanitize_identifier("plugin:role@v1", 64) == "plugin:role@v1"
    assert rc.sanitize_identifier("sess-123/sub:1", 128) == "sess-123/sub:1"
    assert rc.sanitize_identifier("bad@session", 128) is None
    assert rc.sanitize_identifier("bad\nline", 64) is None
    assert rc.sanitize_identifier("bad\x00id", 64) is None
    assert rc.sanitize_identifier("bad space", 64) is None
    assert rc.sanitize_identifier("x" * 65, 64) is None
    assert rc.sanitize_identifier("x" * 129, 128) is None
    assert rc.sanitize_identifier("   ", 64) is None
    assert rc.sanitize_identifier(123, 64) is None


def test_redact_description_linear_time_no_redos():
    cases = [
        ("token" * 20000 + "!", 0.1),
        ("a" * 100000 + ":", 0.1),
        ("token_" * 4000 + "!", 0.1),
        ("://a:" * 4000, 0.1),
    ]
    for raw, budget in cases:
        t0 = time.perf_counter()
        out = rc.redact_description(raw)
        elapsed = time.perf_counter() - t0
        assert elapsed < budget, f"slow redaction ({elapsed:.3f}s >= {budget}s) on len={len(raw)}"
        assert out is not None and len(out) <= 200

    # Oversized credential URL whose @host lies past MAX_RAW_DESC_CHARS must fail closed.
    long_url = "https://" + "alice:shortpassword" + ("a" * 17000) + "@example.test/repo"
    out_url = rc.redact_description(long_url)
    assert out_url == "[REDACTED]"
    assert "shortpassword" not in out_url


def test_redact_description_auth_headers_and_schemes():
    sec = "super_s3cret_" + "val_99"
    short_sec = "s3cret" + "123"
    cases = [
        (
            f'Authorization: Digest username="alice", response="{sec}"',
            ["alice", sec],
        ),
        (f'Authorization: Bearer "{sec}"', [sec]),
        (f"Authorization: Basic '{sec}'", [sec]),
        (f"Authorization: Bot {sec}", [sec]),
        (f"Authorization: SSWS {sec}", [sec]),
        (f"Authorization: ApiKey {sec}", [sec]),
        (f"Authorization: Key {sec}", [sec]),
        (f"Authorization: Token {sec}", [sec]),
        (f'X-API-Key: Bearer "{sec}"', [sec]),
        (f'X-API-Key: Basic "{short_sec}"', [short_sec]),
        (f'AUTH=Bearer "{short_sec}"', [short_sec]),
        (f"Bearer abc123:{sec}", ["abc123", sec]),
        (f"Bearer abc123%2F{sec}", ["abc123", sec]),
        ("Basic alice:" + "hunter" + "2", ["alice", "hunter" + "2"]),
        ("Bearer " + "s3cr3t" + ";tail", ["s3cr3t", "tail"]),
        ("Token " + "abcdefghijklmnopqrstuvwx" + " keep_tail", ["abcdefghijklmnopqrstuvwx"]),
        ("--token " + "abcdefghijklmnopqrstuvwx" + " keep_tail", ["abcdefghijklmnopqrstuvwx"]),
    ]
    for raw, forbidden in cases:
        out = rc.redact_description(raw)
        assert out is not None
        assert "[REDACTED]" in out, f"not redacted: {raw!r} -> {out!r}"
        for leaked in forbidden:
            assert leaked not in out, f"leaked {leaked!r} in {out!r} from {raw!r}"


def test_redact_description_kv_json_escaped_unclosed_quotes_stems_and_cookies():
    sec = "super_s3cret_" + "val_99"
    cases = [
        (r"{\"password\": \"" + sec + r"\"}", [sec]),
        (r"{\"api_token\": \"alpha " + sec + r"\"}", ["alpha", sec]),
        (f'password="alpha {sec}', ["alpha", sec]),
        (f"token='my {sec}", ["my", sec]),
        (f'password="line_one\nline_two_{sec}" tail', ["line_one", f"line_two_{sec}"]),
        (f"password='line_one\nline_two_{sec}' tail", ["line_one", f"line_two_{sec}"]),
        (
            r"{\"password\": \"line_one" + "\n" + f"line_two_{sec}" + r"\"} tail",
            ["line_one", f"line_two_{sec}"],
        ),
        (f'password="unclosed_one\nnext_line_{sec}', ["unclosed_one", f"next_line_{sec}"]),
        (f'{{"password":\n "{sec}"}} tail', [sec]),
        (f"password:\n  {sec} tail", [sec]),
        (f"Cookie:\n  session=aaa111; tok={sec}", ["aaa111", sec]),
        (f"Authorization:\n  Bearer\n  {sec} tail", [sec]),
        (f'PASSWORD=abc"{sec}', ["abc", sec]),
        (f'PASSWORD=abc";{sec}" keep_tail', ["abc", sec]),
        (r"PASSWORD=abc\&" + sec + " keep_tail", ["abc", sec]),
        (r"PASSWORD=abc\;" + sec + " keep_tail", ["abc", sec]),
        (f"DB_PASS=p&{sec}=extra keep_tail", [sec, "extra"]),
        ("password=abc]def keep_tail", ["abc", "def"]),
        ("DB_PWD=" + "p@ss" + "1", ["p@ss" + "1"]),
        (f"DB_PASS={sec} SSH_PASS=ssh_{sec}", [sec]),
        (
            "https://api.example.test/dl?sig="
            + "abc123def"
            + "&X-Amz-Signature="
            + "deadbeef1234567890"
            + "&page=1",
            ["abc123def", "deadbeef1234567890"],
        ),
        (
            f"Cookie: session=aaa111; cf_clearance={sec}",
            ["aaa111", sec],
        ),
        (
            f"Set-Cookie: session=aaa111; cf_clearance={sec}",
            ["aaa111", sec],
        ),
    ]
    for raw, forbidden in cases:
        out = rc.redact_description(raw)
        assert out is not None
        assert "[REDACTED]" in out, f"not redacted: {raw!r} -> {out!r}"
        for leaked in forbidden:
            assert leaked not in out, f"leaked {leaked!r} in {out!r} from {raw!r}"

    # Non-secret words containing short stems must not be corrupted.
    safe = "run build with bypass=true design=v2 signal=SIGTERM passed=10"
    assert rc.redact_description(safe) == safe


def test_redact_description_url_bare_and_cli_credentials():
    sec = "super_s3cret_" + "val_99"
    cases = [
        ("https://" + "p@" + sec + "@example.test/repo", [sec], "example.test/repo"),
        (
            "https://" + "my_super_secret_token" + "@" + "github.com/org/repo.git",
            ["my_super_secret_"],
            "github.com/org/repo.git",
        ),
        ("https://" + "user:p/" + sec + "@example.test/repo", [sec], "example.test/repo"),
        (
            "connect https://" + "alice:abc;" + sec + "@example.test/repo",
            ["abc", sec],
            "example.test/repo",
        ),
        (
            "connect https://" + "alice:abc," + sec + "@example.test/repo",
            ["abc", sec],
            "example.test/repo",
        ),
        (
            "connect https://" + "alice:abc)" + sec + "@example.test/repo",
            ["abc", sec],
            "example.test/repo",
        ),
        (
            "connect https://" + "alice:abc'" + sec + "@example.test/repo",
            ["abc", sec],
            "example.test/repo",
        ),
        (
            'connect "https://' + "alice:abc'" + sec + '@example.test/repo"',
            ["abc", sec],
            "example.test/repo",
        ),
        (
            "curl 'https://" + "alice:" + sec + "'@example.test/repo",
            ["alice", sec],
            "example.test/repo",
        ),
        (
            "https://" + "alice:" + sec + "@a.test/r;https://" + "bob:pw2_" + sec + "@b.test/r",
            [sec, "pw2_"],
            "b.test/r",
        ),
        ("psql " + "user:" + sec + "@db.example.test:5432", [sec], "db.example.test:5432"),
        ("curl -u" + "admin:" + sec + " https://example.test", [sec], "https://example.test"),
        ("curl -u " + "admin:" + sec + " https://example.test", [sec], "https://example.test"),
        ("curl --user=" + "admin:" + sec + " https://example.test", [sec], "https://example.test"),
        ("curl --user " + "admin:" + sec + " https://example.test", [sec], "https://example.test"),
    ]
    for raw, forbidden, keep in cases:
        out = rc.redact_description(raw)
        assert out is not None
        assert "[REDACTED]" in out, f"not redacted: {raw!r} -> {out!r}"
        assert keep in out, f"expected {keep!r} preserved in {out!r}"
        for leaked in forbidden:
            assert leaked not in out, f"leaked {leaked!r} in {out!r}"

    # Ordinary emails and non-credential -u flags remain intact.
    assert rc.redact_description("notify user@example.com about build") == (
        "notify user@example.com about build"
    )
    assert rc.redact_description("sudo -u app pytest") == "sudo -u app pytest"
    assert rc.redact_description("git push -u origin main") == "git push -u origin main"


def test_redact_description_pem_prefixes_and_opaque_segments():
    pgp_key = (
        "-----"
        + "BEGIN PGP PRIVATE KEY BLOCK-----\nlQOYtestBody12345\n-----"
        + "END PGP PRIVATE KEY BLOCK-----"
    )
    ec_hyphen = "-----" + "BEGIN EC-PRIVATE KEY----- MIIHyphenTruncated"
    stripe_sk = "sk" + "_live_" + "abcDEF1234567890"
    stripe_sk_t = "sk" + "_test_" + "abcDEF1234567890"
    stripe_rk = "rk" + "_live_" + "abcDEF1234567890"
    stripe_rk_t = "rk" + "_test_" + "abcDEF1234567890"
    gl_gldt = "gl" + "dt-" + "abcDEF123456_xyz"
    gl_gloas = "gl" + "oas-" + "abcDEF123456_xyz"
    gl_glc = "gl" + "c_" + "AbCd+/=_-1234567890"
    gl_glsa = "gl" + "sa_" + "AbCd+/=_-1234567890"
    lead_slash_b64 = "/" + "aB3dE6gH" + "9jK2mN5p" + "Q8sT1vW4" + "yZ7bC0eF"
    seg_tok = "aB3dE6gH" + "9jK2mN5p" + "Q8sT1vW4" + "yZ7bC0eF"
    webhook_tok = "aB3dE6gH" + "9jK2mN5p" + "Q8sT1vW4"
    lower_digit = "abcdefg12" + "hijklmn34" + "opqrstu56" + "vwxyz78"

    cases = [
        (f"import {pgp_key} ok", ["lQOYtestBody12345"]),
        (f"import {ec_hyphen}", ["MIIHyphenTruncated"]),
        (
            f"stripe {stripe_sk} {stripe_sk_t} {stripe_rk} {stripe_rk_t}",
            [stripe_sk[:12], stripe_sk_t[:12], stripe_rk[:12], stripe_rk_t[:12]],
        ),
        (
            f"gitlab {gl_gldt} {gl_gloas} {gl_glc} {gl_glsa}",
            [gl_gldt[:10], gl_gloas[:10], gl_glc[:10], gl_glsa[:10]],
        ),
        (f"tok {lead_slash_b64}", [seg_tok[:12]]),
        (f"Use {seg_tok}/aB3dE6gH9jK keep_tail", [seg_tok[:12], "aB3dE6gH9jK"]),
        (f"GET /v1/{seg_tok}", [seg_tok[:12]]),
        (
            f"POST https://hooks.example.test/services/T0A1B2C3D/B4E5F6G7H/{webhook_tok}",
            [webhook_tok[:12]],
        ),
        (f"secret {lower_digit}", [lower_digit[:12]]),
    ]
    for raw, forbidden in cases:
        out = rc.redact_description(raw)
        assert out is not None
        assert "[REDACTED]" in out, f"not redacted: {raw!r} -> {out!r}"
        for leaked in forbidden:
            assert leaked not in out, f"leaked {leaked!r} in {out!r}"

    # Readable file paths stay intact.
    path = "Inspect /home/dev/repos/my-project/src/module.py for errors"
    assert rc.redact_description(path) == path


def test_redact_description_strips_nul_surrogates_and_control_chars():
    sec = "super_s3cret_" + "val_99"
    raw = f"\x1b[31mRun\x00\x07\x7f\ud800 tests\x1b[0m\twith\nBearer \x1b[1m{sec}\x1b[0m"
    out = rc.redact_description(raw)
    assert out == "Run tests with Bearer [REDACTED]"
    assert "\x00" not in out
    assert not any(ord(ch) < 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF for ch in out)
    assert rc.redact_description("\x00\x07\x7f\ud800\x1b[31m\x1b[0m   ") is None


def test_validate_tool_name_and_cmd_verb_reject_colon_secrets_and_urls():
    for bad in ("token:abc", "password:pw12", "API_KEY:1234", "secret:xyz"):
        assert rc.validate_tool_name(bad) is None, f"tool name should reject {bad!r}"
        assert rc.validate_cmd_verb(bad) is None, f"cmd verb should reject {bad!r}"
    for url in ("https://example.test", "http://localhost:8080/x"):
        assert rc.validate_cmd_verb(url) is None, f"cmd verb should reject {url!r}"
    assert rc.validate_tool_name("Bash") == "Bash"
    assert rc.validate_tool_name("ok.Tool") == "ok.Tool"
    assert rc.validate_cmd_verb("git") == "git"
    assert rc.validate_cmd_verb("pytest") == "pytest"


def test_extract_repl_context_non_executed_operands_and_shell_depth_cap():
    nested_deep = "git status"
    for _ in range(6):
        escaped = nested_deep.replace("\\", "\\\\").replace('"', '\\"')
        nested_deep = f'sh -c "{escaped}"'
    code = f"""
    tools.Bash({{ command: "command -v private_secret_bin" }});
    tools.Bash({{ command: "command -V private_secret_bin_2" }});
    tools.Bash({{ command: "command -pv private_secret_bin_3" }});
    tools.Bash({{ command: "command -p rg foo" }});
    tools.Bash({{ command: "uv run --module private_corp.secret_tool" }});
    tools.Bash({{ command: "uv run -m private_corp.other_secret" }});
    tools.Bash({{ command: {nested_deep!r} }});
    """
    inner_tools, cmd_verbs = rc.extract_repl_context(code)
    assert inner_tools == ["Bash"]
    assert "rg" in cmd_verbs
    assert "git" not in cmd_verbs
    joined = " ".join(cmd_verbs)
    for leaked in (
        "private_secret_bin",
        "private_secret_bin_2",
        "private_secret_bin_3",
        "private_corp",
        "secret_tool",
        "other_secret",
    ):
        assert leaked not in joined


def test_extract_repl_context_js_regex_and_method_definitions():
    code = """
    if (x) { a(); } /tools.Bash({command: "evil"})/.test(s);
    if (a) /tools.Bash({command: "evil2"})/.test(s);
    while (ok) /tools.Write({file_path: "x"})/.test(s);
    for (let i = 0; i < 1; i++) /tools.Read({file_path: "y"})/.test(s);
    class C {
        Bash({ command }) { return command; }
        async Read({ file_path }) { return file_path; }
    }
    const o = {
        Bash(x) { return x; },
        Write({ file_path }) { return file_path; },
        mcp__srv__op({ x }) { return x; },
    };
    """
    assert rc.extract_repl_context(code) == ([], [])

    # Ordinary division after ')' must not swallow a real call on the same line.
    div_code = 'const r = (a + b) / 2; await tools.Bash({ command: "git status" });'
    assert rc.extract_repl_context(div_code) == (["Bash"], ["git"])

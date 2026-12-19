"""Unit tests for static REPL action context extraction and redaction."""

from __future__ import annotations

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

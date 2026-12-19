"""OpenCode native files through the loader (disposable database only).

Covers what only the loader decides: the legacy file a native export supersedes on either tier,
messages rewritten by later lines, children indexed before their parents and files split across
index runs, plus the catalogue rows the native parser must fill.
"""

from __future__ import annotations

import os
import shutil
from decimal import Decimal
from pathlib import Path

import opencode_native as oc
import pytest

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)

psycopg = pytest.importorskip("psycopg")
from agent_history import common, load  # noqa: E402

COUNTED = (
    "message",
    "llm_call",
    "tool_call",
    "tool_io",
    "file_touch",
    "git_event",
    "attachment",
    "turn",
    "subagent_spawn",
    "compaction",
    "session_event",
    "parse_issue",
)


@pytest.fixture
def conn():
    connection = load.connect(DSN)
    load.apply_schema(connection, force=True)
    truncate = (
        "TRUNCATE " + ", ".join(f"ah.{t}" for t in load.DATA_TABLES) + " RESTART IDENTITY CASCADE"
    )
    connection.execute(truncate)
    connection.commit()
    yield connection
    # the suite shares one catalogue: later tests read its parse issues and totals
    connection.rollback()
    connection.execute(truncate)
    connection.commit()
    connection.close()


def index(conn, hot: Path, cold: Path | None = None) -> load.RunStats:
    stats = load.refresh(conn, hot, cold, textfile=None, log=lambda *_: None)
    assert stats.errors == 0
    return stats


def counts(conn) -> dict[str, int]:
    return {t: conn.execute(f"SELECT count(*) FROM ah.{t}").fetchone()[0] for t in COUNTED}


def one(conn, sql: str, *args):
    return conn.execute(sql, args).fetchone()


def write_family(home: Path) -> None:
    oc.write(home, oc.ROOT, oc.root_records())
    oc.write(home, oc.ROOT, oc.hooks_records(), ".hooks.jsonl")
    oc.write(home, oc.CHILD, oc.child_records())
    oc.write(home, oc.GRANDCHILD, oc.child_records(oc.GRANDCHILD, oc.CHILD, 7000))


def test_native_family_fills_the_catalogue(conn, tmp_path):
    hot = tmp_path / "hot"
    write_family(hot)
    index(conn, hot)
    assert one(conn, "SELECT count(*) FROM ah.parse_issue") == (0,)
    assert sorted(r[0] for r in conn.execute("SELECT file_role FROM ah.source_file")) == [
        "opencode_hooks",
        "opencode_v2",
        "opencode_v2",
        "opencode_v2",
    ]
    # model calls: output includes reasoning; cost and provider kept
    assert one(
        conn,
        "SELECT output, reasoning, cost_usd, provider, effort FROM ah.llm_call WHERE response_id = 'msg_a1'",
    ) == (50, 30, Decimal("0.0123"), "synthprov", "high")
    # failed shell and Code Mode calls
    outcomes = dict(
        conn.execute(
            "SELECT call_uid, outcome || ':' || COALESCE(exit_code::text, '-') FROM ah.tool_call"
        )
    )
    assert outcomes[oc.SHELL_FAIL] == "error:2" and outcomes[oc.SHELL_OK] == "ok:0"
    assert outcomes[oc.EXEC_CALL] == "error:-"
    assert outcomes[f"{oc.EXEC_CALL}/0"] == "ok:-" and outcomes[f"{oc.EXEC_CALL}/1"] == "error:-"
    assert oc.NESTED_READ not in outcomes and oc.NESTED_SHELL not in outcomes
    assert one(
        conn,
        "SELECT meta->>'nested_in' FROM ah.tool_call WHERE call_uid = %s",
        f"{oc.EXEC_CALL}/0",
    ) == (oc.EXEC_CALL,)
    # file touches: none from nested calls
    assert one(
        conn,
        "SELECT count(*), count(*) FILTER (WHERE call_uid LIKE 'call_nested%%') FROM ah.file_touch",
    ) == (
        6,
        0,
    )
    # titles, versions, provider
    assert one(
        conn,
        "SELECT title, cli_version_first, model_provider, is_stub FROM ah.session WHERE session_uid = %s",
        oc.ROOT,
    ) == ("Synthetic title", "2.4.3", "synthprov", False)
    # lineage: child and grandchild, nested depth included
    rows = conn.execute(
        "SELECT c.session_uid, p.session_uid, r.session_uid, c.spawn_depth, c.spawn_kind, c.agent_type "
        "FROM ah.session c JOIN ah.session p ON p.id = c.parent_session_id JOIN ah.session r ON r.id = c.root_session_id "
        "WHERE c.is_subagent ORDER BY c.session_uid"
    ).fetchall()
    assert rows == [
        (oc.CHILD, oc.ROOT, oc.ROOT, 1, "subagent", "explore"),
        (oc.GRANDCHILD, oc.CHILD, oc.ROOT, 2, "subagent", "explore"),
    ]
    assert one(
        conn, "SELECT root_session_id = id FROM ah.session WHERE session_uid = %s", oc.ROOT
    ) == (True,)
    spawn = one(
        conn,
        "SELECT c.session_uid, s.completion_status, c.parent_call_uid FROM ah.subagent_spawn s "
        "JOIN ah.session c ON c.id = s.child_session_id",
    )
    assert spawn == (oc.CHILD, "completed", oc.SPAWN_CALL)
    # compaction
    assert one(conn, "SELECT count(*) FROM ah.compaction") == (1,)
    assert one(
        conn,
        "SELECT compactions, subagents FROM ah.session_rollup r JOIN ah.session s ON s.id = r.session_id "
        "WHERE s.session_uid = %s",
        oc.ROOT,
    ) == (1, 1)
    # one system prompt per distinct content, across the export and the hooks file
    assert one(conn, "SELECT count(*) FROM ah.message WHERE message_class = 'system_prompt'") == (
        2,
    )
    assert one(conn, "SELECT count(*) FROM ah.git_event WHERE op = 'commit'") == (1,)
    # the efficiency classifier sees the native prompt as a user trigger
    triggers = conn.execute(
        "SELECT trigger FROM ah.efficiency_calls(ARRAY[%s], %s, '') ORDER BY ts",
        (oc.NAMESPACE, oc.ROOT),
    ).fetchall()
    assert triggers[0] == ("user",)


def test_legacy_then_native_supersedes_without_duplicates(conn, tmp_path):
    hot = tmp_path / "hot"
    oc.write(hot, oc.ROOT, oc.legacy_records(), ".jsonl")
    index(conn, hot)
    assert one(conn, "SELECT count(*) FROM ah.message") == (2,)
    oc.write(hot, oc.ROOT, oc.root_records())
    index(conn, hot)
    native = counts(conn)
    legacy_source = one(
        conn,
        "SELECT id, parser_version, status, indexed_offset = size_bytes FROM ah.source_file WHERE file_role = 'main'",
    )
    assert legacy_source[1:] == ("superseded", "indexed", True)
    assert one(conn, "SELECT count(*) FROM ah.message WHERE source_id = %s", legacy_source[0]) == (
        0,
    )
    # supersession is expected behaviour, so it raises no parse issue (they alert)
    assert one(
        conn, "SELECT count(*) FROM ah.parse_issue WHERE source_id = %s", legacy_source[0]
    ) == (0,)
    assert one(conn, "SELECT count(*) FROM ah.message WHERE text = 'I will commit it.'") == (1,)
    # the legacy file grows (the old plugin still running): still nothing parsed, nothing refused
    with (hot / oc.NAMESPACE / "projects" / oc.PROJECT / f"{oc.ROOT}.jsonl").open("a") as handle:
        handle.write(oc.jsonl(oc.legacy_records()[:1]))
    index(conn, hot)
    native.pop("parse_issue")
    after = counts(conn)
    after.pop("parse_issue")
    assert after == native
    # a rebuild over the same files reproduces the native rows only
    stats = load.rebuild(
        conn,
        None,
        None,
        textfile=None,
        log=lambda *_: None,
        sources={oc.NAMESPACE: hot / oc.NAMESPACE},
    )
    assert stats.errors == 0
    rebuilt = counts(conn)
    rebuilt.pop("parse_issue")
    assert rebuilt == native


def test_native_on_one_tier_supersedes_legacy_on_the_other(conn, tmp_path):
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    oc.write(cold, oc.ROOT, oc.legacy_records(), ".jsonl")
    oc.write(hot, oc.ROOT, oc.root_records())
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "r").write_text("x")
    index(conn, hot, cold)
    assert one(
        conn, "SELECT parser_version, tier FROM ah.source_file WHERE file_role = 'main'"
    ) == (
        "superseded",
        "cold",
    )
    assert one(
        conn, "SELECT count(*) FROM ah.message WHERE text = 'Please make the synthetic change.'"
    ) == (1,)
    # and the other way round, on a catalogue that had parsed the legacy copy first
    conn.execute(
        "TRUNCATE " + ", ".join(f"ah.{t}" for t in load.DATA_TABLES) + " RESTART IDENTITY CASCADE"
    )
    conn.commit()
    shutil.rmtree(hot)
    shutil.rmtree(cold / oc.NAMESPACE)
    oc.write(hot, oc.ROOT, oc.legacy_records(), ".jsonl")
    index(conn, hot, cold)
    oc.write(cold, oc.ROOT, oc.root_records())
    index(conn, hot, cold)
    assert one(conn, "SELECT parser_version FROM ah.source_file WHERE file_role = 'main'") == (
        "superseded",
    )
    assert one(
        conn, "SELECT count(*) FROM ah.message WHERE text = 'Please make the synthetic change.'"
    ) == (1,)


def test_reclassify_supersedes_rather_than_reparses_a_legacy_file(conn, tmp_path):
    hot = tmp_path / "hot"
    legacy = oc.legacy_records()
    legacy[0]["message"]["content"] = "AUTO: synthetic run"
    oc.write(hot, oc.ROOT, legacy, ".jsonl")
    index(conn, hot)
    oc.write(hot, oc.ROOT, oc.root_records())  # arrives, but no refresh before the reclassify
    previous = common.automation_prefixes()
    common.set_automation_prefixes(["AUTO:"])
    try:
        report = load.reclassify_prompts(conn, hot, None, log=lambda *_: None)
    finally:
        common.set_automation_prefixes(previous)
    assert report["refused_sources"] == 0
    assert one(conn, "SELECT count(*) FROM ah.message") == (0,)
    assert one(conn, "SELECT parser_version FROM ah.source_file WHERE file_role = 'main'") == (
        "superseded",
    )
    index(conn, hot)
    assert one(conn, "SELECT count(*) FROM ah.message WHERE text = 'I will commit it.'") == (1,)


@pytest.mark.parametrize("split", [False, True])
def test_revised_message_replaces_its_rows(conn, tmp_path, split):
    hot = tmp_path / "hot"
    early = oc.assistant(
        oc.ROOT,
        "msg_a1",
        oc.T0 + 2000,
        [
            oc.text(0, "partial", oc.T0 + 2000),
            oc.tool(
                1, "call_late", "shell", oc.T0 + 2000, status="running", input={"command": "make"}
            ),
        ],
        finish=None,
        settled=False,
    )
    late = oc.assistant(
        oc.ROOT,
        "msg_a1",
        oc.T0 + 2000,
        [
            oc.text(0, "final answer", oc.T0 + 2000),
            oc.tool(
                1,
                "call_late",
                "shell",
                oc.T0 + 2000,
                input={"command": "make"},
                text="ok",
                metadata={"exit": 0},
            ),
        ],
        tokens=oc.tokens(10, 5),
    )
    head = [oc.session(oc.ROOT, oc.T0), oc.user(oc.ROOT, "msg_u1", oc.T0 + 1000, "go"), early]
    path = oc.write(hot, oc.ROOT, head if split else head + [late])
    index(conn, hot)
    if split:
        assert one(conn, "SELECT outcome FROM ah.tool_call WHERE call_uid = 'call_late'") == (None,)
        with path.open("a") as handle:
            handle.write(oc.jsonl([late]))
        index(conn, hot)
    texts = conn.execute(
        "SELECT text FROM ah.message WHERE message_class = 'assistant_text'"
    ).fetchall()
    assert texts == [("final answer",)]
    assert one(
        conn, "SELECT outcome, exit_code FROM ah.tool_call WHERE call_uid = 'call_late'"
    ) == ("ok", 0)
    assert one(conn, "SELECT count(*), max(output) FROM ah.llm_call") == (1, 5)
    assert one(conn, "SELECT count(*) FROM ah.tool_io WHERE output_text = 'ok'") == (1,)


def test_rewriting_a_launch_message_keeps_the_workers_completion(conn, tmp_path):
    hot = tmp_path / "hot"
    records = oc.root_records()
    launch = next(r for r in records if r["record"] == "message" and r["message"]["id"] == "msg_a2")
    path = oc.write(hot, oc.ROOT, records)
    index(conn, hot)
    with path.open("a") as handle:
        handle.write(oc.jsonl([launch]))
    index(conn, hot)
    assert conn.execute("SELECT completion_status FROM ah.subagent_spawn").fetchall() == [
        ("completed",)
    ]


def test_child_indexed_before_its_parent_links_later(conn, tmp_path):
    hot = tmp_path / "hot"
    oc.write(hot, oc.GRANDCHILD, oc.child_records(oc.GRANDCHILD, oc.CHILD, 7000))
    oc.write(hot, oc.CHILD, oc.child_records())
    index(conn, hot)
    assert one(
        conn,
        "SELECT parent_session_id IS NOT NULL, root_session_id, spawn_depth FROM ah.session WHERE session_uid = %s",
        oc.GRANDCHILD,
    ) == (True, None, None)
    assert one(
        conn,
        "SELECT parent_session_id, root_session_id FROM ah.session WHERE session_uid = %s",
        oc.CHILD,
    ) == (
        None,
        None,
    )
    oc.write(hot, oc.ROOT, oc.root_records())
    index(conn, hot)
    rows = conn.execute(
        "SELECT c.session_uid, p.session_uid, r.session_uid, c.spawn_depth FROM ah.session c "
        "JOIN ah.session p ON p.id = c.parent_session_id JOIN ah.session r ON r.id = c.root_session_id "
        "WHERE c.is_subagent ORDER BY c.session_uid"
    ).fetchall()
    assert rows == [(oc.CHILD, oc.ROOT, oc.ROOT, 1), (oc.GRANDCHILD, oc.CHILD, oc.ROOT, 2)]
    assert one(
        conn, "SELECT count(*) FROM ah.subagent_spawn WHERE child_session_id IS NOT NULL"
    ) == (1,)


@pytest.mark.parametrize("fraction", [0.2, 0.5, 0.8])
def test_incremental_append_split_across_two_runs_matches_one_run(conn, tmp_path, fraction):
    whole = oc.jsonl(oc.root_records())
    cut = (
        whole.index("\n", int(len(whole) * fraction)) + 40
    )  # mid-record: the second run completes the line
    probe = "SELECT event_uid, message_class, turn_key, text FROM ah.message ORDER BY event_uid"
    once = tmp_path / "once"
    oc.write(once, oc.ROOT, oc.root_records())
    index(conn, once)
    expected = counts(conn)
    expected_rows = conn.execute(probe).fetchall()
    expected_turns = conn.execute(
        "SELECT turn_key, origin, status FROM ah.turn ORDER BY turn_key"
    ).fetchall()
    assert expected["message"] == 9 and expected_turns == [("msg_u1", "human", "completed")]
    conn.execute(
        "TRUNCATE " + ", ".join(f"ah.{t}" for t in load.DATA_TABLES) + " RESTART IDENTITY CASCADE"
    )
    conn.commit()
    twice = tmp_path / "twice"
    path = oc.project_dir(twice) / f"{oc.ROOT}.v2.jsonl"
    path.write_text(whole[:cut])
    index(conn, twice)
    assert one(conn, "SELECT status FROM ah.source_file") == ("partial",)
    with path.open("a") as handle:
        handle.write(whole[cut:])
    index(conn, twice)
    assert counts(conn) == expected
    assert conn.execute(probe).fetchall() == expected_rows
    assert (
        conn.execute("SELECT turn_key, origin, status FROM ah.turn ORDER BY turn_key").fetchall()
        == expected_turns
    )


def test_parser_upgrade_reparses_native_files_instead_of_refusing(conn, tmp_path):
    hot = tmp_path / "hot"
    write_family(hot)
    index(conn, hot)
    before = counts(conn)
    conn.execute("UPDATE ah.source_file SET parser_version = '0' WHERE file_role LIKE 'opencode%%'")
    conn.commit()
    stats = index(conn, hot)
    assert stats.files_rewritten == 4
    kinds = {r[0] for r in conn.execute("SELECT kind FROM ah.parse_issue")}
    assert kinds == {"parser_reparsed"}
    after = counts(conn)
    before.pop("parse_issue"), after.pop("parse_issue")
    assert after == before


def test_mcp_calls_are_found_by_server_and_backfilled_by_the_parser_version(conn, tmp_path):
    hot = tmp_path / "hot"
    oc.write(hot, oc.MCP_SESSION, oc.mcp_records())
    index(conn, hot)
    firecrawl = "SELECT call_uid, mcp_tool FROM ah.tool_call WHERE mcp_server = 'firecrawl'"
    want = [
        ("call_direct_after", "firecrawl_map"),
        ("call_direct_fc", "firecrawl_search"),
        (f"{oc.EXEC_MCP}/0", "firecrawl_scrape"),
    ]
    assert sorted(conn.execute(firecrawl).fetchall()) == want
    assert one(
        conn,
        "SELECT meta->>'nested_in', tool_family FROM ah.tool_call WHERE call_uid = %s",
        f"{oc.EXEC_MCP}/0",
    ) == (oc.EXEC_MCP, "mcp")
    # rows an earlier parser wrote: no MCP columns and no inner calls
    conn.execute("DELETE FROM ah.tool_call WHERE call_uid LIKE %s", (oc.EXEC_MCP + "/%",))
    conn.execute(
        "UPDATE ah.tool_call SET mcp_server = NULL, mcp_tool = NULL, tool_family = 'extension'"
    )
    conn.execute("UPDATE ah.source_file SET parser_version = '1' WHERE file_role = 'opencode_v2'")
    conn.commit()
    assert conn.execute(firecrawl).fetchall() == []
    stats = index(conn, hot)
    assert stats.files_rewritten == 1
    assert sorted(conn.execute(firecrawl).fetchall()) == want


def _mcp_hooks_records() -> list[dict]:
    t = oc.T0 + 20_000
    return [
        oc.envelope(
            "context",
            oc.MCP_SESSION,
            t + 50,
            "mcp_h1",
            agent="build",
            model=oc.MODEL,
            kind="primary",
            system=[{"type": "text", "text": "Hooks MCP context"}],
            tools={"execute": {"description": "Run Code Mode"}},
        ),
        oc.envelope(
            "nested_call",
            oc.MCP_SESSION,
            t + 3600,
            "call_hooks_mcp_nested",
            callID="call_hooks_mcp_nested",
            parentCallID=oc.EXEC_MCP,
            messageID=f"msg_{oc.MCP_SESSION}_a1",
            agent="build",
            tool="firecrawl.firecrawl_scrape",
            input={"url": "https://example.invalid/"},
            status="completed",
            content=[{"type": "text", "text": "scraped"}],
            metadata={},
            startedAt=t + 3100,
            endedAt=t + 3200,
        ),
    ]


def test_hooks_and_v2_together_single_count_inner_calls_and_preserve_contexts(conn, tmp_path):
    hot = tmp_path / "hot"
    oc.write(hot, oc.MCP_SESSION, oc.mcp_records())
    oc.write(hot, oc.MCP_SESSION, _mcp_hooks_records(), ".hooks.jsonl")
    index(conn, hot)
    inner = conn.execute(
        "SELECT call_uid, mcp_server, mcp_tool, turn_key FROM ah.tool_call "
        "WHERE meta->>'nested_in' = %s ORDER BY call_uid",
        (oc.EXEC_MCP,),
    ).fetchall()
    assert [r[0] for r in inner] == [f"{oc.EXEC_MCP}/{i}" for i in range(6)]
    assert inner[0] == (
        f"{oc.EXEC_MCP}/0",
        "firecrawl",
        "firecrawl_scrape",
        f"msg_{oc.MCP_SESSION}_u1",
    )
    assert one(
        conn, "SELECT count(*) FROM ah.tool_call WHERE call_uid = 'call_hooks_mcp_nested'"
    ) == (0,)
    assert one(
        conn,
        "SELECT count(*) FROM ah.tool_io WHERE io_uid = 'call_hooks_mcp_nested'",
    ) == (0,)
    assert one(
        conn,
        "SELECT count(*) FROM ah.message WHERE text = 'Hooks MCP context' AND message_class = 'system_prompt'",
    ) == (1,)
    assert one(
        conn, "SELECT count(*) FROM ah.message WHERE message_class = 'context_injection'"
    ) == (1,)
    assert one(
        conn,
        "SELECT seen_count FROM ah.record_type_seen WHERE agent = 'opencode' AND record_type = 'nested_call'",
    ) == (1,)
    # rebuild and reclassify-prompts keep the exact same single-counted inner calls and contexts
    before = counts(conn)
    stats = load.rebuild(
        conn,
        None,
        None,
        textfile=None,
        log=lambda *_: None,
        sources={oc.NAMESPACE: hot / oc.NAMESPACE},
    )
    assert stats.errors == 0
    assert counts(conn) == before
    previous = common.automation_prefixes()
    common.set_automation_prefixes(["Look"])
    try:
        report = load.reclassify_prompts(conn, hot, None, log=lambda *_: None)
    finally:
        common.set_automation_prefixes(previous)
    assert report["sessions"] == 1 and report["refused_sources"] == 0
    after_reclassify = counts(conn)
    before_no_issues = {k: v for k, v in before.items() if k != "parse_issue"}
    after_no_issues = {k: v for k, v in after_reclassify.items() if k != "parse_issue"}
    assert after_no_issues == before_no_issues


def test_hooks_arrival_before_v2_reparses_hooks_to_drop_duplicates(conn, tmp_path):
    hot = tmp_path / "hot"
    oc.write(hot, oc.ROOT, oc.hooks_records(), ".hooks.jsonl")
    stats1 = index(conn, hot)
    assert stats1.files_parsed == 1
    assert sorted(
        r[0]
        for r in conn.execute("SELECT call_uid FROM ah.tool_call WHERE meta->>'codemode' = 'true'")
    ) == [oc.NESTED_READ, oc.NESTED_SHELL]
    assert one(
        conn,
        "SELECT parser_state->>'skip_nested_calls' FROM ah.source_file WHERE file_role = 'opencode_hooks'",
    ) == ("false",)

    # Pass 2: .v2.jsonl arrives -> hooks file is reparsed from byte 0, removing duplicate inner calls
    oc.write(hot, oc.ROOT, oc.root_records())
    stats2 = index(conn, hot)
    assert stats2.files_rewritten == 1
    assert one(conn, "SELECT count(*) FROM ah.parse_issue") == (0,)
    assert sorted(
        r[0]
        for r in conn.execute("SELECT call_uid FROM ah.tool_call WHERE meta->>'codemode' = 'true'")
    ) == [f"{oc.EXEC_CALL}/0", f"{oc.EXEC_CALL}/1"]
    assert one(
        conn,
        "SELECT count(*) FROM ah.tool_io WHERE io_uid IN (%s, %s)",
        oc.NESTED_READ,
        oc.NESTED_SHELL,
    ) == (0,)
    assert one(
        conn,
        "SELECT count(*) FROM ah.message WHERE text = %s AND message_class = 'system_prompt'",
        oc.SYSTEM_TEXT,
    ) == (1,)
    assert one(
        conn, "SELECT count(*) FROM ah.message WHERE message_class = 'context_injection'"
    ) == (1,)
    assert one(
        conn,
        "SELECT parser_state->>'skip_nested_calls' FROM ah.source_file WHERE file_role = 'opencode_hooks'",
    ) == ("true",)

    # Pass 3: no changes on disk -> hooks file is NOT reparsed again
    stats3 = index(conn, hot)
    assert stats3.files_parsed == 0 and stats3.files_rewritten == 0


def test_v1_hooks_upgrade_alongside_v2_purges_duplicate_rows(conn, tmp_path):
    hot = tmp_path / "hot"
    oc.write(hot, oc.ROOT, oc.hooks_records(), ".hooks.jsonl")
    index(conn, hot)
    assert one(conn, "SELECT count(*) FROM ah.tool_call WHERE call_uid = %s", oc.NESTED_READ) == (
        1,
    )
    assert one(conn, "SELECT count(*) FROM ah.tool_io WHERE io_uid = %s", oc.NESTED_READ) == (1,)
    # Simulate a pre-deduplication v1 indexed hooks source before .v2.jsonl exists alongside it
    conn.execute(
        "UPDATE ah.source_file SET parser_version = '1', parser_state = '{}' WHERE file_role = 'opencode_hooks'"
    )
    conn.commit()
    oc.write(hot, oc.ROOT, oc.root_records())
    stats = index(conn, hot)
    assert stats.files_rewritten == 1
    assert one(
        conn,
        "SELECT parser_version, parser_state->>'skip_nested_calls' FROM ah.source_file WHERE file_role = 'opencode_hooks'",
    ) == ("2", "true")
    assert one(conn, "SELECT kind, detail FROM ah.parse_issue") == ("parser_reparsed", "1->2")
    assert one(
        conn,
        "SELECT count(*) FROM ah.tool_call WHERE call_uid IN (%s, %s)",
        oc.NESTED_READ,
        oc.NESTED_SHELL,
    ) == (0,)
    assert one(
        conn,
        "SELECT count(*) FROM ah.tool_io WHERE io_uid IN (%s, %s)",
        oc.NESTED_READ,
        oc.NESTED_SHELL,
    ) == (0,)
    assert sorted(
        r[0]
        for r in conn.execute("SELECT call_uid FROM ah.tool_call WHERE meta->>'codemode' = 'true'")
    ) == [f"{oc.EXEC_CALL}/0", f"{oc.EXEC_CALL}/1"]
    assert one(
        conn,
        "SELECT count(*) FROM ah.message WHERE text = %s AND message_class = 'system_prompt'",
        oc.SYSTEM_TEXT,
    ) == (1,)


def test_multiple_drift_issues_on_one_line_survive_in_postgres(conn, tmp_path):
    hot = tmp_path / "hot"
    msg = oc.assistant(oc.ROOT, "msg_a1", oc.T0 + 1000, [oc.text(0, "hi", oc.T0 + 1000)])
    msg["message"]["extra_msg_a"] = 1
    msg["message"]["extra_msg_b"] = 2
    msg["parts"][0]["extra_part_a"] = 3
    msg["parts"][0]["extra_part_b"] = 4
    oc.write(
        hot,
        oc.ROOT,
        [
            oc.session(oc.ROOT, oc.T0),
            oc.envelope(
                "schema",
                oc.ROOT,
                oc.T0 + 1,
                "schema",
                tables={
                    "telemetry_sink": ["id"],
                    "future_audit": ["id"],
                    "session_v2": ["id", "time_levitated"],
                    "credential": ["id", "vault"],
                },
                opencodeVersion="9.9",
            ),
            msg,
        ],
    )
    index(conn, hot)
    rows = conn.execute(
        "SELECT kind, detail, line_number, byte_offset FROM ah.parse_issue ORDER BY kind, detail"
    ).fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == [
        ("unknown_field", "column/credential.vault", 2),
        ("unknown_field", "column/session_message.extra_msg_a", 3),
        ("unknown_field", "column/session_message.extra_msg_b", 3),
        ("unknown_field", "column/session_part.extra_part_a", 3),
        ("unknown_field", "column/session_part.extra_part_b", 3),
        ("unknown_field", "column/session_v2.time_levitated", 2),
        ("unknown_type", "table/future_audit", 2),
        ("unknown_type", "table/telemetry_sink", 2),
    ]
    assert len({r[3] for r in rows if r[2] == 2}) == 1
    assert len({r[3] for r in rows if r[2] == 3}) == 1

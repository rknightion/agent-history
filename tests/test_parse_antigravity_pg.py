"""Antigravity raw files through the loader (disposable database only).

Covers what only the loader decides: the legacy files a raw capture supersedes on either tier, a
step rewritten after it was indexed, children indexed before their parents and files split across
index runs, plus the lineage, spawn and cwd post-pass.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import antigravity_raw as ag
import pytest

DSN = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)

psycopg = pytest.importorskip("psycopg")
from agent_history import load  # noqa: E402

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


def receipts(cold: Path) -> None:
    (cold / ".archive-receipts").mkdir(parents=True, exist_ok=True)
    (cold / ".archive-receipts" / "r").write_text("x")


def test_child_before_parent_at_depth_two_links_when_the_root_arrives(conn, tmp_path):
    hot = tmp_path / "hot"
    ag.write(hot, ag.GRANDCHILD, ag.grandchild_records(), ag.UNKNOWN_PROJECT)
    ag.write(hot, ag.CHILD, ag.child_records(), ag.UNKNOWN_PROJECT)
    index(conn, hot)
    assert sorted(r[0] for r in conn.execute("SELECT file_role FROM ah.source_file")) == [
        "antigravity_raw",
        "antigravity_raw",
    ]
    assert one(
        conn,
        "SELECT root_session_id, spawn_depth, cwd FROM ah.session WHERE session_uid = %s",
        ag.CHILD,
    ) == (None, None, None)
    ag.write(hot, ag.ROOT, ag.root_records())
    index(conn, hot)
    assert one(conn, "SELECT count(*) FROM ah.parse_issue") == (0,)
    rows = conn.execute(
        "SELECT c.session_uid, p.session_uid, r.session_uid, c.spawn_depth, c.cwd, c.agent_type "
        "FROM ah.session c JOIN ah.session p ON p.id = c.parent_session_id "
        "JOIN ah.session r ON r.id = c.root_session_id WHERE c.is_subagent ORDER BY c.spawn_depth"
    ).fetchall()
    assert rows == [
        (ag.CHILD, ag.ROOT, ag.ROOT, 1, ag.CWD, "worker"),
        (ag.GRANDCHILD, ag.CHILD, ag.ROOT, 2, ag.CWD, "explorer"),
    ]
    assert one(
        conn, "SELECT root_session_id = id, cwd FROM ah.session WHERE session_uid = %s", ag.ROOT
    ) == (True, ag.CWD)
    spawns = conn.execute(
        "SELECT s.spawn_uid, c.session_uid, s.completion_status, c.parent_call_uid FROM ah.subagent_spawn s "
        "JOIN ah.session c ON c.id = s.child_session_id ORDER BY s.spawn_uid"
    ).fetchall()
    assert spawns == [
        (f"{ag.CHILD}:1:0", ag.GRANDCHILD, "completed", f"{ag.CHILD}:1:0"),
        (f"{ag.ROOT}:8:0", ag.CHILD, "completed", f"{ag.ROOT}:8:0"),
    ]
    # one catalogue session per conversation
    assert one(conn, "SELECT count(*), count(DISTINCT session_uid) FROM ah.session") == (3, 3)


def test_a_better_workspace_in_a_later_pass_replaces_own_and_inherited_cwd(conn, tmp_path):
    hot = tmp_path / "hot"
    history, lane = "/home/tester/history-workspace", "/home/tester/lane-workspace"
    log = "/home/tester/log-workspace"

    def cwds() -> dict[str, str | None]:
        return dict(conn.execute("SELECT session_uid, cwd FROM ah.session"))

    start = ag.step(
        ag.ROOT, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>go</USER_REQUEST>"
    )
    root = ag.write(
        hot, ag.ROOT, [ag.capture(ag.ROOT), ag.workspace(ag.ROOT, "history", history), start]
    )
    child = ag.write(hot, ag.CHILD, ag.child_records(), ag.UNKNOWN_PROJECT)
    ag.write(hot, ag.GRANDCHILD, ag.grandchild_records(), ag.UNKNOWN_PROJECT)
    index(conn, hot)
    # the lanes have no workspace of their own and inherit the root's
    assert cwds() == {ag.ROOT: history, ag.CHILD: history, ag.GRANDCHILD: history}
    # the Stop hook's workspace outranks history: it replaces the root's cwd and what the lanes inherited
    ag.append(root, [ag.workspace(ag.ROOT, "hook", ag.CWD)])
    index(conn, hot)
    assert cwds() == {ag.ROOT: ag.CWD, ag.CHILD: ag.CWD, ag.GRANDCHILD: ag.CWD}
    # a lane's own workspace beats an inherited one, and its own lanes follow it; a lower-ranked
    # source arriving after the hook changes nothing
    ag.append(child, [ag.workspace(ag.CHILD, "cli_log", lane)])
    ag.append(root, [ag.workspace(ag.ROOT, "cli_log", log)])
    index(conn, hot)
    expected = {ag.ROOT: ag.CWD, ag.CHILD: lane, ag.GRANDCHILD: lane}
    assert cwds() == expected
    index(conn, hot)
    assert cwds() == expected
    # a fresh load of the same files gives the same answer
    conn.execute(
        "TRUNCATE " + ", ".join(f"ah.{t}" for t in load.DATA_TABLES) + " RESTART IDENTITY CASCADE"
    )
    conn.commit()
    index(conn, hot)
    assert cwds() == expected


@pytest.mark.parametrize("legacy_tier", ["hot", "cold"])
def test_raw_sibling_supersedes_legacy_main_and_subagent_files_on_either_tier(
    conn, tmp_path, legacy_tier
):
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    receipts(cold)
    legacy_home, raw_home = (hot, cold) if legacy_tier == "hot" else (cold, hot)
    ag.write_legacy_main(legacy_home, ag.ROOT, ag.UNKNOWN_PROJECT)
    ag.write_legacy_subagent(legacy_home, ag.ROOT, ag.CHILD, ag.UNKNOWN_PROJECT)
    index(conn, hot, cold)
    assert one(conn, "SELECT count(*) FROM ah.message WHERE text LIKE 'Legacy%%'")[0] > 0
    ag.write(raw_home, ag.ROOT, ag.root_records())
    ag.write(raw_home, ag.CHILD, ag.child_records())
    index(conn, hot, cold)
    legacy = conn.execute(
        "SELECT file_role, parser_version, status, indexed_offset = size_bytes, tier FROM ah.source_file "
        "WHERE file_role <> 'antigravity_raw' ORDER BY file_role"
    ).fetchall()
    assert legacy == [
        ("main", "superseded", "indexed", True, legacy_tier),
        ("subagent", "superseded", "indexed", True, legacy_tier),
    ]
    assert one(conn, "SELECT count(*) FROM ah.message WHERE text LIKE 'Legacy%%'") == (0,)
    assert one(conn, "SELECT count(*) FROM ah.parse_issue") == (0,)
    # the conversation's rows now come from the raw files only
    assert one(
        conn,
        "SELECT count(*) FROM ah.message m JOIN ah.source_file f ON f.id = m.source_id "
        "WHERE f.file_role <> 'antigravity_raw'",
    ) == (0,)
    assert one(
        conn, "SELECT count(*) FROM ah.message WHERE text = 'Build the synthetic widget'"
    ) == (1,)
    # a further pass changes nothing
    before = counts(conn)
    index(conn, hot, cold)
    assert counts(conn) == before


def test_legacy_file_with_no_raw_sibling_is_still_parsed(conn, tmp_path):
    hot = tmp_path / "hot"
    ag.write_legacy_main(hot, ag.ROOT)
    ag.write(hot, ag.CHILD, ag.child_records())
    index(conn, hot)
    assert sorted(r[0] for r in conn.execute("SELECT file_role FROM ah.source_file")) == [
        "antigravity_raw",
        "main",
    ]
    assert one(
        conn, "SELECT parser_version <> 'superseded' FROM ah.source_file WHERE file_role = 'main'"
    ) == (True,)
    assert one(
        conn,
        "SELECT count(*) FROM ah.message WHERE text = 'Legacy synthetic answer' "
        "AND agent = 'antigravity'",
    ) == (1,)


def test_a_step_rewritten_after_indexing_reparses_the_whole_file(conn, tmp_path):
    hot = tmp_path / "hot"
    c = ag.ROOT
    head = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>go</USER_REQUEST>"),
        ag.planner(
            c,
            1,
            [
                {"name": "run_command", "args": {"CommandLine": "make serve"}},
                {"name": "read_file", "args": {"Path": "/tmp/a"}},
            ],
        ),
        ag.result(c, 2, "still running", "RUNNING"),
        ag.result(c, 3, "file a"),
    ]
    tail = [
        ag.planner(c, 4, [{"name": "read_file", "args": {"Path": "/tmp/b"}}]),
        ag.result(c, 5, "file b"),
    ]
    rewrite = [ag.result(c, 2, "served and stopped")]
    path = ag.write(hot, c, head)
    index(conn, hot)
    assert one(conn, "SELECT outcome FROM ah.tool_call WHERE call_uid = %s", f"{c}:1:0") == (None,)
    ag.append(path, tail)
    index(conn, hot)
    assert one(conn, "SELECT rewrite_count FROM ah.source_file") == (0,)
    ag.append(path, rewrite)
    index(conn, hot)
    after = counts(conn)
    assert one(conn, "SELECT rewrite_count, status FROM ah.source_file") == (1, "indexed")
    outputs = dict(conn.execute("SELECT io_uid, output_text FROM ah.tool_io"))
    assert outputs == {f"{c}:1:0": "served and stopped", f"{c}:1:1": "file a", f"{c}:4:0": "file b"}
    assert one(conn, "SELECT outcome FROM ah.tool_call WHERE call_uid = %s", f"{c}:1:0") == ("ok",)
    # the same file indexed once gives the same rows
    conn.execute(
        "TRUNCATE " + ", ".join(f"ah.{t}" for t in load.DATA_TABLES) + " RESTART IDENTITY CASCADE"
    )
    conn.commit()
    once = tmp_path / "once"
    ag.write(once, c, head + tail + rewrite)
    index(conn, once)
    assert counts(conn) == after


@pytest.mark.parametrize("fraction", [0.3, 0.7])
def test_incremental_append_split_across_two_runs_matches_one_run(conn, tmp_path, fraction):
    whole = ag.jsonl(ag.root_records())
    cut = whole.index("\n", int(len(whole) * fraction)) + 40  # mid-record
    probe = "SELECT event_uid, message_class, turn_key, text FROM ah.message ORDER BY event_uid"
    once = tmp_path / "once"
    ag.write(once, ag.ROOT, ag.root_records())
    index(conn, once)
    expected, expected_rows = counts(conn), conn.execute(probe).fetchall()
    assert (expected["parse_issue"], expected["tool_call"], expected["subagent_spawn"]) == (0, 7, 1)
    conn.execute(
        "TRUNCATE " + ", ".join(f"ah.{t}" for t in load.DATA_TABLES) + " RESTART IDENTITY CASCADE"
    )
    conn.commit()
    twice = tmp_path / "twice"
    path = ag.project_dir(twice) / f"{ag.ROOT}.agy.jsonl"
    path.write_text(whole[:cut])
    index(conn, twice)
    with path.open("a") as handle:
        handle.write(whole[cut:])
    index(conn, twice)
    assert counts(conn) == expected
    assert conn.execute(probe).fetchall() == expected_rows


def test_rebuild_reproduces_the_raw_rows_and_ignores_superseded_legacy(conn, tmp_path):
    hot = tmp_path / "hot"
    ag.write_legacy_main(hot, ag.ROOT, ag.UNKNOWN_PROJECT)
    ag.write(hot, ag.ROOT, ag.root_records())
    index(conn, hot)
    expected = counts(conn)
    assert (expected["parse_issue"], expected["tool_call"]) == (0, 7)
    assert one(conn, "SELECT count(*) FROM ah.message WHERE text LIKE 'Legacy%%'") == (0,)
    stats = load.rebuild(
        conn,
        None,
        None,
        textfile=None,
        log=lambda *_: None,
        sources={ag.NAMESPACE: hot / ag.NAMESPACE},
    )
    assert stats.errors == 0
    assert counts(conn) == expected
    shutil.rmtree(hot)


def test_efficiency_triggers_read_the_raw_message_shapes(conn, tmp_path):
    # Each model call's trigger is the event before it: a human prompt (the second one too), a
    # subagent report or parent message (agent_msg), a harness message (event) or a tool result.
    hot = tmp_path / "hot"
    prompt = "<USER_REQUEST>{}</USER_REQUEST>"
    spawn = {
        "name": "invoke_subagent",
        "args": {"Prompt": "Do lane one work", "TypeName": "worker"},
    }
    ag.write(
        hot,
        ag.ROOT,
        [
            ag.step(ag.ROOT, 0, "USER_INPUT", "USER_EXPLICIT", content=prompt.format("first")),
            ag.planner(ag.ROOT, 1, [spawn]),
            ag.result(ag.ROOT, 2, json.dumps({"conversationId": ag.CHILD})),
            ag.planner(ag.ROOT, 3, []),
            ag.step(ag.ROOT, 4, "SYSTEM_MESSAGE", "SYSTEM", content=ag.message(ag.CHILD, "done")),
            ag.planner(ag.ROOT, 5, []),
            ag.step(
                ag.ROOT, 6, "SYSTEM_MESSAGE", "SYSTEM_SDK", content=ag.message("system", "tick")
            ),
            ag.planner(ag.ROOT, 7, []),
            ag.step(ag.ROOT, 8, "USER_INPUT", "USER_EXPLICIT", content=prompt.format("second")),
            ag.planner(ag.ROOT, 9, []),
        ],
    )
    ag.write(
        hot,
        ag.CHILD,
        [
            ag.step(ag.CHILD, 0, "SYSTEM_MESSAGE", "SYSTEM", content=ag.message(ag.ROOT, "brief")),
            ag.planner(ag.CHILD, 1, []),
            ag.step(ag.CHILD, 2, "SYSTEM_MESSAGE", "SYSTEM", content=ag.message(ag.ROOT, "more")),
            ag.planner(ag.CHILD, 3, []),
        ],
        ag.UNKNOWN_PROJECT,
    )
    index(conn, hot)

    def triggers(uid: str) -> list[str]:
        return [
            row[0]
            for row in conn.execute(
                "SELECT trigger FROM ah.efficiency_calls(NULL, %s) ORDER BY byte_offset", (uid,)
            )
        ]

    assert triggers(ag.ROOT) == ["user", "orchestrate", "agent_msg", "event", "user"]
    assert triggers(ag.CHILD) == ["agent_msg", "agent_msg"]


def test_call_mcp_tool_is_found_by_server_and_backfilled_by_the_parser_version(conn, tmp_path):
    hot = tmp_path / "hot"
    ag.write(hot, ag.MCP_CONVERSATION, ag.mcp_records())
    index(conn, hot)
    query = "SELECT call_uid, mcp_tool, tool_family FROM ah.tool_call WHERE mcp_server = 'agent-history'"
    want = [(f"{ag.MCP_CONVERSATION}:1:0", "sql", "mcp")]
    assert conn.execute(query).fetchall() == want
    conn.execute(
        "UPDATE ah.tool_call SET mcp_server = NULL, mcp_tool = NULL, tool_family = 'builtin'"
    )
    conn.execute("UPDATE ah.source_file SET parser_version = '1'")
    conn.commit()
    assert conn.execute(query).fetchall() == []
    stats = index(conn, hot)
    assert stats.files_rewritten == 1
    assert conn.execute(query).fetchall() == want


def test_notify_lag_includes_raw_antigravity_reports_only(conn, tmp_path):
    hot = tmp_path / "hot"
    c = ag.ROOT
    child1, child2 = ag.CHILD, ag.GRANDCHILD
    ag.write(
        hot,
        c,
        [
            ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>go</USER_REQUEST>"),
            ag.planner(
                c,
                1,
                [
                    {"name": "invoke_subagent", "args": {"Prompt": "one", "TypeName": "worker"}},
                    {"name": "invoke_subagent", "args": {"Prompt": "two", "TypeName": "worker"}},
                ],
            ),
            ag.result(c, 2, json.dumps({"conversationId": child1})),
            ag.result(c, 3, json.dumps({"conversationId": child2})),
            # Empty send_message report followed 2s later by planner call.
            ag.step(c, 4, "SYSTEM_MESSAGE", "SYSTEM", content=ag.message(child1, "")),
            ag.planner(c, 5, [], created_at=ag.iso(6)),
            # Empty idle report followed 3s later by planner call.
            ag.step(
                c,
                6,
                "SYSTEM_MESSAGE",
                "SYSTEM_SDK",
                content=ag.message("system", f"Subagent {child2} has gone idle."),
                created_at=ag.iso(7),
            ),
            ag.planner(c, 7, [], created_at=ag.iso(10)),
            # Non-empty send_message report followed 1s later by planner call.
            ag.step(
                c,
                8,
                "SYSTEM_MESSAGE",
                "SYSTEM",
                content=ag.message(child1, "done"),
                created_at=ag.iso(11),
            ),
            ag.planner(c, 9, [], created_at=ag.iso(12)),
        ],
    )
    index(conn, hot)
    assert one(conn, "SELECT count(*) FROM ah.parse_issue") == (0,)

    # Other agents' subagent_report rows must not appear in ah.v_notify_lag, even with matching detail.source.
    for other_agent in ("claude", "pi", "codex", "opencode"):
        sid = conn.execute(
            "INSERT INTO ah.session (agent, session_uid, agent_id, namespace, profile, is_stub, is_subagent) "
            "VALUES (%s, %s, '', %s, 'p', false, true) RETURNING id",
            (other_agent, f"{other_agent}-uid", f"{other_agent}-test"),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO ah.message (agent, event_uid, session_id, namespace, profile, ts, role, "
            "message_class, text, content_sha256, byte_length, source_id, byte_offset, detail) "
            "VALUES (%s, %s, %s, %s, 'p', now(), 'assistant', 'subagent_report', 'report', 'x', 6, 0, 0, %s::jsonb)",
            (
                other_agent,
                f"{other_agent}-rep",
                sid,
                f"{other_agent}-test",
                '{"source":"send_message"}',
            ),
        )
    conn.commit()

    lag_rows = conn.execute(
        "SELECT agent, source, steered, lag_s::int FROM ah.v_notify_lag ORDER BY notified_at"
    ).fetchall()
    assert lag_rows == [
        ("antigravity", "send_message", False, 2),
        ("antigravity", "idle", False, 3),
        ("antigravity", "send_message", False, 1),
    ]
    triggers = [
        row[0]
        for row in conn.execute(
            "SELECT trigger FROM ah.efficiency_calls(NULL, %s) ORDER BY byte_offset", (c,)
        )
    ]
    assert triggers == ["user", "agent_msg", "event", "agent_msg"]


def test_multiple_drift_issues_on_one_step_line_survive_in_postgres(conn, tmp_path):
    hot = tmp_path / "hot"
    ag.write(
        hot,
        ag.ROOT,
        [
            ag.step(
                ag.ROOT,
                0,
                "USER_INPUT",
                "USER_EXPLICIT",
                content="<USER_REQUEST>hi</USER_REQUEST>",
            ),
            ag.step(
                ag.ROOT,
                2,
                "PLANNER_RESPONSE",
                "NEW_SOURCE",
                "PAUSED",
                tool_calls=[
                    {
                        "name": "read_file",
                        "args": {"Path": "/tmp/x"},
                        "glitter": True,
                        "shimmer": True,
                    }
                ],
                model=ag.MODEL,
                sparkle=1,
                twinkle=2,
            ),
        ],
    )
    index(conn, hot)
    rows = conn.execute(
        "SELECT kind, detail, line_number, byte_offset FROM ah.parse_issue ORDER BY kind, detail"
    ).fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == [
        ("unknown_field", "step/sparkle", 2),
        ("unknown_field", "step/twinkle", 2),
        ("unknown_field", "tool_call/glitter", 2),
        ("unknown_field", "tool_call/shimmer", 2),
        ("unknown_type", "capture/step_gap", 2),
        ("unknown_type", "source/NEW_SOURCE", 2),
        ("unknown_type", "status/PAUSED", 2),
    ]
    assert len({r[3] for r in rows}) == 1


def test_forked_agy_jsonl_coexists_with_canonical_and_resolves_continuation(conn, tmp_path):
    hot = tmp_path / "hot"
    base = ag.ROOT
    fork_stem = f"{base}.fork-hosta-0123456789ab"
    shared = [
        ag.capture(base),
        ag.workspace(base, "hook", ag.CWD),
        ag.step(
            base,
            0,
            "USER_INPUT",
            "USER_EXPLICIT",
            content="<USER_REQUEST>shared start</USER_REQUEST>",
        ),
    ]
    ag.write(
        hot,
        base,
        shared
        + [
            ag.planner(base, 1, [{"name": "read_file", "args": {"Path": "/tmp/a"}}]),
            ag.result(base, 2, "canonical"),
        ],
    )
    ag.write(
        hot,
        fork_stem,
        shared
        + [
            ag.planner(base, 1, [{"name": "read_file", "args": {"Path": "/tmp/b"}}]),
            ag.result(base, 2, "forked"),
        ],
    )

    index(conn, hot)
    assert one(conn, "SELECT count(*) FROM ah.parse_issue") == (0,)

    sessions = {
        row[0]: (row[1], row[2], row[3])
        for row in conn.execute(
            "SELECT session_uid, id, continued_from_session_id, continuation_kind "
            "FROM ah.session WHERE agent = 'antigravity'"
        )
    }
    assert set(sessions) == {base, fork_stem}
    canonical_id, canonical_prev, canonical_kind = sessions[base]
    fork_id, fork_prev, fork_kind = sessions[fork_stem]
    assert (canonical_prev, canonical_kind) == (None, None)
    assert (fork_prev, fork_kind) == (canonical_id, "fork")

    cont = one(
        conn,
        "SELECT child_uid, parent_uid, kind, evidence, child_session_id, parent_session_id "
        "FROM ah.session_continuation WHERE agent = 'antigravity'",
    )
    assert cont == (fork_stem, base, "fork", "fork_filename", fork_id, canonical_id)

    calls = {
        row[0]
        for row in conn.execute("SELECT call_uid FROM ah.tool_call WHERE agent = 'antigravity'")
    }
    assert calls == {f"{base}:1:0", f"{fork_stem}:1:0"}

    # Rewriting a step in the forked file purges and re-folds cleanly while keeping the continuation.
    fork_path = ag.project_dir(hot, ag.PROJECT) / f"{fork_stem}.agy.jsonl"
    ag.append(fork_path, [ag.result(base, 2, "forked updated")])
    index(conn, hot)
    assert one(conn, "SELECT count(*) FROM ah.parse_issue") == (0,)
    assert one(
        conn,
        "SELECT count(*) FROM ah.session_continuation WHERE agent = 'antigravity' AND child_uid = %s",
        fork_stem,
    ) == (1,)
    assert one(
        conn,
        "SELECT output_text FROM ah.tool_io WHERE io_uid = %s",
        f"{fork_stem}:1:0",
    ) == ("forked updated",)

    # A fork previously scanned under parser version 5 (rejected as session_mismatch) is purged
    # and replayed from byte zero when the parser version bumps to 6.
    fork_source_id = one(
        conn,
        "SELECT id FROM ah.source_file WHERE logical_uid = %s",
        fork_stem,
    )[0]
    with conn.transaction():
        load.purge_source(conn, fork_source_id)
        conn.execute(
            "UPDATE ah.source_file SET indexed_offset = size_bytes, parser_version = '5', "
            "status = 'indexed' WHERE id = %s",
            (fork_source_id,),
        )
        conn.execute(
            "INSERT INTO ah.parse_issue (source_id, byte_offset, kind, line_number) "
            "VALUES (%s, 0, 'session_mismatch', 1)",
            (fork_source_id,),
        )
    conn.commit()
    index(conn, hot)
    assert one(
        conn,
        "SELECT count(*) FROM ah.parse_issue WHERE source_id = %s AND kind = 'session_mismatch'",
        fork_source_id,
    ) == (0,)
    assert one(
        conn,
        "SELECT count(*) FROM ah.session_continuation WHERE agent = 'antigravity' AND child_uid = %s",
        fork_stem,
    ) == (1,)
    assert one(
        conn,
        "SELECT parser_version FROM ah.source_file WHERE id = %s",
        fork_source_id,
    ) == ("6",)

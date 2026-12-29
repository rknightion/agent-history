"""The SQL efficiency classifier (sql/efficiency.sql) over the synthetic pi fixtures.

Each expected trigger follows from the definitions in efficiency.sql: the event that last changed
the agent's state before the call. Skipped unless AGENT_HISTORY_TEST_DSN names a *_test database.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from test_loader_pg import DSN, clean, conn  # noqa: F401  (fixtures)

pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)

import opencode_native as oc  # noqa: E402
from efficiency_transcripts import CODEX, Harness, codex, codex_meta, select, usage, user_item  # noqa: E402
from test_efficiency_classifier import AGY_CASES, SHELL_CASES  # noqa: E402
from test_efficiency_contract import (  # noqa: E402
    PI,
    PI_ROOT,
    PI_ROOT_BASE,
    pi_call,
    pi_message,
    pi_record,
    pi_result,
)

from agent_history import load  # noqa: E402
from agent_history.efficiency import classify_tool_result  # noqa: E402


@pytest.mark.parametrize(
    "agent,name,args,result",
    [
        ("codex", "functions.wait_agent", {"timeout_ms": 20}, {"timed_out": False}),
        ("codex", "functions.wait_agent", {}, "timed_out: false"),
        ("codex", "functions.spawn_agent", {"agent_type": "worker"}, {}),
        ("codex", "functions.exec_command", {"other": "x" * 100}, {}),
        ("codex", "functions.exec_command", {"command": "sleep 60"}, {"exit_code": 0}),
        ("codex", "functions.exec_command", "sleep 60\n" + "x" * 80, '{"exit_code": 0}'),
        ("codex", "functions.exec_command", {"cmd": "just check"}, {}),
        ("codex", "functions.exec_command", {"cmd": "gh run watch 7"}, {"exit_code": 0}),
        ("codex", "functions.shell", {"command": ["bash", "-lc", "git status && just check"]}, {}),
        ("codex", "exec", "1 + 1", {}),
        ("codex", "js", "1 + 1", {}),
        (
            "codex",
            "exec",
            'const r = await tools.exec_command({cmd: "sleep 1 && gh run view 7"}); text(r);',
            {"exit_code": 0},
        ),
        (
            "codex",
            "exec",
            'const r = await tools.exec_command({cmd: "gh run watch 7"}); text(r);',
            {"exit_code": 0},
        ),
        (
            "codex",
            "exec",
            (
                'await tools.exec_command({yield_time_ms: 1000, workdir: "/synthetic/work", '
                'cmd: "sleep 1 && gh run view 7"});'
            ),
            {"exit_code": 0},
        ),
        (
            "codex",
            "exec",
            (
                """const note = 'tools.exec_command({cmd: "sleep 1"})'; """
                r'const r = await tools.exec_command({workdir: "/synthetic, cmd: \"sleep 1\"", '
                'cmd: "gh run watch 7"}); text(r);'
            ),
            {"exit_code": 0},
        ),
        (
            "codex",
            "exec_command",
            {
                "yield_time_ms": 1000,
                "workdir": "/synthetic/work",
                "cmd": "sleep 1 && gh run view 7",
            },
            {"exit_code": 0},
        ),
        ("codex", "functions.write_stdin", {"session_id": 7, "chars": ""}, {"exit_code": 0}),
        ("codex", "functions.write_stdin", {"session_id": 7, "chars": ""}, {"session_id": 7}),
        ("codex", "functions.write_stdin", {"session_id": 7, "chars": "x"}, {"exit_code": 0}),
        *(("codex", "functions.exec_command", {"cmd": command}, {}) for command, _ in SHELL_CASES),
        *(("pi", "bash", {"command": command}, {}) for command, _ in SHELL_CASES),
        ("claude", "Bash", {"command": "git status"}, {}),
        ("claude", "TaskOutput", {"task_id": "x"}, {"status": "running"}),
        (
            "opencode",
            "subagent",
            {"agent": "explore", "prompt": "x"},
            {"metadata": {"sessionID": "ses_x"}},
        ),
        ("opencode", "question", {}, {}),
        ("opencode", "shell", {"command": "git status"}, {"metadata": {"exit": 0}}),
        ("opencode", "shell", {"command": "gh run watch 1"}, {"metadata": {"exit": 0}}),
        ("opencode", "shell", {"command": "gh run watch 1"}, {"metadata": {"timeout": True}}),
        ("opencode", "shell", {"command": "sleep 60"}, {"metadata": {"exit": 0}}),
        ("opencode", "shell", {"command": "sleep 60", "background": True}, {}),
        ("opencode", "Bash", {"command": "git status"}, {}),
    ],
)
def test_sql_tool_classifier_matches_public_python(conn, agent, name, args, result):  # noqa: F811
    try:
        actual = conn.execute(
            "SELECT ah.eff_result(%s, %s, %s, %s)",
            (
                agent,
                name,
                args if isinstance(args, str) else json.dumps(args),
                result if isinstance(result, str) else json.dumps(result),
            ),
        ).fetchone()[0]
    finally:
        conn.rollback()
    assert actual == classify_tool_result(agent, name, args, result)


@pytest.mark.parametrize("name,args,result,expected", AGY_CASES)
def test_sql_classifies_antigravity_native_tools(conn, name, args, result, expected):  # noqa: F811
    try:
        actual = conn.execute(
            "SELECT ah.eff_result('antigravity', %s, %s, %s)",
            (name, json.dumps(args), json.dumps(result)),
        ).fetchone()[0]
    finally:
        conn.rollback()
    assert actual == expected == classify_tool_result("antigravity", name, args, result)


FIX = Path(__file__).parent / "fixtures" / "pi"
ASYNC = "01900000-0000-7000-8000-00000000a001"
FAILED = "01900000-0000-7000-8000-00000000a002"
LISTED = "01900000-0000-7000-8000-00000000a003"
LOOP = "01900000-0000-7000-8000-00000000a004"
MAPPER = "01900000-0000-7000-8000-00000000b001"
WORKER = "01900000-0000-7000-8000-00000000b002"


def calls(conn, session_uid: str) -> list[tuple[str, str, str]]:  # noqa: F811
    rows = conn.execute(
        "SELECT response_id, role, trigger FROM ah.efficiency_calls(NULL, %s, '') ORDER BY ts, byte_offset",
        (session_uid,),
    ).fetchall()
    conn.rollback()
    return rows


@pytest.fixture
def loaded(clean, tmp_path):  # noqa: F811
    shutil.copytree(FIX, tmp_path / "pi-local")
    stats = load.refresh(
        clean,
        None,
        None,
        sources={"pi-local": tmp_path / "pi-local"},
        textfile=None,
        log=lambda *_: None,
    )
    assert stats.errors == 0
    return clean


def collect_triggers(eff, now, agent, namespace):
    return {
        dict(labels)["trigger"]: count
        for labels, count in select(
            eff.collect(now),
            "agent_efficiency_llm_calls_total",
            agent=agent,
            namespace=namespace,
            role="solo",
        ).items()
    }


def index_transcript(db, eff, namespace):
    stats = load.refresh(
        db,
        None,
        None,
        sources={namespace: eff.hot / namespace},
        textfile=None,
        log=lambda *_: None,
    )
    assert stats.errors == 0 and stats.files_parsed == 1


def test_opencode_native_message_triggers(clean, tmp_path, monkeypatch):  # noqa: F811
    t = oc.T0
    eff = Harness(tmp_path, monkeypatch, baseline=t / 1000 - 1)
    oc.write(
        eff.hot,
        oc.ROOT,
        [
            oc.session(oc.ROOT, t),
            oc.user(oc.ROOT, "msg_u1", t + 1000, "Please check the result."),
            oc.assistant(oc.ROOT, "msg_a1", t + 2000, [], tokens=oc.tokens(10, 1)),
            oc.message(
                oc.ROOT,
                "msg_s1",
                "synthetic",
                t + 4000,
                {"text": "A worker finished.", "metadata": {"source": "subagent"}},
            ),
            oc.assistant(oc.ROOT, "msg_a2", t + 5000, [], tokens=oc.tokens(10, 1)),
            oc.message(oc.ROOT, "msg_s2", "synthetic", t + 7000, {"text": "A timer fired."}),
            oc.assistant(oc.ROOT, "msg_a3", t + 8000, [], tokens=oc.tokens(10, 1)),
        ],
    )
    assert collect_triggers(eff, t / 1000 + 10, "opencode", oc.NAMESPACE) == {
        "user": 1,
        "agent_msg": 1,
        "event": 1,
    }
    index_transcript(clean, eff, oc.NAMESPACE)
    assert calls(clean, oc.ROOT) == [
        ("msg_a1", "solo", "user"),
        ("msg_a2", "solo", "agent_msg"),
        ("msg_a3", "solo", "event"),
    ]


def test_codex_conversation_calls_and_token_totals(clean, tmp_path, monkeypatch):  # noqa: F811
    t = oc.T0 / 1000
    thread = "77777777-7777-4777-8777-777777777777"
    eff = Harness(tmp_path, monkeypatch, baseline=t - 1)
    eff.codex_file(
        f"rollout-2026-09-25T00-00-00-{thread}.jsonl",
        [
            codex_meta(t, thread),
            user_item(t + 1, "Please check the result."),
            codex(
                t + 2,
                "event_msg",
                {
                    "type": "raw_response_completed",
                    "response_id": "resp-review",
                    "token_usage": usage(40, 10, 5),
                    "guardian": {"parent_turn_id": "turn-1", "model": "synthetic-reviewer"},
                },
            ),
            codex(
                t + 3,
                "token_usage_record",
                {"thread_id": thread, "response_id": "resp-main", "usage": usage(20, 4, 2)},
            ),
        ],
    )
    assert collect_triggers(eff, t + 5, "codex", CODEX) == {"user": 1}
    index_transcript(clean, eff, CODEX)
    assert clean.execute(
        "SELECT input_uncached, cache_read, output FROM ah.llm_call WHERE api = 'codex_guardian'"
    ).fetchall() == [(30, 10, 5)]
    assert clean.execute(
        "SELECT r.input_uncached, r.cache_read, r.output FROM ah.session_rollup r "
        "JOIN ah.session s ON s.id = r.session_id WHERE s.session_uid = %s",
        (thread,),
    ).fetchall() == [(46, 14, 7)]
    assert calls(clean, thread) == [("resp-main", "solo", "user")]


def public_tool_triggers(db, agent):
    rows = db.execute(
        "SELECT tool_name, input_text, result_json FROM ah.tool_io "
        "WHERE agent = %s AND kind = 'call' AND output_at IS NOT NULL",
        (agent,),
    ).fetchall()
    db.rollback()
    return [classify_tool_result(agent, name, args, result) for name, args, result in rows]


@pytest.mark.parametrize(
    "deadline_hit, exit_code, trigger",
    [(False, 2, "event"), (True, -15, "wait")],
    ids=["exited", "deadline"],
)
def test_pi_watch_result_triggers(clean, tmp_path, monkeypatch, deadline_hit, exit_code, trigger):  # noqa: F811
    t = oc.T0 / 1000
    eff = Harness(tmp_path, monkeypatch, baseline=t - 1)
    directory = eff.hot / PI / "sessions" / "-synthetic-"
    directory.mkdir(parents=True)
    (directory / f"{PI_ROOT_BASE}.jsonl").write_text(
        pi_record(t, "session", id=PI_ROOT, cwd="/synthetic/cwd", version=3)
        + pi_message(t + 1, "u1", "user", content=[{"type": "text", "text": "Check the result."}])
        + pi_call(
            t + 2,
            "a1",
            "resp-first",
            "watch-1",
            "watch_process",
            {"command": "just check", "deadline_s": 2},
        )
        + pi_result(
            t + 4,
            "r1",
            "watch-1",
            "watch_process",
            is_error=True,
            details={"deadline_hit": deadline_hit, "exit_code": exit_code},
        )
        + pi_call(t + 5, "a2", "resp-next"),
        encoding="utf-8",
    )
    assert collect_triggers(eff, t + 6, "pi", PI) == {"user": 1, trigger: 1}
    index_transcript(clean, eff, PI)
    assert public_tool_triggers(clean, "pi") == [trigger]
    assert calls(clean, PI_ROOT) == [("resp-first", "solo", "user"), ("resp-next", "solo", trigger)]


@pytest.mark.parametrize(
    "metadata, status, trigger",
    [({"exit": 0}, "completed", "event"), ({"timeout": True}, "error", "wait")],
    ids=["exited", "deadline"],
)
def test_opencode_shell_result_triggers(clean, tmp_path, monkeypatch, metadata, status, trigger):  # noqa: F811
    t = oc.T0
    eff = Harness(tmp_path, monkeypatch, baseline=t / 1000 - 1)
    oc.write(
        eff.hot,
        oc.ROOT,
        [
            oc.session(oc.ROOT, t),
            oc.user(oc.ROOT, "msg_u1", t + 1000, "Check the run."),
            oc.assistant(
                oc.ROOT,
                "msg_a1",
                t + 2000,
                [
                    oc.tool(
                        0,
                        "call-watch",
                        "shell",
                        t + 2000,
                        status=status,
                        input={"command": "gh run watch 7"},
                        metadata=metadata,
                    )
                ],
                tokens=oc.tokens(10, 1),
                finish="tool-calls",
            ),
            oc.assistant(oc.ROOT, "msg_a2", t + 4000, [], tokens=oc.tokens(10, 1)),
        ],
    )
    index_transcript(clean, eff, oc.NAMESPACE)
    assert public_tool_triggers(clean, "opencode") == [trigger]
    assert calls(clean, oc.ROOT) == [("msg_a1", "solo", "user"), ("msg_a2", "solo", trigger)]
    assert collect_triggers(eff, t / 1000 + 5, "opencode", oc.NAMESPACE) == {"user": 1, trigger: 1}


def test_async_root_triggers(loaded):
    assert calls(loaded, ASYNC) == [
        ("resp_root_01", "root", "user"),  # the human prompt
        ("resp_root_02", "root", "status"),  # result of `git status`
        ("resp_root_03", "root", "agent_msg"),  # a child notice arrived after the workflow result
        ("resp_root_04", "root", "wait"),  # a subagent wait that returned no results
        ("resp_root_05", "root", "agent_msg"),  # woken by the completion notice
        ("resp_root_06", "root", "event"),  # a subagent wait that delivered results
        ("resp_root_07", "root", "model"),  # retry straight after a failed model call
    ]


def test_result_physical_offset_beats_recorded_timestamp(loaded):
    # The status result is physically between the prompt and the second model call, even if its
    # recorded timestamp predates both. Timestamp-first SQL would incorrectly report `user`.
    loaded.execute(
        "UPDATE ah.tool_io SET output_at = '2000-01-01'::timestamptz "
        "WHERE call_uid IN (SELECT call_uid FROM ah.tool_call "
        "WHERE session_id = (SELECT id FROM ah.session WHERE session_uid = %s AND agent_id = '') "
        "AND tool_name = 'bash')",
        (ASYNC,),
    )
    assert calls(loaded, ASYNC)[1] == ("resp_root_02", "root", "status")


def test_claude_ignores_attachment_notification_before_call(loaded):
    session_id = loaded.execute(
        "SELECT id FROM ah.session WHERE session_uid = %s AND agent_id = ''", (ASYNC,)
    ).fetchone()[0]
    first_call = loaded.execute(
        "SELECT id, byte_offset FROM ah.llm_call WHERE session_id = %s AND response_id = 'resp_root_01'",
        (session_id,),
    ).fetchone()
    loaded.execute("UPDATE ah.session SET agent = 'claude' WHERE id = %s", (session_id,))
    loaded.execute(
        "UPDATE ah.message SET raw_record_origin = 'user' WHERE session_id = %s AND message_class = 'human_prompt'",
        (session_id,),
    )
    loaded.execute(
        "INSERT INTO ah.message (agent, event_uid, session_id, namespace, profile, ts, role, "
        "message_class, text, content_sha256, byte_offset, byte_length, line_number, turn_key, "
        "is_sidechain, source_id, raw_record_origin, detail) "
        "SELECT agent, 'synthetic-attachment-notification', session_id, namespace, profile, ts, "
        "role, 'agent_message', '<task-notification>synthetic</task-notification>', content_sha256, "
        "%s, byte_length, line_number, turn_key, is_sidechain, source_id, 'attachment', "
        '\'{"source":"task-notification"}\'::jsonb '
        "FROM ah.message WHERE session_id = %s AND message_class = 'human_prompt' LIMIT 1",
        (first_call[1] - 1, session_id),
    )
    assert (
        loaded.execute(
            "SELECT trigger FROM ah.efficiency_calls(NULL, %s, '') WHERE llm_call_id = %s",
            (ASYNC, first_call[0]),
        ).fetchone()[0]
        == "user"
    )
    loaded.rollback()


def test_children_are_workers(loaded):
    assert calls(loaded, MAPPER) == [
        ("resp_mapper_01", "worker", "user"),
        ("resp_mapper_02", "worker", "work"),
    ]
    # a parent message after the tool result is the latest event before the second call
    assert calls(loaded, WORKER) == [
        ("resp_worker_01", "worker", "user"),
        ("resp_worker_02", "worker", "user"),
    ]


def test_loop_root_injected_events(loaded):
    assert [t for _, _, t in calls(loaded, LOOP)] == [
        "user",
        "work",
        "orchestrate",
        "event",
        "orchestrate",
        "event",
        "orchestrate",
        "user",
    ]


def test_error_retries_and_status_list(loaded):
    assert [t for _, _, t in calls(loaded, FAILED)] == ["user", "model", "model", "model", "model"]
    assert [t for _, _, t in calls(loaded, LISTED)] == ["user", "status"]


def test_usage_and_compaction_rows_are_not_calls(loaded):
    total = loaded.execute(
        "SELECT count(*) FROM ah.llm_call l JOIN ah.session s ON s.id = l.session_id WHERE s.session_uid = %s",
        (LOOP,),
    ).fetchone()[0]
    assert total == 9 and len(calls(loaded, LOOP)) == 8  # one row is the compaction's usage


def test_per_session_totals(loaded):
    row = loaded.execute(
        "SELECT calls, user_calls, status_calls, wait_calls, event_calls, agent_msg_calls, "
        "model_calls, unclassified_calls, poll_share FROM ah.efficiency(NULL, %s, '')",
        (ASYNC,),
    ).fetchone()
    loaded.rollback()
    assert row[:8] == (7, 1, 1, 1, 1, 2, 1, 0)
    assert float(row[8]) == pytest.approx(2 / 7, abs=1e-4)


def test_namespace_filter(loaded):
    assert (
        loaded.execute(
            "SELECT count(*) FROM ah.efficiency_calls(ARRAY['claude-local'])"
        ).fetchone()[0]
        == 0
    )
    assert (
        loaded.execute("SELECT count(*) FROM ah.efficiency_calls(ARRAY['pi-local'])").fetchone()[0]
        == 31  # the pi fixtures: 26 calls, plus 5 from the compaction session (3 real, one empty, one failed)
    )
    loaded.rollback()


@pytest.mark.parametrize(
    "command, expected",
    [
        ("", "noop"),
        ("ls", "noop"),
        ("tools.sleep(5)", "wait"),
        ('tools.exec({cmd: "git status"})', "status"),
        ('tools.exec({cmd: "git status"}); tools.exec({cmd: "make"})', "work"),
        ("tools.gh run watch 42", "wait"),
        ("tools.until [ -f done ]; do sleep 5; done", "wait"),
        ("tools.backlog task list --plain", "status"),
        ("tools.cat codex/state-loop3.json", "status"),
        ("tools.npm test", "work"),
        *(("tools." + command, expected) for command, expected in SHELL_CASES),
    ],
)
def test_cls_exec(conn, command, expected):  # noqa: F811
    assert conn.execute("SELECT ah.eff_cls_exec(%s)", (command,)).fetchone()[0] == expected
    conn.rollback()


@pytest.mark.parametrize(
    "tool, arguments, result, expected",
    [
        ("subagent", {"action": "status"}, None, "status"),
        ("subagent", {"action": "wait"}, {"results": [{"agent": "x"}]}, "event"),
        ("subagent", {"action": "wait"}, {"results": []}, "wait"),
        ("subagent", {"tasks": [{"agent": "x", "task": "y"}]}, None, "orchestrate"),
        ("subagent", {"workflowScript": None}, None, "work"),
        ("wake_at", {}, None, "orchestrate"),
        ("read", {"path": "x"}, None, "work"),
    ],
)
def test_pi_result_classes(conn, tool, arguments, result, expected):  # noqa: F811
    got = conn.execute(
        "SELECT ah.eff_pi_result(%s, %s, %s)",
        (tool, json.dumps(arguments), json.dumps(result) if result is not None else None),
    ).fetchone()[0]
    conn.rollback()
    assert got == expected

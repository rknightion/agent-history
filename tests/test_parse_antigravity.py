"""The Antigravity raw parser over synthetic "agy.raw.v1" files, through the in-memory store."""

from __future__ import annotations

import json
from pathlib import Path

import antigravity_raw as ag
import pytest

from agent_history import load
from agent_history.memstore import MemStore, run_file


def entry_for(path: Path, *roots: Path | None) -> load.SourceEntry:
    hot = roots[0] if roots else path.parents[3]
    cold = roots[1] if len(roots) > 1 else None
    return next(e for e in load.inventory(hot, cold).values() if path in (e.hot, e.cold))


def ctx_for(path: Path) -> load.FileContext:
    entry = entry_for(path)
    return load.FileContext(
        str(path),
        entry.rel_path,
        entry.namespace,
        entry.agent,
        entry.profile,
        entry.machine,
        entry.role,
    )


def parse(path: Path, store: MemStore | None = None) -> MemStore:
    ctx = ctx_for(path)
    store = store or MemStore()
    run_file(load.parser_for(ctx.agent, ctx.file_role)[0], ctx, store)
    return store


def by(store: MemStore, table: str, field: str) -> dict:
    return {row[field]: row for row in store.rows(table)}


def issues(store: MemStore) -> list[tuple[str, str | None]]:
    return sorted((i.kind, i.detail) for i in store.issues)


def call(cid: str, step: int, n: int) -> str:
    return f"{cid}:{step}:{n}"


def test_raw_files_have_their_own_role_parser_and_logical_uid(tmp_path):
    path = ag.write(tmp_path, ag.ROOT, ag.root_records())
    entry = entry_for(path)
    assert (entry.agent, entry.role, entry.logical_uid) == (
        "antigravity",
        "antigravity_raw",
        ag.ROOT,
    )
    assert load.parser_for("antigravity", "antigravity_raw")[0].__name__ == "AntigravityParser"
    # legacy Claude-shaped files keep the Claude parser
    assert load.parser_for("antigravity", "main")[0].__name__ == "ClaudeParser"
    assert ("antigravity", "antigravity_raw") in load.REPARSE_ROLES


def test_every_known_type_source_and_status_parses_without_issues(tmp_path):
    store = MemStore()
    for cid, records in (
        (ag.ROOT, ag.root_records()),
        (ag.CHILD, ag.child_records()),
        (ag.GRANDCHILD, ag.grandchild_records()),
    ):
        parse(ag.write(tmp_path, cid, records), store)
    assert issues(store) == []
    sessions = {(r["session"].session_uid, r["session"].agent_id): r for r in store.rows("session")}
    assert set(sessions) == {(ag.ROOT, ""), (ag.CHILD, ""), (ag.GRANDCHILD, "")}
    root = sessions[(ag.ROOT, "")]
    assert (
        root["is_subagent"],
        root["parent_session_uid"],
        root["cwd"],
        root["cli_version_first"],
    ) == (False, None, ag.CWD, "1.5.25")
    child = sessions[(ag.CHILD, "")]
    assert (
        child["is_subagent"],
        child["parent_session_uid"],
        child["spawn_kind"],
        child["cwd"],
    ) == (True, ag.ROOT, "subagent", None)
    assert sessions[(ag.GRANDCHILD, "")]["parent_session_uid"] == ag.CHILD


def test_prompt_model_call_and_reasoning(tmp_path):
    store = parse(ag.write(tmp_path, ag.ROOT, ag.root_records()))
    messages = by(store, "message", "event_uid")
    prompt = messages[f"{ag.ROOT}:0"]
    assert (prompt["message_class"], prompt["text"], prompt["prompt_origin"]) == (
        "human_prompt",
        "Build the synthetic widget",
        "typed",
    )
    # the wrapper around the request is kept, not dropped
    assert "local time is synthetic" in messages[f"{ag.ROOT}:0:context"]["text"]
    assert messages[f"{ag.ROOT}:1"]["message_class"] == "assistant_text"
    assert messages[f"{ag.ROOT}:1:think"]["text"] == "Plan the synthetic widget"
    llm = by(store, "llm_call", "response_id")[f"{ag.ROOT}:1"]
    assert (
        llm["model"],
        llm["input_uncached"],
        llm["cache_read"],
        llm["output"],
        llm["stop_reason"],
    ) == (ag.MODEL, 101, 50, 20, "tool_use")
    turns = by(store, "turn", "turn_key")
    assert turns[f"{ag.ROOT}:0"]["origin"] == "human"
    # a cancelled planner response aborts its turn
    assert by(store, "llm_call", "response_id")[f"{ag.ROOT}:14"]["raw_stop_reason"] == "CANCELED"
    cancelled_turn = by(store, "llm_call", "response_id")[f"{ag.ROOT}:14"]["turn_key"]
    assert (turns[cancelled_turn]["status"], turns[cancelled_turn]["abort_reason"]) == (
        "aborted",
        "canceled",
    )


def test_results_pair_with_calls_by_order_and_keep_agy_names(tmp_path):
    store = parse(ag.write(tmp_path, ag.ROOT, ag.root_records()))
    calls = by(store, "tool_call", "call_uid")
    names = [calls[call(ag.ROOT, 1, n)]["tool_name"] for n in range(6)]
    assert names == [
        "read_file",
        "write_file",
        "edit_file",
        "run_command",
        "run_command",
        "run_command",
    ]
    outcomes = [calls[call(ag.ROOT, 1, n)]["outcome"] for n in range(6)]
    assert outcomes == ["ok", "ok", "error", "ok", "interrupted", None]
    assert calls[call(ag.ROOT, 1, 5)]["background"] is True
    io = by(store, "tool_io", "io_uid")
    assert io[call(ag.ROOT, 1, 0)]["output_text"] == "def widget(): pass"
    assert json.loads(io[call(ag.ROOT, 1, 1)]["input_text"]) == {
        "Path": f"{ag.CWD}/AUTHORITY.md",
        "Content": "one\ntwo\n",
    }
    assert "Target not found" in io[call(ag.ROOT, 1, 2)]["result_json"]
    touches = {
        (r["tool"], r["op"], r["path"], r["lines_added"], r["lines_removed"])
        for r in store.rows("file_touch")
    }
    assert touches == {
        ("read_file", "read", f"{ag.CWD}/src/widget.py", None, None),
        ("write_file", "create", f"{ag.CWD}/AUTHORITY.md", 2, None),
        ("edit_file", "edit", f"{ag.CWD}/src/widget.py", 2, 1),
    }
    commits = [(r["op"], r["sha_short"], r["call_uid"]) for r in store.rows("git_event")]
    assert ("commit", "1a2b3c4", call(ag.ROOT, 1, 3)) in commits
    assert calls[call(ag.ROOT, 1, 3)]["exit_code"] == 0


def test_subagent_spawn_brief_report_and_completion(tmp_path):
    store = MemStore()
    for cid, records in ((ag.ROOT, ag.root_records()), (ag.CHILD, ag.child_records())):
        parse(ag.write(tmp_path, cid, records), store)
    spawn_uid = call(ag.ROOT, 8, 0)
    spawn = by(store, "subagent_spawn", "spawn_uid")[spawn_uid]
    assert spawn["session"].session_uid == ag.ROOT
    assert (spawn["child_session_uid"], spawn["child_agent_id"], spawn["launch_status"]) == (
        ag.CHILD,
        None,
        "async_launched",
    )
    assert (
        spawn["requested_type"],
        spawn["requested_model"],
        spawn["isolation"],
        spawn["name"],
    ) == ("worker", "synthetic-lane-model", "worktree", "Lane one")
    assert spawn["completion_status"] == "completed" and spawn["completed_at"] is not None
    messages = by(store, "message", "event_uid")
    brief = messages[f"{spawn_uid}:brief"]
    assert (brief["message_class"], brief["text"], brief["session"].session_uid) == (
        "subagent_brief",
        "Do lane one work",
        ag.ROOT,
    )
    report = messages[f"{ag.ROOT}:10"]
    assert (report["message_class"], report["text"]) == ("subagent_report", "Lane one report body")
    assert messages[f"{ag.ROOT}:11"]["message_class"] == "system_reminder"
    # in the child: the parent's first message is its brief, later ones are agent messages
    assert messages[f"{ag.CHILD}:0"]["message_class"] == "subagent_brief"
    assert messages[f"{ag.CHILD}:4"]["message_class"] == "agent_message"
    # the grandchild's idle notice completes the child's own spawn
    nested = by(store, "subagent_spawn", "spawn_uid")[call(ag.CHILD, 1, 0)]
    assert (nested["child_session_uid"], nested["completion_status"]) == (
        ag.GRANDCHILD,
        "completed",
    )
    assert messages[f"{ag.CHILD}:3"]["text"] == "grand done"


def test_checkpoint_error_message_and_media(tmp_path):
    store = parse(ag.write(tmp_path, ag.ROOT, ag.root_records()))
    assert [r["event_uid"] for r in store.rows("compaction")] == [f"{ag.ROOT}:12"]
    messages = by(store, "message", "event_uid")
    assert messages[f"{ag.ROOT}:12"]["message_class"] == "compaction_summary"
    assert messages[f"{ag.ROOT}:12"]["text"] == "Summary of the synthetic work so far"
    events = {(r["kind"], r["event_uid"]) for r in store.rows("session_event")}
    assert ("error", f"{ag.ROOT}:13") in events and ("compaction", f"{ag.ROOT}:12") in events
    assert messages[f"{ag.ROOT}:13"]["text"] == "Synthetic quota exceeded"
    (attachment,) = store.rows("attachment")
    assert (
        attachment["kind"],
        attachment["source"],
        attachment["mime"],
        attachment["event_uid"],
        attachment["file_name"],
    ) == ("image", "prompt", "image/png", f"{ag.ROOT}:0", "shot.png")


def test_unknown_values_and_fields_are_issues_once_per_file(tmp_path):
    c = ag.ROOT
    records = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>hi</USER_REQUEST>"),
        ag.step(c, 1, "BRAND_NEW_STEP", "MODEL", content="kept anyway"),
        ag.step(c, 2, "BRAND_NEW_STEP", "MODEL", content="kept again"),
        ag.step(c, 3, "USER_INPUT", "NEW_SOURCE", content="<USER_REQUEST>two</USER_REQUEST>"),
        ag.step(
            c,
            4,
            "USER_INPUT",
            "USER_EXPLICIT",
            "PAUSED",
            content="<USER_REQUEST>three</USER_REQUEST>",
        ),
        ag.step(
            c,
            5,
            "USER_INPUT",
            "USER_EXPLICIT",
            content="<USER_REQUEST>four</USER_REQUEST>",
            sparkle=1,
        ),
        ag.planner(c, 6, [{"name": "read_file", "args": {"Path": "/tmp/x"}, "glitter": True}]),
        ag.planner(
            c, 7, [{"name": "read_file", "args": {"Path": "/tmp/y"}, "glitter": True}], sparkle=2
        ),
    ]
    store = parse(ag.write(tmp_path, c, records))
    assert issues(store) == [
        ("unknown_field", "step/sparkle"),
        ("unknown_field", "tool_call/glitter"),
        ("unknown_type", "source/NEW_SOURCE"),
        ("unknown_type", "status/PAUSED"),
        ("unknown_type", "step/BRAND_NEW_STEP"),
    ]
    messages = by(store, "message", "event_uid")
    # the records still fill what rows they can
    assert messages[f"{c}:1"]["text"] == "kept anyway"
    assert messages[f"{c}:3"]["message_class"] == "human_prompt"
    assert {r["call_uid"] for r in store.rows("tool_call")} == {call(c, 6, 0), call(c, 7, 0)}


def test_step_error_code_is_recognised_and_not_stored(tmp_path):
    c = ag.ROOT
    records = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>hi</USER_REQUEST>"),
        ag.step(
            c,
            1,
            "ERROR_MESSAGE",
            "SYSTEM",
            content="synthetic failure",
            error_code="SYNTHETIC_ERROR_CODE",
        ),
    ]
    store = parse(ag.write(tmp_path, c, records))
    assert issues(store) == []
    assert "SYNTHETIC_ERROR_CODE" not in repr(store.tables)


def test_step_response_id_is_recognised_and_not_stored(tmp_path):
    c = ag.ROOT
    records = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>hi</USER_REQUEST>"),
        ag.step(
            c,
            1,
            "PLANNER_RESPONSE",
            "MODEL",
            content="synthetic reply",
            response_id="synthetic-response-0001",
        ),
    ]
    store = parse(ag.write(tmp_path, c, records))
    assert issues(store) == []
    assert "synthetic-response-0001" not in repr(store.tables)


@pytest.mark.parametrize(
    ("after_one", "expected"),
    [(3, []), (4, [("unknown_type", "capture/step_gap")])],
)
def test_step_gap_is_reported_from_two_missing_steps(tmp_path, after_one, expected):
    """agy's own transcript can skip a single index, so only a run of two or more is drift."""
    c = ag.ROOT
    records = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>hi</USER_REQUEST>"),
        ag.planner(c, 1, [], content="one"),
        ag.planner(c, after_one, [], content="later"),
    ]
    store = parse(ag.write(tmp_path, c, records))
    assert issues(store) == expected


def test_later_line_for_a_step_wins_within_a_file(tmp_path):
    """agy rewrites a step in place; the capture appends the new version and the fold keeps it."""
    c = ag.ROOT
    records = [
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
        ag.planner(c, 4, [{"name": "read_file", "args": {"Path": "/tmp/b"}}]),
        ag.result(c, 5, "file b"),
        # the backgrounded command finished after a later call was answered
        ag.result(c, 2, "served and stopped", "DONE"),
    ]
    store = parse(ag.write(tmp_path, c, records))
    calls = by(store, "tool_call", "call_uid")
    io = by(store, "tool_io", "io_uid")
    assert (calls[call(c, 1, 0)]["outcome"], io[call(c, 1, 0)]["output_text"]) == (
        "ok",
        "served and stopped",
    )
    assert io[call(c, 1, 1)]["output_text"] == "file a"
    assert io[call(c, 4, 0)]["output_text"] == "file b"
    assert issues(store) == []


def feed(parser, path: Path, start: int):
    """Read the lines after `start` into one parser and flush it, as one loader pass does."""
    rows = []
    with path.open("rb") as handle:
        handle.seek(start)
        offset = start
        for number, raw in enumerate(handle, 1):
            rows.extend(parser.line(json.loads(raw), load.LinePos(offset, len(raw), number)))
            offset += len(raw)
    rows.extend(parser.flush())
    return rows


def test_rewrite_of_an_interpreted_step_asks_for_a_whole_file_reparse(tmp_path):
    c = ag.ROOT
    first = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>go</USER_REQUEST>"),
        ag.planner(c, 1, [{"name": "run_command", "args": {"CommandLine": "make serve"}}]),
        ag.result(c, 2, "still running", "RUNNING"),
    ]
    path = ag.write(tmp_path, c, first)
    ctx = ctx_for(path)
    parser_cls = load.parser_for(ctx.agent, ctx.file_role)[0]
    parser = parser_cls(ctx, {})
    feed(parser, path, 0)
    assert not getattr(parser, "reparse", False)
    # a new step alone resumes incrementally from the stored state
    end = path.stat().st_size
    ag.append(path, [ag.planner(c, 3, [], content="later")])
    parser = parser_cls(ctx, json.loads(json.dumps(parser.state())))
    rows = feed(parser, path, end)
    assert not getattr(parser, "reparse", False)
    assert any(getattr(r, "response_id", None) == f"{c}:3" for r in rows)
    # a later version of a step already interpreted cannot be applied in place
    end = path.stat().st_size
    ag.append(path, [ag.result(c, 2, "served", "DONE")])
    parser = parser_cls(ctx, json.loads(json.dumps(parser.state())))
    feed(parser, path, end)
    assert parser.reparse is True


def test_workspace_precedence_hook_then_history_then_log(tmp_path):
    c = ag.ROOT
    steps = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>hi</USER_REQUEST>")
    ]
    store = parse(
        ag.write(
            tmp_path,
            c,
            [
                ag.workspace(c, "cli_log", "/srv/log-ws"),
                ag.workspace(c, "history", "/srv/history-ws"),
                *steps,
            ],
        )
    )
    assert store.rows("session")[0]["cwd"] == "/srv/history-ws"
    store = parse(ag.write(tmp_path / "b", c, [ag.workspace(c, "cli_log", "/srv/log-ws"), *steps]))
    assert store.rows("session")[0]["cwd"] == "/srv/log-ws"


def test_legacy_main_and_subagent_files_are_superseded_by_a_raw_sibling(tmp_path):
    hot = tmp_path / "hot"
    cold = tmp_path / "cold"
    # raw files live in the workspace directory; the legacy ones were written under another
    ag.write(hot, ag.ROOT, ag.root_records())
    ag.write(hot, ag.CHILD, ag.child_records())
    main = ag.write_legacy_main(cold, ag.ROOT, ag.UNKNOWN_PROJECT)
    lane = ag.write_legacy_subagent(cold, ag.ROOT, ag.CHILD, ag.UNKNOWN_PROJECT)
    orphan = ag.write_legacy_main(cold, "agyorphan0009synth", ag.UNKNOWN_PROJECT)
    entries = load.inventory(hot, cold)
    flags = {e.rel_path.rsplit("/", 1)[-1]: (e.role, e.superseded) for e in entries.values()}
    assert flags[main.name] == ("main", True)
    assert flags[lane.name] == ("subagent", True)
    assert flags[orphan.name] == ("main", False)
    # Only the legacy tier in this inventory: the raw copy on disk elsewhere in the namespace is
    # not visible, so the catalogue's own sources decide.
    alone = load.inventory(cold, None)
    assert not any(e.superseded for e in alone.values())
    known = [
        f"{ag.NAMESPACE}/projects/{ag.PROJECT}/{ag.ROOT}.agy.jsonl",
        f"{ag.NAMESPACE}/projects/{ag.PROJECT}/{ag.CHILD}.agy.jsonl",
    ]
    marked = load.mark_superseded(alone, known)
    assert {k.rsplit("/", 1)[-1]: e.superseded for k, e in marked.items()} == {
        main.name: True,
        lane.name: True,
        orphan.name: False,
    }


def test_raw_sibling_on_disk_supersedes_a_legacy_file_in_the_same_tier(tmp_path):
    ag.write(tmp_path, ag.CHILD, ag.child_records())
    lane = ag.write_legacy_subagent(tmp_path, ag.ROOT, ag.CHILD, ag.UNKNOWN_PROJECT)
    # an inventory of the legacy file alone still finds the raw file elsewhere in its namespace
    entries = {rel: e for rel, e in load.inventory(tmp_path, None).items() if e.role == "subagent"}
    for entry in entries.values():
        entry.superseded = False
    marked = load.mark_superseded(entries)
    assert [e.superseded for e in marked.values()] == [True] and lane.exists()


def test_call_mcp_tool_records_server_and_tool(tmp_path):
    store = parse(ag.write(tmp_path, ag.MCP_CONVERSATION, ag.mcp_records()))
    calls = by(store, "tool_call", "call_uid")
    mcp = calls[call(ag.MCP_CONVERSATION, 1, 0)]
    assert (mcp["tool_name"], mcp["tool_family"], mcp["mcp_server"], mcp["mcp_tool"]) == (
        "call_mcp_tool",
        "mcp",
        "agent-history",
        "sql",
    )
    assert mcp["outcome"] == "ok"
    io = by(store, "tool_io", "io_uid")[call(ag.MCP_CONVERSATION, 1, 0)]
    assert json.loads(io["input_text"])["Arguments"] == {"query": "select 1"}
    other = calls[call(ag.MCP_CONVERSATION, 1, 1)]
    assert (other["tool_family"], other["mcp_server"], other["mcp_tool"]) == ("builtin", None, None)
    assert not store.issues


def test_invalid_status_is_known_and_leaves_the_result_unsettled(tmp_path):
    """agy writes some steps with status INVALID: a known value, not drift, and like RUNNING it
    gives the tool result no outcome."""
    c = ag.ROOT
    records = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>go</USER_REQUEST>"),
        ag.planner(c, 1, [{"name": "read_file", "args": {"Path": "/tmp/synthetic/a"}}]),
        ag.result(c, 2, "synthetic invalid output", "INVALID"),
    ]
    store = parse(ag.write(tmp_path, c, records))
    assert issues(store) == []
    tool_call = by(store, "tool_call", "call_uid")[call(c, 1, 0)]
    assert (
        tool_call["tool_name"],
        tool_call["outcome"],
        tool_call["is_error"],
        tool_call["ended_at"],
        tool_call["background"],
    ) == ("read_file", None, None, None, None)
    io = by(store, "tool_io", "io_uid")[call(c, 1, 0)]
    assert io["output_text"] == "synthetic invalid output"
    assert json.loads(io["result_json"]) == {"status": "INVALID"}


def test_checkpoint_tokens_populate_pre_tokens_and_compaction_llm_call(tmp_path):
    from agent_history import parse_antigravity

    assert parse_antigravity.PARSER_VERSION == "6"
    c = ag.ROOT
    records = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>start</USER_REQUEST>"),
        ag.planner(c, 1, [], content="working"),
        ag.step(
            c,
            2,
            "CHECKPOINT",
            "SYSTEM",
            content="Compacted summary",
            input_tokens=12000,
            cache_read_tokens=48000,
            output_tokens=1500,
        ),
        # Explicit model overrides session model; output-only still emits compaction call, pre_tokens NULL.
        ag.step(
            c,
            3,
            "CHECKPOINT",
            "SYSTEM",
            content="Second checkpoint",
            model="synthetic-compactor",
            output_tokens=400,
        ),
        # No token counts (and non-int ignored) emits no compaction llm_call and leaves pre_tokens NULL.
        ag.step(
            c,
            4,
            "CHECKPOINT",
            "SYSTEM",
            content="Tokenless checkpoint",
            input_tokens=True,
        ),
    ]
    store = parse(ag.write(tmp_path, c, records))
    assert issues(store) == []

    compactions = by(store, "compaction", "event_uid")
    assert compactions[f"{c}:2"]["pre_tokens"] == 60000
    assert compactions[f"{c}:3"]["pre_tokens"] is None
    assert compactions[f"{c}:4"]["pre_tokens"] is None

    calls = by(store, "llm_call", "response_id")
    # Planner response keeps its own response_id without collision.
    assert f"{c}:1" in calls and calls[f"{c}:1"]["stop_reason"] == "end_turn"
    c2 = calls[f"{c}:2:compaction"]
    assert (
        c2["stop_reason"],
        c2["model"],
        c2["input_uncached"],
        c2["cache_read"],
        c2["output"],
    ) == ("compaction", ag.MODEL, 12000, 48000, 1500)
    c3 = calls[f"{c}:3:compaction"]
    assert (
        c3["stop_reason"],
        c3["model"],
        c3["input_uncached"],
        c3["cache_read"],
        c3["output"],
    ) == ("compaction", "synthetic-compactor", None, None, 400)
    assert f"{c}:4:compaction" not in calls


def test_model_provider_follows_the_latest_planner_model(tmp_path):
    """agy records no provider, only the model of each planner response: the session's provider is
    the one the latest model belongs to, and a model of no known family leaves it unset."""

    def planner(cid: str, index: int, model: str | None) -> dict:
        fields = {"model": model} if model else {}
        return ag.step(cid, index, "PLANNER_RESPONSE", "MODEL", content="ok", **fields)

    def prompt(cid: str) -> dict:
        return ag.step(
            cid, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>go</USER_REQUEST>"
        )

    cases = {
        "agygemini0001synth": (["gemini-9-synthetic-high"], "google"),
        "agyclaude0002synth": (["claude-synthetic-medium"], "anthropic"),
        "agyswitch0003synth": (
            ["gemini-9-synthetic-high", "claude-synthetic-medium"],
            "anthropic",
        ),
        "agyunknown004synth": ([ag.MODEL], None),
        "agynomodel005synth": ([None], None),
    }
    store = MemStore()
    for cid, (models, _) in cases.items():
        records = [prompt(cid)] + [planner(cid, i, m) for i, m in enumerate(models, start=1)]
        parse(ag.write(tmp_path, cid, records), store)
    providers = {r["session"].session_uid: r["model_provider"] for r in store.rows("session")}
    assert providers == {cid: expected for cid, (_, expected) in cases.items()}
    assert issues(store) == []


def test_raw_line_record_emits_issue_once_without_reparsing(tmp_path):
    from agent_history import parse_antigravity

    assert parse_antigravity.RECORDS["raw_line"] == "line"
    c = ag.ROOT
    first = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>go</USER_REQUEST>"),
        ag.raw_line(c, "unkeyed-1", "raw line one"),
        ag.raw_line(c, "unkeyed-2", "raw line two"),
        ag.planner(c, 1, [{"name": "read_file", "args": {"Path": "/tmp/a"}}]),
        ag.result(c, 2, "file a"),
    ]
    path = ag.write(tmp_path, c, first)
    ctx = ctx_for(path)
    parser_cls = load.parser_for(ctx.agent, ctx.file_role)[0]
    parser = parser_cls(ctx, {})
    rows = feed(parser, path, 0)
    assert parser.reparse is False
    assert [(r.kind, r.detail) for r in rows if r.TABLE == "parse_issue"] == [
        ("unknown_type", "capture/unkeyed_line")
    ]
    record_types = {
        (r.record_type, r.subtype): r.count for r in rows if r.TABLE == "record_type_seen"
    }
    assert record_types[("raw_line", "")] == 2
    assert by(parse(path), "tool_io", "io_uid")[call(c, 1, 0)]["output_text"] == "file a"

    # A later raw_line in an incremental pass also does not trigger a reparse or duplicate the issue.
    end = path.stat().st_size
    ag.append(path, [ag.raw_line(c, "unkeyed-3", "raw line three")])
    parser = parser_cls(ctx, json.loads(json.dumps(parser.state())))
    later_rows = feed(parser, path, end)
    assert parser.reparse is False
    assert [r for r in later_rows if r.TABLE == "parse_issue"] == []


def test_empty_subagent_reports_still_emit_message_rows(tmp_path):
    c = ag.ROOT
    child1 = "agychild0010synth"
    child2 = "agychild0011synth"
    records = [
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
        ag.step(c, 4, "SYSTEM_MESSAGE", "SYSTEM", content=ag.message(child1, "")),
        ag.step(
            c,
            5,
            "SYSTEM_MESSAGE",
            "SYSTEM_SDK",
            content=ag.message("system", f"Subagent {child2} has gone idle."),
        ),
    ]
    store = parse(ag.write(tmp_path, c, records))
    messages = by(store, "message", "event_uid")
    m_send = messages[f"{c}:4"]
    m_idle = messages[f"{c}:5"]
    assert (m_send["message_class"], m_send["text"], m_send["detail"]) == (
        "subagent_report",
        "",
        {"source": "send_message", "child": child1},
    )
    assert (m_idle["message_class"], m_idle["text"], m_idle["detail"]) == (
        "subagent_report",
        "",
        {"source": "idle", "child": child2},
    )


def test_run_command_exit_code_from_step_and_anchored_framing(tmp_path):
    c = ag.ROOT
    ts_hdr = f"Created At: {ag.iso(0)}\nCompleted At: {ag.iso(1)}\n"
    records = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>go</USER_REQUEST>"),
        ag.planner(
            c,
            1,
            [
                {"name": "run_command", "args": {"CommandLine": "git push"}},
                {"name": "run_command", "args": {"CommandLine": "git commit -m fake"}},
                {"name": "run_command", "args": {"CommandLine": "make check"}},
                {"name": "run_command", "args": {"CommandLine": "make big"}},
                {"name": "run_command", "args": {"CommandLine": "make big2"}},
                {"name": "run_command", "args": {"CommandLine": "echo spoof"}},
                {"name": "run_command", "args": {"CommandLine": "echo bool"}},
                {"name": "read_file", "args": {"Path": "/tmp/a"}},
            ],
        ),
        # 0: structured integer step.exit_code (non-zero on DONE) -> error, no unknown_field, no git event
        ag.result(
            c,
            2,
            f"{ts_hdr}Duration: 1.5s\nCommand exited with code 0.",
            exit_code=2,
        ),
        # 1: standard framing with Duration and non-zero exit -> error, suppresses git commit extraction
        ag.result(
            c,
            3,
            f"{ts_hdr}Duration: 0.4s\nCommand exited with code 1.\n\nCommand output:\n[main 1a2b3c4] fake\n",
        ),
        # 2: older doubled timestamp header
        ag.result(c, 4, f"{ts_hdr}{ts_hdr}Command exited with code 7.\n\nCommand output:\nfailed"),
        # 3: truncated preview wrapper with inner Created At / Completed At / Duration
        ag.result(
            c,
            5,
            f"{ts_hdr}"
            "The tool's output was truncated due to being too long. You can find the full output in a file at file:///tmp/o.txt.\n\n"
            "Here is a preview with the middle of the output truncated:\n"
            f"{ts_hdr}Duration: 2.0s\n"
            "Command exited with code 127.\n\nCommand output:\nmissing",
        ),
        # 4: truncated preview wrapper without inner timestamps, exit 0
        ag.result(
            c,
            6,
            f"{ts_hdr}"
            "The tool's output was truncated due to being too long.\n\n"
            "Here is a preview of the output:\n"
            "Command exited with code 0.\n\nCommand output:\nok",
        ),
        # 5: outer exit 0 must not be overridden by stdout containing "Command exited with code 1."
        ag.result(c, 7, ag.run_output("Command exited with code 1.\n", 0)),
        # 6: bool exit_code is ignored; unframed stdout is NOT parsed as exit code
        ag.result(c, 8, "Command exited with code 9.\n", exit_code=True),
        # 7: non-run_command never parses run_command framing
        ag.result(c, 9, f"{ts_hdr}Command exited with code 3."),
    ]
    store = parse(ag.write(tmp_path, c, records))
    assert issues(store) == []
    assert store.rows("git_event") == []
    calls = by(store, "tool_call", "call_uid")
    io = by(store, "tool_io", "io_uid")

    expected = [
        (0, 2, "error", True, {"status": "DONE", "exit_code": 2}),
        (1, 1, "error", True, {"status": "DONE", "exit_code": 1}),
        (2, 7, "error", True, {"status": "DONE", "exit_code": 7}),
        (3, 127, "error", True, {"status": "DONE", "exit_code": 127}),
        (4, 0, "ok", False, {"status": "DONE", "exit_code": 0}),
        (5, 0, "ok", False, {"status": "DONE", "exit_code": 0}),
        (6, None, "ok", False, {"status": "DONE"}),
        (7, None, "ok", False, {"status": "DONE"}),
    ]
    for idx, exp_exit, exp_outcome, exp_err, exp_json in expected:
        uid = call(c, 1, idx)
        assert (
            calls[uid]["exit_code"],
            calls[uid]["outcome"],
            calls[uid]["is_error"],
            json.loads(io[uid]["result_json"]),
        ) == (exp_exit, exp_outcome, exp_err, exp_json)


def test_multiple_issues_of_same_kind_on_one_step_line_are_all_emitted(tmp_path):
    c = ag.ROOT
    records = [
        ag.step(c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>hi</USER_REQUEST>"),
        ag.step(
            c,
            3,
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
    ]
    store = parse(ag.write(tmp_path, c, records))
    expected = [
        ("unknown_field", "step/sparkle"),
        ("unknown_field", "step/twinkle"),
        ("unknown_field", "tool_call/glitter"),
        ("unknown_field", "tool_call/shimmer"),
        ("unknown_type", "capture/step_gap"),
        ("unknown_type", "source/NEW_SOURCE"),
        ("unknown_type", "status/PAUSED"),
    ]
    assert issues(store) == expected
    assert sorted((r["kind"], r["detail"]) for r in store.rows("parse_issue")) == expected
    assert {i.line_number for i in store.issues} == {2}
    assert len({i.byte_offset for i in store.issues}) == 1


def test_forked_agy_jsonl_ingests_as_distinct_session_with_fork_continuation(tmp_path):
    base = ag.ROOT
    for fork_stem in (f"{base}.fork-hosta-0123456789ab", f"{base}.fork-fedcba987654"):
        records = [
            ag.capture(base),
            ag.workspace(base, "hook", ag.CWD),
            ag.step(
                base,
                0,
                "USER_INPUT",
                "USER_EXPLICIT",
                content="<USER_REQUEST>forked prompt</USER_REQUEST>",
            ),
            ag.planner(
                base,
                1,
                [{"name": "read_file", "args": {"Path": "/tmp/f"}}],
                content="checking file",
            ),
            ag.result(base, 2, "file body"),
        ]
        store = parse(ag.write(tmp_path, fork_stem, records))
        assert issues(store) == []

        sessions = store.rows("session")
        assert len(sessions) == 1
        assert sessions[0]["session"].session_uid == fork_stem
        assert sessions[0]["is_subagent"] is False

        messages = by(store, "message", "event_uid")
        assert f"{fork_stem}:0" in messages
        assert messages[f"{fork_stem}:0"]["text"] == "forked prompt"
        calls = by(store, "tool_call", "call_uid")
        assert call(fork_stem, 1, 0) in calls

        conts = store.rows("session_continuation")
        assert len(conts) == 1
        assert (
            conts[0]["agent"],
            conts[0]["child_uid"],
            conts[0]["parent_uid"],
            conts[0]["kind"],
            conts[0]["evidence"],
        ) == ("antigravity", fork_stem, base, "fork", "fork_filename")


def test_forked_agy_jsonl_rejects_wrong_conversation_and_avoids_self_parent(tmp_path):
    base = ag.ROOT
    fork_stem = f"{base}.fork-hosta-0123456789ab"
    records = [
        ag.step(
            base,
            0,
            "SYSTEM_MESSAGE",
            "SYSTEM",
            content=ag.message(base, "self echo should not self-parent"),
        ),
        ag.step(
            ag.CHILD,
            1,
            "USER_INPUT",
            "USER_EXPLICIT",
            content="<USER_REQUEST>stranger</USER_REQUEST>",
        ),
    ]
    store = parse(ag.write(tmp_path, fork_stem, records))
    assert issues(store) == [("session_mismatch", None)]
    sessions = store.rows("session")
    assert len(sessions) == 1
    assert sessions[0]["is_subagent"] is False
    assert sessions[0]["parent_session_uid"] is None

    # A forked subagent still records its real parent conversation from step 0.
    child_fork = f"{ag.CHILD}.fork-hosta-abcdef012345"
    child_records = [
        ag.step(
            ag.CHILD,
            0,
            "SYSTEM_MESSAGE",
            "SYSTEM",
            content=ag.message(base, "run lane"),
        ),
    ]
    child_store = parse(ag.write(tmp_path, child_fork, child_records))
    assert issues(child_store) == []
    child_sessions = child_store.rows("session")
    assert child_sessions[0]["is_subagent"] is True
    assert child_sessions[0]["parent_session_uid"] == base

    # Nested .fork- names or non-hex suffixes do not match and keep failing closed.
    bad_stem = f"{fork_stem}.fork-hostb-fedcba987654"
    bad_store = parse(ag.write(tmp_path, bad_stem, [ag.capture(base)]))
    assert issues(bad_store) == [("session_mismatch", None)]
    assert bad_store.rows("session") == []


def test_forked_agy_jsonl_incremental_append_and_reparse(tmp_path):
    base = ag.ROOT
    fork_stem = f"{base}.fork-hosta-112233445566"
    path = ag.write(
        tmp_path,
        fork_stem,
        [
            ag.capture(base),
            ag.step(
                base,
                0,
                "USER_INPUT",
                "USER_EXPLICIT",
                content="<USER_REQUEST>turn one</USER_REQUEST>",
            ),
        ],
    )
    ctx = ctx_for(path)
    parser_cls = load.parser_for(ctx.agent, ctx.file_role)[0]
    parser = parser_cls(ctx, {})
    rows1 = feed(parser, path, 0)
    assert not getattr(parser, "reparse", False)
    conts1 = [r for r in rows1 if getattr(r, "TABLE", None) == "session_continuation"]
    assert len(conts1) == 1
    assert parser.state()["fork_linked"] is True

    # Incremental append (no step rewrite): keeps existing continuation without emitting a duplicate.
    end = path.stat().st_size
    ag.append(path, [ag.planner(base, 1, [], content="reply one")])
    parser2 = parser_cls(ctx, json.loads(json.dumps(parser.state())))
    rows2 = feed(parser2, path, end)
    assert not getattr(parser2, "reparse", False)
    assert [r for r in rows2 if getattr(r, "TABLE", None) == "session_continuation"] == []
    assert any(getattr(r, "event_uid", None) == f"{fork_stem}:1" for r in rows2)

    # Rewriting an earlier step requests reparse; a clean fold from byte 0 preserves the continuation.
    end = path.stat().st_size
    ag.append(path, [ag.planner(base, 1, [], content="reply one updated")])
    parser3 = parser_cls(ctx, json.loads(json.dumps(parser2.state())))
    feed(parser3, path, end)
    assert parser3.reparse is True
    store = parse(path)
    assert issues(store) == []
    assert len(store.rows("session_continuation")) == 1
    assert by(store, "message", "event_uid")[f"{fork_stem}:1"]["text"] == "reply one updated"

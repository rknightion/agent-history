"""The OpenCode native parsers over synthetic "opencode.v2" files, through the in-memory store."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import opencode_native as oc

from agent_history import load
from agent_history.memstore import MemStore, run_file
from agent_history.parse_opencode import OpenCodeHooksParser, OpenCodeParser, tool_outcome


def parse(
    path: Path, parser=OpenCodeParser, batch_lines: int = 5000, store: MemStore | None = None
) -> MemStore:
    entry = next(e for e in load.inventory(path.parents[3], None).values() if e.path == path)
    ctx = load.FileContext(
        str(path),
        entry.rel_path,
        entry.namespace,
        entry.agent,
        entry.profile,
        entry.machine,
        entry.role,
    )
    store = store or MemStore()
    run_file(parser, ctx, store, batch_lines=batch_lines)
    return store


def by(store: MemStore, table: str, field: str) -> dict:
    return {row[field]: row for row in store.rows(table)}


def test_roles_and_parsers(tmp_path):
    oc.write(tmp_path, oc.ROOT, oc.root_records())
    oc.write(tmp_path, oc.ROOT, oc.hooks_records(), ".hooks.jsonl")
    oc.write(tmp_path, oc.ROOT, oc.legacy_records(), ".jsonl")
    entries = load.inventory(tmp_path, None)
    roles = {
        rel.rsplit("/", 1)[-1]: (e.role, e.logical_uid, e.superseded) for rel, e in entries.items()
    }
    assert roles == {
        f"{oc.ROOT}.v2.jsonl": ("opencode_v2", oc.ROOT, False),
        f"{oc.ROOT}.hooks.jsonl": ("opencode_hooks", oc.ROOT, False),
        f"{oc.ROOT}.jsonl": ("main", oc.ROOT, True),
    }
    assert load.parser_for("opencode", "opencode_v2")[0] is OpenCodeParser
    assert load.parser_for("opencode", "opencode_hooks")[0] is OpenCodeHooksParser
    assert load.parser_for("opencode", "main")[0].__name__ == "ClaudeParser"


def test_legacy_without_native_sibling_is_not_superseded(tmp_path):
    oc.write(tmp_path, oc.ROOT, oc.legacy_records(), ".jsonl")
    oc.write(tmp_path, oc.ROOT, oc.hooks_records(), ".hooks.jsonl")
    entry = next(e for e in load.inventory(tmp_path, None).values() if e.role == "main")
    assert not entry.superseded


def test_supersession_crosses_tiers(tmp_path):
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    oc.write(cold, oc.ROOT, oc.legacy_records(), ".jsonl")
    oc.write(hot, oc.ROOT, oc.root_records())
    entries = load.inventory(hot, cold)
    legacy = next(e for e in entries.values() if e.role == "main")
    assert legacy.superseded and legacy.cold is not None and legacy.hot is None
    # Only the legacy copy in this inventory: the catalogue's knowledge of the native file decides.
    alone = load.inventory(cold, None)
    assert not next(iter(alone.values())).superseded
    rel = next(iter(alone))
    assert load.mark_superseded(alone, [rel.removesuffix(".jsonl") + ".v2.jsonl"])[rel].superseded


def test_model_calls_count_reasoning_cost_and_provider(tmp_path):
    store = parse(oc.write(tmp_path, oc.ROOT, oc.root_records()))
    calls = by(store, "llm_call", "response_id")
    first = calls["msg_a1"]
    assert (first["output"], first["reasoning"], first["input_uncached"], first["cache_read"]) == (
        50,
        30,
        100,
        50,
    )
    assert (first["cache_write_5m"], first["cost_usd"], first["provider"], first["effort"]) == (
        10,
        Decimal("0.0123"),
        "synthprov",
        "high",
    )
    assert (first["stop_reason"], first["ttft_ms"], first["duration_ms"]) == (
        "tool-calls",
        200,
        900,
    )
    assert calls["msg_c1"]["stop_reason"] == "compaction" and calls["msg_c1"]["output"] == 40


def test_tool_outcomes_and_exit_codes(tmp_path):
    store = parse(oc.write(tmp_path, oc.ROOT, oc.root_records()))
    calls = by(store, "tool_call", "call_uid")
    got = {k: (v["outcome"], v["exit_code"]) for k, v in calls.items()}
    assert got[oc.SHELL_OK] == ("ok", 0)
    assert got[oc.SHELL_FAIL] == ("error", 2)
    assert got[oc.EXEC_CALL][0] == "error"
    assert got["call_denied"][0] == "denied" and calls["call_denied"]["denial_kind"] == "rejected"
    assert got["call_aborted"][0] == "interrupted" and calls["call_aborted"]["interrupted"] is True
    assert got["call_timeout"][0] == "timeout" and calls["call_timeout"]["timed_out"] is True
    assert calls[oc.SHELL_OK]["meta"] == {"cmd_verb": "git"}
    io = by(store, "tool_io", "io_uid")
    assert io["call_timeout"]["output_truncated"] is True
    assert (
        json.loads(io[oc.EXEC_CALL]["result_json"])["metadata"]["toolCalls"][1]["status"] == "error"
    )


def test_pending_tool_has_no_outcome():
    assert tool_outcome("running", None, {}) == {}
    assert tool_outcome("streaming", None, None) == {}


def test_file_touches_git_and_artifacts(tmp_path):
    store = parse(oc.write(tmp_path, oc.ROOT, oc.root_records()))
    touches = sorted(
        (r["tool"], r["path"].rsplit("/", 1)[-1], r["op"], r["lines_added"], r["lines_removed"])
        for r in store.rows("file_touch")
    )
    assert touches == [
        ("edit", "a.txt", "edit", 3, 1),
        ("execute", "b.txt", "edit", 2, 0),
        ("patch", "added.txt", "create", 4, 0),
        ("patch", "gone.txt", "delete", 0, 2),
        ("read", "a.txt", "read", None, None),
        ("write", "new.txt", "create", 2, None),
    ]
    git = {(r["op"], r["sha_short"], r["evidence"]) for r in store.rows("git_event")}
    assert git == {("commit", "1a2b3c4", "output_regex")}


def test_messages_turns_and_classes(tmp_path):
    store = parse(oc.write(tmp_path, oc.ROOT, oc.root_records()))
    messages = by(store, "message", "event_uid")
    assert messages["msg_u1"]["message_class"] == "human_prompt"
    assert (
        messages["msg_u1"]["prompt_origin"] == "typed"
        and messages["msg_u1"]["raw_record_origin"] == "user"
    )
    assert messages["msg_a1:text:1"]["message_class"] == "assistant_text"
    assert messages["msg_a1:reasoning:0"]["text"] == "Thinking about the change."
    opaque = messages["msg_a2:reasoning:0"]
    assert opaque["text"] == "" and opaque["detail"]["encrypted"] is True
    assert messages["msg_s1"]["message_class"] == "subagent_report"
    assert messages["msg_c1"]["message_class"] == "compaction_summary"
    assert messages[f"{oc.SPAWN_CALL}:brief"]["message_class"] == "subagent_brief"
    systems = [m for m in store.rows("message") if m["message_class"] == "system_prompt"]
    assert [m["detail"]["source"] for m in systems] == ["instructions"]
    turns = store.rows("turn")
    assert [(t["turn_key"], t["origin"], t["status"]) for t in turns] == [
        ("msg_u1", "human", "completed")
    ]
    assert {
        m["turn_key"] for m in store.rows("message") if m["message_class"] != "system_prompt"
    } == {"msg_u1"}
    attachments = by(store, "attachment", "attachment_uid")
    assert attachments["msg_u1:att:0"]["text"] == "synthetic note\n"
    assert attachments[f"{oc.ROOT}:blob:{'f' * 64}"]["size_bytes"] == 1234
    events = {(e["kind"], e["value"]) for e in store.rows("session_event")}
    assert {
        ("compaction", "auto"),
        ("model_switch", "other-model"),
        ("job", "completed"),
        ("message_removed", "assistant"),
    } <= events
    assert not store.issues


def test_session_and_spawn(tmp_path):
    root = parse(oc.write(tmp_path, oc.ROOT, oc.root_records()))
    (session,) = [s for s in root.rows("session") if s.get("title")]
    assert (
        session["title"],
        session["cli_version_first"],
        session["model_provider"],
        session["cwd"],
        session["git_branch"],
        session["is_subagent"],
    ) == ("Synthetic title", "2.4.3", "synthprov", oc.CWD, "main", False)
    (spawn,) = root.rows("subagent_spawn")
    assert (
        spawn["spawn_uid"],
        spawn["child_session_uid"],
        spawn["requested_type"],
        spawn["launch_status"],
        spawn["completion_status"],
    ) == (oc.SPAWN_CALL, oc.CHILD, "explore", "launched", "completed")
    child = parse(oc.write(tmp_path, oc.CHILD, oc.child_records()))
    head = next(s for s in child.rows("session") if s.get("is_subagent"))
    assert (head["parent_session_uid"], head["spawn_kind"], head["agent_type"]) == (
        oc.ROOT,
        "subagent",
        "explore",
    )
    assert (
        by(child, "message", "event_uid")[f"msg_{oc.CHILD}_u1"]["message_class"] == "subagent_brief"
    )


def test_hooks_nested_calls_and_context(tmp_path):
    store = parse(
        oc.write(tmp_path, oc.ROOT, oc.hooks_records(), ".hooks.jsonl"), OpenCodeHooksParser
    )
    calls = by(store, "tool_call", "call_uid")
    assert calls[oc.NESTED_READ]["meta"] == {"codemode": True, "nested_in": oc.EXEC_CALL}
    assert (calls[oc.NESTED_SHELL]["outcome"], calls[oc.NESTED_SHELL]["exit_code"]) == ("error", 1)
    assert not store.rows("file_touch")
    classes = sorted(m["message_class"] for m in store.rows("message"))
    assert classes == ["context_injection", "system_prompt"]  # the second context repeats the first
    assert by(store, "message", "message_class")["system_prompt"]["text"] == oc.SYSTEM_TEXT
    assert not store.issues


def test_unknown_records_and_types_are_issues_not_crashes(tmp_path):
    records = [
        oc.session(oc.ROOT, oc.T0),
        oc.envelope("mystery", oc.ROOT, oc.T0 + 1, "k"),
        oc.message(oc.ROOT, "msg_x", "telepathy", oc.T0 + 2, {}),
        {"format": "other", "record": "session"},
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert sorted(i.kind for i in store.issues) == ["unknown_type", "unknown_type", "unknown_type"]


def test_rewriting_a_launch_message_keeps_the_workers_completion(tmp_path):
    records = oc.root_records()
    launch = next(r for r in records if r["record"] == "message" and r["message"]["id"] == "msg_a2")
    store = parse(oc.write(tmp_path, oc.ROOT, [*records, launch]))
    spawn = store.rows("subagent_spawn")
    assert [(s["completion_status"], s["completed_at"] is not None) for s in spawn] == [
        ("completed", True)
    ]


def test_revised_message_replaces_its_rows(tmp_path):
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
    records = [
        oc.session(oc.ROOT, oc.T0),
        oc.user(oc.ROOT, "msg_u1", oc.T0 + 1000, "go"),
        early,
        oc.user(oc.ROOT, "msg_u2", oc.T0 + 3000, "and then"),
        late,
    ]
    for batch in (5000, 3):
        store = parse(oc.write(tmp_path / str(batch), oc.ROOT, records), batch_lines=batch)
        texts = [m["text"] for m in store.rows("message") if m["message_class"] == "assistant_text"]
        assert texts == ["final answer"], batch
        call = by(store, "tool_call", "call_uid")["call_late"]
        assert (call["outcome"], call["exit_code"], call["turn_key"]) == ("ok", 0, "msg_u1")
        assert by(store, "message", "event_uid")["msg_u2"]["message_class"] == "queued_prompt"


def test_efficiency_classifies_native_tools():
    from agent_history.efficiency import classify_tool_result

    assert classify_tool_result("opencode", "subagent", {"agent": "explore"}, {}) == "orchestrate"
    assert classify_tool_result("opencode", "question", {}, {}) == "human"
    assert (
        classify_tool_result(
            "opencode", "shell", {"command": "gh run watch 1"}, {"metadata": {"exit": 0}}
        )
        == "event"
    )
    assert (
        classify_tool_result(
            "opencode", "shell", {"command": "gh run watch 1"}, {"metadata": {"timeout": True}}
        )
        == "wait"
    )
    assert (
        classify_tool_result("opencode", "shell", {"command": "sleep 5", "background": True}, {})
        == "work"
    )
    # Claude names keep their Claude meaning; the native names mean nothing to Claude.
    assert classify_tool_result("claude", "subagent", {}, {}) == "work"


def _samples(families, name: str) -> float:
    return sum(
        s.value
        for f in families
        if f.name == name
        for s in f.samples
        if dict(s.labels)["agent"] == "opencode"
    )


def test_efficiency_collector_counts_a_native_session_once(tmp_path):
    from agent_history.config import parse_config
    from agent_history.metrics.efficiency import EfficiencyCollector

    home = tmp_path / "home"
    oc.write(home, oc.ROOT, oc.root_records())
    oc.write(home, oc.ROOT, oc.hooks_records(), ".hooks.jsonl")
    oc.write(
        home, oc.ROOT, oc.legacy_records(), ".jsonl"
    )  # superseded: never counted beside the export
    # a legacy subagent file under the superseded session is superseded with it
    subagents = oc.project_dir(home) / oc.ROOT / "subagents"
    subagents.mkdir(parents=True)
    (subagents / "agent-worker.jsonl").write_text(oc.jsonl(oc.legacy_records()))
    config = parse_config(
        {
            "sources": {oc.NAMESPACE: str(home / oc.NAMESPACE)},
            "efficiency": {"baseline_ts": 0, "first_parse_days": 100000},
        }
    )
    collector = EfficiencyCollector(config, tmp_path / "state")
    assert sorted(rel.rsplit("/", 1)[-1] for rel in collector.inventory()) == [
        f"{oc.ROOT}.v2.jsonl"
    ]
    families = collector.collect()
    assert _samples(families, "agent_efficiency_llm_calls_total") == 3
    # failures agree with the catalogue, whichever way OpenCode recorded them (state, exit, error flag, timeout)
    catalogue = parse(oc.write(tmp_path / "catalogue", oc.ROOT, oc.root_records()))
    failed = [c for c in catalogue.rows("tool_call") if c["is_error"]]
    assert len(failed) > 2
    assert _samples(families, "agent_efficiency_tool_failures_total") == len(failed)
    assert _samples(families, "agent_efficiency_output_tokens_total") == 20 + 30 + 10 + 15
    assert _samples(families, "agent_efficiency_spawns_total") == 1
    assert _samples(families, "agent_efficiency_compactions_total") == 1
    # a second collection over unchanged files adds nothing
    again = EfficiencyCollector(config, tmp_path / "state").collect()
    assert _samples(again, "agent_efficiency_llm_calls_total") == 3


def test_efficiency_session_keys_for_native_files():
    from agent_history.efficiency.parser import efficiency_session_keys

    rel = f"{oc.NAMESPACE}/projects/{oc.PROJECT}/{oc.CHILD}.v2.jsonl"
    assert efficiency_session_keys(rel, {"parent": oc.ROOT}) == (
        f"opencode\t{oc.CHILD}\t",
        f"opencode\t{oc.ROOT}\t",
    )
    assert efficiency_session_keys(rel.replace(oc.CHILD, oc.ROOT), {}) == (
        f"opencode\t{oc.ROOT}\t",
        None,
    )


def test_checkout_reads_native_cwd_and_children():
    from agent_history.metrics.checkout import _record

    entry: dict = {}
    _record(entry, "opencode", oc.session(oc.CHILD, oc.T0, parent=oc.ROOT))
    assert entry == {"cwd": oc.CWD, "child": True}
    root: dict = {}
    _record(root, "opencode", oc.session(oc.ROOT, oc.T0))
    _record(root, "opencode", oc.user(oc.ROOT, "msg_u1", oc.T0, "hello"))
    assert root == {"cwd": oc.CWD, "child": False}

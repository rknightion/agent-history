"""The OpenCode native parsers over synthetic "opencode.v2" files, through the in-memory store."""

from __future__ import annotations

import base64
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


def test_hooks_skip_nested_calls_flag_across_inventory_and_tiers(tmp_path):
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    oc.write(hot, oc.ROOT, oc.hooks_records(), ".hooks.jsonl")
    alone = load.inventory(hot, None)
    assert not next(iter(alone.values())).skip_nested_calls
    rel = next(iter(alone))
    assert load.mark_superseded(alone, [rel.removesuffix(".hooks.jsonl") + ".v2.jsonl"])[
        rel
    ].skip_nested_calls
    # cross-tier: hooks on hot, v2 on cold
    oc.write(cold, oc.ROOT, oc.root_records())
    both = load.inventory(hot, cold)
    hooks_entry = next(e for e in both.values() if e.role == "opencode_hooks")
    assert hooks_entry.skip_nested_calls and not hooks_entry.superseded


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


def test_hooks_skip_nested_calls_preserves_contexts_and_counts(tmp_path):
    records = [
        *oc.hooks_records(),
        # Even a nested_call without callID must not emit a parse issue when skipped.
        oc.envelope(
            "nested_call",
            oc.ROOT,
            oc.T0 + 4500,
            "missing_id",
            tool="read",
            input={"path": "x"},
            status="completed",
        ),
    ]
    path = oc.write(tmp_path, oc.ROOT, records, ".hooks.jsonl")
    entry = next(e for e in load.inventory(tmp_path, None).values() if e.path == path)
    ctx = load.FileContext(
        str(path),
        entry.rel_path,
        entry.namespace,
        entry.agent,
        entry.profile,
        entry.machine,
        entry.role,
    )
    # skip_nested_calls=True across batch boundaries (simulating resume from persisted state)
    store = MemStore()
    state: dict = {"skip_nested_calls": True}
    parser = OpenCodeHooksParser(ctx, {}, skip_nested_calls=True)
    assert parser.state()["skip_nested_calls"] is True
    _, resumed_state = run_file(OpenCodeHooksParser, ctx, store, state=state, batch_lines=1)
    assert resumed_state["skip_nested_calls"] is True
    assert not store.rows("tool_call")
    assert not store.rows("tool_io")
    assert not store.rows("attachment")
    assert not store.rows("git_event")
    classes = sorted(m["message_class"] for m in store.rows("message"))
    assert classes == ["context_injection", "system_prompt"]
    assert by(store, "message", "message_class")["system_prompt"]["text"] == oc.SYSTEM_TEXT
    seen = {(r["record_type"], r["subtype"]): r["count"] for r in store.rows("record_type_seen")}
    assert seen[("context", "primary")] == 2
    assert seen[("nested_call", "read")] == 2
    assert seen[("nested_call", "shell")] == 1
    assert not store.issues

    # skip_nested_calls=False keeps nested_call rows
    unskipped = MemStore()
    _, unskipped_state = run_file(
        OpenCodeHooksParser, ctx, unskipped, state={"skip_nested_calls": False}, batch_lines=1
    )
    assert unskipped_state["skip_nested_calls"] is False
    calls = by(unskipped, "tool_call", "call_uid")
    assert oc.NESTED_READ in calls and oc.NESTED_SHELL in calls
    assert [(i.kind, i.detail) for i in unskipped.issues] == [
        ("missing_field", "nested_call.callID")
    ]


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
    # Code Mode inner calls are catalogue rows but not calls the model made; the collector counts
    # the model's calls, whose execute call already fails with its inner call
    failed = [
        c
        for c in catalogue.rows("tool_call")
        if c["is_error"] and not (c["meta"] or {}).get("nested_in")
    ]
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


# --- drift: unknown columns and tables, and the records added for OpenCode 2.4.5 -----------------

SCHEMA_245 = json.loads(
    '{"account_state":["id","active_account_id","active_org_id"],"account":["id","email","url","access_token","refresh_token","token_expiry","time_created","time_updated"],"control_account":["email","url","access_token","refresh_token","token_expiry","active","time_created","time_updated"],"automation":["id","project_id","session_id","directory","name","trigger","tz","action","status","next_due_at","expires_at","run_count","failures","last_run_at","last_message_id","last_outcome","last_output","retry_at","state","event_position","time_created","time_updated"],"credential":["id","integration_id","label","value","connector_id","method_id","active","time_created","time_updated"],"event_sequence":["aggregate_id","seq","owner_id"],"event":["id","aggregate_id","seq","created","type","data"],"job":["notification_id","id","session_id","child_session_id","kind","title","status","output","error","recovery","time_created","time_updated"],"kv":["key","value","time_created","time_updated"],"machine":["id","key","time_created"],"permission":["id","project_id","action","resource","time_created","time_updated"],"project_directory":["project_id","directory","type","strategy","time_created"],"project":["id","worktree","vcs","name","icon_url","icon_url_override","icon_color","time_created","time_updated","time_initialized","time_active","time_archived","sandboxes","commands"],"blob_ref":["session_id","message_id","hash","seq"],"blob":["hash","mime","bytes","width","height","data","time_created"],"instruction_blob":["hash","value"],"instruction_entry":["session_id","key","value","removed","time_created","time_updated"],"instruction_state":["session_id","epoch_start","through_seq","initial_values","current_values"],"session_inbox":["id","session_id","type","payload","delivery","enqueued_seq","time_created","wake_on_restart"],"session_message":["id","session_id","type","seq","time_created","time_updated","data"],"session_part":["message_id","session_id","ordinal","type","call_id","time_created","time_updated","data"],"session_v2":["id","project_id","workspace_id","parent_id","fork_session_id","fork_boundary","slug","directory","path","title","version","share_url","summary_additions","summary_deletions","summary_files","summary_diffs","metadata","cost","tokens_input","tokens_output","tokens_reasoning","tokens_cache_read","tokens_cache_write","revert","permission","agent","model","time_created","time_updated","time_busy","time_idle","time_viewed","idle_outcome","time_compacting","time_archived","time_suspended","resume_attempts"],"space":["space","key","value","revision"],"workspace":["id","provider","binding","created_at","last_used_at"],"worktree":["project_id","directory","strategy","time_created"],"migration":["id","time_completed"],"blob_v2":["id","session_id","hash","mime","bytes","name","width","height","duration_ms","metadata","time_created","time_updated"]}'
)


def _drift(store: MemStore) -> list[tuple[str, str | None]]:
    return sorted((i.kind, i.detail) for i in store.issues)


def _body(record: dict, name: str) -> dict:
    return record[name]


SCHEMA_250 = {
    **SCHEMA_245,
    "artifact": [
        "id",
        "project_id",
        "session_id",
        "directory",
        "provider",
        "title",
        "entry",
        "url",
        "time_created",
        "time_updated",
        "visibility",
        "destination",
        "manifest",
        "receipt",
    ],
    "codemode_repl_blob": ["hash", "bytes", "data"],
    "codemode_repl_blob_ref": ["session_id", "hash"],
    "codemode_repl_session": [
        "session_id",
        "visible_seq",
        "root_blob",
        "bytes",
        "time_updated",
        "metadata",
    ],
}


def test_known_columns_raise_nothing_and_the_schema_record_is_counted(tmp_path):
    records = [
        oc.session(oc.ROOT, oc.T0),
        oc.envelope(
            "schema", oc.ROOT, oc.T0 + 1, "schema", tables=SCHEMA_245, opencodeVersion="2.4.5"
        ),
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert not store.issues
    assert ("opencode", "schema", "") in {
        (r["agent"], r["record_type"], r["subtype"]) for r in store.rows("record_type_seen")
    }


def test_opencode_250_schema_tables_raise_no_drift(tmp_path):
    records = [
        oc.session(oc.ROOT, oc.T0),
        oc.envelope(
            "schema", oc.ROOT, oc.T0 + 1, "schema", tables=SCHEMA_250, opencodeVersion="2.5.0"
        ),
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert _drift(store) == []


def test_opencode_251_env_secret_table_raises_no_drift(tmp_path):
    columns = [
        "id",
        "name",
        "scope",
        "scope_key",
        "project_id",
        "value",
        "time_created",
        "time_updated",
    ]
    records = [
        oc.session(oc.ROOT, oc.T0),
        oc.envelope(
            "schema",
            oc.ROOT,
            oc.T0 + 1,
            "schema",
            tables={**SCHEMA_250, "env_secret": columns},
            opencodeVersion="2.5.1",
        ),
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert _drift(store) == []


def test_newer_opencode_timeout_column_and_blob_ref_v2_table_raise_no_drift(tmp_path):
    changed = {
        **SCHEMA_250,
        "automation": [*SCHEMA_250["automation"], "timeout"],
        "blob_ref_v2": ["session_id", "message_id", "blob_id", "seq"],
    }
    records = [
        oc.session(oc.ROOT, oc.T0),
        oc.envelope(
            "schema", oc.ROOT, oc.T0 + 1, "schema", tables=changed, opencodeVersion="2.6.4"
        ),
        oc.envelope(
            "automation",
            oc.ROOT,
            oc.T0 + 2,
            "auto_1",
            automation={"id": "auto_1", "session_id": oc.ROOT, "timeout": 60},
        ),
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert _drift(store) == []


def test_opencode_session_asset_table_raises_no_drift(tmp_path):
    columns = [
        "id",
        "session_id",
        "message_id",
        "seq",
        "position",
        "call_id",
        "source",
        "type",
        "mime",
        "name",
        "key",
        "blob_id",
        "path",
        "environment_id",
        "bytes",
        "width",
        "height",
        "duration_ms",
        "text",
        "time_created",
        "time_updated",
    ]
    records = [
        oc.session(oc.ROOT, oc.T0),
        oc.envelope(
            "schema",
            oc.ROOT,
            oc.T0 + 1,
            "schema",
            tables={**SCHEMA_250, "session_asset": columns},
            opencodeVersion="2.6.6",
        ),
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert _drift(store) == []


def test_opencode_270_tool_state_tables_raise_no_drift(tmp_path):
    records = [
        oc.session(oc.ROOT, oc.T0),
        oc.envelope(
            "schema",
            oc.ROOT,
            oc.T0 + 1,
            "schema",
            tables={
                **SCHEMA_250,
                "tool_blob": ["hash", "value"],
                "tool_state": ["session_id", "model", "epoch_start", "baseline", "changes"],
            },
            opencodeVersion="2.7.0",
        ),
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert _drift(store) == []


def test_opencode_session_doorbell_column_raises_no_drift(tmp_path):
    first = oc.session(oc.ROOT, oc.T0)
    first["session"]["doorbell"] = 1
    first["session"]["time_teleported"] = 5
    records = [
        first,
        oc.envelope(
            "schema",
            oc.ROOT,
            oc.T0 + 1,
            "schema",
            tables={**SCHEMA_250, "session_v2": [*SCHEMA_250["session_v2"], "doorbell"]},
            opencodeVersion="9.9",
        ),
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert _drift(store) == [("unknown_field", "column/session_v2.time_teleported")]


def test_unknown_session_column_is_one_issue_per_file_and_column(tmp_path):
    first = oc.session(oc.ROOT, oc.T0)
    first["session"]["time_teleported"] = 5
    second = oc.session(oc.ROOT, oc.T0 + 10)
    second["session"]["time_teleported"] = 6
    second["session"]["share_depth"] = 1
    for batch in (5000, 1):
        store = parse(oc.write(tmp_path / str(batch), oc.ROOT, [first, second]), batch_lines=batch)
        assert _drift(store) == [
            ("unknown_field", "column/session_v2.share_depth"),
            ("unknown_field", "column/session_v2.time_teleported"),
        ], batch


def test_unknown_message_part_job_and_blob_columns(tmp_path):
    msg = oc.assistant(oc.ROOT, "msg_a1", oc.T0 + 1000, [oc.text(0, "hi", oc.T0 + 1000)])
    msg["message"]["new_message_col"] = 1
    msg["parts"][0]["new_part_col"] = 2
    job = oc.envelope(
        "job",
        oc.ROOT,
        oc.T0 + 2000,
        "j:n1",
        job={"notification_id": "n1", "id": "j1", "status": "running", "new_job_col": 3},
    )
    blob = oc.envelope(
        "blob", oc.ROOT, oc.T0 + 3000, "b:h1", hash="h1", mime="text/plain", new_blob_col=4
    )
    store = parse(oc.write(tmp_path, oc.ROOT, [oc.session(oc.ROOT, oc.T0), msg, job, blob]))
    assert _drift(store) == [
        ("unknown_field", "column/blob.new_blob_col"),
        ("unknown_field", "column/job.new_job_col"),
        ("unknown_field", "column/session_message.new_message_col"),
        ("unknown_field", "column/session_part.new_part_col"),
    ]
    assert [m["text"] for m in store.rows("message") if m["message_class"] == "assistant_text"] == [
        "hi"
    ]  # the record still fills its rows


def test_schema_record_flags_new_tables_and_columns_once(tmp_path):
    changed = {
        **SCHEMA_245,
        "telemetry_sink": ["id"],
        "session_v2": [*SCHEMA_245["session_v2"], "time_levitated"],
        "credential": [*SCHEMA_245["credential"], "vault"],
    }
    records = [
        oc.session(oc.ROOT, oc.T0),
        oc.envelope("schema", oc.ROOT, oc.T0 + 1, "schema", tables=changed, opencodeVersion="9.9"),
        oc.envelope("schema", oc.ROOT, oc.T0 + 2, "schema", tables=changed, opencodeVersion="9.9"),
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert _drift(store) == [
        ("unknown_field", "column/credential.vault"),
        ("unknown_field", "column/session_v2.time_levitated"),
        ("unknown_type", "table/telemetry_sink"),
    ]


def test_inbox_blob_v2_and_instruction_entry_records(tmp_path):
    note = base64.b64encode(b"synthetic attachment\n").decode()
    records = [
        oc.session(oc.ROOT, oc.T0),
        oc.envelope(
            "inbox",
            oc.ROOT,
            oc.T0 + 100,
            "ib_1",
            inbox={
                "id": "ib_1",
                "session_id": oc.ROOT,
                "type": "prompt",
                "payload": {"text": "queued while away"},
                "delivery": "immediate",
                "enqueued_seq": 7,
                "time_created": oc.T0 + 100,
                "wake_on_restart": 1,
            },
        ),
        oc.envelope(
            "instruction_entry",
            oc.ROOT,
            oc.T0 + 200,
            f"{oc.ROOT}:agents",
            instruction_entry={
                "session_id": oc.ROOT,
                "key": "agents",
                "value": "Synthetic rules.",
                "removed": 0,
                "time_created": oc.T0 + 200,
                "time_updated": oc.T0 + 200,
            },
        ),
        oc.envelope(
            "blob_v2",
            oc.ROOT,
            oc.T0 + 300,
            "bv_1",
            blob_v2={
                "id": "bv_1",
                "session_id": oc.ROOT,
                "hash": "abc123",
                "mime": "text/plain",
                "bytes": 20,
                "name": "note.txt",
                "data": note,
                "time_created": oc.T0 + 300,
            },
        ),
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert not store.issues
    (event,) = [e for e in store.rows("session_event") if e["kind"] == "inbox"]
    assert event["event_uid"] == "inbox:ib_1"
    assert event["detail"]["type"] == "prompt" and event["detail"]["delivery"] == "immediate"
    (att,) = store.rows("attachment")
    assert (att["mime"], att["size_bytes"], att["text"]) == (
        "text/plain",
        20,
        "synthetic attachment\n",
    )
    assert att["detail"]["name"] == "note.txt"
    seen = {r["record_type"] for r in store.rows("record_type_seen")}
    assert {"inbox", "instruction_entry", "blob_v2"} <= seen


def test_inbox_payload_is_stored_whole_as_content(tmp_path):
    long_text = "".join(
        f"synthetic queued line {n}\n" for n in range(400)
    )  # well over 2,000 characters
    structured = {"text": long_text, "files": [{"name": "note.txt"}]}
    records = [oc.session(oc.ROOT, oc.T0)]
    for iid, payload in (("ib_text", long_text), ("ib_obj", structured)):
        records.append(
            oc.envelope(
                "inbox",
                oc.ROOT,
                oc.T0 + 100,
                iid,
                inbox={
                    "id": iid,
                    "session_id": oc.ROOT,
                    "type": "prompt",
                    "payload": payload,
                    "delivery": "immediate",
                    "enqueued_seq": 3,
                    "time_created": oc.T0 + 100,
                    "wake_on_restart": 0,
                },
            )
        )
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert not store.issues
    inbox = {
        m["event_uid"]: m
        for m in store.rows("message")
        if (m["detail"] or {}).get("source") == "inbox"
    }
    text_row, obj_row = inbox[f"{oc.ROOT}:inbox:ib_text"], inbox[f"{oc.ROOT}:inbox:ib_obj"]
    assert len(long_text) > 2000
    assert text_row["text"] == long_text
    assert json.loads(obj_row["text"]) == structured
    assert {r["message_class"] for r in (text_row, obj_row)} == {"context_injection"}
    assert text_row["detail"] == {"source": "inbox", "type": "prompt", "delivery": "immediate"}
    events = {e["event_uid"]: e for e in store.rows("session_event") if e["kind"] == "inbox"}
    for iid in ("ib_text", "ib_obj"):
        detail = events[f"inbox:{iid}"]["detail"]
        assert "payload" not in detail  # content lives in the message row, not the event
        assert detail["message"] == f"{oc.ROOT}:inbox:{iid}"


def test_instruction_entry_values_are_stored_as_system_prompts(tmp_path):
    removed_rule = "Synthetic rule added then removed.\n" * 80
    records = [oc.session(oc.ROOT, oc.T0)]
    for n, (key, value, removed) in enumerate(
        (("agents", "Synthetic rules.", 0), ("scratch", removed_rule, 1))
    ):
        records.append(
            oc.envelope(
                "instruction_entry",
                oc.ROOT,
                oc.T0 + 200 + n,
                f"{oc.ROOT}:{key}",
                instruction_entry={
                    "session_id": oc.ROOT,
                    "key": key,
                    "value": value,
                    "removed": removed,
                    "time_created": oc.T0 + 200,
                    "time_updated": oc.T0 + 200 + n,
                },
            )
        )
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert not store.issues
    rows = [
        m for m in store.rows("message") if (m["detail"] or {}).get("source") == "instruction_entry"
    ]
    assert sorted(m["text"] for m in rows) == sorted(["Synthetic rules.", removed_rule])
    assert {m["message_class"] for m in rows} == {"system_prompt"}
    by_key = {m["detail"]["key"]: m["detail"] for m in rows}
    assert by_key["scratch"]["removed"] is True and by_key["agents"]["removed"] is False


def test_rewrite_outside_the_retraction_window_does_not_double_rows(tmp_path):
    day = 25 * 3600 * 1000
    first = oc.assistant(
        oc.ROOT,
        "msg_a1",
        oc.T0 + 1000,
        [
            oc.text(0, "answer", oc.T0 + 1000),
            oc.tool(1, "call_one", "shell", oc.T0 + 1000, input={"command": "ls"}, text="x"),
        ],
        tokens=oc.tokens(10, 5),
    )
    later = oc.user(oc.ROOT, "msg_u9", oc.T0 + day, "much later")
    base = [oc.session(oc.ROOT, oc.T0), first, later]
    plain = parse(oc.write(tmp_path / "plain", oc.ROOT, base))
    again = parse(oc.write(tmp_path / "again", oc.ROOT, [*base, first]), batch_lines=2)
    for table in ("message", "llm_call", "tool_call", "tool_io"):
        assert len(again.rows(table)) == len(plain.rows(table)), table


# --- MCP server and tool ----------------------------------------------------------------------

MCP_CALLS = {
    "call_direct_fc": ("firecrawl", "firecrawl_search"),
    "call_direct_ah": ("agent-history", "sql"),
    "call_direct_ha": ("home-assistant", "ha_get_state"),
    "call_direct_longest": ("my_server", "do_thing"),
    "call_direct_after": ("firecrawl", "firecrawl_map"),
    f"{oc.EXEC_MCP}/0": ("firecrawl", "firecrawl_scrape"),
    f"{oc.EXEC_MCP}/4": ("agent-history", "sql"),
    f"{oc.EXEC_MCP}/5": ("home-assistant", "ha_get_state"),
}


def mcp_columns(store: MemStore) -> dict:
    return {
        row["call_uid"]: (row["mcp_server"], row["mcp_tool"])
        for row in store.rows("tool_call")
        if row["mcp_server"] is not None or row["tool_family"] == "mcp"
    }


def test_mcp_calls_record_server_and_tool_from_the_sessions_server_list(tmp_path):
    store = parse(oc.write(tmp_path, oc.MCP_SESSION, oc.mcp_records()))
    assert mcp_columns(store) == MCP_CALLS
    calls = by(store, "tool_call", "call_uid")
    assert all(calls[uid]["tool_family"] == "mcp" for uid in MCP_CALLS)
    # names no known server prefixes, and OpenCode's own Code Mode namespaces, are not MCP
    assert calls["call_plugin"]["tool_family"] == "extension"
    for n in (1, 2, 3):
        assert calls[f"{oc.EXEC_MCP}/{n}"]["mcp_server"] is None
    assert not store.issues


def test_code_mode_inner_calls_are_their_own_rows(tmp_path):
    store = parse(oc.write(tmp_path, oc.MCP_SESSION, oc.mcp_records()))
    calls = by(store, "tool_call", "call_uid")
    io = by(store, "tool_io", "io_uid")
    inner = [f"{oc.EXEC_MCP}/{n}" for n in range(6)]
    assert [calls[uid]["tool_name"] for uid in inner] == [
        "firecrawl.firecrawl_scrape",
        "search",
        "opencode.models",
        "automation.list",
        "agent-history.sql",
        "home-assistant.ha_get_state",
    ]
    assert [calls[uid]["outcome"] for uid in inner] == ["ok", "ok", "ok", "ok", "error", None]
    assert calls[inner[0]]["meta"] == {
        "codemode": True,
        "nested_in": oc.EXEC_MCP,
        "nested_index": 0,
    }
    parent = calls[oc.EXEC_MCP]
    assert (parent["tool_name"], parent["meta"], parent["mcp_server"]) == (
        "execute",
        {"nested_calls": 6},
        None,
    )
    for uid in inner:
        assert calls[uid]["turn_key"] == parent["turn_key"]
        assert calls[uid]["started_at"] == parent["started_at"]
    # the inner input is stored whole, however long; a call recorded without one has none
    stored = json.loads(io[inner[0]]["input_text"])
    assert stored == {"url": "https://example.invalid/", "formats": [oc.LONG_FORMAT]}
    assert io[inner[0]]["call_uid"] == inner[0] and io[inner[2]]["input_text"] is None
    # the execute call keeps its own input and result
    assert json.loads(io[oc.EXEC_MCP]["result_json"])["metadata"]["toolCalls"][0]["tool"] == (
        "firecrawl.firecrawl_scrape"
    )
    assert not any(t["call_uid"].startswith(oc.EXEC_MCP + "/") for t in store.rows("file_touch"))


def test_code_mode_interrupted_inner_call_is_not_ok(tmp_path):
    records = oc.mcp_records()
    stack, found = list(records), []
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            found += [node["toolCalls"]] if "toolCalls" in node else []
            stack += node.values()
        elif isinstance(node, list):
            stack += node
    (inner,) = found
    inner.append({"tool": "search", "status": "interrupted", "input": {"query": "q"}})
    store = parse(oc.write(tmp_path, oc.MCP_SESSION, records))
    calls = by(store, "tool_call", "call_uid")
    got = {
        entry["status"]: tuple(
            calls[f"{oc.EXEC_MCP}/{n}"].get(column)
            for column in ("outcome", "is_error", "interrupted")
        )
        for n, entry in enumerate(inner)
    }
    assert got == {
        "completed": ("ok", False, None),
        "error": ("error", True, None),
        "running": (None, None, None),
        "interrupted": ("interrupted", True, True),
    }
    assert calls[f"{oc.EXEC_MCP}/6"]["ended_at"] == calls[oc.EXEC_MCP]["ended_at"]


def test_mcp_columns_survive_batch_boundaries(tmp_path):
    path = oc.write(tmp_path, oc.MCP_SESSION, oc.mcp_records())
    assert mcp_columns(parse(path, batch_lines=1)) == MCP_CALLS


def test_the_whole_server_list_of_an_instructions_record_is_learned_before_splitting(tmp_path):
    # initial names only the guidance servers (`my`); current adds the Code Mode namespaces
    # (`my_server`). A call waiting for the list must split against both, not the first set alone.
    records = oc.mcp_records()
    for record in records:
        if record["record"] == "instructions":
            record["initial"] = {
                k: v for k, v in record["current"].items() if k == "core/mcp-guidance"
            }
    store = parse(oc.write(tmp_path, oc.MCP_SESSION, records))
    assert mcp_columns(store) == MCP_CALLS


def test_mcp_columns_without_a_server_list_are_left_empty(tmp_path):
    store = parse(oc.write(tmp_path, oc.BARE_SESSION, oc.bare_mcp_records()))
    call = by(store, "tool_call", "call_uid")["call_bare_fc"]
    assert (call["mcp_server"], call["mcp_tool"], call["tool_family"]) == (None, None, "extension")


def test_a_call_retracted_before_the_server_list_arrives_is_not_revived(tmp_path):
    records = oc.mcp_records()
    first = next(
        r for r in records if r["record"] == "message" and r["message"]["id"].endswith("_a1")
    )
    early = oc.assistant(
        oc.MCP_SESSION,
        first["message"]["id"],
        oc.T0 + 20_200,
        [oc.tool(0, "call_gone", "firecrawl_firecrawl_crawl", oc.T0 + 20_200, status="running")],
        finish=None,
        settled=False,
    )
    at = records.index(first)
    store = parse(oc.write(tmp_path, oc.MCP_SESSION, [*records[:at], early, *records[at:]]))
    calls = by(store, "tool_call", "call_uid")
    assert "call_gone" not in calls
    assert mcp_columns(store) == MCP_CALLS


def test_automation_record_emits_session_event_and_checks_column_drift(tmp_path):
    from agent_history import parse_opencode

    assert parse_opencode.PARSER_VERSION == "3"
    records = [
        *oc.root_records()[:1],
        oc.envelope(
            "automation",
            oc.ROOT,
            oc.T0 + 5_000,
            "auto_1",
            automation={
                "id": "auto_1",
                "session_id": oc.ROOT,
                "name": "nightly-check",
                "trigger": {"type": "cron", "expr": "0 5 * * *"},
                "action": "run a huge prompt body that must not live in detail",
                "status": "active",
                "run_count": 4,
                "failures": 1,
                "last_run_at": oc.T0 + 4_000,
                "last_message_id": "msg_a1",
                "last_outcome": "ok",
                "last_output": "x" * 2000,
                "time_created": oc.T0 + 1_000,
                "time_updated": oc.T0 + 5_000,
            },
        ),
        # Unknown column on automation still triggers column drift.
        oc.envelope(
            "automation",
            oc.ROOT,
            oc.T0 + 6_000,
            "auto_2",
            automation={
                "id": "auto_2",
                "session_id": oc.ROOT,
                "name": "drift-check",
                "status": "paused",
                "run_count": 0,
                "future_col": 123,
            },
        ),
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    assert [(i.kind, i.detail) for i in store.issues] == [
        ("unknown_field", "column/automation.future_col")
    ]
    events = sorted(
        [r for r in store.rows("session_event") if r["kind"] == "automation"],
        key=lambda r: r["byte_offset"],
    )
    assert len(events) == 2
    first = events[0]
    assert first["value"] == "active"
    assert first["detail"] == {
        "id": "auto_1",
        "name": "nightly-check",
        "trigger": "cron",
        "status": "active",
        "run_count": 4,
        "failures": 1,
        "last_run_at": oc.T0 + 4_000,
        "last_message_id": "msg_a1",
        "last_outcome": "ok",
    }
    assert "last_output" not in first["detail"] and "action" not in first["detail"]
    assert events[1]["value"] == "paused" and events[1]["detail"]["id"] == "auto_2"


def test_multiple_unknown_columns_and_tables_on_same_line_keep_every_issue(tmp_path):
    changed = {
        **SCHEMA_245,
        "telemetry_sink": ["id"],
        "future_audit": ["id"],
        "session_v2": [*SCHEMA_245["session_v2"], "time_levitated"],
        "credential": [*SCHEMA_245["credential"], "vault"],
    }
    msg = oc.assistant(oc.ROOT, "msg_a1", oc.T0 + 1000, [oc.text(0, "hi", oc.T0 + 1000)])
    msg["message"]["extra_msg_a"] = 1
    msg["message"]["extra_msg_b"] = 2
    msg["parts"][0]["extra_part_a"] = 3
    msg["parts"][0]["extra_part_b"] = 4
    records = [
        oc.session(oc.ROOT, oc.T0),
        oc.envelope("schema", oc.ROOT, oc.T0 + 1, "schema", tables=changed, opencodeVersion="9.9"),
        msg,
    ]
    store = parse(oc.write(tmp_path, oc.ROOT, records))
    expected = [
        ("unknown_field", "column/credential.vault"),
        ("unknown_field", "column/session_message.extra_msg_a"),
        ("unknown_field", "column/session_message.extra_msg_b"),
        ("unknown_field", "column/session_part.extra_part_a"),
        ("unknown_field", "column/session_part.extra_part_b"),
        ("unknown_field", "column/session_v2.time_levitated"),
        ("unknown_type", "table/future_audit"),
        ("unknown_type", "table/telemetry_sink"),
    ]
    assert _drift(store) == expected
    assert sorted((r["kind"], r["detail"]) for r in store.rows("parse_issue")) == expected
    assert {
        i.line_number
        for i in store.issues
        if i.detail is not None
        and i.detail.startswith(("table/", "column/credential.", "column/session_v2."))
    } == {2}
    assert {
        i.line_number
        for i in store.issues
        if i.detail is not None
        and i.detail.startswith(("column/session_message.", "column/session_part."))
    } == {3}

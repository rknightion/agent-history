"""parse_claude against synthetic fixtures (structure mirrors real transcripts, content is invented)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_common import MALFORMED_PEER_ATTRIBUTES

from agent_history import parse_claude
from agent_history.memstore import MemStore, run_file
from agent_history.model import FileContext, LinePos, LlmCallRow, SessionKey
from agent_history.parse_claude import RESPONSE_SEEN_BITS, STATE_KEYS_MAX, ClaudeParser

FIX = Path(__file__).parent / "fixtures" / "claude"
SID = "11111111-1111-4111-8111-111111111111"
PROJ = FIX / "projects" / "-home-tester-repo"
MAIN = PROJ / f"{SID}.jsonl"
SUB = PROJ / SID / "subagents"
MAIN_KEY = SessionKey("claude", SID, "")


def ctx(path: Path, role: str | None = None) -> FileContext:
    base = FIX if path.is_relative_to(FIX) else FIX.parent / "claude_v4"
    rel = path.relative_to(base).as_posix()
    if role is None:
        parts = rel.split("/")
        role = "main"
        if "subagents" in parts:
            role = ("workflow_journal" if parts[-1] == "journal.jsonl"
                    else "workflow_agent" if "workflows" in parts else "subagent")
    return FileContext(path=str(path), rel_path=f"claude-test/{rel}", namespace="claude-test",
                       agent="claude", profile="test", machine=None, file_role=role)


def load(*paths: Path, batch_lines: int = 5000) -> MemStore:
    store = MemStore()
    for p in paths:
        run_file(ClaudeParser, ctx(p), store, batch_lines=batch_lines)
    return store


def by(store: MemStore, table: str, **match):
    return [r for r in store.rows(table) if all(r.get(k) == v for k, v in match.items())]


def one(store: MemStore, table: str, **match):
    rows = by(store, table, **match)
    assert len(rows) == 1, (table, match, len(rows))
    return rows[0]


@pytest.mark.parametrize("safety", [0, 1])
@pytest.mark.parametrize("batch", [1, 3])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("unicode_attributes", [False, True])
def test_legacy_peer_envelope_lossless_public_boundary(tmp_path, safety, batch, mixed, unicode_attributes):
    from test_common import assert_legacy_peer_rows, legacy_peer_envelope

    envelope = legacy_peer_envelope(safety, batch)
    if unicode_attributes:
        for n in range(batch):
            envelope = envelope.replace(
                f'teammate_id="synthetic-peer-{n}" color="blue" summary="Synthetic update"',
                f"summary=\"teammate_id='decoy'\" color='blue' teammate_id='synthetic-\u00e9\U0001f680-{n}'")
    text = " \n" + envelope + ("\n\nHuman follow-up: keep my request.\n " if mixed else "\n ")
    # Mirrors historical user-record metadata; no origin/promptSource/isMeta is invented.
    record = {"type": "user", "sessionId": SID, "uuid": "synthetic-peer-event",
              "timestamp": "2026-10-01T10:00:00Z", "isSidechain": False,
              "userType": "external", "entrypoint": "cli",
              "message": {"role": "user", "content": [{"type": "text", "text": text}]}}
    path = tmp_path / "peer.jsonl"
    path.write_text(json.dumps(record) + "\n")
    store = MemStore()
    run_file(ClaudeParser, FileContext(str(path), "claude-test/projects/peer.jsonl", "claude-test",
                                      "claude", "test", None, "main"), store, batch_lines=1)
    human = " \n\n\nHuman follow-up: keep my request.\n " if mixed else ""
    assert_legacy_peer_rows(store, "claude", text, human)
    peer = one(store, "message", message_class="agent_message")
    assert peer["event_uid"] == ("synthetic-peer-event:injection:0" if mixed else "synthetic-peer-event")
    assert (one(store, "session")["first_human_at"] is not None) == mixed


@pytest.mark.parametrize("case", ["fenced", "quoted", "mention", "incomplete", "unknown-safety", "origin", "typed"])
def test_legacy_peer_counterexamples_stay_human(tmp_path, case):
    from test_common import legacy_peer_envelope

    text = legacy_peer_envelope()
    if case == "fenced":
        text = "```text\n" + text + "\n```"
    elif case == "quoted":
        text = "\n".join("> " + line for line in text.splitlines())
    elif case == "mention":
        text = "Discuss permission laundering and Another Claude session sent a message: as literal words."
    elif case == "incomplete":
        text = text.replace("</teammate-message>", "")
    elif case == "unknown-safety":
        text = text[:text.index("\n\nThis came")] + "\n\nHuman discussion of permission laundering."
    record = {"type": "user", "sessionId": SID, "uuid": "synthetic-human-event",
              "timestamp": "2026-10-01T10:00:00Z", "message": {"role": "user", "content": text}}
    if case == "origin":
        record["origin"] = {"kind": "human"}
    elif case == "typed":
        record["promptSource"] = "typed"
    path = tmp_path / "human.jsonl"
    path.write_text(json.dumps(record) + "\n")
    store = MemStore()
    run_file(ClaudeParser, FileContext(str(path), "claude-test/projects/human.jsonl", "claude-test",
                                      "claude", "test", None, "main"), store, batch_lines=1)
    assert [(m["message_class"], m["text"]) for m in store.rows("message")] == [("human_prompt", text)]


@pytest.mark.parametrize("attributes", MALFORMED_PEER_ATTRIBUTES)
def test_legacy_peer_malformed_direct_id_stays_human_public_boundary(tmp_path, attributes):
    from test_common import legacy_peer_envelope

    text = legacy_peer_envelope().replace(
        'teammate_id="synthetic-peer-0" color="blue" summary="Synthetic update"', attributes)
    text = "Human example: caf\u00e9 \U0001f680.\n" + text + "\nHuman follow-up."
    record = {"type": "user", "sessionId": SID, "uuid": "synthetic-id-boundary",
              "timestamp": "2026-10-01T10:00:00Z", "message": {"role": "user", "content": text}}
    path = tmp_path / "id-boundary.jsonl"
    path.write_text(json.dumps(record) + "\n")
    store = MemStore()
    run_file(ClaudeParser, FileContext(str(path), "claude-test/projects/id-boundary.jsonl", "claude-test",
                                      "claude", "test", None, "main"), store, batch_lines=1)
    message = one(store, "message")
    assert (message["message_class"], message["text"], message["event_uid"], message["agent"]) == (
        "human_prompt", text, "synthetic-id-boundary", "claude")
    assert message["session"].agent == "claude"
    assert message["prompt_origin"] == "typed"


@pytest.fixture(scope="module")
def main_store() -> MemStore:
    return load(MAIN)


@pytest.mark.parametrize(
    "tag,cls",
    [
        ("system-reminder", "system_reminder"),
        ("local-command-caveat", "system_reminder"),
        ("environment_context", "context_injection"),
        ("hook_prompt", "hook_output"),
        ("skill", "skill_body"),
    ],
)
@pytest.mark.parametrize("mixed", [False, True])
def test_user_injections_are_not_human_prompts(tmp_path, tag, cls, mixed):
    block = f"<{tag}>syntheticboundaryneedle</{tag}>"
    text = f"Human request before.\n{block}\nHuman request after." if mixed else block
    record = {
        "type": "user",
        "sessionId": SID,
        "uuid": "boundary",
        "timestamp": "2026-10-01T10:00:00Z",
        "origin": {"kind": "human"},
        "message": {"role": "user", "content": text},
    }
    path = tmp_path / "boundary.jsonl"
    path.write_text(json.dumps(record) + "\n")
    store = MemStore()
    run_file(
        ClaudeParser,
        FileContext(str(path), "claude-test/projects/boundary.jsonl", "claude-test", "claude", "test", None, "main"),
        store,
        batch_lines=1,
    )
    prompts = by(store, "message", message_class="human_prompt")
    assert len(prompts) == int(mixed)
    if mixed:
        assert prompts[0]["text"] == "Human request before.\n\nHuman request after."
        assert prompts[0]["event_uid"] == "boundary"
    assert not any("syntheticboundaryneedle" in m["text"] for m in prompts)
    injected = one(store, "message", message_class=cls)
    assert injected["text"] == block
    assert injected["detail"]["source"] == tag
    session = one(store, "session")
    assert (session["first_human_at"] is not None) == mixed



@pytest.mark.parametrize(
    "text",
    [
        "Explain <system-reminder>literal markup</system-reminder> please.",
        "```xml\n<system-reminder>literal markup</system-reminder>\n```",
        "~~~xml\n<system-reminder>literal markup</system-reminder>\n~~~",
        "> <system-reminder>quoted markup</system-reminder>",
        "<example>ordinary XML</example>",
        "<system-reminder>incomplete markup",
    ],
)
def test_injection_splitter_does_not_guess_human_markup(text):
    from agent_history.common import split_prompt_injections

    assert split_prompt_injections(text) == (text, [])



def test_injection_splitter_balances_nested_blocks_and_preserves_every_character():
    from agent_history.common import split_prompt_injections

    blocks = [
        "<system-reminder>outer <system-reminder>inner</system-reminder> end</system-reminder>",
        "<environment_context>synthetic environment</environment_context>",
    ]
    text = "Human before.\n" + "\n".join(blocks) + "\nHuman after."
    human, injected = split_prompt_injections(text)
    assert human == "Human before.\n\n\nHuman after."
    assert [b[2] for b in injected] == blocks
    # Reconstruct exact original text using recorded character offsets and the human remainder.
    restored, pos = "", 0
    for _, _, body, start, stop in injected:
        gap = start - pos
        restored += human[:gap] + body
        human = human[gap:]
        pos = stop
    assert restored + human == text
    whitespace = " \n" + "\n \n".join(blocks) + "\n "
    human, injected = split_prompt_injections(whitespace)
    assert human == ""
    assert "".join(b[2] for b in injected) == whitespace



@pytest.mark.parametrize("agent", ["claude", "codex", "pi"])
@pytest.mark.parametrize("fence", ["```", "~~~", ">"])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("case", ["fenced_closer", "fenced_opener", "incomplete"])
def test_fenced_matching_tags_do_not_change_prompt_boundaries(tmp_path, agent, fence, mixed, case):
    from agent_history.common import split_prompt_injections
    from agent_history.parse_codex import CodexParser
    from agent_history.parse_pi import PiParser

    literal = "<system-reminder>literal example" if case == "fenced_opener" else "</system-reminder>"
    if fence == ">":
        block = f"<system-reminder>Boundary start\n> {literal}"
    else:
        block = f"<system-reminder>Boundary start\n{fence}xml\n{literal}\n{fence}"
    if case != "incomplete":
        block += "\nsyntheticinjectedtail\n</system-reminder>"
    text = f"Human before.\n{block}\nHuman after." if mixed else block
    expected_human = text if case == "incomplete" else "Human before.\n\nHuman after." if mixed else ""
    human, injected = split_prompt_injections(text)
    assert human == expected_human
    if case == "incomplete":
        assert injected == []
    else:
        start = text.index("<system-reminder>")
        assert injected == [("system_reminder", "system-reminder", block, start, start + len(block))]
        assert text[:start] + injected[0][2] + text[start + len(block):] == text

    at = "2026-10-01T10:00:00Z"
    records = {
        "claude": [{
            "type": "user", "sessionId": SID, "uuid": "boundary", "timestamp": at,
            "message": {"role": "user", "content": text},
        }],
        "codex": [
            {"type": "session_meta", "ordinal": 1, "timestamp": at,
             "payload": {"id": SID, "source": "cli", "cli_version": "0.145.0"}},
            {"type": "event_msg", "ordinal": 2, "timestamp": at,
             "payload": {"type": "user_message", "message": text}},
        ],
        "pi": [
            {"type": "session", "id": SID, "version": 3, "timestamp": at, "cwd": "/tmp/synthetic"},
            {"type": "message", "id": "boundary", "timestamp": at,
             "message": {"role": "user", "content": [{"type": "text", "text": text}]}},
        ],
    }
    path = tmp_path / "boundary.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records[agent]))
    store = MemStore()
    parser = {"claude": ClaudeParser, "codex": CodexParser, "pi": PiParser}[agent]
    run_file(parser, FileContext(str(path), f"{agent}-test/sessions/boundary.jsonl",
                                f"{agent}-test", agent, "test", None, "main"), store, batch_lines=1)
    prompts = by(store, "message", message_class="human_prompt")
    assert [row["text"] for row in prompts] == ([expected_human] if expected_human else [])
    original_uid = {"claude": "boundary", "codex": f"{SID}:2", "pi": f"{SID}:boundary"}[agent]
    if prompts:
        assert prompts[0]["event_uid"] == original_uid
    wrappers = by(store, "message", message_class="system_reminder")
    assert [row["text"] for row in wrappers] == ([] if case == "incomplete" else [block])
    if wrappers:
        assert wrappers[0]["detail"]["source"] == "system-reminder"
        start = text.index("<system-reminder>")
        assert (wrappers[0]["detail"]["text_start"], wrappers[0]["detail"]["text_end"]) == (start, start + len(block))
        if not prompts:
            assert wrappers[0]["event_uid"] == original_uid



def test_injected_harness_text_is_searchable_only_outside_human_class_pg(tmp_path):
    import os

    dsn = os.environ.get("AGENT_HISTORY_TEST_DSN", "")
    if not dsn or "agent_history_test" not in dsn:
        pytest.skip("AGENT_HISTORY_TEST_DSN (a *_test database) not set")
    pytest.importorskip("psycopg")
    from agent_history import load as loader

    at = "2026-10-01T10:00:00Z"
    block = "<system-reminder>syntheticboundaryneedle</system-reminder>"
    texts = [f"synthetichumanneedle before.\n{block}\nHuman after.", block]
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    records = {
        "claude": [
            {
                "type": "user",
                "sessionId": SID,
                "uuid": f"boundary-{n}",
                "timestamp": at,
                "message": {"role": "user", "content": text},
            }
            for n, text in enumerate(texts)
        ],
        "codex": [
            {
                "type": "session_meta",
                "timestamp": at,
                "payload": {"id": SID, "source": "cli", "cli_version": "0.145.0"},
            },
            *[
                {"type": "event_msg", "timestamp": at, "payload": {"type": "user_message", "message": text}}
                for text in texts
            ],
        ],
        "pi": [
            {"type": "session", "id": SID, "version": 3, "timestamp": at, "cwd": "/tmp/synthetic"},
            *[
                {
                    "type": "message",
                    "id": f"boundary-{n}",
                    "timestamp": at,
                    "message": {"role": "user", "content": [{"type": "text", "text": text}]},
                }
                for n, text in enumerate(texts)
            ],
        ],
    }
    paths = {
        "claude": hot / "claude-local" / "projects" / "-synthetic-" / f"{SID}.jsonl",
        "codex": hot / "codex-local" / "sessions" / f"rollout-2026-10-01T10-00-00-{SID}.jsonl",
        "pi": hot / "pi-local" / "sessions" / "-synthetic-" / f"2026-10-01T10-00-00-000Z_{SID}.jsonl",
    }
    for agent, path in paths.items():
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records[agent]))
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    with loader.connect(dsn) as conn:
        loader.apply_schema(conn, force=True)
        conn.execute("TRUNCATE " + ", ".join(f"ah.{t}" for t in loader.DATA_TABLES) + " RESTART IDENTITY CASCADE")
        conn.commit()
        stats = loader.refresh(conn, hot, cold, log=lambda *_: None)
        assert stats.errors == 0 and stats.files_parsed == 3
        loader.create_post_load_indexes(conn)  # the search below needs the BM25 index; do not rely on another file
        assert conn.execute(
            "SELECT agent, count(*) FROM ah.message WHERE message_class='human_prompt' GROUP BY agent ORDER BY agent"
        ).fetchall() == [("claude", 1), ("codex", 1), ("pi", 1)]
        assert conn.execute("SELECT DISTINCT text FROM ah.message WHERE message_class='human_prompt'").fetchall() == [
            ("synthetichumanneedle before.\n\nHuman after.",)
        ]
        query = "SELECT agent, message_class FROM ah.search(%s, NULL, NULL, 20, 'any', %s) ORDER BY 1, 2"
        assert conn.execute(query, ("syntheticboundaryneedle", ["human_prompt", "queued_prompt"])).fetchall() == []
        assert conn.execute(query, ("syntheticboundaryneedle", ["system_reminder"])).fetchall() == [
            (agent, "system_reminder") for agent in ("claude", "codex", "pi") for _ in range(2)
        ]
        assert conn.execute(query, ("synthetichumanneedle", ["human_prompt"])).fetchall() == [
            (agent, "human_prompt") for agent in ("claude", "codex", "pi")
        ]
        # The persisted rows and search stay the same on the normal no-op refresh path.
        again = loader.refresh(conn, hot, cold, log=lambda *_: None)
        assert again.errors == 0 and again.files_parsed == 0
        assert conn.execute("SELECT count(*) FROM ah.message").fetchone() == (9,)



TELEMETRY = FIX / "telemetry.jsonl"


def _telemetry_records():
    return [json.loads(line) for line in TELEMETRY.read_text().splitlines()]


def _load_telemetry_records(tmp_path, records):
    path = tmp_path / "telemetry.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    context = FileContext(str(path), "claude-test/telemetry.jsonl", "claude-test", "claude", "test", None, "main")
    store = MemStore()
    run_file(ClaudeParser, context, store, batch_lines=1)
    return store


@pytest.mark.parametrize("batch", [1, 2, 5000])
def test_telemetry_streaming_response_and_parallel_causal_parent(batch):
    store = load(TELEMETRY, batch_lines=batch)
    stream = one(store, "llm_call", response_id="stream-response")
    assert (stream["duration_ms"], stream["latency_basis"]) == (2005, "claude_parent_to_last_line")
    assert stream["line_count"] == 2 and stream["output"] == 20
    assert stream["stop_reason"] == "tool_use" and stream["turn_key"] == "telemetry-turn"
    reply = one(store, "llm_call", response_id="reply-response")
    # The referenced result A, not the later result B or unrelated attachment, starts this call.
    assert (reply["duration_ms"], reply["latency_basis"]) == (8000, "claude_parent_to_last_line")
    assert len(store.rows("llm_call")) == 2
    for call_uid in ("parallel-a", "parallel-b"):
        assert one(store, "tool_call", call_uid=call_uid)["outcome"] == "ok"
    assert one(store, "message", event_uid="thinking-line:think:0")["text"] == "Synthetic reasoning retained in full."
    assert one(store, "message", event_uid="text-line")["text"] == "Synthetic answer retained in full."
    assert one(store, "tool_io", io_uid="parallel-a")["output_text"] == "Synthetic result A retained in full."
    assert one(store, "turn")["origin"] == "human"  # turnOrigin does not reclassify the prompt.


@pytest.mark.parametrize("batch", [1, 5000])
@pytest.mark.parametrize("content", [[], "", None])
def test_telemetry_empty_final_assistant_line_is_an_endpoint(tmp_path, batch, content):
    records = _telemetry_records()[:3]
    records[-1]["message"]["content"] = content
    records[-1]["thinkingDurationMs"] = 1600
    path = tmp_path / "telemetry.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    context = FileContext(str(path), "claude-test/telemetry.jsonl", "claude-test", "claude", "test", None, "main")
    store = MemStore()
    run_file(ClaudeParser, context, store, batch_lines=batch)
    call = one(store, "llm_call")
    assert (call["duration_ms"], call["latency_basis"]) == (2005, "claude_parent_to_last_line")
    assert call["line_count"] == 2 and call["output"] == 20 and call["stop_reason"] == "tool_use"
    assert call["thinking_ms"] == 1600 and call["advisor_model"] == "synthetic-advisor-latest"
    assert len(store.rows("message")) == 2  # Original prompt and reasoning, no invented answer.
    assert one(store, "message", event_uid="thinking-line:think:0")["text"] == "Synthetic reasoning retained in full."
    assert not store.rows("tool_call")


@pytest.mark.parametrize("batch", [1, 5000])
@pytest.mark.parametrize("gap", [STATE_KEYS_MAX, 4 * STATE_KEYS_MAX])
def test_telemetry_evicted_streaming_parent_never_rebases_on_resume(tmp_path, batch, gap):
    records = _telemetry_records()[:2]
    for index in range(gap):
        records.append({"type": "assistant", "sessionId": "telemetry", "uuid": f"unrelated-line-{index}",
                        "parentUuid": "prompt", "timestamp": "2026-10-01T10:00:10Z",
                        "message": {"id": f"unrelated-response-{index}", "model": "synthetic-model",
                                    "content": [{"type": "text", "text": "Synthetic unrelated response."}]}})
    final = _telemetry_records()[2]
    final["timestamp"] = "2026-10-01T10:00:20Z"
    final["thinkingDurationMs"] = 1600
    records.append(final)
    path = tmp_path / "telemetry.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    context = FileContext(str(path), "claude-test/telemetry.jsonl", "claude-test", "claude", "test", None, "main")
    cut = len(records) - 1
    store = MemStore()
    offset, state = run_file(ClaudeParser, context, store, batch_lines=batch, stop_after_lines=cut)
    state = json.loads(json.dumps(state))
    assert "stream-response" not in state["response_parents"]
    assert "stream-response" not in state["msg_lines"]
    assert len(state["response_parents"]) <= STATE_KEYS_MAX
    assert len(state["record_ts"]) <= 4 * STATE_KEYS_MAX
    assert len(state["response_seen"]) <= RESPONSE_SEEN_BITS // 4
    assert "Synthetic" not in json.dumps(state)
    # Inspect the emitted observation as well as MemStore's NULL-preserving merge.
    parser = ClaudeParser(context, json.loads(json.dumps(state)))
    row = next(row for row in parser.line(final, LinePos(offset, 1, cut + 1)) if isinstance(row, LlmCallRow))
    assert row.duration_ms is None and row.latency_basis is None
    run_file(ClaudeParser, context, store, batch_lines=batch, start=offset, state=state, line_base=cut)
    call = one(store, "llm_call", response_id="stream-response")
    assert (call["duration_ms"], call["latency_basis"]) == (2000, "claude_parent_to_last_line")
    assert call["thinking_ms"] == 1600 and call["advisor_model"] == "synthetic-advisor-latest"
    assert len(store.rows("llm_call")) == gap + 1
    assert _comparable(store) == _comparable(_load_telemetry_records(tmp_path, records))


def test_telemetry_retained_lineage_survives_identity_filter_collisions():
    store = MemStore()
    _, state = run_file(ClaudeParser, ctx(TELEMETRY), store, stop_after_lines=2)
    # A saturated identity filter is conservative only for uncached response identities.
    state["response_seen"] = "f" * (RESPONSE_SEEN_BITS // 4)
    parser = ClaudeParser(ctx(TELEMETRY), state)
    final = _telemetry_records()[2]
    final["timestamp"] = "2026-10-01T10:00:20Z"
    row = next(row for row in parser.line(final, LinePos(0, 1, 3)) if isinstance(row, LlmCallRow))
    assert row.duration_ms == 20000 and row.latency_basis == "claude_parent_to_last_line"
    unseen = json.loads(json.dumps(final))
    unseen["message"]["id"] = "synthetic-filter-collision"
    row = next(row for row in parser.line(unseen, LinePos(0, 1, 4)) if isinstance(row, LlmCallRow))
    assert row.duration_ms is None and row.latency_basis is None


def test_telemetry_old_snapshot_keeps_known_lineage_without_guessing_lost_history():
    store = MemStore()
    _, state = run_file(ClaudeParser, ctx(TELEMETRY), store, stop_after_lines=2)
    state.pop("response_seen")
    parser = ClaudeParser(ctx(TELEMETRY), json.loads(json.dumps(state)))
    final = _telemetry_records()[2]
    row = next(row for row in parser.line(final, LinePos(0, 1, 3)) if isinstance(row, LlmCallRow))
    assert row.duration_ms == 2005
    state["response_parents"].clear()
    state["msg_lines"].clear()
    parser = ClaudeParser(ctx(TELEMETRY), state)
    row = next(row for row in parser.line(final, LinePos(0, 1, 3)) if isinstance(row, LlmCallRow))
    assert row.duration_ms is None and row.latency_basis is None


def test_telemetry_selected_fields_and_known_zero_false_empty():
    store = load(TELEMETRY, batch_lines=1)
    stream = one(store, "llm_call", response_id="stream-response")
    assert stream["thinking_ms"] == 1500  # MAX, not the final line's 1000.
    assert (stream["cache_miss_type"], stream["cache_missed_tokens"]) == ("messages_changed", 3_000_000_000)
    assert stream["input_transform_types"] == ["thinking_dropped", "synthetic_transform"]
    assert stream["advisor_model"] == "synthetic-advisor-latest"
    assert stream["inference_geo"] == "synthetic-region-latest" and stream["iterations"] == 0
    reply = one(store, "llm_call", response_id="reply-response")
    assert reply["thinking_ms"] == 0 and reply["cache_missed_tokens"] == 0
    assert reply["input_transform_types"] == [] and reply["iterations"] == 2
    turn = one(store, "turn")
    assert (turn["origin_hint"], turn["prompt_index"], turn["turn_index"]) == ("sdk", 0, 2)
    assert (turn["pending_bg_agents"], turn["pending_workflows"]) == (0, 2)
    assert turn["duration_ms"] == 13000 and turn["status"] == "complete"
    assert one(store, "cost_state")["has_unknown_model_cost"] is False


@pytest.mark.parametrize("cut", [1, 2, 3, 4, 6, 7])
def test_telemetry_incremental_json_state_and_content_free(cut):
    store = MemStore()
    offset, state = run_file(ClaudeParser, ctx(TELEMETRY), store, stop_after_lines=cut)
    state = json.loads(json.dumps(state))
    assert "retained in full" not in json.dumps(state)
    assert "transformation body" not in json.dumps(state)
    run_file(ClaudeParser, ctx(TELEMETRY), store, start=offset, state=state, line_base=cut, batch_lines=1)
    assert _comparable(store) == _comparable(load(TELEMETRY))


@pytest.mark.parametrize("case", ["missing_parent", "unknown_parent", "missing_start", "invalid_start",
                                  "missing_end", "invalid_end", "negative", "ambiguous_parent", "missing_id"])
def test_telemetry_duration_requires_independent_authoritative_endpoints(tmp_path, case):
    records = _telemetry_records()[:2]
    parent, assistant = records
    if case == "missing_parent":
        del assistant["parentUuid"]
    elif case == "unknown_parent":
        assistant["parentUuid"] = "unseen-record"
    elif case == "missing_start":
        del parent["timestamp"]
    elif case == "invalid_start":
        parent["timestamp"] = "invalid"
    elif case == "missing_end":
        del assistant["timestamp"]
    elif case == "invalid_end":
        assistant["timestamp"] = "invalid"
    elif case == "negative":
        assistant["timestamp"] = "2026-10-01T09:59:59Z"
    elif case == "ambiguous_parent":
        duplicate = dict(parent, timestamp="2026-10-01T10:00:01Z")
        records.insert(1, duplicate)
    elif case == "missing_id":
        del assistant["message"]["id"]
    call = one(_load_telemetry_records(tmp_path, records), "llm_call")
    assert call["duration_ms"] is None and call["latency_basis"] is None
    assert call["thinking_ms"] == 1500  # Neither timing is substituted for the other.


@pytest.mark.parametrize("value", [None, True, False, -1, 1.5, "12", {}, []])
def test_telemetry_invalid_measurements_are_independently_null(tmp_path, value):
    records = _telemetry_records()
    for record in records:
        if record["type"] == "assistant":
            record["thinkingDurationMs"] = value
            message = record["message"]
            message["usage"]["iterations"] = value
            message["usage"]["inference_geo"] = 12
            message["diagnostics"] = {"cache_miss_reason": {"type": "synthetic-miss", "cache_missed_input_tokens": value}}
            record["advisorModel"] = 12
            message["input_transformations"] = [{"type": "valid"}, {"type": 12}]
        elif record["type"] == "user":
            record["turnPosition"] = {"promptIndex": value, "turnIndex": 0}
        elif record["type"] == "system":
            record["pendingBackgroundAgentCount"] = value
            record["pendingWorkflowCount"] = 0
        elif record["type"] == "cost-state":
            record["hasUnknownModelCost"] = "false"
    store = _load_telemetry_records(tmp_path, records)
    for call in store.rows("llm_call"):
        assert call["thinking_ms"] is None and call["cache_missed_tokens"] is None
        assert call["cache_miss_type"] == "synthetic-miss"
        assert call["advisor_model"] is None and call["inference_geo"] is None
        assert call["input_transform_types"] is None
        assert call["iterations"] == (0 if value == [] else None)
        assert call["duration_ms"] is not None
    turn = one(store, "turn")
    assert turn["prompt_index"] is None and turn["turn_index"] == 0
    assert turn["pending_bg_agents"] is None and turn["pending_workflows"] == 0
    assert one(store, "cost_state")["has_unknown_model_cost"] is None


def test_telemetry_absent_source_fields_never_inferred(main_store, tmp_path):
    fields = ("thinking_ms", "cache_miss_type", "cache_missed_tokens", "input_transform_types",
              "advisor_model", "inference_geo", "iterations")
    assert all(call[field] is None for call in main_store.rows("llm_call") for field in fields)
    fields = ("origin_hint", "prompt_index", "turn_index", "pending_bg_agents", "pending_workflows")
    assert all(turn[field] is None for turn in main_store.rows("turn") for field in fields)
    records = _telemetry_records()
    for record in records:
        record.pop("thinkingDurationMs", None)
        record.pop("advisorModel", None)
        record.pop("turnOrigin", None)
        record.pop("turnPosition", None)
        record.pop("pendingBackgroundAgentCount", None)
        record.pop("pendingWorkflowCount", None)
        record.pop("hasUnknownModelCost", None)
        message = record.get("message", {})
        message.pop("diagnostics", None)
        message.pop("input_transformations", None)
        message.get("usage", {}).pop("inference_geo", None)
        message.get("usage", {}).pop("iterations", None)
    absent = _load_telemetry_records(tmp_path, records)
    assert one(absent, "cost_state")["has_unknown_model_cost"] is None
    for call in absent.rows("llm_call"):
        assert all(call[field] is None for field in ("thinking_ms", "cache_miss_type", "cache_missed_tokens",
                                                     "input_transform_types", "advisor_model", "inference_geo", "iterations"))
    turn = one(absent, "turn")
    assert all(turn[field] is None for field in fields)


def test_telemetry_latest_nonnull_enrichment_keeps_immutable_content(tmp_path):
    records = _telemetry_records()[:2]
    last = json.loads(json.dumps(records[1]))
    last.update(uuid="enriched-line", parentUuid="thinking-line", timestamp="2026-10-01T10:00:02.001Z",
                thinkingDurationMs=0, advisorModel="synthetic-latest")
    message = last["message"]
    message["usage"].update(inference_geo="synthetic-latest", iterations=[])
    message["diagnostics"]["cache_miss_reason"].update(type="synthetic-latest", cache_missed_input_tokens=0)
    message["input_transformations"] = []
    empty = json.loads(json.dumps(last))
    empty.update(uuid="absent-line", parentUuid="enriched-line", timestamp="2026-10-01T10:00:02.002Z")
    empty.pop("thinkingDurationMs")
    empty.pop("advisorModel")
    for field in ("usage", "diagnostics", "input_transformations"):
        empty["message"].pop(field)
    records.extend([last, empty])
    store = _load_telemetry_records(tmp_path, records)
    call = one(store, "llm_call")
    assert (call["duration_ms"], call["thinking_ms"]) == (2002, 1500)
    assert (call["cache_miss_type"], call["cache_missed_tokens"]) == ("synthetic-latest", 0)
    assert call["input_transform_types"] == [] and call["iterations"] == 0
    assert call["advisor_model"] == call["inference_geo"] == "synthetic-latest"

    # Replay the exact file offset: cost totals and message content keep their old immutability,
    # but explicit false/zero turn telemetry can enrich the new seam alone.
    path = tmp_path / "telemetry.jsonl"
    context = FileContext(str(path), "claude-test/telemetry.jsonl", "claude-test", "claude", "test", None, "main")
    first = _telemetry_records()
    first[0]["turnPosition"] = {"promptIndex": 4, "turnIndex": 5}
    first[-1]["hasUnknownModelCost"] = True
    first[-1]["totalCostUSD"] = 7
    path.write_text("".join(json.dumps(record) + "\n" for record in first))
    replay = MemStore()
    run_file(ClaudeParser, context, replay)
    # Keep preceding bytes identical so the cost-state natural key stays the same.
    first[-1]["hasUnknownModelCost"] = False
    first[-1]["totalCostUSD"] = 9
    path.write_text("".join(json.dumps(record) + "\n" for record in first))
    run_file(ClaudeParser, context, replay)
    assert one(replay, "cost_state")["has_unknown_model_cost"] is False
    assert one(replay, "cost_state")["total_cost_usd"] == 7
    first[0]["message"]["content"] = "Synthetic replacement that must not overwrite content."
    first[0]["turnPosition"] = {"promptIndex": 0, "turnIndex": 0}
    first[0]["turnOrigin"] = "peer"
    path.write_text(json.dumps(first[0]) + "\n")
    run_file(ClaudeParser, context, replay)
    turn = one(replay, "turn")
    assert (turn["origin_hint"], turn["prompt_index"], turn["turn_index"]) == ("peer", 0, 0)
    assert turn["origin"] == "human"
    assert one(replay, "message", event_uid="prompt")["text"] == "Synthetic telemetry request."


@pytest.mark.parametrize("value", [2**31, 2**63])
def test_telemetry_integer_overflow_is_null_not_a_loader_error(tmp_path, value):
    records = _telemetry_records()[:2]
    records[0]["turnPosition"] = {"promptIndex": value, "turnIndex": 0}
    records[1]["thinkingDurationMs"] = value
    records[1]["message"]["diagnostics"]["cache_miss_reason"]["cache_missed_input_tokens"] = value
    store = _load_telemetry_records(tmp_path, records)
    assert one(store, "turn")["prompt_index"] is None
    call = one(store, "llm_call")
    assert call["thinking_ms"] is None
    assert call["cache_missed_tokens"] == (value if value < 2**63 else None)


def test_telemetry_identical_parent_replay_is_not_ambiguous(tmp_path):
    records = _telemetry_records()[:2]
    records.insert(1, dict(records[0]))
    call = one(_load_telemetry_records(tmp_path, records), "llm_call")
    assert call["duration_ms"] == 2000


def test_multi_line_message_usage_merges_to_last_line(main_store):
    call = one(main_store, "llm_call", response_id="msg_1")
    assert call["output"] == 40            # MAX over the three content-block lines
    assert call["line_count"] == 3
    assert call["input_uncached"] == 10 and call["cache_read"] == 100
    assert call["cache_write_5m"] == 50 and call["cache_write_1h"] == 0
    assert call["reasoning"] == 5
    assert call["stop_reason"] == "tool_use"
    assert call["turn_key"] == "p1"


def test_tool_only_response_has_usage(main_store):
    call = one(main_store, "llm_call", response_id="msg_2")
    assert call["output"] == 60 and call["cache_read"] == 200
    assert call["line_count"] == 2
    # no assistant_text message for a tool-only response
    assert not [m for m in main_store.rows("message") if m["event_uid"] in ("u-007", "u-008")]


def test_web_search_and_api_error_rows(main_store):
    assert one(main_store, "llm_call", response_id="msg_9")["web_search_requests"] == 1
    err = one(main_store, "llm_call", response_id="msg_synth")
    assert err["is_api_error"] and err["error_kind"] == "rate_limit"
    assert err["api_error_status"] == 429 and err["model"] == "<synthetic>"
    rl = one(main_store, "rate_limit_sample", window_kind="claude_five_hour")
    assert rl["reached_type"] == "rejected" and rl["resets_at"] is not None
    assert by(main_store, "session_event", kind="api_error")


def test_tool_results_match_with_outcomes(main_store):
    calls = {r["call_uid"]: r for r in main_store.rows("tool_call")}
    assert calls["toolu_b1"]["outcome"] == "ok" and calls["toolu_b1"]["exit_code"] == 0
    assert calls["toolu_b1"]["meta"] == {"caller": "direct", "cmd_verb": "git"}
    assert calls["toolu_b1"]["duration_ms"] == 1000
    assert calls["toolu_r1"]["outcome"] == "ok" and calls["toolu_r1"]["tool_name"] == "Read"
    assert calls["toolu_b2"]["outcome"] == "error" and calls["toolu_b2"]["exit_code"] == 1
    assert calls["toolu_e1"]["outcome"] == "denied"
    assert calls["toolu_e1"]["denial_kind"] == "permission-rule"
    assert calls["toolu_b4"]["outcome"] == "interrupted" and calls["toolu_b4"]["interrupted"]
    assert calls["toolu_m1"]["mcp_server"] == "srv_a" and calls["toolu_m1"]["mcp_tool"] == "do_thing"
    assert calls["toolu_m1"]["tool_family"] == "mcp"
    assert calls["toolu_s1"]["attribution_skill"] == "writing"
    assert all(c["started_at"] and c["ended_at"] for c in calls.values())
    assert not [i for i in main_store.issues if i.kind == "orphan_tool_result"]
    assert one(main_store, "session_event", kind="denial")["value"] == "permission-rule"


def test_tool_meta_carries_no_content(main_store):
    for row in main_store.rows("tool_call"):
        for value in (row["meta"] or {}).values():
            assert " " not in str(value)


def test_spawn_launch_and_notification_merge(main_store):
    spawn = one(main_store, "subagent_spawn", spawn_uid="toolu_a1")
    assert spawn["session"] == MAIN_KEY
    assert spawn["child_agent_id"] == "a0000000000000001"
    assert spawn["child_session_uid"] == SID
    assert spawn["background"] is True              # "true" string normalised
    assert spawn["requested_type"] == "Explore" and spawn["requested_model"] == "sonnet"
    assert spawn["requested_type_source"] == "explicit"
    assert spawn["resolved_model"] == "claude-sonnet-5"
    assert spawn["launch_status"] == "async_launched"
    assert spawn["completion_status"] == "completed" and spawn["completed_at"] is not None
    assert (spawn["reported_tokens"], spawn["reported_tool_uses"], spawn["reported_duration_ms"]) == (1234, 7, 5555)
    brief = one(main_store, "message", event_uid="toolu_a1:brief")
    assert brief["message_class"] == "subagent_brief" and brief["session"] == MAIN_KEY
    # the notification is written twice (attachment mirror + user line) and stored once
    assert len(by(main_store, "message", message_class="task_notification_summary")) == 1
    report = by(main_store, "message", message_class="subagent_report")
    assert len(report) == 1 and report[0]["session"] == MAIN_KEY
    wf = one(main_store, "subagent_spawn", spawn_uid="toolu_w1")
    assert wf["workflow_id"] == "wf_abc" and wf["launch_status"] == "async_launched"


def test_task_without_subagent_type_records_harness_default(tmp_path):
    records = [json.loads(line) for line in MAIN.read_text().splitlines()]
    changed = False
    for record in records:
        if record.get("type") != "assistant":
            continue
        for block in record.get("message", {}).get("content", []):
            if isinstance(block, dict) and block.get("name") in ("Task", "Agent") and "subagent_type" in block.get("input", {}):
                del block["input"]["subagent_type"]
                changed = True
                break
        if changed:
            break
    assert changed
    target = tmp_path / "main.jsonl"
    target.write_text("".join(json.dumps(record) + "\n" for record in records))
    store = MemStore()
    context = FileContext(str(target), f"claude-test/projects/synthetic/{SID}.jsonl", "claude-test",
                          "claude", "test", None, "main")
    run_file(ClaudeParser, context, store)
    spawn = one(store, "subagent_spawn", spawn_uid="toolu_a1")
    assert (spawn["requested_type"], spawn["requested_type_source"]) == ("general-purpose", "default")


def test_genuine_prompt_classification(main_store):
    human = by(main_store, "message", message_class="human_prompt")
    # v4 intentional change 1: the typed slash command (u-027) and bash-mode input (u-031) join
    assert sorted(m["event_uid"] for m in human) == ["u-001", "u-018", "u-027", "u-031"]
    origins = {m["event_uid"]: m["prompt_origin"] for m in human}
    assert origins == {"u-001": "typed", "u-018": "typed", "u-027": "slash_command", "u-031": "local_command"}
    assert [m["event_uid"] for m in by(main_store, "message", message_class="queued_prompt")] == ["u-033"]
    turns = {t["turn_key"]: t for t in main_store.rows("turn")}
    assert turns["p1"]["origin"] == "human"
    assert turns["p2"]["origin"] == "human"          # interrupt marker first, then the prompt
    assert turns["p3"]["origin"] == "task_notification"
    assert turns["p4"]["origin"] == "slash_command"  # isMeta caveat first, then the command
    assert turns["p5"]["origin"] == "compaction_summary"
    assert turns["p6"]["origin"] == "bash"
    assert turns["p7"]["origin"] == "queued"
    assert turns["p8"]["origin"] == "sdk"
    assert turns["p1"]["duration_ms"] is None and turns["p2"]["duration_ms"] == 25000
    assert turns["p2"]["message_count"] == 21 and turns["p2"]["status"] == "complete"
    session = one(main_store, "session", session=MAIN_KEY)
    assert session["first_human_at"].isoformat().startswith("2026-09-20T10:00:01")
    assert session["title"] == "Synthetic widget fix"
    assert session["cli_version_first"] == "2.1.280" and session["cwd"] == "/home/tester/repo"
    kinds = {e["kind"] for e in main_store.rows("session_event")}
    assert {"slash_command", "interrupt", "queue_op", "skill_invoke", "permission_mode"} <= kinds


def test_compaction(main_store):
    comp = one(main_store, "compaction", event_uid="u-029")
    assert (comp["trigger"], comp["pre_tokens"], comp["post_tokens"]) == ("manual", 150000, 9000)
    assert comp["dropped_tokens"] == 141000
    assert one(main_store, "message", event_uid="u-030")["message_class"] == "compaction_summary"


def test_git_events(main_store):
    rows = {r["event_uid"]: r for r in main_store.rows("git_event")}
    assert rows["toolu_b1:commit:abc1234"]["evidence"] == "gitOperation"
    assert rows["toolu_b3:push:main"]["evidence"] == "output_regex"
    assert rows["toolu_b3:push:main"]["sha_short"] == "2222222"
    assert not [k for k in rows if k.startswith("toolu_b2:")]   # failed push, no evidence
    assert len([k for k in rows if k.startswith("toolu_b1:")]) == 1   # regex skipped
    assert one(main_store, "git_event", evidence="pr_link")["pr_number"] == 42


def test_git_structured_and_regex_sightings_merge():
    store = load(MAIN, FIX / "archive" / "-home-tester-repo" / f"{SID}.jsonl")
    commits = [r for r in store.rows("git_event") if r["op"] == "commit"]
    assert len(commits) == 1 and commits[0]["evidence"] == "gitOperation"


def test_artifacts_and_hooks_and_cost(main_store):
    arts = {(a["path"], a["action"], a["evidence_type"]) for a in main_store.rows("artifact")}
    assert ("/tmp/notes.md", "linked", "assistant-markdown") in arts
    assert ("/home/tester/repo/widget.py", "read", "tool_input") in arts
    assert ("/home/tester/repo/widget.py", "edited", "tool_input") in arts
    assert ("/home/tester/repo/widget.py", "modified", "claude-file-history") in arts
    hook = one(main_store, "hook_event", event_uid="u-002")
    assert hook["outcome"] == "success" and hook["hook_event"] == "UserPromptSubmit"
    assert len(hook["command_sha256"]) == 64
    cost = one(main_store, "cost_state")
    assert cost["total_cost_usd"] == 1.5 and cost["model_usage"]["claude-opus-5-5"]["outputTokens"] == 2
    # cost-state totals are per process: the row keeps the process start so reconciliation can split them
    assert cost["start_time"] == datetime.fromtimestamp(1790000000, UTC)


def test_request_capture_tools_used_and_session_owner_records_are_known(tmp_path):
    sid = "capture-session"
    records = [
        {"type": "api-request-shape", "sessionId": sid, "agentId": "a1", "shapeHash": "s" * 64,
         "timestamp": "2026-10-24T16:34:34.099Z", "version": "2.1.310",
         "shape": {"system": [{"type": "text", "text": "synthetic"}], "tools": []}},
        {"type": "api-request-blob", "sessionId": sid, "agentId": "a1", "hash": "b" * 64,
         "message": {"role": "user", "content": [{"type": "text", "text": "synthetic"}]}},
        {"type": "api-request", "sessionId": sid, "agentId": "a1", "id": "req-1",
         "timestamp": "2026-10-24T16:34:34.099Z", "version": "2.1.310", "shapeHash": "s" * 64,
         "params": {"model": "claude-opus-5-5", "max_tokens": 1000}, "keep": 0, "tail": ["b" * 64]},
        {"type": "tools-used", "tools": ["Bash"], "sessionId": sid},
        {"type": "session-owner", "sessionId": sid,
         "accountUuid": "synthetic-account", "organizationUuid": "synthetic-organization"},
    ]
    store = _load_telemetry_records(tmp_path, records)
    assert not [i.detail for i in store.issues if i.kind == "unknown_type"]
    types = {r["record_type"] for r in store.rows("record_type_seen")}
    assert {"api-request", "api-request-blob", "api-request-shape", "tools-used", "session-owner"} <= types


def test_call_started_record_is_known_and_duplicates_the_tool_use(tmp_path):
    sid = "call-started-session"
    records = [
        {"type": "call-started", "sessionId": sid, "timestamp": "2026-12-16T19:00:00.000Z",
         "toolUseId": "toolu_synthetic", "name": "REPL", "input": {"code": "synthetic"},
         "promptUuid": "prompt-synthetic", "lastRowUuid": "row-synthetic"},
    ]
    store = _load_telemetry_records(tmp_path, records)
    assert not [i.detail for i in store.issues if i.kind == "unknown_type"]
    types = {r["record_type"] for r in store.rows("record_type_seen")}
    assert "call-started" in types
    assert not store.rows("tool_call")


def test_host_row_record_is_known_and_stores_no_second_tool_call(tmp_path):
    sid = "host-row-session"
    inner = "repl_synthetic"
    use = {"type": "tool_use", "id": inner, "name": "Bash", "input": {"command": "true"}}
    result = {"type": "tool_result", "tool_use_id": inner, "content": "synthetic output"}
    records = [
        {"type": "assistant", "sessionId": sid, "uuid": "a1", "timestamp": "2026-12-01T10:00:00Z",
         "message": {"role": "assistant", "id": "msg_synthetic", "content": [use]}},
        {"type": "host-row", "sessionId": sid, "rowUuid": "row-1", "ranByToolUseId": "toolu_outer",
         "timestamp": "2026-12-01T10:00:00Z", "block": use},
        {"type": "user", "sessionId": sid, "uuid": "u1", "timestamp": "2026-12-01T10:00:01Z",
         "message": {"role": "user", "content": [result]}},
        {"type": "host-row", "sessionId": sid, "rowUuid": "row-2", "ranByToolUseId": "toolu_outer",
         "timestamp": "2026-12-01T10:00:01Z", "block": result},
    ]
    store = _load_telemetry_records(tmp_path, records)
    assert not [i.detail for i in store.issues if i.kind == "unknown_type"]
    assert "host-row" in {r["record_type"] for r in store.rows("record_type_seen")}
    assert [r["call_uid"] for r in store.rows("tool_call")] == [inner]
    assert len(store.rows("tool_io")) == 1


def test_repl_data_flow_and_derived_from_records_are_known(tmp_path):
    sid = "meta-session"
    records = [
        {"type": "repl-mode", "replMode": True, "sessionId": sid},
        {"type": "data-flow-records", "v": 1, "sessionId": sid,
         "records": [{"tool_name": "Read", "tool_use_id": "toolu_1", "inner_call_index": 0}]},
        {"type": "data-flow-incomplete", "v": 1, "sessionId": sid},
        {"type": "derived-from", "v": 1, "sessionId": sid,
         "sessions": [{"type": "claude_code_session", "via": "compact", "sessionId": "parent"}]},
    ]
    store = _load_telemetry_records(tmp_path, records)
    assert not [i.detail for i in store.issues if i.kind == "unknown_type"]
    types = {r["record_type"] for r in store.rows("record_type_seen")}
    assert {"repl-mode", "data-flow-records", "data-flow-incomplete", "derived-from"} <= types


def test_api_request_route_record_is_known(tmp_path):
    records = [{"type": "api-request-route", "provider": "anthropic", "credential": "login",
                "sessionId": "route-session"}]
    store = _load_telemetry_records(tmp_path, records)
    assert not [i.detail for i in store.issues if i.kind == "unknown_type"]
    assert "api-request-route" in {r["record_type"] for r in store.rows("record_type_seen")}


def test_curious_sprout_record_is_known_and_its_values_are_not_stored(tmp_path):
    records = [
        {"type": "user", "sessionId": "telemetry", "uuid": "u-sprout",
         "timestamp": "2026-12-01T10:00:00Z", "message": {"role": "user", "content": "hi"}},
        {"type": "curious-sprout", "sessionId": "telemetry", "began": "2001-02-03T04:05:06Z",
         "account": "synthetic-sprout-account", "organization": "synthetic-sprout-organisation"},
    ]
    store = _load_telemetry_records(tmp_path, records)
    assert not [i.detail for i in store.issues if i.kind == "unknown_type"]
    assert "curious-sprout" in {r["record_type"] for r in store.rows("record_type_seen")}
    stored = repr(store.tables) + repr(store.issues)
    for value in ("synthetic-sprout-account", "synthetic-sprout-organisation", "2001-02-03", "datetime(2001,"):
        assert value not in stored


def test_genuinely_unknown_record_type_still_raises_issue(tmp_path):
    store = _load_telemetry_records(tmp_path, [{"type": "not-a-real-record", "sessionId": "s"}])
    assert [i.detail for i in store.issues if i.kind == "unknown_type"] == ["not-a-real-record"]


def test_drift_rows(main_store):
    assert [i.detail for i in main_store.issues if i.kind == "unknown_type"] == ["brand-new-record-type"]
    types = {(r["record_type"], r["subtype"]) for r in main_store.rows("record_type_seen")}
    assert ("attachment", "hook_success") in types and ("system", "turn_duration") in types


def test_no_tool_io_in_messages(main_store):
    texts = " ".join(m["text"] for m in main_store.rows("message"))
    for leaked in ("print()", "failed to push", "Permission to use Edit", "git commit"):
        assert leaked not in texts


def _comparable(store: MemStore) -> dict:
    return {t: {k: v for k, v in rows.items()} for t, rows in store.tables.items()
            if t != "record_type_seen"}      # per-batch counts by design


@pytest.mark.parametrize("batch", [1, 2, 3, 7])
def test_incremental_resumption_matches_one_shot(batch):
    paths = [MAIN, SUB / "agent-a0000000000000001.jsonl"]
    assert _comparable(load(*paths, batch_lines=batch)) == _comparable(load(*paths))


def test_resume_from_saved_offset_and_state():
    one_shot = load(MAIN)
    store = MemStore()
    c = ctx(MAIN)
    offset, state = run_file(ClaudeParser, c, store, stop_after_lines=17)
    lines_done = 17
    run_file(ClaudeParser, c, store, start=offset, state=state, line_base=lines_done)
    assert _comparable(store) == _comparable(one_shot)


def test_subagent_session_and_report():
    store = load(MAIN, SUB / "agent-a0000000000000001.jsonl")
    key = SessionKey("claude", SID, "a0000000000000001")
    sess = one(store, "session", session=key)
    assert sess["is_subagent"] and sess["parent_session_uid"] == SID and sess["spawn_kind"] == "agent"
    report = one(store, "message", event_uid="toolu_h1:report")
    assert report["session"] == key and report["message_class"] == "subagent_report"
    assert one(store, "turn", session=key)["origin"] == "subagent_brief"
    # the child's brief line is not stored again (it lives in the parent as toolu_a1:brief)
    assert not by(store, "message", event_uid="s-001")
    assert one(store, "llm_call", response_id="msg_s1")["session"] == key


def test_fork_replay_counted_once():
    store = load(SUB / "agent-a0000000000000002.jsonl", SUB / "agent-a0000000000000003.jsonl")
    pre = one(store, "llm_call", response_id="msg_pre")
    assert pre["session"] == SessionKey("claude", SID, "a0000000000000002")   # first observer owns it
    assert len(by(store, "message", event_uid="f-002")) == 1
    assert {s["spawn_kind"] for s in store.rows("session")} == {"fork"}
    assert len(store.rows("llm_call")) == 3      # msg_pre once + one own response per fork


def test_workflow_journal_and_agent():
    store = load(SUB / "workflows" / "wf_abc" / "journal.jsonl",
                 SUB / "workflows" / "wf_abc" / "agent-a0000000000000004.jsonl")
    spawn = one(store, "subagent_spawn", spawn_uid="wf:wf_abc:a0000000000000004")
    assert spawn["session"] == MAIN_KEY and spawn["child_agent_id"] == "a0000000000000004"
    assert spawn["launch_status"] == "started" and spawn["completion_status"] == "completed"
    assert spawn["description"] == "review:widget" and spawn["workflow_phase"] == "Review"
    # The opening {"type":"launched"} line is recognised and counted, never a missing agentId.
    assert not store.issues
    assert len(store.rows("subagent_spawn")) == 1
    assert {r["record_type"] for r in store.rows("record_type_seen")} >= {"launched", "started", "result"}
    sessions = store.rows("session")
    assert len(sessions) == 1                         # the journal emits no session
    assert sessions[0]["spawn_kind"] == "workflow" and sessions[0]["workflow_id"] == "wf_abc"
    assert one(store, "message", event_uid="w-001")["message_class"] == "subagent_brief"
    assert one(store, "message", event_uid="toolu_so1:report")["message_class"] == "subagent_report"
    assert not by(store, "message", message_class="human_prompt")


def test_journal_line_without_agent_id_is_still_an_issue(tmp_path):
    journal = tmp_path / "projects" / "-home-tester-repo" / SID / "subagents" / "workflows" / "wf_x" / "journal.jsonl"
    journal.parent.mkdir(parents=True)
    journal.write_text('{"type":"started","key":"k","label":"x"}\n')
    store = MemStore()
    run_file(ClaudeParser, FileContext(str(journal), f"claude-test/projects/-home-tester-repo/{SID}/subagents/"
                                       "workflows/wf_x/journal.jsonl", "claude-test", "claude", "test", None,
                                       "workflow_journal"), store)
    assert [(i.kind, i.detail) for i in store.issues] == [("missing_field", "journal agentId")]


def _permission_session(tmp_path, result_lines):
    call = {"type": "assistant", "sessionId": SID, "uuid": "perm-a", "timestamp": "2026-10-01T10:00:00Z",
            "message": {"id": "msg_perm", "role": "assistant", "model": "claude-opus-5-5",
                        "content": [{"type": "tool_use", "id": "toolu_perm", "name": "Bash",
                                     "input": {"command": "git status"}}]}}
    result = {"type": "user", "sessionId": SID, "uuid": "perm-u", "timestamp": "2026-10-01T10:00:01Z",
              "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_perm",
                                                       "content": "clean", "is_error": False}]},
              "permissionDecision": {"decision": "reject", "source": "config", "reasonType": "classifier",
                                     "reasonCode": "classifier:auto-mode", "classifierCategory": "git_destructive",
                                     "circuitBreaker": "dangerousRemoval", "unexpected": {"nested": 1}},
              "sandboxed": False,
              "serverClassifierContext": {"context": "synthetic classifier context", "request": "r"}}
    lines = {"call": call, "result": result}
    path = tmp_path / "perm.jsonl"
    path.write_text("".join(json.dumps(lines[name]) + "\n" for name in result_lines))
    store = MemStore()
    run_file(ClaudeParser, FileContext(str(path), "claude-test/projects/perm.jsonl", "claude-test", "claude",
                                       "test", None, "main"), store, batch_lines=1)
    return one(store, "tool_call", call_uid="toolu_perm")


@pytest.mark.parametrize("order", [("call", "result"), ("result", "call")])
def test_permission_decision_joins_the_call_meta(tmp_path, order):
    call = _permission_session(tmp_path, order)
    assert call["tool_name"] == "Bash" and call["outcome"] == "ok"
    # Both halves add keys to meta whichever line comes first; classifier text is never stored.
    assert call["meta"] == {"cmd_verb": "git", "permission_decision": "reject",
                            "permission_source": "config", "permission_reason": "classifier",
                            "permission_code": "classifier:auto-mode", "permission_category": "git_destructive",
                            "permission_breaker": "dangerousRemoval", "sandboxed": False}
    assert "synthetic classifier context" not in json.dumps(call["meta"])


@pytest.mark.parametrize("batch", [1, 5000])
def test_requested_model_and_tool_input_stream_time(tmp_path, batch):
    def line(uid, call, stream_ms):
        return {"type": "assistant", "sessionId": SID, "uuid": uid, "timestamp": "2026-10-01T10:00:00Z",
                "requestedModel": "claude-opus-5-5[1m]", "toolInputStreamMs": stream_ms,
                "message": {"id": "msg_stream", "role": "assistant", "model": "claude-opus-5-5",
                            "content": [{"type": "tool_use", "id": call, "name": "Read",
                                         "input": {"file_path": "/home/tester/repo/a.py"}}]}}
    path = tmp_path / "stream.jsonl"
    # One response, one line per tool_use block: the longest stream is kept, in either order.
    records = [line("s-1", "toolu_s1", 340), line("s-2", "toolu_s2", 120), line("s-3", "toolu_s3", 1.5)]
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    store = MemStore()
    run_file(ClaudeParser, FileContext(str(path), "claude-test/projects/stream.jsonl", "claude-test", "claude",
                                       "test", None, "main"), store, batch_lines=batch)
    call = one(store, "llm_call", response_id="msg_stream")
    assert (call["model"], call["requested_model"], call["tool_input_stream_ms"]) == (
        "claude-opus-5-5", "claude-opus-5-5[1m]", 340)
    assert call["context_window"] is None   # never inferred from the [1m] suffix


def test_subagent_meta_sidecar_columns_and_unknown_keys():
    from agent_history.parse_claude import subagent_meta

    row = subagent_meta({"agentType": "workflow-subagent", "isBuiltIn": True, "description": "review:widget",
                         "workflowPhase": "Review", "spawnDepth": 1, "requestShape": "foreground",
                         "requestNonInteractive": False, "model": "sonnet", "pickedEffortModel": "claude-opus-5-5",
                         "toolUseId": "toolu_side", "finished": True, "worktreePath": "/home/tester/wt",
                         "brandNewKey": {"nested": "value"}, "anotherNewKey": 1})
    assert row == {"agent_type": "workflow-subagent", "model": "sonnet", "picked_effort_model": "claude-opus-5-5",
                   "effort": None, "spawn_depth": 1, "request_shape": "foreground", "request_non_interactive": False,
                   "workflow_phase": "Review", "tool_use_id": "toolu_side", "parent_agent_id": None,
                   "finished": True, "stopped_by_user": None, "launched_with_defaults": None, "is_fork": None,
                   "unknown_keys": ["anotherNewKey", "brandNewKey"]}
    # Wrong types are unknown values, never coerced; a non-object snapshot is no row.
    bad = subagent_meta({"spawnDepth": "1", "requestNonInteractive": 0, "model": 5, "finished": "yes"})
    assert bad is not None
    assert (bad["spawn_depth"], bad["request_non_interactive"], bad["model"], bad["finished"]) == (None,) * 4
    assert subagent_meta([1, 2]) is None


def test_subagent_meta_sidecar_drops_nul_from_strings_and_key_names():
    from agent_history.parse_claude import subagent_meta

    # Parsed from JSON text, as the loader does: an escaped \u0000 decodes to a NUL PostgreSQL rejects.
    raw = '{"description": "label\\u0000x", "model": "son\\u0000net", "new\\u0000Key": 1, "\\u0000": 2}'
    row = subagent_meta(json.loads(raw))
    assert row is not None
    assert row["model"] == "sonnet"
    assert row["unknown_keys"] == ["newKey"]
    assert not any("\x00" in v for v in row.values() if isinstance(v, str))


def test_subagent_meta_sidecar_role_and_identity():
    from agent_history.load import file_role, logical_uid

    plain = ("projects", "-home-tester-repo", SID, "subagents", "agent-a01.meta.json")
    workflow = ("projects", "-home-tester-repo", SID, "subagents", "workflows", "wf_abc", "agent-a02.meta.json")
    for parts, agent_id in ((plain, "a01"), (workflow, "a02")):
        assert file_role("claude", parts) == "claude_subagent_meta"
        assert logical_uid("claude", "claude_subagent_meta", parts) == f"{SID}/{agent_id}"
    assert file_role("claude", ("projects", "-home-tester-repo", "agent-a01.meta.json")) is None
    assert file_role("claude", ("projects", "-home-tester-repo", SID, "subagents", "other.meta.json")) is None
    assert file_role("codex", ("sessions", SID, "subagents", "agent-a01.meta.json")) is None


def test_state_is_json_and_content_free():
    import json
    store = MemStore()
    _, state = run_file(ClaudeParser, ctx(MAIN), store)
    blob = json.dumps(state)
    for leaked in ("widget", "Synthetic", "continue please", "git push"):
        assert leaked not in blob


def test_result_written_before_call():
    path = FIX / "projects" / "-home-tester-order" / "22222222-2222-4222-8222-222222222222.jsonl"
    for batch in (1, 5000):
        store = load(path, batch_lines=batch)
        call = one(store, "tool_call", call_uid="toolu_o1")
        assert call["tool_name"] == "Bash" and call["outcome"] == "ok" and call["exit_code"] == 0
        assert call["duration_ms"] == 3000
        assert one(store, "git_event", op="commit")["event_uid"] == "toolu_o1:commit:fedcba9"
        assert not store.issues
        assert one(store, "session_event", kind="continued_in")["value"].startswith("33333333")


# --- parser v4 ---------------------------------------------------------------------------------

V4_SID = "66666666-6666-4666-8666-666666666666"
V4_MAIN = FIX.parent / "claude_v4" / "projects" / "-home-tester-v4" / f"{V4_SID}.jsonl"
V4_SUB = FIX.parent / "claude_v4" / "projects" / "-home-tester-v4" / V4_SID / "subagents" / "agent-a0000000000000009.jsonl"
B64 = "iVBORw0KGgo="


@pytest.fixture(scope="module")
def v4_store() -> MemStore:
    return load(V4_MAIN, V4_SUB)


def _msgs(store):
    return {m["event_uid"]: m for m in store.rows("message")}


def test_v4_reasoning_rows(v4_store):
    m = _msgs(v4_store)
    assert m["v-007:think:0"]["message_class"] == "reasoning" and m["v-007:think:0"]["role"] == "assistant"
    assert m["v-007:think:0"]["text"] == "Synthetic reasoning about the widget."
    assert m["v-007:think:0"]["model"] == "claude-opus-5-5" and m["v-007:think:0"]["turn_key"] == "v1"
    assert (m["v-008:think:0"]["text"], m["v-008:think:0"]["detail"]) == ("", {"signature_only": True})
    assert (m["v-008:think:1"]["text"], m["v-008:think:1"]["detail"]) == ("", {"redacted": True})


def test_v4_harness_content_classes(v4_store):
    m = _msgs(v4_store)
    got = {uid: (row["message_class"], (row["detail"] or {}).get("source")) for uid, row in m.items()}
    assert got["v-001"] == ("system_prompt", "prompt_snapshot.systemPrompt")
    assert m["v-001"]["role"] == "system"
    assert m["v-001"]["text"] == "Synthetic system block one.\n\nSynthetic block two."
    assert got["v-001:tools"] == ("context_injection", "prompt_snapshot.tools")
    assert got["v-001:ctx"] == ("context_injection", "prompt_snapshot")        # cliPrefix
    assert [m[f"v-002:{n}"]["text"] for n in (0, 1)] == ["Synthetic rule A.", "Synthetic rule B."]
    assert m["v-002:0"]["detail"]["path"] == "/home/tester/v4/CLAUDE.md"
    assert got["v-003"] == ("system_reminder", "total_tokens_reminder")
    assert got["v-004"] == ("context_injection", "file")
    # a hook with two non-empty fields yields one row per field; the HookEventRow is still there
    assert (m["v-006:stdout"]["text"], m["v-006:stderr"]["text"]) == ("synthetic hook out", "synthetic hook err")
    assert got["v-006:stdout"] == ("hook_output", "hook_success")
    assert one(v4_store, "hook_event", event_uid="v-006")["outcome"] == "success"
    assert got["v-019"] == ("system_reminder", "local-command-caveat")
    assert got["v-021"] == ("command_expansion", "slash_command")    # the isMeta body after /review
    assert got["v-024"] == ("skill_body", "skill_command")
    assert got["v-025"] == ("system_reminder", "system-reminder")    # not taken for the skill command
    assert got["v-028"] == ("local_command_output", "bash-stdout")
    assert got["v-029"] == ("interrupt_marker", "interrupt")
    # peer message v3 stores as queued_prompt keeps its class and gains an honest origin
    assert (m["v-030"]["message_class"], m["v-030"]["prompt_origin"]) == ("queued_prompt", "agent_message")


def test_v4_prompt_origins(v4_store):
    m = _msgs(v4_store)
    assert (m["v-005"]["message_class"], m["v-005"]["prompt_origin"]) == ("human_prompt", "pasted")
    assert (m["v-020"]["message_class"], m["v-020"]["prompt_origin"]) == ("human_prompt", "slash_command")
    assert (m["v-023"]["message_class"], m["v-023"]["prompt_origin"]) == ("human_prompt", "skill")
    assert (m["v-027"]["message_class"], m["v-027"]["prompt_origin"]) == ("human_prompt", "local_command")
    turns = {t["turn_key"]: t["origin"] for t in v4_store.rows("turn")}
    assert turns["v2"] == "slash_command" and turns["v4"] == "bash"    # v3 turn origins unchanged


def test_v4_tool_io(v4_store):
    io = {r["io_uid"]: r for r in v4_store.rows("tool_io")}
    bash = io["toolu_v_bash"]
    assert bash["input_text"] == '{"command": "ls -la", "description": "list é"}'
    assert (bash["output_text"], bash["stdout_text"], bash["stderr_text"]) == ("synthetic listing", "synthetic listing", "warn")
    assert bash["output_truncated"] is True and bash["tool_name"] == "Bash" and bash["turn_key"] == "v1"
    rj = json.loads(bash["result_json"])
    assert "stdout" not in rj and "stderr" not in rj and rj["persistedOutputSize"] == 99999
    assert bash["ts"] < bash["output_at"]
    read = io["toolu_v_read"]
    assert read["output_text"] is None
    assert read["output_parts"] == [{"index": 0, "type": "image", "mime": "image/png", "bytes": 8}]
    assert json.loads(read["result_json"])["file"]["base64"] == {"type": "base64", "mime": "image/png", "bytes": 8}
    assert read["output_truncated"] is True                        # read_truncation_notice merged in
    ts_row = io["toolu_v_ts"]
    assert ts_row["output_text"] == "synthetic ref"
    assert ts_row["output_parts"] == [{"index": 0, "type": "tool_reference", "tool_name": "Monitor"}]
    for table in ("tool_io", "attachment", "message"):
        for row in v4_store.rows(table):
            assert B64 not in json.dumps(row, default=str)


def test_v4_early_result_merges():
    path = FIX / "projects" / "-home-tester-order" / "22222222-2222-4222-8222-222222222222.jsonl"
    for batch in (1, 5000):
        row = one(load(path, batch_lines=batch), "tool_io", io_uid="toolu_o1")
        assert row["tool_name"] == "Bash" and row["input_text"] and row["output_text"]
        assert row["output_at"] is not None and row["byte_offset"] > 0


def test_v4_attachments(v4_store):
    att = {a["attachment_uid"]: a for a in v4_store.rows("attachment")}
    img = att["v-005:att:0"]
    assert (img["kind"], img["source"], img["mime"], img["size_bytes"]) == ("image", "prompt", "image/png", 8)
    assert img["detail"] == {"paste_id": 7} and img["text"] is None
    pasted = att["v-005:att:1"]
    assert (pasted["kind"], pasted["text"], pasted["detail"]) == ("pasted_text", "synthetic pasted block", {"paste_id": "p1"})
    assert _msgs(v4_store)["v-005"]["text"].startswith("Look at this <pasted_content")    # prompt keeps full text
    tr = att["toolu_v_read:att:0"]
    assert (tr["source"], tr["call_uid"], tr["event_uid"]) == ("tool_result", "toolu_v_read", "v-012")
    f = att["v-004:att:0"]
    assert (f["kind"], f["file_name"], f["text"]) == ("file", "/home/tester/v4/notes.txt", "synthetic file body")


def test_v4_file_touches(v4_store):
    t = {r["touch_uid"]: r for r in v4_store.rows("file_touch")}
    assert (t["toolu_v_read:0"]["op"], t["toolu_v_read:0"]["path"]) == ("read", "/home/tester/v4/pic.png")
    edit = t["toolu_v_edit:0"]
    assert (edit["op"], edit["lines_added"], edit["lines_removed"], edit["tool"]) == ("edit", 2, 1, "Edit")
    assert (t["toolu_v_write:0"]["op"], t["toolu_v_write:0"]["lines_added"]) == ("create", 3)
    assert "toolu_v_ts:0" not in t


def test_v4_continuation(v4_store):
    row = one(v4_store, "session_continuation")
    assert (row["child_uid"], row["parent_uid"], row["kind"], row["evidence"]) == (
        "55555555-5555-4555-8555-555555555555", V4_SID, "resume", "continued-in")


def test_v4_subagent_follow_ups(v4_store):
    m = _msgs(v4_store)
    assert "x-001" not in m                                   # the brief lives in the parent
    assert (m["x-003"]["message_class"], m["x-003"]["detail"]) == ("agent_message", {"source": "followup"})
    assert (m["x-004"]["message_class"], m["x-004"]["detail"]) == ("agent_message", {"source": "coordinator"})


@pytest.mark.parametrize("batch", [1, 3, 7])
def test_v4_batch_independence(batch):
    paths = [V4_MAIN, V4_SUB]
    assert _comparable(load(*paths, batch_lines=batch)) == _comparable(load(*paths))


def _with_b3(tmp_path, command: str, output: str, is_error: bool = False) -> MemStore:
    """The main fixture with its `git push` call (toolu_b3) rewritten to the given command and output."""
    records = [json.loads(line) for line in MAIN.read_text().splitlines()]
    for record in records:
        for block in (record.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id") == "toolu_b3":
                block["input"] = {"command": command}
            if block.get("type") == "tool_result" and block.get("tool_use_id") == "toolu_b3":
                block["content"], block["is_error"] = output, is_error
                record["toolUseResult"] = {"stdout": "", "stderr": output, "interrupted": False}
    target = tmp_path / "main.jsonl"
    target.write_text("".join(json.dumps(record) + "\n" for record in records))
    store = MemStore()
    run_file(ClaudeParser, FileContext(str(target), f"claude-test/projects/synthetic/{SID}.jsonl", "claude-test",
                                       "claude", "test", None, "main"), store)
    return store


def test_quiet_git_push_is_captured_by_command_text(tmp_path):
    store = _with_b3(tmp_path, 'git -C "/w t" push -q origin main', "")
    [event] = [r for r in store.rows("git_event") if r["event_uid"].startswith("toolu_b3:")]
    assert (event["event_uid"], event["op"], event["evidence"], event["sha_short"]) == \
        ("toolu_b3:push:cmd0", "push", "command", None)


def test_command_text_adds_no_second_event_when_output_matched_or_call_failed(tmp_path):
    out = "To example.invalid:x/y.git\n   1111111..2222222  main -> main"
    matched = _with_b3(tmp_path, "git push origin main", out)
    assert [r["evidence"] for r in matched.rows("git_event") if r["event_uid"].startswith("toolu_b3:")] == \
        ["output_regex"]
    failed = _with_b3(tmp_path, "git push -q origin main", "error: failed to push", is_error=True)
    assert not [r for r in failed.rows("git_event") if r["event_uid"].startswith("toolu_b3:")]


def test_fetch_ref_ranges_are_not_pushes(tmp_path):
    # `git pull` and `gh pr merge` print a fetch block whose ref range has the push shape.
    out = ("From https://example.invalid/x/y\n * branch            main       -> FETCH_HEAD\n"
           "   1111111..2222222  main       -> origin/main\nUpdating 1111111..2222222\nFast-forward\n")
    pulled = _with_b3(tmp_path, "git pull --ff-only", out)
    assert not [r for r in pulled.rows("git_event") if r["event_uid"].startswith("toolu_b3:")]
    # A fetch block before a real push leaves exactly the push, from its own To block.
    both = out + "To example.invalid:x/y.git\n   2222222..3333333  main -> main\n"
    pushed = _with_b3(tmp_path, "git pull --ff-only && git push origin main", both)
    events = [r for r in pushed.rows("git_event") if r["event_uid"].startswith("toolu_b3:")]
    assert [(r["op"], r["evidence"], r["sha_short"]) for r in events] == [("push", "output_regex", "3333333")]


def _subagent_blocks(tmp_path, blocks):
    """One synthetic subagent response written as one record per content block, as Claude Code does."""
    zero = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0}
    records = []
    for n, (mid, stop, usage) in enumerate(blocks):
        records.append({"type": "assistant", "sessionId": SID, "agentId": "a1", "isSidechain": True,
                        "uuid": f"sub-{n}", "timestamp": f"2026-09-20T10:00:{10 + n:02d}.000Z",
                        "message": {"id": mid, "role": "assistant", "model": "synthetic-proxied",
                                    "stop_reason": stop, "usage": usage or zero,
                                    "content": [{"type": "text", "text": f"block {n}"}]}})
    path = tmp_path / "agent-a1.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    store = MemStore()
    run_file(ClaudeParser, FileContext(str(path), f"claude-test/projects/synthetic/{SID}/subagents/agent-a1.jsonl",
                                       "claude-test", "claude", "test", None, "subagent"), store)
    return store


def test_all_zero_usage_without_stop_reason_is_unknown(tmp_path):
    real = {"input_tokens": 7, "output_tokens": 30, "cache_read_input_tokens": 900,
            "cache_creation_input_tokens": 0}
    store = _subagent_blocks(tmp_path, [("msg_a", None, None), ("msg_a", None, None), ("msg_a", "end_turn", real),
                                        ("msg_b", None, None), ("msg_b", None, None)])
    complete = one(store, "llm_call", response_id="msg_a")
    assert (complete["input_uncached"], complete["cache_read"], complete["output"]) == (7, 900, 30)
    # Only message_start usage was written: every count is unknown, never a measured zero.
    partial = one(store, "llm_call", response_id="msg_b")
    assert [partial[k] for k in ("input_uncached", "cache_read", "cache_write_5m", "output")] == [None] * 4


def test_zero_usage_with_a_stop_reason_stays_a_known_zero(tmp_path):
    store = _subagent_blocks(tmp_path, [("msg_c", "end_turn", None)])
    call = one(store, "llm_call", response_id="msg_c")
    assert (call["input_uncached"], call["output"]) == (0, 0)


# -- Code Mode (REPL) inner calls ------------------------------------------------------------------

CM_SID = "cm-session"


def _cm_ts(n):
    return f"2026-11-23T15:{n // 60:02d}:{n % 60:02d}.000Z"


def _cm_real(n, call_id, name="REPL", msg="msg_real"):
    return {"type": "assistant", "sessionId": CM_SID, "uuid": f"real-{n}", "timestamp": _cm_ts(n),
            "message": {"id": f"{msg}_{n}", "role": "assistant", "model": "synthetic-model", "stop_reason": "tool_use",
                        "usage": {"input_tokens": 5, "output_tokens": 7},
                        "content": [{"type": "tool_use", "id": call_id, "name": name, "input": {"code": "x"}}]}}


def _cm_result(n, call_id, virtual=False):
    rec = {"type": "user", "sessionId": CM_SID, "uuid": f"res-{n}", "timestamp": _cm_ts(n),
           "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id,
                                                      "content": "ok", "is_error": False}]}}
    if virtual:
        rec["isVirtual"] = True
        rec["toolUseResult"] = {"type": "text"}
    return rec


def _cm_inner(n, name, call_id=None):
    call_id = call_id or f"repl_00000000-0000-4000-8000-{n:012d}"
    return [{"type": "assistant", "sessionId": CM_SID, "uuid": f"virt-{n}", "timestamp": _cm_ts(n), "isVirtual": True,
             "message": {"id": f"virt-msg-{n}", "role": "assistant", "model": "<synthetic>", "stop_reason": "stop_sequence",
                         "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0,
                                   "cache_creation_input_tokens": 0},
                         "content": [{"type": "tool_use", "id": call_id, "name": name, "input": {"x": n}}]}},
            _cm_result(n, call_id, virtual=True)], call_id


def _cm_flow(*records):
    return {"type": "data-flow-records", "v": 1, "sessionId": CM_SID,
            "records": [{"tool_name": n, "tool_use_id": p, "inner_call_index": i} for n, p, i in records]}


def _cm_load(tmp_path, records, batch_lines=1):
    path = tmp_path / "codemode.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    store = MemStore()
    run_file(ClaudeParser, FileContext(str(path), "claude-test/codemode.jsonl", "claude-test", "claude", "test",
                                       None, "main"), store, batch_lines=batch_lines)
    return store


def _cm_nested(store):
    return {r["call_uid"]: (r["meta"] or {}).get("nested_in") for r in store.rows("tool_call")}


def test_code_mode_inner_calls_are_not_model_calls(tmp_path):
    a, a_id = _cm_inner(10, "Read")
    b, b_id = _cm_inner(11, "Bash")
    records = [_cm_real(5, "toolu_repl1"), _cm_result(6, "toolu_repl1"), *a, *b]
    store = _cm_load(tmp_path, records)
    # Only the model's own response is a call; the two client-written inner messages are not.
    assert [r["response_id"] for r in store.rows("llm_call")] == ["msg_real_5"]
    assert not [r for r in store.rows("llm_call") if r["model"] == "<synthetic>"]
    # The calls and their results are recorded exactly as before.
    calls = {r["call_uid"]: r for r in store.rows("tool_call")}
    assert set(calls) == {"toolu_repl1", a_id, b_id}
    assert (calls[a_id]["tool_name"], calls[a_id]["outcome"], calls[b_id]["tool_name"]) == ("Read", "ok", "Bash")
    assert calls[a_id]["response_id"] is None and calls["toolu_repl1"]["response_id"] == "msg_real_5"
    assert {r["io_uid"] for r in store.rows("tool_io") if r["kind"] == "call"} >= {a_id, b_id}
    assert {r["io_uid"] for r in store.rows("tool_io") if r["output_text"] == "ok"} >= {a_id, b_id}


def test_synthetic_api_error_record_stays_a_call_row(tmp_path):
    error = {"type": "assistant", "sessionId": CM_SID, "uuid": "err-1", "timestamp": _cm_ts(3), "isApiErrorMessage": True,
             "error": "rate_limit", "message": {"id": "err-msg", "role": "assistant", "model": "<synthetic>",
                                                "usage": {"input_tokens": 0, "output_tokens": 0},
                                                "content": [{"type": "text", "text": "API Error"}]}}
    store = _cm_load(tmp_path, [error])
    assert [(r["response_id"], r["model"], r["is_api_error"]) for r in store.rows("llm_call")] == [
        ("err-msg", "<synthetic>", True)]


def test_synthetic_repl_tool_use_without_the_virtual_flag_is_still_not_a_call(tmp_path):
    inner, _ = _cm_inner(10, "Read")
    del inner[0]["isVirtual"]
    store = _cm_load(tmp_path, [_cm_real(5, "toolu_repl1"), *inner])
    assert [r["response_id"] for r in store.rows("llm_call")] == ["msg_real_5"]


def _cm_mixed(flagged):
    inner, call_id = _cm_inner(10, "Read")
    block = inner[0]["message"]["content"]
    block[:0] = [{"type": "thinking", "thinking": "weigh it up", "signature": "sig"},
                 {"type": "text", "text": "Reading the file now."}]
    if not flagged:
        del inner[0]["isVirtual"]
    return inner, call_id


def test_virtual_record_keeps_its_text_and_thinking_but_makes_no_call_row(tmp_path):
    inner, call_id = _cm_mixed(flagged=True)
    store = _cm_load(tmp_path, [_cm_real(5, "toolu_repl1"), *inner])
    assert [r["response_id"] for r in store.rows("llm_call")] == ["msg_real_5"]
    msgs = {(r["message_class"], r["text"]) for r in store.rows("message")}
    assert ("assistant_text", "Reading the file now.") in msgs and ("reasoning", "weigh it up") in msgs
    assert call_id in {r["call_uid"] for r in store.rows("tool_call")}


def test_unflagged_synthetic_record_with_content_is_a_real_call_with_its_messages(tmp_path):
    inner, _ = _cm_mixed(flagged=False)
    store = _cm_load(tmp_path, [_cm_real(5, "toolu_repl1"), *inner])
    assert [r["response_id"] for r in store.rows("llm_call")] == ["msg_real_5", "virt-msg-10"]
    msgs = {(r["message_class"], r["text"]) for r in store.rows("message")}
    assert ("assistant_text", "Reading the file now.") in msgs and ("reasoning", "weigh it up") in msgs


@pytest.mark.parametrize("batch", [1, 3, 5000])
def test_code_mode_inner_calls_link_to_their_repl_call(tmp_path, batch):
    ids = {}
    records = [_cm_real(5, "toolu_repl1"), _cm_result(6, "toolu_repl1"), _cm_real(7, "toolu_repl2"),
               _cm_result(8, "toolu_repl2")]
    # Records repeat, arrive before and after their calls, and cover only some calls.
    records.append(_cm_flow(("Read", "toolu_repl1", 0), ("Bash", "toolu_repl2", 0)))
    for n, name in ((10, "Read"), (11, "Bash"), (12, "searchTools")):
        pair, ids[n] = _cm_inner(n, name)
        records.extend(pair)
    records.append(_cm_flow(("Read", "toolu_repl1", 0), ("Read", "toolu_repl1", 1), ("Bash", "toolu_repl2", 0)))
    pair, ids[13] = _cm_inner(13, "Read")
    records.extend(pair)
    store = _cm_load(tmp_path, records, batch)
    nested = _cm_nested(store)
    assert nested[ids[10]] == "toolu_repl1"
    assert nested[ids[11]] == "toolu_repl2"
    assert nested[ids[12]] is None            # no record names this tool
    assert nested[ids[13]] == "toolu_repl1"
    assert nested["toolu_repl1"] is None and nested["toolu_repl2"] is None
    # The link is added to the call's own row, not a second row.
    row = [r for r in store.rows("tool_call") if r["call_uid"] == ids[10]]
    assert len(row) == 1 and row[0]["tool_name"] == "Read" and row[0]["outcome"] == "ok"


def test_code_mode_oldest_repl_call_pairs_first_and_index_order_holds(tmp_path):
    records = [_cm_real(5, "toolu_a"), _cm_real(6, "toolu_b"),
               _cm_flow(("Read", "toolu_b", 0), ("Read", "toolu_a", 1), ("Read", "toolu_a", 0))]
    ids = []
    for n in (10, 11, 12):
        pair, cid = _cm_inner(n, "Read")
        ids.append(cid)
        records.extend(pair)
    nested = _cm_nested(_cm_load(tmp_path, records))
    assert [nested[i] for i in ids] == ["toolu_a", "toolu_a", "toolu_b"]


@pytest.mark.parametrize("batch", [1, 5000])
def test_code_mode_late_records_pair_in_call_order_not_array_order(tmp_path, batch):
    records = [_cm_real(5, "toolu_a"), _cm_real(6, "toolu_b")]
    ids = []
    for n in (10, 11):
        pair, cid = _cm_inner(n, "Read")
        ids.append(cid)
        records.extend(pair)
    records.append(_cm_flow(("Read", "toolu_b", 0), ("Read", "toolu_a", 0)))
    nested = _cm_nested(_cm_load(tmp_path, records, batch))
    assert [nested[i] for i in ids] == ["toolu_a", "toolu_b"]


def test_code_mode_a_later_conflicting_record_retracts_an_existing_link(tmp_path):
    pair, cid = _cm_inner(10, "Read")
    records = [_cm_real(5, "toolu_repl1"), _cm_flow(("Read", "toolu_repl1", 0)), *pair]
    assert _cm_nested(_cm_load(tmp_path, records))[cid] == "toolu_repl1"
    records.append(_cm_flow(("Bash", "toolu_repl1", 0)))
    for batch in (1, 5000):
        store = _cm_load(tmp_path, records, batch)
        assert _cm_nested(store)[cid] is None
        assert len([r for r in store.rows("tool_call") if r["call_uid"] == cid]) == 1


def test_code_mode_a_late_record_retracts_a_link_made_from_a_waiting_call(tmp_path):
    pair, cid = _cm_inner(10, "Read")
    records = [_cm_real(5, "toolu_repl1"), *pair, _cm_flow(("Read", "toolu_repl1", 0)),
               _cm_flow(("Bash", "toolu_repl1", 0))]
    assert _cm_nested(_cm_load(tmp_path, records))[cid] is None


def test_code_mode_conflicting_records_in_one_array_link_nothing_to_a_waiting_call(tmp_path):
    pair, cid = _cm_inner(10, "Read")
    records = [_cm_real(5, "toolu_repl1"), *pair,
               _cm_flow(("Read", "toolu_repl1", 0), ("Bash", "toolu_repl1", 0))]
    assert _cm_nested(_cm_load(tmp_path, records))[cid] is None


def test_code_mode_no_link_without_data_flow_records(tmp_path):
    pair, cid = _cm_inner(10, "Read")
    store = _cm_load(tmp_path, [_cm_real(5, "toolu_repl1"), *pair])
    assert _cm_nested(store)[cid] is None


def test_code_mode_no_link_to_a_repl_call_the_session_never_showed(tmp_path):
    pair, cid = _cm_inner(10, "Read")
    store = _cm_load(tmp_path, [_cm_real(5, "toolu_repl1"), _cm_flow(("Read", "toolu_elsewhere", 0)), *pair])
    assert _cm_nested(store)[cid] is None


def test_code_mode_no_link_before_the_repl_call_was_seen(tmp_path):
    pair, cid = _cm_inner(10, "Read")
    store = _cm_load(tmp_path, [*pair, _cm_real(12, "toolu_late"), _cm_flow(("Read", "toolu_late", 0))])
    assert _cm_nested(store)[cid] is None


def test_code_mode_contradicting_records_link_nothing(tmp_path):
    pair, cid = _cm_inner(10, "Read")
    records = [_cm_real(5, "toolu_repl1"), _cm_flow(("Read", "toolu_repl1", 0)), _cm_flow(("Bash", "toolu_repl1", 0)), *pair]
    assert _cm_nested(_cm_load(tmp_path, records))[cid] is None


def test_code_mode_incomplete_capture_drops_unpaired_calls_and_records(tmp_path):
    first, first_id = _cm_inner(10, "Read")
    second, second_id = _cm_inner(12, "Read")
    incomplete = {"type": "data-flow-incomplete", "v": 1, "sessionId": CM_SID}
    records = [_cm_real(5, "toolu_repl1"), *first, incomplete, _cm_flow(("Read", "toolu_repl1", 0)), *second]
    nested = _cm_nested(_cm_load(tmp_path, records))
    # The call before the gap is forgotten, so the record after it cannot pair with it; it pairs the next call.
    assert nested[first_id] is None and nested[second_id] == "toolu_repl1"


def test_code_mode_pending_overflow_never_links_a_wrong_call(tmp_path, monkeypatch):
    monkeypatch.setattr(parse_claude, "FLOW_PENDING_MAX", 2)
    calls, ids = [], []
    for n in (10, 12, 14):
        pair, cid = _cm_inner(n, "Read")
        calls += pair
        ids.append(cid)
    flow = _cm_flow(*[("Read", "toolu_repl1", i) for i in range(3)])
    # The calls land in one batch and overflow the pending window; their records arrive in a later one.
    records = [_cm_real(5, "toolu_repl1"), *calls, flow]
    nested = _cm_nested(_cm_load(tmp_path, records, batch_lines=len(calls) + 1))
    assert {nested[c] for c in ids} == {None}
    # A call that arrives after the overflow, with a fresh REPL call and records, still links.
    later, later_id = _cm_inner(20, "Read")
    records += [_cm_real(18, "toolu_repl2"), *later, _cm_flow(("Read", "toolu_repl2", 0))]
    nested = _cm_nested(_cm_load(tmp_path, records, batch_lines=len(calls) + 1))
    assert {nested[c] for c in ids} == {None} and nested[later_id] == "toolu_repl2"


def test_code_mode_malformed_data_flow_records_are_ignored(tmp_path):
    pair, cid = _cm_inner(10, "Read")
    bad = {"type": "data-flow-records", "v": 1, "sessionId": CM_SID,
           "records": [None, 3, {"tool_name": "Read"}, {"tool_name": "Read", "tool_use_id": "toolu_repl1",
                                                        "inner_call_index": True},
                       {"tool_name": "Read", "tool_use_id": "toolu_repl1", "inner_call_index": -1}]}
    worse = {"type": "data-flow-records", "v": 1, "sessionId": CM_SID, "records": "nope"}
    store = _cm_load(tmp_path, [_cm_real(5, "toolu_repl1"), bad, worse, *pair])
    assert _cm_nested(store)[cid] is None
    assert not [i for i in store.issues if i.kind == "unknown_type"]


AUTOMODE_UNCHECKED_TEXT = ("This code was NOT run. Auto mode could not check it, because it contains a \\uXXXX escape. "
                           "This is not a judgment that the code is unsafe.")


def test_automode_unchecked_refusal_is_its_own_denial_kind(tmp_path):
    """Code Mode refuses a script auto mode cannot check before the classifier sees it; Claude Code records
    that as permission-rule, which hides it among the rules' own denials."""
    base = {"sessionId": SID, "isSidechain": False, "userType": "external", "entrypoint": "cli"}
    lines = [
        {**base, "type": "assistant", "uuid": "am-1", "timestamp": "2026-11-20T10:00:00Z",
         "message": {"id": "msg_am", "role": "assistant", "model": "claude-opus-5-5", "content": [
             {"type": "tool_use", "id": "toolu_am1", "name": "REPL", "input": {"code": "1"}},
             {"type": "tool_use", "id": "toolu_am2", "name": "Bash", "input": {"command": "true"}}]}},
        {**base, "type": "user", "uuid": "am-2", "timestamp": "2026-11-20T10:00:01Z",
         "toolDenialKind": "permission-rule",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "toolu_am1", "content": AUTOMODE_UNCHECKED_TEXT,
              "is_error": True}]}},
        {**base, "type": "user", "uuid": "am-3", "timestamp": "2026-11-20T10:00:02Z",
         "toolDenialKind": "permission-rule",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "toolu_am2", "content": "Permission to use Bash has been denied.",
              "is_error": True}]}},
    ]
    path = tmp_path / "automode.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in lines))
    store = MemStore()
    run_file(ClaudeParser, FileContext(str(path), "claude-test/projects/automode.jsonl", "claude-test",
                                      "claude", "test", None, "main"), store)
    calls = {r["call_uid"]: r for r in store.rows("tool_call")}
    assert calls["toolu_am1"]["denial_kind"] == "automode-unchecked"
    assert calls["toolu_am1"]["outcome"] == "denied"
    assert calls["toolu_am2"]["denial_kind"] == "permission-rule"
    events = {r["event_uid"]: r["value"] for r in by(store, "session_event", kind="denial")}
    assert events == {"toolu_am1:denial": "automode-unchecked", "toolu_am2:denial": "permission-rule"}


def test_isolation_latch_is_known_without_issues(tmp_path):
    records = [
        {"type": "isolation-latch", "sessionId": "telemetry", "isolation": "worktree"},
        {"type": "user", "sessionId": "telemetry", "uuid": "u-iso",
         "timestamp": "2026-12-01T10:00:00Z", "message": {"role": "user", "content": "hi"}},
    ]
    store = _load_telemetry_records(tmp_path, records)
    assert not [i for i in store.issues if i.kind == "unknown_type"]
    assert "isolation-latch" in {r["record_type"] for r in store.rows("record_type_seen")}


@pytest.mark.parametrize("batch_lines", [1, 5000])
def test_derived_from_emits_continuations_skips_self_and_flushes_pending_ts(tmp_path, batch_lines):
    path = tmp_path / "telemetry.jsonl"
    records = [
        # Appears before any timestamp: exercises pending flush across batch boundaries.
        {"type": "derived-from", "v": 1, "sessionId": "telemetry",
         "sessions": [
             {"id": "parent-clear", "type": "claude_code_session", "via": "clear"},
             {"sessionId": "parent-compact", "type": "claude_code_session", "via": "compact"},
             {"id": "parent-unknown", "type": "claude_code_session", "via": "handoff"},
             {"id": "telemetry", "type": "claude_code_session", "via": "clear"},  # self-link skipped
         ]},
        # Fallback top-level sessionId when sessions list is absent.
        {"type": "derived-from", "v": 1, "sessionId": "parent-fallback", "via": "compact"},
        {"type": "user", "sessionId": "telemetry", "uuid": "u-derived-1",
         "timestamp": "2026-12-01T10:00:05Z", "message": {"role": "user", "content": "hello"}},
        # After timestamp: resolves immediately from eff_ts.
        {"type": "derived-from", "v": 1, "sessionId": "telemetry",
         "sessions": [{"id": "parent-later", "type": "local", "via": "clear"}]},
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    store = MemStore()
    ctx_file = FileContext(str(path), "claude-test/telemetry.jsonl", "claude-test", "claude", "test", None, "main")
    run_file(ClaudeParser, ctx_file, store, batch_lines=batch_lines)
    assert not [i for i in store.issues if i.kind in ("unknown_type", "session_mismatch")]
    got = {(r["child_uid"], r["parent_uid"], r["kind"], r["evidence"]) for r in store.rows("session_continuation")}
    assert got == {
        ("telemetry", "parent-clear", "clear", "derived-from"),
        ("telemetry", "parent-compact", "compaction_continuation", "derived-from"),
        ("telemetry", "parent-unknown", "other", "derived-from"),
        ("telemetry", "parent-fallback", "compaction_continuation", "derived-from"),
        ("telemetry", "parent-later", "clear", "derived-from"),
    }
    assert all(r["ts"] == datetime(2026, 12, 1, 10, 0, 5, tzinfo=UTC) for r in store.rows("session_continuation"))


@pytest.mark.parametrize("batch_lines", [1, 5000])
def test_api_request_route_repl_mode_tag_system_notice_and_thinking_drop(tmp_path, batch_lines):
    path = tmp_path / "telemetry.jsonl"
    records = [
        # Pre-timestamp metadata records: must defer and flush on the first timestamp.
        {"type": "api-request-route", "provider": "anthropic", "credential": "oauth", "sessionId": "telemetry"},
        {"type": "repl-mode", "replMode": True, "sessionId": "telemetry"},
        {"type": "tag", "tag": "release-check", "sessionId": "telemetry"},
        {"type": "user", "sessionId": "telemetry", "uuid": "u-1",
         "timestamp": "2026-12-01T11:00:00Z", "message": {"role": "user", "content": "check"}},
        {"type": "repl-mode", "replMode": False, "sessionId": "telemetry"},
        # Invalid replMode must not emit a bogus event.
        {"type": "repl-mode", "replMode": "yes", "sessionId": "telemetry"},
        {"type": "system", "subtype": "informational", "uuid": "sys-info-1", "sessionId": "telemetry",
         "timestamp": "2026-12-01T11:00:02Z", "level": "info", "tag": "compacted_while_away",
         "content": "Conversation compacted while you were away"},
        {"type": "system", "subtype": "informational", "uuid": "sys-info-2", "sessionId": "telemetry",
         "timestamp": "2026-12-01T11:00:03Z", "level": "warning"},
        {"type": "attachment", "uuid": "att-td-1", "sessionId": "telemetry",
         "timestamp": "2026-12-01T11:00:04Z", "requestId": "req_fallback",
         "attachment": {
             "type": "thinking_drop",
             "newlyDropped": 3,
             "thinkingBlocksSent": 2,
             "thinkingTurnsSent": 1,
             "model": "synthetic-claude",
             "requestId": "req_td_1",
         }},
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    store = MemStore()
    ctx_file = FileContext(str(path), "claude-test/telemetry.jsonl", "claude-test", "claude", "test", None, "main")
    run_file(ClaudeParser, ctx_file, store, batch_lines=batch_lines)
    assert not [i for i in store.issues if i.kind == "unknown_type"]

    session = one(store, "session")
    assert session["model_provider"] == "anthropic"

    route = one(store, "session_event", kind="api_request_route")
    assert route["value"] == "anthropic" and route["detail"] == {"credential": "oauth"}
    assert route["ts"] == datetime(2026, 12, 1, 11, 0, 0, tzinfo=UTC)

    repls = sorted(by(store, "session_event", kind="repl_mode"), key=lambda r: r["byte_offset"])
    assert [r["value"] for r in repls] == ["true", "false"]

    tag = one(store, "session_event", kind="tag")
    assert tag["value"] == "release-check"

    notices = sorted(by(store, "session_event", kind="system_notice"), key=lambda r: r["event_uid"])
    assert [(n["value"], n["detail"]) for n in notices] == [
        ("compacted_while_away", {"tag": "compacted_while_away", "level": "info"}),
        ("warning", {"level": "warning"}),
    ]

    td = one(store, "session_event", kind="thinking_drop")
    assert td["value"] == "synthetic-claude"
    assert td["detail"] == {
        "newlyDropped": 3,
        "thinkingBlocksSent": 2,
        "thinkingTurnsSent": 1,
        "model": "synthetic-claude",
        "requestId": "req_td_1",
    }
    # thinking_drop stays out of ah.message (telemetry event only).
    assert not [m for m in store.rows("message") if (m.get("detail") or {}).get("source") == "thinking_drop"]


def test_repl_tool_call_populates_redacted_action_meta_and_merges_permission_outcome(tmp_path):
    from agent_history import model

    assert model.PARSER_VERSION_CLAUDE == "10"
    gh_tok = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz012345"
    base = {"sessionId": SID, "isSidechain": False, "userType": "external", "entrypoint": "cli"}
    lines = [
        {
            **base,
            "type": "assistant",
            "uuid": "rc-1",
            "timestamp": "2026-12-02T10:00:00Z",
            "message": {
                "id": "msg_rc_1",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_repl_normal",
                        "name": "REPL",
                        "input": {
                            "code": 'await tools.Read({file_path: "x"}); await tools.Bash({command: "git status"});',
                            "description": f"Inspect repo with {gh_tok}",
                        },
                    }
                ],
            },
        },
        {
            **base,
            "type": "user",
            "uuid": "rc-2",
            "timestamp": "2026-12-02T10:00:01Z",
            "toolDenialKind": "auto-mode",
            "permissionDecision": {
                "decision": "deny",
                "source": "classifier",
                "reasonType": "unsafe",
            },
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_repl_normal", "content": "Denied", "is_error": True}
                ],
            },
        },
        # Early result arriving before tool_use still merges cleanly without dropping REPL context.
        {
            **base,
            "type": "user",
            "uuid": "rc-3",
            "timestamp": "2026-12-02T10:00:02Z",
            "toolDenialKind": "user-rejected",
            "permissionDecision": {"decision": "deny", "source": "user"},
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_repl_early", "content": "User rejected", "is_error": True}
                ],
            },
        },
        {
            **base,
            "type": "assistant",
            "uuid": "rc-4",
            "timestamp": "2026-12-02T10:00:03Z",
            "message": {
                "id": "msg_rc_2",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_repl_early",
                        "name": "REPL",
                        "input": {
                            "code": 'tools["Bash"]({command: "pytest -q"});',
                            "description": "Run pytest",
                        },
                    }
                ],
            },
        },
    ]
    path = tmp_path / "repl_meta.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in lines))
    store = MemStore()
    run_file(ClaudeParser, FileContext(str(path), "claude-test/repl_meta.jsonl", "claude-test",
                                      "claude", "test", None, "main"), store)

    normal = one(store, "tool_call", call_uid="toolu_repl_normal")
    assert normal["outcome"] == "denied"
    assert normal["denial_kind"] == "auto-mode"
    assert normal["meta"]["inner_tools"] == ["Read", "Bash"]
    assert normal["meta"]["cmd_verbs"] == ["git"]
    assert normal["meta"]["cmd_verb"] == "git"
    assert normal["meta"]["description"] == "Inspect repo with [REDACTED]"
    assert gh_tok[:10] not in normal["meta"]["description"]
    assert normal["meta"]["permission_decision"] == "deny"
    assert normal["meta"]["permission_source"] == "classifier"
    assert normal["meta"]["permission_reason"] == "unsafe"

    early = one(store, "tool_call", call_uid="toolu_repl_early")
    assert early["outcome"] == "denied"
    assert early["meta"]["inner_tools"] == ["Bash"]
    assert early["meta"]["cmd_verbs"] == ["pytest"]
    assert early["meta"]["cmd_verb"] == "pytest"
    assert early["meta"]["description"] == "Run pytest"
    assert early["meta"]["permission_decision"] == "deny"
    assert early["meta"]["permission_source"] == "user"

    # tool_io stays unredacted per CONTRACT.md.
    io_normal = one(store, "tool_io", io_uid="toolu_repl_normal")
    assert gh_tok in io_normal["input_text"]


FORK_ORIGIN = "22222222-2222-4222-8222-222222222222"
FORK_STEM = f"{FORK_ORIGIN}.fork-host-a-0123456789ab"
FOREIGN = "33333333-3333-4333-8333-333333333333"


def parse_named(tmp_path, stem: str, sids: list[str], batch_lines: int,
                untimed: tuple[int, ...] = (), *, state: dict | None = None) -> MemStore:
    path = tmp_path / f"{stem}.jsonl"
    path.write_text("".join(
        json.dumps({"type": "user", "sessionId": sid, "uuid": f"u-name-{n}",
                    **({} if n in untimed else {"timestamp": f"2026-12-01T10:00:0{n}Z"}),
                    "message": {"role": "user", "content": "synthetic"}}) + "\n"
        for n, sid in enumerate(sids)))
    store = MemStore()
    ctx_file = FileContext(str(path), f"claude-test/projects/-p/{stem}.jsonl", "claude-test",
                           "claude", "test", None, "main")
    run_file(ClaudeParser, ctx_file, store, batch_lines=batch_lines, state=state)
    return store


def mismatches(store: MemStore) -> list[int | None]:
    return [i.line_number for i in store.issues if i.kind == "session_mismatch"]


def links(store: MemStore) -> set[tuple[str, str, str, str]]:
    return {(r["child_uid"], r["parent_uid"], r["kind"], r["evidence"])
            for r in store.rows("session_continuation")}


@pytest.mark.parametrize("batch_lines", [1, 5000])
def test_fork_file_name_is_not_a_session_mismatch(tmp_path, batch_lines):
    store = parse_named(tmp_path, FORK_STEM, [FORK_ORIGIN, FORK_ORIGIN], batch_lines)
    assert mismatches(store) == []
    assert links(store) == {(FORK_STEM, FORK_ORIGIN, "other", "sessionId_mismatch")}
    assert {r["session"].session_uid for r in store.rows("session")} == {FORK_STEM}


@pytest.mark.parametrize("batch_lines", [1, 5000])
def test_fork_file_still_reports_a_real_session_mismatch(tmp_path, batch_lines):
    store = parse_named(tmp_path, FORK_STEM, [FORK_ORIGIN, FOREIGN, FOREIGN], batch_lines)
    assert mismatches(store) == [2]
    assert (FORK_STEM, FORK_ORIGIN, "other", "sessionId_mismatch") in links(store)


@pytest.mark.parametrize("batch_lines", [1, 5000])
def test_fork_file_links_once_a_matching_record_has_a_timestamp(tmp_path, batch_lines):
    store = parse_named(tmp_path, FORK_STEM, [FORK_ORIGIN] * 3, batch_lines, untimed=(0,))
    assert mismatches(store) == []
    assert links(store) == {(FORK_STEM, FORK_ORIGIN, "other", "sessionId_mismatch")}
    assert [r["ts"] for r in store.rows("session_continuation")] == [
        datetime(2026, 12, 1, 10, 0, 1, tzinfo=UTC)]


@pytest.mark.parametrize("batch_lines", [1, 5000])
@pytest.mark.parametrize("stem, intervening_sid, unrelated_sid", [
    (SID, SID, FORK_ORIGIN),
    (FORK_STEM, FORK_ORIGIN, SID),
])
def test_session_mismatch_links_once_on_later_timestamped_record(
    tmp_path, batch_lines, stem, intervening_sid, unrelated_sid,
):
    store = parse_named(tmp_path, stem,
                        [FOREIGN, intervening_sid, unrelated_sid, FOREIGN, FOREIGN, FOREIGN, unrelated_sid],
                        batch_lines, untimed=(0, 3))
    assert mismatches(store) == [1]
    expected = {FOREIGN: datetime(2026, 12, 1, 10, 0, 4, tzinfo=UTC)}
    if stem == FORK_STEM:
        expected[FORK_ORIGIN] = datetime(2026, 12, 1, 10, 0, 1, tzinfo=UTC)
    assert links(store) == {(stem, parent, "other", "sessionId_mismatch") for parent in expected}, (
        "missing or incorrect continuation for the first mismatch"
    )
    assert {row["parent_uid"]: row["ts"] for row in store.rows("session_continuation")} == expected


def test_session_mismatch_checkpoint_without_parent_does_not_guess(tmp_path):
    # Older checkpoints record whether the two latches fired, but not which foreign ID was seen.
    store = parse_named(tmp_path, FORK_STEM, [FOREIGN, FORK_ORIGIN], 1,
                        state={"mismatch": True, "fork_linked": True})
    assert mismatches(store) == []
    assert links(store) == set()


@pytest.mark.parametrize("stem", [
    FORK_ORIGIN[:-1] + "9",                        # an ordinary file under another name
    f"{FORK_ORIGIN}.fork-0123456789ab",            # no machine
    f"{FORK_ORIGIN}.fork-host-a-0123456789a",      # 11 hex
    f"{FORK_ORIGIN}.fork-host-a-0123456789abc",    # 13 hex
    f"{FORK_ORIGIN}.fork-host-a-0123456789AB",     # upper case
    f"{FORK_STEM}.copy",                           # suffix not last
])
def test_other_file_names_still_report_a_session_mismatch(tmp_path, stem):
    store = parse_named(tmp_path, stem, [FORK_ORIGIN], 5000)
    assert mismatches(store) == [1]
    assert links(store) == {(stem, FORK_ORIGIN, "other", "sessionId_mismatch")}

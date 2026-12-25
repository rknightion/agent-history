"""Antigravity raw capture (.agy.jsonl) in the efficiency collector and the checkout observer."""

import json
import subprocess
from datetime import UTC, datetime

import opencode_native as oc
import pytest

from agent_history.config import parse_config
from agent_history.efficiency import classify_tool_result
from agent_history.efficiency import parser as rules
from agent_history.metrics import checkout
from agent_history.metrics.efficiency import EfficiencyCollector

ROOT = "11111111-1111-4111-8111-111111111111"
CHILD = "22222222-2222-4222-8222-222222222222"
LONE = "33333333-3333-4333-8333-333333333333"
NS = "antigravity-local"


def step(conversation, index, kind, status="DONE", source="MODEL", second=None, **fields):
    body = {
        "step_index": index,
        "source": source,
        "type": kind,
        "status": status,
        "created_at": f"2026-01-01T00:00:{index if second is None else second:02d}Z",
        **fields,
    }
    return {
        "format": "agy.raw.v1",
        "record": "step",
        "key": str(index),
        "uuid": "synthetic",
        "capturedAt": "2026-01-01T00:01:00Z",
        "conversationId": conversation,
        "step": body,
    }


def lines(*records):
    return "".join(json.dumps(record, separators=(",", ":")) + "\n" for record in records)


def value(families, name, **labels):
    return sum(
        s.value
        for f in families
        if f.name == name
        for s in f.samples
        if all(dict(s.labels).get(k) == v for k, v in labels.items())
    )


def collect(tmp_path, home):
    config = parse_config(
        {"sources": {NS: str(home)}, "efficiency": {"baseline_ts": 0, "first_parse_days": 100000}}
    )
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    return EfficiencyCollector(config, state).collect()


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_conversation_ids_and_session_keys():
    raw = f"{NS}/projects/-unknown-workspace/{ROOT}.agy.jsonl"
    assert rules.efficiency_agy_conversation(raw) == ("raw", ROOT)
    assert rules.efficiency_agy_conversation(f"{NS}/projects/-p/{ROOT}.jsonl") == ("legacy", ROOT)
    # A legacy subagent file's conversation is the child, not the root that owns the directory.
    legacy_child = f"{NS}/projects/-p/{ROOT}/subagents/agent-{CHILD}.jsonl"
    assert rules.efficiency_agy_conversation(legacy_child) == ("legacy", CHILD)
    assert rules.efficiency_agy_conversation(f"claude-x/projects/-p/{ROOT}.jsonl") is None
    assert rules.efficiency_session_keys(raw, {}) == (f"antigravity\t{ROOT}\t", None)
    assert rules.efficiency_session_keys(raw, {"parent": ROOT}) == (
        f"antigravity\t{ROOT}\t",
        f"antigravity\t{ROOT}\t",
    )
    # The legacy keys are unchanged.
    assert rules.efficiency_session_keys(legacy_child, {}) == (
        f"antigravity\t{ROOT}\t{CHILD}",
        f"antigravity\t{ROOT}\t",
    )


def test_raw_steps_are_counted_once_by_their_folded_meaning(tmp_path):
    home = tmp_path / "home"
    records = [
        step(
            ROOT,
            0,
            "USER_INPUT",
            source="USER_EXPLICIT",
            content="<USER_REQUEST>\nhello\n</USER_REQUEST>",
        ),
        {
            "format": "agy.raw.v1",
            "record": "workspace",
            "key": "hook",
            "conversationId": ROOT,
            "paths": ["/x"],
        },
        {
            "format": "agy.raw.v1",
            "record": "capture",
            "key": "capture",
            "conversationId": ROOT,
            "capture": {},
        },
        {
            "format": "agy.raw.v1",
            "record": "raw_line",
            "key": "unkeyed-1",
            "conversationId": ROOT,
            "line": "unparsed raw line",
        },
        # Still RUNNING: not a model call yet.
        step(ROOT, 1, "PLANNER_RESPONSE", status="RUNNING", model="m-one"),
        # Its rewrite settles it: counted once, with its tokens.
        step(
            ROOT,
            1,
            "PLANNER_RESPONSE",
            model="m-one",
            input_tokens=10,
            cache_read_tokens=4,
            output_tokens=3,
            tool_calls=[{"name": "run_command", "args": {"CommandLine": "make test"}}],
        ),
        step(ROOT, 2, "GENERIC", status="RUNNING", content="Tool is running as a background task"),
        # A backgrounded result later turns DONE: a rewrite of a step already paired.
        step(ROOT, 2, "GENERIC", second=40, content="done"),
        step(
            ROOT,
            3,
            "PLANNER_RESPONSE",
            model="m-one",
            input_tokens=20,
            cache_read_tokens=10,
            output_tokens=5,
            tool_calls=[
                {
                    "name": "invoke_subagent",
                    "args": {"Prompt": "go", "TypeName": "worker", "Model": "m-two"},
                }
            ],
        ),
        step(ROOT, 4, "GENERIC", status="ERROR", error="refused", content="failed"),
        step(ROOT, 5, "CHECKPOINT", content="summary"),
        step(ROOT, 6, "ERROR_MESSAGE", source="SYSTEM", content="boom"),
        step(ROOT, 7, "GENERIC", status="CANCELED", source="SYSTEM"),
        # Not an agy.raw.v1 record: never read as a Claude line.
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:00:09Z",
            "message": {"id": "x", "usage": {"input_tokens": 99}},
        },
    ]
    write(home / f"projects/-x/{ROOT}.agy.jsonl", lines(*records))
    families = collect(tmp_path, home)
    assert value(families, "agent_efficiency_llm_calls_total") == 2
    assert value(families, "agent_efficiency_input_tokens_total", cache="hit") == 14
    assert value(families, "agent_efficiency_input_tokens_total", cache="miss") == 30
    assert value(families, "agent_efficiency_output_tokens_total") == 8
    assert value(families, "agent_efficiency_tool_calls_total", **{"class": "work"}) == 1
    assert value(families, "agent_efficiency_tool_calls_total", **{"class": "orchestrate"}) == 1
    assert value(families, "agent_efficiency_spawns_total") == 1
    assert value(families, "agent_efficiency_tool_failures_total", **{"class": "orchestrate"}) == 1
    assert value(families, "agent_efficiency_compactions_total") == 1
    assert value(families, "agent_efficiency_turn_errors_total", kind="api_error") == 1
    assert value(families, "agent_efficiency_turn_errors_total", kind="aborted") == 1
    assert value(families, "agent_efficiency_malformed_records_total") == 0
    # A second collection with nothing new changes nothing.
    assert value(collect(tmp_path, home), "agent_efficiency_llm_calls_total") == 2


# (tool, args, result status, tool class, trigger of the next model call)
NATIVE_TOOLS = [
    ("send_message", {"Recipient": "lane", "Message": "x"}, "DONE", "orchestrate", "orchestrate"),
    (
        "invoke_subagent",
        {"Prompt": "x", "TypeName": "worker"},
        "DONE",
        "orchestrate",
        "orchestrate",
    ),
    ("manage_task", {"Action": "status", "TaskId": "c/task-1"}, "DONE", "status", "status"),
    ("manage_task", {"Action": "kill", "TaskId": "c/task-1"}, "DONE", "orchestrate", "orchestrate"),
    ("manage_task", {"Action": "send_input", "Input": "y"}, "DONE", "work", "work"),
    ("manage_subagents", {"Action": "list"}, "DONE", "status", "status"),
    ("manage_subagents", {"Action": "delete"}, "DONE", "orchestrate", "orchestrate"),
    ("schedule", {"DurationSeconds": 600, "Prompt": "check"}, "DONE", "wait", "wait"),
    ("ask_question", {"Question": "which?"}, "DONE", "human", "human"),
    ("read_file", {"Path": "/tmp/a"}, "DONE", "work", "work"),
    ("run_command", {"CommandLine": "git status"}, "DONE", "status", "status"),
    ("run_command", {"CommandLine": "git status && just check"}, "DONE", "work", "work"),
    ("run_command", {"CommandLine": "just test; sleep 2"}, "DONE", "work", "work"),
    ("run_command", {"CommandLine": "sleep 2; true"}, "DONE", "wait", "wait"),
    ("run_command", {"CommandLine": "git status | head; just test"}, "DONE", "status", "status"),
    ("run_command", {"CommandLine": "sleep 10"}, "DONE", "wait", "wait"),
    # A poll that finished delivered something; a cancelled one only waited.
    ("run_command", {"CommandLine": "gh run watch 7"}, "DONE", "wait", "event"),
    ("run_command", {"CommandLine": "gh run watch 7"}, "CANCELED", "wait", "wait"),
    # agy moved the command to the background: the next call follows a launch.
    ("run_command", {"CommandLine": "gh run watch 7"}, "RUNNING", "wait", "work"),
    ("run_command", {"CommandLine": "git status"}, "RUNNING", "status", "work"),
]


@pytest.mark.parametrize("name,args,status,cls,trigger", NATIVE_TOOLS)
def test_native_tools_classify_as_the_catalogue_does(tmp_path, name, args, status, cls, trigger):
    # The streaming collector and ah.eff_result / classify_tool_result read the same names.
    assert classify_tool_result("antigravity", name, args, {"status": status}) == trigger
    home = tmp_path / "home"
    records = [
        step(
            ROOT, 0, "USER_INPUT", source="USER_EXPLICIT", content="<USER_REQUEST>go</USER_REQUEST>"
        ),
        step(
            ROOT,
            1,
            "PLANNER_RESPONSE",
            model="m-one",
            input_tokens=10,
            output_tokens=1,
            tool_calls=[{"name": name, "args": args}],
        ),
        step(ROOT, 2, "GENERIC", status=status, content="result"),
        step(ROOT, 3, "PLANNER_RESPONSE", model="m-one", input_tokens=10, output_tokens=1),
    ]
    write(home / f"projects/-x/{ROOT}.agy.jsonl", lines(*records))
    families = collect(tmp_path, home)
    assert value(families, "agent_efficiency_tool_calls_total") == 1
    assert value(families, "agent_efficiency_tool_calls_total", **{"class": cls}) == 1
    assert value(families, "agent_efficiency_llm_calls_total") == 2
    assert value(families, "agent_efficiency_llm_calls_total", trigger="user") == 1
    assert value(families, "agent_efficiency_llm_calls_total", trigger=trigger) == (
        2 if trigger == "user" else 1
    )


def test_a_subagent_conversation_is_a_worker_naming_its_parent(tmp_path):
    home = tmp_path / "home"
    write(
        home / f"projects/-x/{CHILD}.agy.jsonl",
        lines(
            step(
                CHILD, 0, "SYSTEM_MESSAGE", source="SYSTEM", content=f"sender={ROOT}\nDo the task"
            ),
            step(CHILD, 1, "PLANNER_RESPONSE", model="m-one", input_tokens=5, output_tokens=1),
        ),
    )
    families = collect(tmp_path, home)
    assert (
        value(families, "agent_efficiency_llm_calls_total", role="worker", trigger="agent_msg") == 1
    )
    state = json.loads((tmp_path / "state" / "efficiency-state.json").read_text())
    (entry,) = state["files"].values()
    assert entry["parent"] == ROOT
    assert entry["tid"] == CHILD


@pytest.mark.parametrize("namespace,suffix", [(NS, ".agy.jsonl"), ("opencode-local", ".v2.jsonl")])
def test_a_native_lane_file_is_in_flight_for_the_root_it_names(namespace, suffix):
    now = 1_000_000.0
    root = {"role": "root", "proto": "v5.5", "tid": ROOT, "in_task": True, "last": now - 10}
    lane = {"role": "worker", "parent": ROOT, "tid": CHILD, "in_task": True, "last": now - 20}

    def stalled(files):
        rendered = {}
        metrics = type(
            "Metrics",
            (),
            {"add": lambda _self, name, amount, *_a, **_k: rendered.__setitem__(name, amount)},
        )()
        rules.efficiency_emit_stalls(metrics, files, {namespace}, now)
        return rendered["agent_efficiency_roots_without_lanes"]

    files = {f"{namespace}/projects/-x/{ROOT}{suffix}": root}
    assert stalled(files) == 1
    assert stalled({**files, f"{namespace}/projects/-y/{CHILD}{suffix}": lane}) == 0


@pytest.mark.parametrize("agent", ["antigravity", "opencode"])
def test_active_native_lane_clears_idle_worker_gauge(tmp_path, monkeypatch, agent):
    now = datetime(2026, 1, 1, 0, 1, 0, tzinfo=UTC).timestamp()
    monkeypatch.setattr("agent_history.metrics.efficiency.time.time", lambda: now)
    namespace = f"{agent}-local"
    home = tmp_path / "home"
    state = tmp_path / "state"
    state.mkdir()
    config = parse_config(
        {
            "sources": {namespace: str(home)},
            "efficiency": {"baseline_ts": 0, "first_parse_days": 100000},
        }
    )

    if agent == "antigravity":
        write(
            home / f"projects/-x/{ROOT}.agy.jsonl",
            lines(
                step(
                    ROOT,
                    0,
                    "USER_INPUT",
                    source="USER_EXPLICIT",
                    second=10,
                    content="<USER_REQUEST>\nContract: loop-v5.5\ngo\n</USER_REQUEST>",
                ),
                step(
                    ROOT,
                    1,
                    "PLANNER_RESPONSE",
                    second=20,
                    model="m-one",
                    input_tokens=10,
                    output_tokens=1,
                    tool_calls=[
                        {"name": "invoke_subagent", "args": {"Prompt": "go", "TypeName": "worker"}}
                    ],
                ),
            ),
        )
        lane_path = home / f"projects/-y/{CHILD}.agy.jsonl"
        lane_text = lines(
            step(
                CHILD,
                0,
                "SYSTEM_MESSAGE",
                source="SYSTEM",
                second=30,
                content=f"sender={ROOT}\nDo the task",
            ),
            step(
                CHILD,
                1,
                "PLANNER_RESPONSE",
                second=40,
                model="m-one",
                input_tokens=5,
                output_tokens=1,
                tool_calls=[{"name": "read_file", "args": {"Path": "/tmp/a"}}],
            ),
        )
    else:
        ms = int((now - 50) * 1000)
        write(
            home / f"projects/-x/{ROOT}.v2.jsonl",
            lines(
                oc.session(ROOT, ms),
                oc.user(ROOT, "u1", ms + 1000, "Contract: loop-v5.5\ngo"),
                oc.assistant(
                    ROOT,
                    "a1",
                    ms + 2000,
                    [oc.tool(0, "c1", "subagent", ms + 2000, input={"agent": "worker"})],
                    tokens=oc.tokens(10, 1),
                    finish=None,
                ),
            ),
        )
        lane_path = home / f"projects/-y/{CHILD}.v2.jsonl"
        lane_text = lines(
            oc.session(CHILD, ms + 3000, parent=ROOT),
            oc.user(CHILD, "u1", ms + 4000, "Do the task"),
            oc.assistant(
                CHILD,
                "a1",
                ms + 5000,
                [oc.tool(0, "c1", "shell", ms + 5000, status="running", input={"command": "ls"})],
                tokens=oc.tokens(5, 1),
                finish=None,
            ),
        )

    before = EfficiencyCollector(config, state).collect()
    assert (
        value(
            before,
            "agent_efficiency_active_roots_with_idle_workers",
            agent=agent,
            namespace=namespace,
        )
        == 1
    )
    assert (
        value(
            before,
            "agent_efficiency_roots_without_lanes",
            agent=agent,
            namespace=namespace,
        )
        == 1
    )

    write(lane_path, lane_text)
    after = EfficiencyCollector(config, state).collect()
    assert (
        value(
            after,
            "agent_efficiency_active_roots_with_idle_workers",
            agent=agent,
            namespace=namespace,
        )
        == 0
    )
    assert (
        value(
            after,
            "agent_efficiency_roots_without_lanes",
            agent=agent,
            namespace=namespace,
        )
        == 0
    )


def test_a_legacy_file_is_superseded_only_by_a_raw_sibling_in_its_namespace(tmp_path):
    home = tmp_path / "home"
    other = tmp_path / "other"
    legacy = '{"type":"user","timestamp":"2026-01-01T00:00:00Z","message":{"content":"hi"}}\n'
    write(home / f"projects/-a/{ROOT}.jsonl", legacy)
    write(home / f"projects/-a/{ROOT}/subagents/agent-{CHILD}.jsonl", legacy)
    write(home / f"projects/-a/{LONE}.jsonl", legacy)
    # The raw files sit under other workspace groupings: the match is by conversation id.
    write(
        home / f"projects/-unknown-workspace/{ROOT}.agy.jsonl", lines(step(ROOT, 0, "USER_INPUT"))
    )
    write(home / f"projects/-b/{CHILD}.agy.jsonl", lines(step(CHILD, 0, "USER_INPUT")))
    write(other / f"projects/-a/{ROOT}.jsonl", legacy)
    config = parse_config({"sources": {NS: str(home), "antigravity-other": str(other)}})
    names = sorted(EfficiencyCollector(config, tmp_path).inventory())
    assert names == sorted(
        [
            f"{NS}/projects/-a/{LONE}.jsonl",
            f"{NS}/projects/-unknown-workspace/{ROOT}.agy.jsonl",
            f"{NS}/projects/-b/{CHILD}.agy.jsonl",
            f"antigravity-other/projects/-a/{ROOT}.jsonl",
        ]
    )


def test_what_the_superseded_legacy_file_counted_is_not_counted_again(tmp_path):
    home = tmp_path / "home"

    def call(second, ident):
        return {
            "type": "assistant",
            "timestamp": f"2026-01-01T00:00:{second:02d}Z",
            "message": {
                "id": ident,
                "model": "m-one",
                "usage": {"input_tokens": 10, "output_tokens": 1},
                "content": [],
            },
        }

    write(home / f"projects/-a/{ROOT}.jsonl", lines(call(1, "a"), call(2, "b")))
    assert value(collect(tmp_path, home), "agent_efficiency_llm_calls_total") == 2
    # The raw capture of the same conversation repeats those two calls and adds a third.
    planner = {"model": "m-one", "input_tokens": 10, "output_tokens": 1}
    write(
        home / f"projects/-unknown-workspace/{ROOT}.agy.jsonl",
        lines(
            step(ROOT, 1, "PLANNER_RESPONSE", second=1, **planner),
            step(ROOT, 2, "PLANNER_RESPONSE", second=2, **planner),
            step(ROOT, 3, "PLANNER_RESPONSE", second=3, **planner),
        ),
    )
    assert value(collect(tmp_path, home), "agent_efficiency_llm_calls_total") == 3


def _git(path, origin="https://github.com/example/widget.git"):
    path.mkdir()
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
    return path


def test_checkout_observer_reads_the_raw_capture_workspace_and_subagent_link(tmp_path):
    repo = _git(tmp_path / "checkout")
    other = _git(tmp_path / "other", origin="https://github.com/example/other.git")
    config = parse_config({"identities": {"git_owners": ["github.com/example"]}})
    launch = (
        "<USER_REQUEST>\nYou are the root. Write codex/closeout-widget-loop1.md\n</USER_REQUEST>"
    )

    def workspace(conversation, key, path):
        return {
            "format": "agy.raw.v1",
            "record": "workspace",
            "key": key,
            "conversationId": conversation,
            "paths": [str(path)],
        }

    def source(name, records):
        path = write(tmp_path / name, lines(*records))
        stat = path.stat()
        return path, stat.st_size, stat.st_mtime_ns

    sources = {
        # The process log names another directory first; the hook's word outranks it.
        f"{NS}/projects/-x/{ROOT}.agy.jsonl": source(
            "root.agy.jsonl",
            [
                workspace(ROOT, "cli_log", other),
                workspace(ROOT, "hook", repo),
                step(ROOT, 0, "USER_INPUT", source="USER_EXPLICIT", content=launch),
            ],
        ),
        # A subagent conversation's brief is never a launch, even with the same words.
        f"{NS}/projects/-x/{CHILD}.agy.jsonl": source(
            "child.agy.jsonl",
            [
                workspace(CHILD, "hook", other),
                step(CHILD, 0, "SYSTEM_MESSAGE", source="SYSTEM", content=f"sender={ROOT}"),
                step(CHILD, 1, "USER_INPUT", source="USER_EXPLICIT", content=launch),
            ],
        ),
    }
    state = {}
    summary = checkout.observe(config, sources, state)
    assert summary["count"] == 1
    assert summary["complete"]
    entries = state["checkout_files"]
    assert entries[f"{NS}/projects/-x/{ROOT}.agy.jsonl"]["root_cwd"] == str(repo)
    assert entries[f"{NS}/projects/-x/{CHILD}.agy.jsonl"]["child"] is True
    assert "root_cwd" not in entries[f"{NS}/projects/-x/{CHILD}.agy.jsonl"]

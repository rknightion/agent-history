"""Synthetic OpenCode native ("opencode.v2") transcripts, built in code for the tests.

Every value here is invented: session ids, paths, prompts and outputs. The shapes follow the frozen
exporter and plugin format (CONTRACT.md, "OpenCode native transcripts").
"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = "ses_0001synthroot"
CHILD = "ses_0002synthchild"
GRANDCHILD = "ses_0003synthgrand"
CWD = "/home/tester/repo"
PROJECT = "-home-tester-repo"
NAMESPACE = "opencode-work"
T0 = 1_790_000_000_000  # epoch milliseconds
MODEL = {"id": "synthetic-model", "providerID": "synthprov", "variant": "high"}
EXEC_CALL = "call_exec1"
SPAWN_CALL = "call_spawn1"
SHELL_OK = "call_shell_ok"
SHELL_FAIL = "call_shell_fail"
NESTED_READ = "call_nested_read"
NESTED_SHELL = "call_nested_shell"
SYSTEM_TEXT = "You are a synthetic assistant.\n\nFollow the synthetic rules."


def iso(ms: int) -> str:
    return (
        datetime.fromtimestamp(ms / 1000, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def envelope(record: str, sid: str, ms: int, key: str, **payload: Any) -> dict[str, Any]:
    digest = hashlib.sha256(json.dumps([record, key, payload], sort_keys=True).encode()).digest()
    line = {
        "format": "opencode.v2",
        "record": record,
        "uuid": str(uuid.UUID(bytes=digest[:16])),
        "timestamp": iso(ms),
    }
    return {**line, "sessionId": sid, **payload}


def session(
    sid: str,
    ms: int,
    *,
    parent: str | None = None,
    title: str | None = "Synthetic title",
    agent: str = "build",
    fork: str | None = None,
) -> dict[str, Any]:
    columns = {
        "id": sid,
        "project_id": "prj_synth",
        "workspace_id": None,
        "parent_id": parent,
        "fork_session_id": fork,
        "fork_boundary": None,
        "slug": "synthetic",
        "directory": CWD,
        "path": None,
        "title": title,
        "version": "2.4.3",
        "metadata": None,
        "cost": 0.05,
        "tokens_input": 0,
        "tokens_output": 0,
        "tokens_reasoning": 0,
        "tokens_cache_read": 0,
        "tokens_cache_write": 0,
        "revert": None,
        "permission": None,
        "agent": agent,
        "model": MODEL,
        "time_created": ms,
        "time_updated": ms,
        "time_idle": None,
        "idle_outcome": None,
        "time_compacting": None,
        "time_archived": None,
    }
    return envelope("session", sid, ms, sid, session=columns, cwd=CWD, gitBranch="main")


def message(
    sid: str,
    mid: str,
    mtype: str,
    ms: int,
    data: dict[str, Any],
    *,
    parts: list | None = None,
    settled: bool = True,
    seq: int = 0,
) -> dict[str, Any]:
    data = {**data, "time": {"created": ms, **data.get("time", {})}}
    body = {
        "id": mid,
        "seq": seq,
        "type": mtype,
        "time_created": ms,
        "time_updated": ms,
        "data": data,
    }
    return envelope(
        "message",
        sid,
        ms,
        mid,
        message=body,
        parts=parts or [],
        settled=settled,
        cwd=CWD,
        gitBranch="main",
    )


def part(ordinal: int, data: dict[str, Any], ms: int) -> dict[str, Any]:
    return {
        "ordinal": ordinal,
        "type": data["type"],
        "call_id": data.get("id"),
        "time_created": ms,
        "time_updated": ms,
        "data": data,
    }


def tool(
    ordinal: int,
    call_id: str,
    name: str,
    ms: int,
    *,
    status: str = "completed",
    input: Any = None,
    text: str | None = "done",
    metadata: dict | None = None,
    error: dict | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {"status": status, "input": input if input is not None else {}}
    if status in ("completed", "error") and text is not None:
        state["content"] = [{"type": "text", "text": text}]
    if metadata is not None:
        state["metadata"] = metadata
    if error is not None:
        state["error"] = error
    times = {"created": ms, "ran": ms + 10}
    if status in ("completed", "error"):
        times["completed"] = ms + 500
    return part(
        ordinal, {"type": "tool", "id": call_id, "name": name, "state": state, "time": times}, ms
    )


def text(ordinal: int, body: str, ms: int) -> dict[str, Any]:
    return part(ordinal, {"type": "text", "text": body}, ms)


def reasoning(ordinal: int, body: str, ms: int, native: dict | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {"type": "reasoning", "text": body}
    if native is not None:
        data["native"] = native
    return part(ordinal, data, ms)


def assistant(
    sid: str,
    mid: str,
    ms: int,
    parts: list,
    *,
    tokens: dict | None = None,
    cost: float | None = None,
    finish: str | None = "stop",
    settled: bool = True,
    error: dict | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {"agent": "build", "model": MODEL, "content": []}
    if tokens is not None:
        data["tokens"] = tokens
    if cost is not None:
        data["cost"] = cost
    if finish is not None:
        data["finish"] = finish
        data["rawFinish"] = finish
    if error is not None:
        data["error"] = error
    times = {"firstToken": ms + 200, "streamed": ms + 900}
    if settled:
        times["completed"] = ms + 1000
    data["time"] = times
    return message(sid, mid, "assistant", ms, data, parts=parts, settled=settled)


def tokens(
    input: int, output: int, reasoning: int = 0, read: int = 0, write: int = 0
) -> dict[str, Any]:
    return {
        "input": input,
        "output": output,
        "reasoning": reasoning,
        "cache": {"read": read, "write": write},
    }


def user(sid: str, mid: str, ms: int, body: str, files: list | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {"text": body}
    if files is not None:
        data["files"] = files
    return message(sid, mid, "user", ms, data)


def idle(sid: str, mid: str, ms: int, outcome: str = "succeeded") -> dict[str, Any]:
    return message(sid, mid, "idle", ms, {"outcome": outcome})


def root_records() -> list[dict[str, Any]]:
    """A root session that exercises every mapping the native parser owns."""
    t = T0
    note = base64.b64encode(b"synthetic note\n").decode()
    shell_ok_out = "[main 1a2b3c4] synthetic change\n 1 file changed, 1 insertion(+)\n"
    return [
        session(ROOT, t),
        envelope(
            "instructions",
            ROOT,
            t + 1,
            ROOT,
            epochStart=0,
            throughSeq=0,
            initial={"agents": "Synthetic project rules."},
            current={"agents": "Synthetic project rules."},
        ),
        user(
            ROOT,
            "msg_u1",
            t + 1000,
            "Please make the synthetic change.",
            files=[
                {
                    "data": note,
                    "mime": "text/plain",
                    "source": {"type": "inline"},
                    "name": "note.txt",
                }
            ],
        ),
        assistant(
            ROOT,
            "msg_a1",
            t + 2000,
            [
                reasoning(0, "Thinking about the change.", t + 2000),
                text(1, "I will commit it.", t + 2000),
                tool(
                    2,
                    SHELL_OK,
                    "shell",
                    t + 2000,
                    input={"command": "git commit -am synthetic"},
                    text=shell_ok_out,
                    metadata={"truncated": False, "exit": 0},
                ),
                tool(
                    3,
                    SHELL_FAIL,
                    "shell",
                    t + 2000,
                    input={"command": "false"},
                    text="Exit code: 2",
                    metadata={"truncated": False, "exit": 2},
                ),
            ],
            tokens=tokens(100, 20, 30, 50, 10),
            cost=0.0123,
            finish="tool-calls",
        ),
        assistant(
            ROOT,
            "msg_a2",
            t + 4000,
            [
                reasoning(0, "", t + 4000, native={"encrypted_content": "opaque-bytes"}),
                tool(1, "call_read", "read", t + 4000, input={"path": CWD + "/a.txt"}, text="line"),
                tool(
                    2,
                    "call_edit",
                    "edit",
                    t + 4000,
                    input={"path": CWD + "/a.txt", "old": "x", "new": "y"},
                    metadata={
                        "files": [
                            {
                                "file": CWD + "/a.txt",
                                "patch": "",
                                "status": "modified",
                                "additions": 3,
                                "deletions": 1,
                            }
                        ]
                    },
                ),
                tool(
                    3,
                    "call_write",
                    "write",
                    t + 4000,
                    input={"path": CWD + "/new.txt", "content": "one\ntwo\n"},
                    text="Created file successfully: " + CWD + "/new.txt",
                ),
                tool(
                    4,
                    "call_patch",
                    "patch",
                    t + 4000,
                    input={"patchText": "*** Begin Patch"},
                    metadata={
                        "files": [
                            {
                                "file": CWD + "/added.txt",
                                "patch": "",
                                "status": "added",
                                "additions": 4,
                                "deletions": 0,
                            },
                            {
                                "file": CWD + "/gone.txt",
                                "patch": "",
                                "status": "deleted",
                                "additions": 0,
                                "deletions": 2,
                            },
                        ]
                    },
                ),
                tool(
                    5,
                    EXEC_CALL,
                    "execute",
                    t + 4000,
                    input={"code": "await tools.read({path: 'b'})"},
                    text="Error: inner call failed",
                    metadata={
                        "toolCalls": [
                            {"tool": "read", "status": "completed"},
                            {"tool": "shell", "status": "error"},
                        ],
                        "error": True,
                        "files": [
                            {
                                "file": CWD + "/b.txt",
                                "status": "modified",
                                "additions": 2,
                                "deletions": 0,
                            }
                        ],
                    },
                ),
                tool(
                    6,
                    SPAWN_CALL,
                    "subagent",
                    t + 4000,
                    input={
                        "agent": "explore",
                        "description": "Look around",
                        "prompt": "Find the synthetic thing.",
                    },
                    text="The subagent is working in the background.",
                    metadata={"sessionID": CHILD, "status": "running"},
                ),
                tool(
                    7,
                    "call_denied",
                    "shell",
                    t + 4000,
                    status="error",
                    input={"command": "rm -rf /tmp/x"},
                    text=None,
                    error={"type": "permission.rejected", "message": "rejected"},
                ),
                tool(
                    8,
                    "call_aborted",
                    "glob",
                    t + 4000,
                    status="error",
                    input={"pattern": "*"},
                    text=None,
                    error={"type": "aborted", "message": "Tool execution interrupted"},
                ),
                tool(
                    9,
                    "call_timeout",
                    "shell",
                    t + 4000,
                    input={"command": "sleep 999"},
                    text="Command timed out",
                    metadata={"truncated": True, "timeout": True},
                ),
            ],
            tokens=tokens(200, 10, 0, 100, 0),
            cost=0.002,
            finish="tool-calls",
        ),
        message(
            ROOT,
            "msg_s1",
            "synthetic",
            t + 9000,
            {
                "text": '<background-result kind="subagent">\nFound it.\n</background-result>',
                "description": "Look around",
                "metadata": {
                    "source": "subagent",
                    "childID": CHILD,
                    "agent": "explore",
                    "state": "completed",
                },
            },
        ),
        message(
            ROOT,
            "msg_c1",
            "compaction",
            t + 10000,
            {
                "status": "completed",
                "reason": "auto",
                "summary": "Synthetic summary of the work.",
                "model": MODEL,
                "tokens": tokens(500, 40),
                "cost": 0.01,
            },
        ),
        message(
            ROOT,
            "msg_m1",
            "model-switched",
            t + 10500,
            {"model": {"id": "other-model", "providerID": "synthprov"}, "previous": MODEL},
        ),
        assistant(
            ROOT,
            "msg_a3",
            t + 11000,
            [text(0, "Status: complete\n\nAll synthetic work done.", t + 11000)],
            tokens=tokens(300, 15),
            cost=0.003,
            finish="stop",
        ),
        idle(ROOT, "msg_i1", t + 12000),
        envelope(
            "blob",
            ROOT,
            t + 12001,
            "f" * 64,
            hash="f" * 64,
            mime="image/png",
            bytes=1234,
            data="AAAA",
            messageID="msg_u1",
        ),
        envelope(
            "job",
            ROOT,
            t + 12002,
            "msg_s1",
            job={
                "notification_id": "msg_s1",
                "id": "job_1",
                "session_id": ROOT,
                "child_session_id": CHILD,
                "kind": "subagent",
                "title": "Look around",
                "status": "completed",
                "output": None,
                "error": None,
                "recovery": {},
                "time_created": t + 4000,
                "time_updated": t + 9000,
            },
        ),
        envelope(
            "removed", ROOT, t + 12003, "removed:msg_gone", messageID="msg_gone", type="assistant"
        ),
    ]


def hooks_records() -> list[dict[str, Any]]:
    t = T0
    system = [
        {"type": "text", "text": "You are a synthetic assistant."},
        {"type": "text", "text": "Follow the synthetic rules."},
    ]
    tools = {"read": {"description": "Read a file", "input": {"type": "object"}}}
    context = {
        "hash": "h1",
        "agent": "build",
        "model": MODEL,
        "kind": "primary",
        "system": system,
        "tools": tools,
    }
    return [
        envelope("context", ROOT, t + 1500, "h1", **context),
        envelope("context", ROOT, t + 1600, "h2", **{**context, "hash": "h2"}),
        envelope(
            "nested_call",
            ROOT,
            t + 4400,
            NESTED_READ,
            callID=NESTED_READ,
            parentCallID=EXEC_CALL,
            messageID="msg_a2",
            agent="build",
            tool="read",
            input={"path": "b"},
            status="completed",
            content=[{"type": "text", "text": "b contents"}],
            output=None,
            metadata={},
            error=None,
            startedAt=t + 4100,
            endedAt=t + 4200,
        ),
        envelope(
            "nested_call",
            ROOT,
            t + 4450,
            NESTED_SHELL,
            callID=NESTED_SHELL,
            parentCallID=EXEC_CALL,
            messageID="msg_a2",
            agent="build",
            tool="shell",
            input={"command": "exit 1"},
            status="completed",
            content=[{"type": "text", "text": "Exit code: 1"}],
            output={"exitCode": 1},
            metadata={"exit": 1, "truncated": False},
            error=None,
            startedAt=t + 4300,
            endedAt=t + 4400,
        ),
    ]


def child_records(sid: str = CHILD, parent: str = ROOT, offset: int = 5000) -> list[dict[str, Any]]:
    t = T0 + offset
    return [
        session(sid, t, parent=parent, title="Child task", agent="explore"),
        user(
            sid,
            f"msg_{sid}_u1",
            t + 100,
            "You are a subagent spawned by another session.\nFind the synthetic thing.",
        ),
        assistant(
            sid, f"msg_{sid}_a1", t + 200, [text(0, "Found it.", t + 200)], tokens=tokens(40, 5)
        ),
        idle(sid, f"msg_{sid}_i1", t + 300),
    ]


def jsonl(records: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records)


def project_dir(home: Path, namespace: str = NAMESPACE) -> Path:
    target = home / namespace / "projects" / PROJECT
    target.mkdir(parents=True, exist_ok=True)
    return target


def write(
    home: Path,
    sid: str,
    records: list[dict[str, Any]],
    suffix: str = ".v2.jsonl",
    namespace: str = NAMESPACE,
) -> Path:
    path = project_dir(home, namespace) / f"{sid}{suffix}"
    path.write_text(jsonl(records))
    return path


def legacy_records(sid: str = ROOT) -> list[dict[str, Any]]:
    """The older plugin's Claude-shaped lines for the same session."""

    def base(kind: str, uid: str, ts: str, **extra: Any) -> dict[str, Any]:
        return {
            "type": kind,
            "uuid": uid,
            "parentUuid": None,
            "sessionId": sid,
            "cwd": CWD,
            "timestamp": ts,
            "gitBranch": "main",
            "version": "1.0.0",
            "source": "opencode",
            **extra,
        }

    return [
        base(
            "user",
            "l-1",
            iso(T0 + 1000),
            message={"role": "user", "content": "Please make the synthetic change."},
        ),
        base(
            "assistant",
            "l-2",
            iso(T0 + 2000),
            requestId="req_l2",
            message={
                "id": "msg_l2",
                "role": "assistant",
                "model": "synthetic-model",
                "content": [{"type": "text", "text": "I will commit it."}],
                "usage": {"input_tokens": 100, "output_tokens": 20},
            },
        ),
    ]


MCP_SESSION = "ses_0004synthmcp"
BARE_SESSION = "ses_0005synthbare"
EXEC_MCP = "call_exec_mcp"
LONG_FORMAT = "markdown " * 4000  # an inner input longer than any display cap: stored whole


def instructions(sid: str, ms: int, current: dict[str, Any]) -> dict[str, Any]:
    return envelope(
        "instructions",
        sid,
        ms,
        sid,
        epochStart=0,
        throughSeq=0,
        initial=current,
        current=current,
    )


def mcp_instructions(sid: str, ms: int) -> dict[str, Any]:
    """The resolved instructions of a 2.4.5 session with Code Mode and four MCP servers.

    firecrawl, agent-history and my come from core/mcp-guidance; home-assistant and my_server only
    from core/codemode (an MCP namespace has no description); automation and opencode are
    OpenCode's own namespaces (they carry one).
    """
    guidance = [
        {"server": name, "instructions": f"Synthetic guidance for {name}."}
        for name in ("agent-history", "firecrawl", "my")
    ]

    def ns(name: str, tools: list[str], description: str | None = None) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "name": name,
            "tools": [f"{name}.{t}" for t in tools],
            "entries": [],
        }
        if description is not None:
            entry["description"] = description
        return entry

    codemode = {
        "total": 9,
        "namespaces": [
            ns("agent-history", ["sql", "schema"]),
            ns("automation", ["list"], "Synthetic automations."),
            ns("firecrawl", ["firecrawl_scrape", "firecrawl_search"]),
            ns("home-assistant", ["ha_get_state"]),
            ns("my_server", ["do_thing"]),
            ns("opencode", ["models"], "Synthetic OpenCode tools."),
        ],
    }
    return instructions(
        sid,
        ms,
        {
            "core/instructions": "Synthetic instructions.",
            "core/codemode": codemode,
            "core/mcp-guidance": guidance,
        },
    )


def mcp_records(sid: str = MCP_SESSION) -> list[dict[str, Any]]:
    """MCP calls made directly and from Code Mode, with the instructions after them, as the
    exporter writes them; one more direct call follows the instructions."""
    t = T0 + 20_000
    inner = [
        {
            "tool": "firecrawl.firecrawl_scrape",
            "status": "completed",
            "input": {"url": "https://example.invalid/", "formats": [LONG_FORMAT]},
        },
        {"tool": "search", "status": "completed", "input": {"query": "firecrawl"}},
        {"tool": "opencode.models", "status": "completed"},
        {"tool": "automation.list", "status": "completed", "input": {}},
        {"tool": "agent-history.sql", "status": "error", "input": {"query": "select 1"}},
        {"tool": "home-assistant.ha_get_state", "status": "running", "input": {"id": "x"}},
    ]
    return [
        session(sid, t),
        user(sid, f"msg_{sid}_u1", t + 100, "Look something up."),
        assistant(
            sid,
            f"msg_{sid}_a1",
            t + 200,
            [
                tool(
                    0, "call_direct_fc", "firecrawl_firecrawl_search", t + 200, input={"query": "q"}
                ),
                tool(
                    1, "call_direct_ah", "agent-history_sql", t + 200, input={"query": "select 2"}
                ),
                tool(
                    2, "call_direct_ha", "home-assistant_ha_get_state", t + 200, input={"id": "y"}
                ),
                tool(3, "call_direct_longest", "my_server_do_thing", t + 200, input={}),
                tool(4, "call_plugin", "unknown_plugin_tool", t + 200, input={}),
                tool(
                    5,
                    EXEC_MCP,
                    "execute",
                    t + 200,
                    input={"code": "await tools.firecrawl.firecrawl_scrape({})"},
                    text="done",
                    metadata={"toolCalls": inner, "truncated": False},
                ),
            ],
            tokens=tokens(10, 5),
            finish="tool-calls",
        ),
        mcp_instructions(sid, t + 300),
        assistant(
            sid,
            f"msg_{sid}_a2",
            t + 400,
            [tool(0, "call_direct_after", "firecrawl_firecrawl_map", t + 400, input={"url": "u"})],
            tokens=tokens(10, 5),
        ),
        idle(sid, f"msg_{sid}_i1", t + 500),
    ]


def bare_mcp_records(sid: str = BARE_SESSION) -> list[dict[str, Any]]:
    """An MCP-shaped direct call in a session whose export names no server: never split."""
    t = T0 + 30_000
    return [
        session(sid, t),
        user(sid, f"msg_{sid}_u1", t + 100, "Look something up."),
        assistant(
            sid,
            f"msg_{sid}_a1",
            t + 200,
            [tool(0, "call_bare_fc", "firecrawl_firecrawl_search", t + 200, input={"query": "q"})],
            tokens=tokens(10, 5),
        ),
        instructions(sid, t + 300, {"core/instructions": "Synthetic instructions."}),
        idle(sid, f"msg_{sid}_i1", t + 500),
    ]

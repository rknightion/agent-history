"""Synthetic Antigravity raw ("agy.raw.v1") transcripts, built in code for the tests.

Every value here is invented: conversation ids, paths, prompts and outputs. The shapes follow the
frozen capture format (CONTRACT.md, "Antigravity raw transcripts"): one envelope per line around one
agy step, workspace record or capture record.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = "agyroot0001synth"
CHILD = "agychild0002synth"
GRANDCHILD = "agygrand0003synth"
NAMESPACE = "antigravity-work"
CWD = "/home/tester/agy-repo"
PROJECT = "-home-tester-agy-repo"
UNKNOWN_PROJECT = "-unknown-workspace"
MODEL = "synthetic-agy-model"
T0 = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)


def iso(seconds: float) -> str:
    return (
        (T0 + timedelta(seconds=seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    )


def envelope(cid: str, record: str, key: str, field: str, body: Any) -> dict[str, Any]:
    canonical = json.dumps([record, key, body], sort_keys=True, separators=(",", ":"))
    return {
        "format": "agy.raw.v1",
        "record": record,
        "key": key,
        "uuid": hashlib.sha256(canonical.encode()).hexdigest(),
        "capturedAt": iso(3600),
        "conversationId": cid,
        field: body,
    }


def step(cid: str, index: int, kind: str, source: str, status: str = "DONE", **fields: Any) -> dict:
    body = {
        "step_index": index,
        "source": source,
        "type": kind,
        "status": status,
        "created_at": iso(index),
        **fields,
    }
    return envelope(cid, "step", str(index), "step", body)


def workspace(cid: str, key: str, *paths: str) -> dict[str, Any]:
    return envelope(cid, "workspace", key, "paths", list(paths))


def capture(cid: str, version: str = "1.5.25") -> dict[str, Any]:
    return envelope(
        cid, "capture", "capture", "capture", {"captureVersion": 1, "agyVersion": version}
    )


def raw_line(cid: str, key: str, line: str) -> dict[str, Any]:
    return envelope(cid, "raw_line", key, "line", line)


def run_output(body: str = "", code: int = 0, *, duration: str | None = None) -> str:
    header = f"Created At: {iso(0)}\nCompleted At: {iso(1)}\n"
    if duration is not None:
        header += f"Duration: {duration}\n"
    header += f"Command exited with code {code}."
    return f"{header}\n\nCommand output:\n{body}" if body else header


def message(sender: str, body: str, wrapped: bool = True) -> str:
    text = f"[Message] sender={sender} content={body}"
    return f"<SYSTEM_MESSAGE>{text}</SYSTEM_MESSAGE>" if wrapped else text


def planner(cid: str, index: int, calls: list[dict], status: str = "DONE", **fields: Any) -> dict:
    return step(
        cid,
        index,
        "PLANNER_RESPONSE",
        "MODEL",
        status,
        tool_calls=calls,
        model=MODEL,
        input_tokens=100 + index,
        cache_read_tokens=50,
        output_tokens=20,
        **fields,
    )


def result(cid: str, index: int, content: Any, status: str = "DONE", **fields: Any) -> dict:
    return step(cid, index, "GENERIC", "MODEL", status, content=content, **fields)


def root_records() -> list[dict[str, Any]]:
    """A top-level conversation using every known step type, source and status."""
    c = ROOT
    return [
        capture(c),
        # Workspace sources in reverse precedence order: the hook path must still win.
        workspace(c, "cli_log", "/home/tester/log-workspace"),
        workspace(c, "history", "/home/tester/history-workspace"),
        workspace(c, "hook", CWD),
        step(
            c,
            0,
            "USER_INPUT",
            "USER_EXPLICIT",
            content="<USER_REQUEST>\nBuild the synthetic widget\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>local time is synthetic</ADDITIONAL_METADATA>",
            media=[{"mime_type": "image/png", "uri": "file:///tmp/synthetic/shot.png"}],
        ),
        planner(
            c,
            1,
            [
                {"name": "read_file", "args": {"Path": f"{CWD}/src/widget.py"}},
                {
                    "name": "write_file",
                    "args": {"Path": f"{CWD}/AUTHORITY.md", "Content": "one\ntwo\n"},
                },
                {
                    "name": "edit_file",
                    "args": {
                        "Path": f"{CWD}/src/widget.py",
                        "Target": "a\nb",
                        "Replacement": "a\nc\nd",
                    },
                },
                {
                    "name": "run_command",
                    "args": {"CommandLine": "git commit -m synthetic", "Cwd": CWD},
                },
                {"name": "run_command", "args": {"CommandLine": "sleep 600", "Cwd": CWD}},
                {"name": "run_command", "args": {"CommandLine": "make serve", "Cwd": CWD}},
            ],
            thinking="Plan the synthetic widget",
            content="Reading and writing the widget.",
        ),
        result(c, 2, "def widget(): pass"),
        result(c, 3, "Wrote file"),
        result(c, 4, "edit failed", "ERROR", error="Target not found"),
        result(c, 5, run_output("[main 1a2b3c4] synthetic\n 1 file changed")),
        result(c, 6, "", "CANCELED"),
        result(c, 7, "Tool is running as a background task", "RUNNING"),
        planner(
            c,
            8,
            [
                {
                    "name": "invoke_subagent",
                    "args": {
                        "Prompt": "Do lane one work",
                        "TypeName": "worker",
                        "Role": "Lane one",
                        "Workspace": "branch",
                        "Model": "synthetic-lane-model",
                    },
                }
            ],
        ),
        result(c, 9, json.dumps({"conversationId": CHILD, "status": "started"})),
        step(c, 10, "SYSTEM_MESSAGE", "SYSTEM", content=message(CHILD, "Lane one report body")),
        step(
            c,
            11,
            "SYSTEM_MESSAGE",
            "SYSTEM_SDK",
            content=message("system", "A synthetic timer fired"),
        ),
        step(c, 12, "CHECKPOINT", "SYSTEM", content="Summary of the synthetic work so far"),
        step(c, 13, "ERROR_MESSAGE", "SYSTEM", "ERROR", content="Synthetic quota exceeded"),
        planner(c, 14, [], "CANCELED", content="Partial answer"),
    ]


def child_records() -> list[dict[str, Any]]:
    """A lane of ROOT that spawns GRANDCHILD; it has no workspace record of its own."""
    c = CHILD
    return [
        step(c, 0, "SYSTEM_MESSAGE", "SYSTEM", content=message(ROOT, "Do lane one work")),
        planner(
            c,
            1,
            [{"name": "invoke_subagent", "args": {"Prompt": "Grand work", "TypeName": "explorer"}}],
        ),
        result(c, 2, json.dumps({"conversationId": GRANDCHILD})),
        step(
            c,
            3,
            "SYSTEM_MESSAGE",
            "SYSTEM",
            content=message(
                "system",
                f"Subagent {GRANDCHILD} has gone idle. This was the subagent's most recent "
                "response: grand done",
            ),
        ),
        step(c, 4, "SYSTEM_MESSAGE", "SYSTEM", content=message(ROOT, "One more synthetic thing")),
        planner(c, 5, [], content="Lane one finished"),
    ]


def grandchild_records() -> list[dict[str, Any]]:
    c = GRANDCHILD
    return [
        step(c, 0, "SYSTEM_MESSAGE", "SYSTEM", content=message(CHILD, "Grand work")),
        planner(c, 1, [], content="grand done"),
    ]


def jsonl(records: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


def project_dir(home: Path, project: str = PROJECT, namespace: str = NAMESPACE) -> Path:
    path = home / namespace / "projects" / project
    path.mkdir(parents=True, exist_ok=True)
    return path


def write(home: Path, cid: str, records: list[dict[str, Any]], project: str = PROJECT) -> Path:
    path = project_dir(home, project) / f"{cid}.agy.jsonl"
    path.write_text(jsonl(records))
    return path


def append(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("a") as handle:
        handle.write(jsonl(records))


def legacy_line(
    session: str, uuid: str, kind: str, seconds: float, text: str, agent_id: str | None = None
) -> dict[str, Any]:
    """One Claude-shaped line as the retired converter wrote it."""
    line: dict[str, Any] = {
        "parentUuid": None,
        "isSidechain": agent_id is not None,
        "uuid": uuid,
        "timestamp": iso(seconds),
        "sessionId": session,
        "cwd": CWD,
        "gitBranch": "HEAD",
        "source": "antigravity",
        "agyStep": int(seconds),
        "type": kind,
    }
    if agent_id is not None:
        line["agentId"] = agent_id
    if kind == "user":
        line["message"] = {"role": "user", "content": text}
    else:
        line["message"] = {
            "id": f"msg_{uuid}",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    return line


def write_legacy_main(home: Path, cid: str, project: str = PROJECT) -> Path:
    path = project_dir(home, project) / f"{cid}.jsonl"
    path.write_text(
        jsonl(
            [
                legacy_line(cid, f"{cid}-u0", "user", 0, "Legacy synthetic prompt"),
                legacy_line(cid, f"{cid}-a1", "assistant", 1, "Legacy synthetic answer"),
            ]
        )
    )
    return path


def write_legacy_subagent(home: Path, root: str, cid: str, project: str = PROJECT) -> Path:
    path = project_dir(home, project) / root / "subagents" / f"agent-{cid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        jsonl(
            [
                legacy_line(root, f"{cid}-u0", "user", 0, "Legacy lane brief", agent_id=cid),
                legacy_line(root, f"{cid}-a1", "assistant", 1, "Legacy lane answer", agent_id=cid),
            ]
        )
    )
    return path


MCP_CONVERSATION = "agymcp0004synth"


def mcp_records(c: str = MCP_CONVERSATION) -> list[dict[str, Any]]:
    """A conversation that calls an MCP tool through call_mcp_tool."""
    return [
        capture(c),
        workspace(c, "hook", CWD),
        step(
            c, 0, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>\nSearch\n</USER_REQUEST>"
        ),
        planner(
            c,
            1,
            [
                {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "agent-history",
                        "ToolName": "sql",
                        "Arguments": {"query": "select 1"},
                    },
                },
                {"name": "read_file", "args": {"Path": f"{CWD}/src/widget.py"}},
            ],
        ),
        result(c, 2, '[{"?column?": 1}]'),
        result(c, 3, "def widget(): pass"),
        planner(c, 4, [], content="Done"),
    ]

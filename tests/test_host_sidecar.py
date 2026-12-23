"""Host sidecars: the machine a shared archive namespace cannot name, read from <stem>.host.json.

A shared namespace (claude-personal, codex-personal, ...) holds uploads from several machines in one
tree. The uploader puts a sidecar beside each new transcript naming the machine; the loader reads it
into SourceEntry.machine. A standalone namespace keeps the machine its name carries. Synthetic only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agent_history import load, source_availability

CLAUDE = "projects/-home-tester-repo/11111111-1111-4111-8111-111111111111"
CODEX = "sessions/2026/09/25/rollout-2026-09-25T00-00-00-44444444-4444-4444-8444-444444444444"
OPENCODE = "projects/-home-tester-repo/ses_a1.v2"


def place(root: Path, rel: str, body: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


def sidecar(machine: str) -> str:
    return json.dumps({"version": 1, "machine": machine}) + "\n"


def machines(entries: dict[str, load.SourceEntry]) -> dict[str, str | None]:
    return {rel: entry.machine for rel, entry in entries.items()}


def test_sidecar_name_replaces_only_the_jsonl_suffix():
    assert source_availability.host_sidecar_name("a/b/s.jsonl") == "a/b/s.host.json"
    assert source_availability.host_sidecar_name("p/ses_a1.v2.jsonl") == "p/ses_a1.v2.host.json"
    assert source_availability.host_sidecar_name("p/c.agy.jsonl") == "p/c.agy.host.json"


@pytest.mark.parametrize("strict", [False, True])
def test_shared_namespace_takes_the_machine_from_its_sidecar_in_either_tier(tmp_path, strict):
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    place(hot, f"claude-personal/{CLAUDE}.jsonl", "{}\n")
    place(hot, f"claude-personal/{CLAUDE}.host.json", sidecar("host-a"))
    # Transcript still hot, sidecar already pruned to the archive.
    place(hot, f"codex-personal/{CODEX}.jsonl", "{}\n")
    place(cold, f"codex-personal/{CODEX}.jsonl", "{}\n")
    place(cold, f"codex-personal/{CODEX}.host.json", sidecar("host-b"))
    place(hot, f"opencode-personal/{OPENCODE}.jsonl", "{}\n")
    place(hot, f"opencode-personal/{OPENCODE}.host.json", sidecar("host-a"))
    # No sidecar: unknown, as before.
    place(
        hot,
        "claude-personal/projects/-home-tester-repo/22222222-2222-4222-8222-222222222222.jsonl",
        "{}\n",
    )
    entries = load.inventory(hot, cold, strict=strict)
    assert machines(entries) == {
        f"claude-personal/{CLAUDE}.jsonl": "host-a",
        "claude-personal/projects/-home-tester-repo/22222222-2222-4222-8222-222222222222.jsonl": None,
        f"codex-personal/{CODEX}.jsonl": "host-b",
        f"opencode-personal/{OPENCODE}.jsonl": "host-a",
    }
    assert all(entry.profile == "personal" for entry in entries.values())


def test_standalone_namespace_keeps_the_machine_its_name_carries(tmp_path):
    hot = tmp_path / "hot"
    place(hot, f"codex-standalone-host-c/{CODEX}.jsonl", "{}\n")
    place(hot, f"codex-standalone-host-c/{CODEX}.host.json", sidecar("host-a"))
    [entry] = load.inventory(hot, None).values()
    assert (entry.profile, entry.machine) == ("standalone", "host-c")


def test_configured_home_reads_a_sidecar_beside_its_transcript(tmp_path):
    home = tmp_path / "home"
    place(home, f"{CLAUDE}.jsonl", "{}\n")
    place(home, f"{CLAUDE}.host.json", sidecar("host-b"))
    [entry] = load.inventory_map({"claude-personal": home}).values()
    assert entry.machine == "host-b"


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"version": 2, "machine": "host-a"}),
        json.dumps({"machine": "host-a"}),
        json.dumps({"version": 1, "machine": "Host-A"}),
        json.dumps({"version": 1, "machine": "host/a"}),
        json.dumps({"version": 1, "machine": ""}),
        json.dumps({"version": 1, "machine": 7}),
        json.dumps(["host-a"]),
        '{"version": 1, "machine": "host-a"',
        json.dumps({"version": 1, "machine": "host-a", "pad": "x" * 5000}),
        "",
    ],
)
def test_a_malformed_sidecar_names_no_machine(tmp_path, body):
    hot = tmp_path / "hot"
    place(hot, f"claude-personal/{CLAUDE}.jsonl", "{}\n")
    place(hot, f"claude-personal/{CLAUDE}.host.json", body)
    [entry] = load.inventory(hot, None).values()
    assert entry.machine is None


def test_a_linked_sidecar_names_no_machine(tmp_path):
    hot = tmp_path / "hot"
    place(hot, f"claude-personal/{CLAUDE}.jsonl", "{}\n")
    target = place(tmp_path, "elsewhere.json", sidecar("host-a"))
    os.symlink(target, hot / f"claude-personal/{CLAUDE}.host.json")
    [entry] = load.inventory(hot, None).values()
    assert entry.machine is None


def test_a_sidecar_is_never_a_source_file(tmp_path):
    hot = tmp_path / "hot"
    place(hot, f"claude-personal/{CLAUDE}.host.json", sidecar("host-a"))
    place(hot, "pi-personal/sessions/--p--/2026-09-01T10-00-00-000Z_s.host.json", sidecar("host-a"))
    assert load.inventory(hot, None) == {}

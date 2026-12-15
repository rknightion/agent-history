"""Synthetic shell evidence, paired with the catalogue reader check in test_loop_usage_pg."""

import json

from agent_history.outcomes import report


def sample(*events, role="worker", raw=None):
    member = {
        "run": 7,
        "sid": 4,
        "namespace": "pi-test",
        "agent": "pi",
        "profile": "test",
        "role": role,
        "settings": None,
        "requests": None,
        "raw": raw,
    }
    rows = [{"run": "7", "kind": "session", "payload": json.dumps(member)}]
    for i, event in enumerate(events):
        at = f"2026-11-01T08:00:{i:02d}+00:00"
        if event == "dispatch":
            rows.append({"run": "7", "kind": "spawn", "at": at})
        else:
            command, data = event
            rows.append(
                {
                    "run": "7",
                    "kind": "pi",
                    "at": at,
                    "args": json.dumps({"command": command}),
                    "payload": json.dumps(dict(at=at, **data)),
                }
            )

    def query(_, variables):
        if variables:
            return [dict(**target, runs="0") for target in json.loads(variables["targets"])]
        return rows

    return report("ARRAY[7]", "NULL", query)


def snapshot(live, ready, limit=3):
    return (
        "run-coordinator status",
        {
            "held_tasks": 1,
            "hold_reasons": ["dependency"],
            "capacity": {
                "effective_ceiling": limit,
                "ceiling_source": "launch",
                "live": live,
                "runnable": ready,
            },
        },
    )


def test_readiness_expires_at_next_snapshot():
    result = sample(
        snapshot(1, 1),
        snapshot(1, 0),
        "dispatch",
        snapshot(3, 1),
        "dispatch",
        snapshot(0, 1, None),
        "dispatch",
        snapshot(0, 1),
        "dispatch",
        snapshot(0, 1),
    )
    assert [c["dispatch_delay_s"] for c in result["capacity"]] == [None, None, None, None, 1, None]
    assert result["capacity"][-1]["hold_reasons"] == ["dependency"]


def test_only_an_explicit_unique_link_counts():
    sha = "1" * 40
    origin = {
        "repo": "example/app",
        "pr": 4,
        "sha": sha,
        "head": "a" * 40,
        "review_head": "a" * 40,
        "verdict": "clear",
        "checks": "pending",
        "merged": False,
    }
    raw = {"v": 3, "lane": "build", "task": "T", "status": "candidate", "sha": sha}
    record = ("run-drive sweep", {"outcomes": [origin]})
    old = ("cat report.json", {"outcomes": [dict(origin, head="c" * 40)]})
    seen = sample(record, record, old, raw=raw)
    lane = seen["sessions"][0]
    assert lane["head"] == "a" * 40 and lane["verdict"] == "clear"
    assert lane["model"] == lane["effort"] == "unknown"
    assert lane["ci_runs"] == 0 and seen["missing"]["ci_runs"] == 1
    assert seen["missing"]["merged"] == 0 and seen["missing"]["repairs"] == 1
    for second in (dict(origin, pr=5), dict(origin, head=None), dict(origin, head="abc")):
        result = sample(record, ("run-drive sweep", {"outcomes": [second]}), raw=raw)
        assert result["sessions"][0].get("verdict") is None
        assert result["missing"]["head"] == 1


def test_shared_head_keeps_each_origin_and_rejects_conflicts():
    first = {"repo": "example/app", "pr": 4, "sha": "1" * 40, "head": "a" * 40}
    second = dict(first, sha="2" * 40)
    raw = {"v": 3, "lane": "build", "status": "candidate", "sha": first["sha"]}
    command = ("run-drive sweep", {"outcomes": [first, second]})
    lane = sample(command, raw=raw)["sessions"][0]
    assert lane["head"] == first["head"] and lane["shared"]
    conflict = ("run-drive sweep", {"outcomes": [first, dict(first, head="c" * 40)]})
    assert sample(conflict, raw=raw)["missing"]["head"] == 1


def test_unsupported_raw_status_never_links_a_commit():
    item = {"repo": "example/app", "pr": 4, "sha": "1" * 40, "head": "1" * 40, "merged": True}
    command = ("run-drive status", {"outcomes": [item]})
    for v in (2, 4):
        lane = sample(command, raw={"v": v, "lane": "a", "status": "candidate", "sha": "1" * 40})[
            "sessions"
        ][0]
        assert lane["status"] is None and not lane.get("merged")

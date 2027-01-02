"""Synthetic shell evidence, paired with the catalogue reader check in test_loop_usage_pg."""

import json

import pytest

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


@pytest.mark.parametrize("kind", ["pi_watch", "pi_watch_read"])
def test_receipt_is_ordered_by_when_its_command_finished(kind):
    sha, old_head, new_head = "1" * 40, "a" * 40, "b" * 40
    origin = {"repo": "example/app", "pr": 4, "sha": sha}
    command = "run-drive sweep"

    def at(second):
        return f"2026-11-01T08:00:{second:02d}+00:00"

    def shell(second, head, merged):
        return {
            "run": "7",
            "kind": "pi",
            "at": at(second),
            "args": json.dumps({"command": command}),
            "payload": json.dumps({"outcomes": [dict(origin, head=head, merged=merged)]}),
        }

    def receipt(second, finished, head, merged, **read):
        body = {
            "phase": "done",
            "command": command,
            "result": {"exit_code": 0, "deadline_hit": False, "signal": None},
            "last_observed_at": f"2026-11-01T08:00:{finished:02d}.000Z",
            "tail": [json.dumps({"outcomes": [dict(origin, head=head, merged=merged)]})],
        }
        args = {
            "watch": json.dumps({"command": command}),
            "read": json.dumps({"path": "/tmp/loop-wait/r/receipts/w1.json", **read}),
            "id": "w1",
        }
        return {
            "run": "7",
            "kind": kind,
            "at": at(second),
            "args": json.dumps(args),
            "payload": json.dumps(body),
        }

    def lane(*events):
        member = {
            "run": 7,
            "sid": 4,
            "role": "worker",
            "settings": None,
            "requests": None,
            "raw": {"v": 3, "lane": "build", "status": "candidate", "sha": sha},
        }
        rows = [{"run": "7", "kind": "session", "payload": json.dumps(member)}, *events]

        def query(_, variables):
            if variables:
                return [dict(**t, runs="0") for t in json.loads(variables["targets"])]
            return rows

        return report("ARRAY[7]", "NULL", query)["sessions"][0]

    # An old receipt read again after a newer result does not replace it.
    seen = lane(shell(5, new_head, True), receipt(9, 2, old_head, False))
    assert (seen["head"], seen["merged"]) == (new_head, True)
    # A watch that started before another result but finished after it is the newer one.
    seen = lane(shell(5, old_head, False), receipt(9, 8, new_head, True))
    assert (seen["head"], seen["merged"]) == (new_head, True)
    if kind == "pi_watch_read":
        # A partial read does not hide the later full one.
        seen = lane(
            shell(1, old_head, False),
            receipt(6, 4, new_head, True, limit=5),
            receipt(9, 4, new_head, True),
        )
        assert (seen["head"], seen["merged"]) == (new_head, True)


def test_watch_framed_and_receipt_drain_outcomes_link_fail_closed():
    sha = "1" * 40
    head = "a" * 40
    origin = {
        "repo": "example/app",
        "pr": 11,
        "sha": sha,
        "head": head,
        "review_head": head,
        "verdict": "clear",
        "checks": "pass",
        "merged": True,
        "repairs": 0,
    }
    raw = {"v": 3, "lane": "build", "task": "T-11", "status": "candidate", "sha": sha}
    drain_cmd = "~/tools/run-drive drain --run codex/run-20261219-1 --timeout 4h --json"
    drain_json = json.dumps({"verb": "drain", "result": {"wake": "empty"}, "outcomes": [origin]})

    def run_rows(*extra_rows):
        member = {
            "run": 7,
            "sid": 4,
            "namespace": "pi-test",
            "agent": "pi",
            "profile": "test",
            "role": "worker",
            "settings": None,
            "requests": None,
            "raw": raw,
        }
        rows = [{"run": "7", "kind": "session", "payload": json.dumps(member)}, *extra_rows]

        def query(_, variables):
            if variables:
                return [dict(**target, runs="1") for target in json.loads(variables["targets"])]
            return rows

        return report("ARRAY[7]", "NULL", query)["sessions"][0]

    # Direct watch_process / watch_start framed stdout (exit 0 and drain deadline 124).
    for exit_code in (0, 124):
        framed = f"exit_code={exit_code} deadline_hit=false signal=none\n--- tail ---\n{drain_json}"
        lane = run_rows(
            {
                "run": "7",
                "kind": "pi",
                "at": "2026-11-01T08:00:01+00:00",
                "args": json.dumps({"command": drain_cmd, "deadline_s": 14700, "tail_lines": 200}),
                "payload": framed,
            }
        )
        assert lane["head"] == head and lane["merged"] is True and lane["verdict"] == "clear"

    # Non-zero error exit, deadline_hit, signal, or exit 124 on a non-drain verb must fail closed.
    sweep_json = json.dumps({"verb": "sweep", "outcomes": [origin]})
    for bad_payload in (
        f"exit_code=2 deadline_hit=false signal=none\n--- tail ---\n{drain_json}",
        f"exit_code=0 deadline_hit=true signal=none\n--- tail ---\n{drain_json}",
        f"exit_code=0 deadline_hit=false signal=SIGTERM\n--- tail ---\n{drain_json}",
        f"exit_code=124 deadline_hit=false signal=none\n--- tail ---\n{sweep_json}",
    ):
        lane = run_rows(
            {
                "run": "7",
                "kind": "pi",
                "at": "2026-11-01T08:00:01+00:00",
                "args": json.dumps({"command": drain_cmd, "deadline_s": 14700, "tail_lines": 200}),
                "payload": bad_payload,
            }
        )
        assert lane.get("head") is None

    # pi loop-watch receipt (psql CSV emits "" for SQL NULL args) and matched watch_start receipt read.
    receipt = {
        "phase": "done",
        "command": drain_cmd,
        "result": {"exit_code": 0, "deadline_hit": False, "signal": None},
        "tail": [drain_json],
    }
    for kind, watch_args in (
        ("pi_watch", ""),
        (
            "pi_watch_read",
            json.dumps(
                {
                    "watch": json.dumps({"command": drain_cmd, "deadline_s": 14700}),
                    "read": json.dumps({"path": "/tmp/loop-wait/r/receipts/w1.json"}),
                    "id": "w1",
                }
            ),
        ),
    ):
        lane = run_rows(
            {
                "run": "7",
                "kind": kind,
                "at": "2026-11-01T08:00:02+00:00",
                "args": watch_args,
                "payload": json.dumps(receipt),
            }
        )
        assert lane["head"] == head and lane["merged"] is True and lane["checks"] == "pass"

    # Mismatched watch_start command, missing watch metadata, non-run-drive command, or failed receipt fail closed.
    for kind, bad_args, bad_receipt in (
        (
            "pi_watch_read",
            json.dumps(
                {
                    "watch": json.dumps({"command": "echo hi"}),
                    "read": json.dumps({"path": "/tmp/loop-wait/r/receipts/w1.json"}),
                    "id": "w1",
                }
            ),
            receipt,
        ),
        (
            "pi_watch_read",
            json.dumps(
                {
                    "watch": json.dumps({"command": drain_cmd}),
                    "read": json.dumps(
                        {"path": "/tmp/loop-wait/r/receipts/w1.json", "offset": True}
                    ),
                    "id": "w1",
                }
            ),
            receipt,
        ),
        (
            "pi_watch_read",
            json.dumps(
                {
                    "watch": json.dumps({"command": drain_cmd}),
                    "read": json.dumps(
                        {
                            "path": "/tmp/loop-wait/r/receipts/w1.json",
                            "file_path": "/tmp/other.json",
                        }
                    ),
                    "id": "w1",
                }
            ),
            receipt,
        ),
        ("pi_watch_read", "", receipt),
        ("pi_watch", "", {**receipt, "command": "cat report.json"}),
        (
            "pi_watch",
            "",
            {**receipt, "result": {"exit_code": 2, "deadline_hit": False, "signal": None}},
        ),
        (
            "pi_watch",
            "",
            {**receipt, "result": {"exit_code": 0, "deadline_hit": True, "signal": None}},
        ),
        (
            "pi_watch",
            "",
            {**receipt, "result": {"exit_code": 0, "deadline_hit": False, "signal": "SIGTERM"}},
        ),
    ):
        lane = run_rows(
            {
                "run": "7",
                "kind": kind,
                "at": "2026-11-01T08:00:02+00:00",
                "args": bad_args,
                "payload": json.dumps(bad_receipt),
            }
        )
        assert lane.get("head") is None

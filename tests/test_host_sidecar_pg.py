"""Host sidecars reach ah.source_file.machine and ah.session.machine (disposable database only)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

# Pytest finds these fixtures and the disposable database guard by name.
from test_loader_pg import clean, conn, pytestmark  # noqa: F401

from agent_history import load

FIXTURES = Path(__file__).parent / "fixtures"
CLAUDE_SID = "11111111-1111-4111-8111-111111111111"
CODEX_SID = "44444444-4444-4444-8444-444444444444"
STANDALONE_SID = "77777777-7777-4777-8777-777777777777"
CLAUDE = f"claude-personal/projects/-home-tester-repo/{CLAUDE_SID}"
CODEX = f"codex-personal/sessions/2026/09/25/rollout-2026-09-25T00-00-00-{CODEX_SID}"
STANDALONE = (
    f"codex-standalone-host-c/sessions/2026/09/25/rollout-2026-09-25T00-00-00-{STANDALONE_SID}"
)


def place(hot: Path, stem: str, source: Path, machine: str | None) -> None:
    target = hot / f"{stem}.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(source, target)
    if machine is not None:
        (hot / f"{stem}.host.json").write_text(
            json.dumps({"version": 1, "machine": machine}) + "\n"
        )


@pytest.mark.parametrize("with_sidecars", [True, False])
def test_shared_namespace_sessions_carry_the_sidecar_machine(clean, tmp_path, with_sidecars):  # noqa: F811
    hot = tmp_path / "hot"
    place(
        hot,
        CLAUDE,
        FIXTURES / f"claude/projects/-home-tester-repo/{CLAUDE_SID}.jsonl",
        "host-a" if with_sidecars else None,
    )
    place(hot, CODEX, FIXTURES / "codex/main_v155.jsonl", "host-b" if with_sidecars else None)
    # A standalone namespace keeps the machine its name carries, whatever a sidecar says.
    place(
        hot,
        STANDALONE,
        FIXTURES / "codex/nullable_telemetry.jsonl",
        "host-a" if with_sidecars else None,
    )
    result = load.refresh(clean, hot, None, log=lambda *_: None)
    assert result.errors == 0
    assert dict(clean.execute("SELECT rel_path, machine FROM ah.source_file").fetchall()) == {
        f"{CLAUDE}.jsonl": "host-a" if with_sidecars else None,
        f"{CODEX}.jsonl": "host-b" if with_sidecars else None,
        f"{STANDALONE}.jsonl": "host-c",
    }
    assert dict(
        clean.execute(
            "SELECT session_uid, machine FROM ah.session WHERE session_uid = ANY(%s) AND parent_session_id IS NULL",
            ([CLAUDE_SID, CODEX_SID, STANDALONE_SID],),
        ).fetchall()
    ) == {
        CLAUDE_SID: "host-a" if with_sidecars else None,
        CODEX_SID: "host-b" if with_sidecars else None,
        STANDALONE_SID: "host-c",
    }


def tiers(tmp_path):
    """A hot home holding the transcript and a cold home holding it with its sidecar only."""
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    place(hot, CLAUDE, FIXTURES / f"claude/projects/-home-tester-repo/{CLAUDE_SID}.jsonl", None)
    place(
        cold, CLAUDE, FIXTURES / f"claude/projects/-home-tester-repo/{CLAUDE_SID}.jsonl", "host-a"
    )
    return {"claude-personal": hot / "claude-personal"}, {
        "claude-personal": cold / "claude-personal"
    }


def test_configured_refresh_reads_a_sidecar_only_the_cold_tier_holds(clean, tmp_path):  # noqa: F811
    sources, cold_sources = tiers(tmp_path)
    result = load.refresh(
        clean, None, None, sources=sources, cold_sources=cold_sources, log=lambda *_: None
    )
    assert result.errors == 0
    assert clean.execute("SELECT machine FROM ah.source_file").fetchall() == [("host-a",)]
    assert clean.execute(
        "SELECT machine FROM ah.session WHERE session_uid = %s AND parent_session_id IS NULL",
        (CLAUDE_SID,),
    ).fetchall() == [("host-a",)]


def test_configured_rebuild_preserves_a_sidecar_only_the_cold_tier_holds(clean, tmp_path):  # noqa: F811
    sources, cold_sources = tiers(tmp_path)
    entries, _ = load.check_rebuild_sources(clean, sources, cold_sources)
    assert {rel: e.machine for rel, e in entries.items()} == {f"{CLAUDE}.jsonl": "host-a"}
    result = load.rebuild(
        clean, sources=sources, cold_sources=cold_sources, textfile=None, log=lambda *_: None
    )
    assert result.errors == 0
    assert clean.execute("SELECT machine FROM ah.source_file").fetchall() == [("host-a",)]
    assert clean.execute(
        "SELECT machine FROM ah.session WHERE session_uid = %s AND parent_session_id IS NULL",
        (CLAUDE_SID,),
    ).fetchall() == [("host-a",)]


def sidecar(hot: Path, stem: str, machine: str) -> None:
    (hot / f"{stem}.host.json").write_text(json.dumps({"version": 1, "machine": machine}) + "\n")


def machines(db):
    return (
        dict(db.execute("SELECT rel_path, machine FROM ah.source_file").fetchall()),
        dict(
            db.execute(
                "SELECT session_uid, machine FROM ah.session WHERE session_uid = ANY(%s)"
                " AND parent_session_id IS NULL",
                ([CLAUDE_SID, CODEX_SID, STANDALONE_SID],),
            ).fetchall()
        ),
    )


def test_a_sidecar_arriving_after_indexing_fills_the_machine_without_a_reparse(clean, tmp_path):  # noqa: F811
    hot = tmp_path / "hot"
    place(hot, CLAUDE, FIXTURES / f"claude/projects/-home-tester-repo/{CLAUDE_SID}.jsonl", None)
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    assert machines(clean) == ({f"{CLAUDE}.jsonl": None}, {CLAUDE_SID: None})
    messages = clean.execute("SELECT count(*) FROM ah.message").fetchone()
    parsed = clean.execute("SELECT indexed_offset, line_count FROM ah.source_file").fetchall()
    sidecar(hot, CLAUDE, "host-a")
    result = load.refresh(clean, hot, None, log=lambda *_: None)
    assert result.errors == 0
    assert machines(clean) == ({f"{CLAUDE}.jsonl": "host-a"}, {CLAUDE_SID: "host-a"})
    assert clean.execute("SELECT count(*) FROM ah.message").fetchone() == messages
    assert (
        clean.execute("SELECT indexed_offset, line_count FROM ah.source_file").fetchall() == parsed
    )


def test_a_later_sidecar_never_replaces_a_machine_already_set(clean, tmp_path):  # noqa: F811
    hot = tmp_path / "hot"
    place(hot, CLAUDE, FIXTURES / f"claude/projects/-home-tester-repo/{CLAUDE_SID}.jsonl", "host-a")
    place(hot, CODEX, FIXTURES / "codex/main_v155.jsonl", None)
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    sidecar(hot, CLAUDE, "host-z")
    # A session that already carries a machine keeps it when a source still without one is filled.
    clean.execute("UPDATE ah.session SET machine = 'host-q' WHERE session_uid = %s", (CODEX_SID,))
    clean.commit()
    sidecar(hot, CODEX, "host-b")
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    sources, sessions = machines(clean)
    assert sources == {f"{CLAUDE}.jsonl": "host-a", f"{CODEX}.jsonl": "host-b"}
    assert sessions[CLAUDE_SID] == "host-a"
    assert sessions[CODEX_SID] == "host-q"


def test_a_standalone_namespace_and_a_bad_sidecar_are_left_alone_on_refresh(clean, tmp_path):  # noqa: F811
    hot = tmp_path / "hot"
    place(hot, STANDALONE, FIXTURES / "codex/nullable_telemetry.jsonl", None)
    place(hot, CLAUDE, FIXTURES / f"claude/projects/-home-tester-repo/{CLAUDE_SID}.jsonl", None)
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    sidecar(hot, STANDALONE, "host-a")
    (hot / f"{CLAUDE}.host.json").write_text("{not json")
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    sources, sessions = machines(clean)
    assert sources == {f"{STANDALONE}.jsonl": "host-c", f"{CLAUDE}.jsonl": None}
    assert sessions[STANDALONE_SID] == "host-c"
    assert sessions[CLAUDE_SID] is None


def test_a_session_fed_by_sources_with_different_machines_stays_unset(clean, tmp_path):  # noqa: F811
    hot = tmp_path / "hot"
    place(hot, CLAUDE, FIXTURES / f"claude/projects/-home-tester-repo/{CLAUDE_SID}.jsonl", None)
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    # A second source of the same session, already known to be on another machine.
    clean.execute(
        "INSERT INTO ah.source_file (rel_path, namespace, agent, profile, machine, file_role, tier, parser_version)"
        " SELECT 'other.jsonl', namespace, agent, profile, 'host-b', file_role, tier, parser_version"
        " FROM ah.source_file"
    )
    clean.execute(
        "UPDATE ah.message SET source_id = (SELECT id FROM ah.source_file WHERE rel_path = 'other.jsonl')"
        " WHERE id = (SELECT min(id) FROM ah.message)"
    )
    clean.commit()
    sidecar(hot, CLAUDE, "host-a")
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    sources, sessions = machines(clean)
    assert sources[f"{CLAUDE}.jsonl"] == "host-a"
    assert sessions[CLAUDE_SID] is None


def test_session_fill_runs_once_a_pass(clean, tmp_path, monkeypatch):  # noqa: F811
    hot = tmp_path / "hot"
    place(hot, CLAUDE, FIXTURES / f"claude/projects/-home-tester-repo/{CLAUDE_SID}.jsonl", None)
    place(hot, CODEX, FIXTURES / "codex/main_v155.jsonl", None)
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    sidecar(hot, CLAUDE, "host-a")
    sidecar(hot, CODEX, "host-b")
    calls = []
    real = load._fill_session_machines
    monkeypatch.setattr(load, "_fill_session_machines", lambda c: calls.append(1) or real(c))
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    assert len(calls) == 1
    assert machines(clean)[1][CLAUDE_SID] == "host-a"
    # No late sidecar this pass: the set-based fill does not run at all.
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    assert len(calls) == 1
    # Recording a late machine writes nothing: only the end of the pass does.
    clean.execute("UPDATE ah.source_file SET machine = NULL")
    clean.commit()
    sid = clean.execute("SELECT id FROM ah.source_file LIMIT 1").fetchone()[0]
    stats = load.RunStats()
    load._fill_machine(sid, "host-a", stats)
    assert stats.machine_fills == {sid: "host-a"}
    assert (
        clean.execute("SELECT count(*) FROM ah.source_file WHERE machine IS NOT NULL").fetchone()[0]
        == 0
    )


def test_an_interrupted_pass_fills_on_the_next(clean, tmp_path, monkeypatch):  # noqa: F811
    hot = tmp_path / "hot"
    place(hot, CLAUDE, FIXTURES / f"claude/projects/-home-tester-repo/{CLAUDE_SID}.jsonl", None)
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    sidecar(hot, CLAUDE, "host-a")
    with monkeypatch.context() as m:

        def boom(_conn):
            raise RuntimeError("interrupted")

        m.setattr(load, "_fill_session_machines", boom)
        with pytest.raises(RuntimeError):
            load.refresh(clean, hot, None, log=lambda *_: None)
    clean.rollback()
    sources, sessions = machines(clean)
    assert sources[f"{CLAUDE}.jsonl"] is None
    assert sessions[CLAUDE_SID] is None
    assert load.refresh(clean, hot, None, log=lambda *_: None).errors == 0
    sources, sessions = machines(clean)
    assert sources[f"{CLAUDE}.jsonl"] == "host-a"
    assert sessions[CLAUDE_SID] == "host-a"

"""Automation origin on disposable real PostgreSQL: launch_kind, the filters and reclassify-prompts.

Synthetic rows only. Skipped unless AGENT_HISTORY_TEST_DSN names a *_test database.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from test_loader_pg import DSN, build_tree, clean, conn  # noqa: F401
from test_structure_pg import db, msg, session_row, write  # noqa: F401

psycopg = pytest.importorskip("psycopg")
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)

from agent_history import common, load  # noqa: E402
from agent_history.model import SessionKey  # noqa: E402


@pytest.fixture(autouse=True)
def no_prefixes():
    common.set_automation_prefixes(())
    yield
    common.set_automation_prefixes(())


def kinds(db):  # noqa: F811
    rows = db.execute(
        "SELECT session_uid, agent_id, launch_kind FROM ah.v_session_orchestration"
    ).fetchall()
    db.commit()
    return {(u, a): k for u, a, k in rows}


def test_launch_kind_root_descendants_and_clearing(db):  # noqa: F811
    auto, child = SessionKey("claude", "auto"), SessionKey("claude", "auto", "a1")
    human, late = SessionKey("claude", "human"), SessionKey("claude", "late")
    write(
        db,
        [
            session_row(auto),
            msg(auto, "auto-1", 1, "human_prompt", "[auto] nightly sweep", "automation", "user"),
            msg(auto, "auto-2", 2, "human_prompt", "keep going", "typed", "user"),
        ],
        rel="projects/p/auto.jsonl",
    )
    write(
        db,
        [session_row(child, is_subagent=True, root_session_uid="auto", parent_session_uid="auto")],
        rel="projects/p/auto/subagents/agent-a1.jsonl",
    )
    write(
        db,
        [session_row(human), msg(human, "human-1", 1, "human_prompt", "fix it", "typed", "user")],
        rel="projects/p/human.jsonl",
    )
    # automation only later: the first human prompt decides, so this is not an automation launch
    write(
        db,
        [
            session_row(late),
            msg(late, "late-1", 1, "human_prompt", "fix it", "typed", "user"),
            msg(late, "late-2", 2, "human_prompt", "[auto] later", "automation", "user"),
        ],
        rel="projects/p/late.jsonl",
    )
    load.post_passes(db, None)
    db.commit()
    assert kinds(db) == {
        ("auto", ""): "automation",
        ("auto", "a1"): "automation",
        ("human", ""): None,
        ("late", ""): None,
    }
    # automation is not a genuine prompt: it never becomes the first prompt
    first = db.execute(
        "SELECT first_prompt_event_uid FROM ah.session WHERE session_uid = 'auto' AND agent_id = ''"
    ).fetchone()[0]
    assert first == "auto-2"
    assert (
        db.execute("SELECT ah.is_genuine_prompt('human_prompt', 'automation')").fetchone()[0]
        is False
    )
    # v_session_summary carries it too
    assert (
        db.execute(
            "SELECT launch_kind FROM ah.v_session_summary WHERE session_uid = 'auto' AND agent_id = ''"
        ).fetchone()[0]
        == "automation"
    )
    # cleared when it stops holding
    db.execute(
        "UPDATE ah.message SET prompt_origin = 'typed' WHERE event_uid = 'auto-1' AND session_id = "
        "(SELECT id FROM ah.session WHERE session_uid = 'auto' AND agent_id = '')"
    )
    db.execute("INSERT INTO ah.dirty_session SELECT id FROM ah.session WHERE session_uid = 'auto'")
    db.commit()
    load.post_passes(db, None)
    db.commit()
    assert kinds(db)[("auto", "")] is None and kinds(db)[("auto", "a1")] is None


def test_check_constraints(db):  # noqa: F811
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "INSERT INTO ah.session (agent, namespace, session_uid, agent_id, launch_kind) "
            "VALUES ('claude', 'claude-local', 'bad', '', 'other')"
        )
    db.rollback()
    cons = dict(
        db.execute(
            "SELECT conname, convalidated FROM pg_constraint WHERE conname IN "
            "('session_launch_kind_check', 'message_prompt_origin_check')"
        ).fetchall()
    )
    db.commit()
    assert set(cons) == {"session_launch_kind_check", "message_prompt_origin_check"}


def test_filters_in_find_sessions_search_and_hybrid(db):  # noqa: F811
    auto, human = SessionKey("claude", "auto"), SessionKey("claude", "human")
    write(
        db,
        [
            session_row(auto),
            msg(
                auto, "auto-1", 1, "human_prompt", "zebrafish migration plan", "automation", "user"
            ),
        ],
        rel="projects/p/auto.jsonl",
    )
    write(
        db,
        [
            session_row(human),
            msg(human, "human-1", 1, "human_prompt", "zebrafish migration notes", "typed", "user"),
        ],
        rel="projects/p/human.jsonl",
    )
    load.post_passes(db, None)
    load.create_post_load_indexes(db)
    db.commit()

    def uids(sql, *args):
        rows = db.execute(sql, args).fetchall()
        db.commit()
        return sorted(r[0] for r in rows)

    for fn, sql in (
        ("find_sessions", "SELECT session_uid FROM ah.find_sessions('zebrafish', NULL, 10{})"),
        ("search", "SELECT session_uid FROM ah.search('zebrafish', NULL, NULL, 20, 'all', NULL{})"),
        (
            "hybrid",
            "SELECT session_uid FROM ah.hybrid_search('zebrafish', NULL, NULL, NULL, 20, 0.7, NULL{})",
        ),
    ):
        assert uids(sql.format("")) == ["auto", "human"], fn
        assert uids(sql.format(", 'include'")) == ["auto", "human"], fn
        assert uids(sql.format(", 'exclude'")) == ["human"], fn
        assert uids(sql.format(", 'only'")) == ["auto"], fn
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            db.execute(sql.format(", 'bogus'")).fetchall()
        db.rollback()


def test_reclassify_applies_and_removes_the_prefix(clean, tmp_path):  # noqa: F811
    hot, cold = build_tree(tmp_path)
    sid = "44444444-4444-4444-8444-444444444444"
    path = hot / "claude-local" / "projects" / "-home-tester-auto" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)

    def rec(uuid, ts, role, content):
        base = {
            "type": role,
            "sessionId": sid,
            "uuid": uuid,
            "timestamp": ts,
            "isSidechain": False,
            "userType": "external",
            "entrypoint": "cli",
            "cwd": "/home/tester/auto",
        }
        if role == "assistant":
            return {
                **base,
                "message": {
                    "role": "assistant",
                    "id": "m-" + uuid,
                    "model": "synthetic-model",
                    "content": [{"type": "text", "text": content}],
                },
            }
        return {**base, "message": {"role": "user", "content": content}}

    path.write_text(
        "".join(
            json.dumps(x) + "\n"
            for x in (
                rec("u1", "2026-09-22T01:00:00.000Z", "user", "[auto] nightly sweep"),
                rec("a1", "2026-09-22T01:00:05.000Z", "assistant", "Synthetic reply."),
            )
        )
    )
    quiet = lambda *_: None
    clean.execute("DELETE FROM ah.meta WHERE key='rebuild_in_progress'")
    clean.commit()
    assert load.refresh(clean, hot, cold, textfile=None, log=quiet).errors == 0

    def state():
        row = clean.execute(
            "SELECT m.prompt_origin, s.first_human_at IS NULL, s.launch_kind FROM ah.message m "
            "JOIN ah.session s ON s.id = m.session_id WHERE m.event_uid = 'u1'"
        ).fetchone()
        clean.commit()
        return row

    assert state() == ("typed", False, None)
    assert (
        load.reclassify_prompts(clean, hot, cold, log=quiet)["sessions"] == 0
    )  # no prefixes: nothing to do
    common.set_automation_prefixes(["[auto]"])
    assert load.reclassify_prompts(clean, hot, cold, log=quiet)["sessions"] == 1
    assert state() == ("automation", True, "automation")
    assert load.reclassify_prompts(clean, hot, cold, log=quiet)["sessions"] == 0  # idempotent
    common.set_automation_prefixes(())
    assert load.reclassify_prompts(clean, hot, cold, log=quiet)["sessions"] == 1
    assert state() == ("typed", False, None)


def test_reclassify_covers_a_stored_skill_prompt(clean, tmp_path):  # noqa: F811
    """Codex gives automation precedence over skill, so a stored skill prompt can need the reparse."""
    hot, cold = build_tree(tmp_path)
    target = hot / "codex-local" / "sessions" / "2026" / "09" / "26"
    target.mkdir(parents=True)
    source = Path(__file__).parent / "fixtures" / "codex_v4" / "v4_modern.jsonl"
    shutil.copy(
        source, target / "rollout-2026-09-26T00-00-00-00000000-0000-4000-8000-0000000000aa.jsonl"
    )
    quiet = lambda *_: None
    clean.execute("DELETE FROM ah.meta WHERE key='rebuild_in_progress'")
    clean.commit()
    assert load.refresh(clean, hot, cold, textfile=None, log=quiet).errors == 0

    def origin():
        row = clean.execute(
            "SELECT m.prompt_origin, s.launch_kind FROM ah.message m JOIN ah.session s ON s.id = m.session_id "
            "WHERE m.text LIKE '$synthetic-skill%' AND m.message_class = 'human_prompt'"
        ).fetchone()
        clean.commit()
        return row

    assert origin() == ("skill", None)
    common.set_automation_prefixes(["$synthetic-skill"])
    assert load.reclassify_prompts(clean, hot, cold, log=quiet)["sessions"] == 1
    assert origin() == ("automation", "automation")
    common.set_automation_prefixes(())
    assert load.reclassify_prompts(clean, hot, cold, log=quiet)["sessions"] == 1
    assert origin() == ("skill", None)


@pytest.mark.parametrize(
    ("prefix", "text"),
    [
        ("verify:", "verify: nightly checks"),
        ("[auto]", "\t\x0c[auto] nightly checks"),
        ("verify:", " \x0b\nverify: nightly"),
    ],
)
def test_reclassify_matches_prefixes_with_whitespace_and_v(clean, tmp_path, prefix, text):  # noqa: F811
    """The prefilter's trim set must be whitespace only: a 'v' in it would eat a prefix such as 'verify:'."""
    hot, cold = build_tree(tmp_path)
    sid = "55555555-5555-4555-8555-555555555555"
    path = hot / "claude-local" / "projects" / "-home-tester-ws" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)
    base = {
        "sessionId": sid,
        "isSidechain": False,
        "userType": "external",
        "entrypoint": "cli",
        "cwd": "/home/tester/ws",
    }
    lines = [
        {
            **base,
            "type": "user",
            "uuid": "w1",
            "timestamp": "2026-09-22T02:00:00.000Z",
            "message": {"role": "user", "content": text},
        },
        {
            **base,
            "type": "assistant",
            "uuid": "w2",
            "timestamp": "2026-09-22T02:00:05.000Z",
            "message": {
                "role": "assistant",
                "id": "m-w2",
                "model": "synthetic-model",
                "content": [{"type": "text", "text": "Synthetic reply."}],
            },
        },
    ]
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))
    quiet = lambda *_: None
    clean.execute("DELETE FROM ah.meta WHERE key='rebuild_in_progress'")
    clean.commit()
    assert load.refresh(clean, hot, cold, textfile=None, log=quiet).errors == 0

    def origin():
        row = clean.execute(
            "SELECT prompt_origin FROM ah.message WHERE event_uid = 'w1'"
        ).fetchone()[0]
        clean.commit()
        return row

    assert origin() == "typed"
    common.set_automation_prefixes([prefix])
    assert load.reclassify_prompts(clean, hot, cold, log=quiet)["sessions"] == 1
    assert origin() == "automation"


def test_prefilter_trim_set_has_no_v_escape():
    """PostgreSQL before 18 reads E'\\v' as the letter v, which would trim 'v' off a prefix such as 'verify:'.
    The disposable test server is newer, so pin the portable spelling (octal 013, vertical tab) in the source."""
    import inspect

    source = inspect.getsource(load.reclassify_candidates)
    assert "\\013" in source and "\\v" not in source

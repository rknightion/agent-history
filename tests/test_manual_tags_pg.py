"""Manual session tags (migration 077, sql/tagger_role.sql, agent_history.tagging) on a disposable database.

Skipped unless AGENT_HISTORY_TEST_DSN names a *_test database (see test_loader_pg.py). Sessions are
synthetic rows or the synthetic Claude fixtures. The role tests also need AGENT_HISTORY_TEST_ADMIN_DSN
and the MCP test AGENT_HISTORY_TEST_READER_DSN, as `just ci` sets them.
"""

from __future__ import annotations

import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import LiteralString, cast

import pytest

psycopg = pytest.importorskip("psycopg")

from psycopg import errors, sql  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402
from test_enrich_pg import DSN, NS, FakeClient, db, make_session  # noqa: E402, F401
from test_enrich_pg import run as enrich_run  # noqa: E402
from test_loader_pg import build_tree  # noqa: E402

from agent_history import cli, enrich, load, tagging  # noqa: E402

ADMIN_DSN = os.environ.get("AGENT_HISTORY_TEST_ADMIN_DSN", "")
READER_DSN = os.environ.get("AGENT_HISTORY_TEST_READER_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN,
    reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set",
)
ROLE_SCRIPT = Path(load.SQL_DIR) / "tagger_role.sql"
FIXTURE_ROOT = "11111111-1111-4111-8111-111111111111"  # the Claude fixture root with sub-agents


@pytest.fixture
def tags(db):  # noqa: F811
    db.execute("TRUNCATE ah.session_manual_tag")
    db.commit()
    yield db
    db.rollback()
    db.execute("TRUNCATE ah.session_manual_tag")
    db.commit()


def manual_view(conn) -> list[tuple]:
    rows = conn.execute(
        "SELECT agent, session_uid, agent_id, tag, source, session_id FROM ah.v_session_tags "
        "WHERE source = 'manual' ORDER BY session_uid, tag"
    ).fetchall()
    conn.commit()
    return rows


def found(conn, query: str | None, tag: str | None) -> list[tuple]:
    rows = conn.execute(
        "SELECT session_uid, agent_id FROM ah.find_sessions(%s, NULL, 10, NULL, %s) "
        "ORDER BY session_uid, agent_id",
        (query, tag),
    ).fetchall()
    conn.commit()
    return rows


def session_id(conn, uid: str, agent_id: str = "") -> int:
    sid = conn.execute(
        "SELECT id FROM ah.session WHERE agent = 'claude' AND session_uid = %s AND agent_id = %s",
        (uid, agent_id),
    ).fetchone()[0]
    conn.commit()
    return sid


def roots(conn, *pairs: tuple[int, int]) -> None:
    """Set root_session_id as the post-pass would: (session, its root)."""
    for sid, root in pairs:
        conn.execute("UPDATE ah.session SET root_session_id = %s WHERE id = %s", (root, sid))
    conn.commit()


def topic(conn, uid: str, slug: str, confidence: float) -> None:
    conn.execute(
        "INSERT INTO ah.session_topic (journal_conversation_id, topic, provenance, confidence, "
        "session_agent, session_uid, session_agent_id) VALUES (%s, %s, 'decisions', %s, 'claude', %s, '')",
        (f"ah:claude:{uid}:", slug, confidence, uid),
    )
    conn.commit()


def manual_rows(conn) -> list[tuple]:
    rows = conn.execute("SELECT * FROM ah.session_manual_tag ORDER BY session_uid, tag").fetchall()
    conn.commit()
    return rows


# --- natural-key linking ---------------------------------------------------------------------------


def test_a_tag_added_before_indexing_links_when_the_session_appears(tags, tmp_path):
    with pytest.raises(tagging.TagError, match="--agent"):
        tagging.add(tags, FIXTURE_ROOT, "project:widget")
    assert tagging.add(tags, FIXTURE_ROOT, "project:widget", agent="claude", by="cc-mod") == {
        "agent": "claude",
        "session_uid": FIXTURE_ROOT,
        "tag": "project:widget",
        "added": True,
        "indexed": False,
    }
    assert manual_view(tags) == []
    assert found(tags, None, "project:widget") == []

    hot, cold = build_tree(tmp_path)
    assert load.refresh(tags, hot, cold, textfile=None, log=lambda *_: None).errors == 0

    root = session_id(tags, FIXTURE_ROOT)
    assert manual_view(tags) == [("claude", FIXTURE_ROOT, "", "project:widget", "manual", root)]
    assert found(tags, None, "project:widget") == [(FIXTURE_ROOT, "")]
    # The fixtures reuse this uid for a Codex thread, so the agent must be named; adding it again
    # is then a no-op, resolved through the indexed session.
    with pytest.raises(tagging.TagError, match="several agents"):
        tagging.add(tags, FIXTURE_ROOT, "project:widget")
    assert tagging.add(tags, FIXTURE_ROOT, "project:widget", agent="claude") == {
        "agent": "claude",
        "session_uid": FIXTURE_ROOT,
        "tag": "project:widget",
        "added": False,
        "indexed": True,
    }


def test_tags_survive_a_rebuild_and_relink_by_natural_key(tags, tmp_path, monkeypatch):
    hot, cold = build_tree(tmp_path)
    assert load.refresh(tags, hot, cold, textfile=None, log=lambda *_: None).errors == 0
    assert tagging.add(tags, FIXTURE_ROOT, "project:widget", "claude", "kept")["indexed"] is True
    stored = manual_rows(tags)

    monkeypatch.setattr(load, "cold_tier_ok", lambda _: True)
    assert load.rebuild(tags, hot, cold, textfile=None, log=lambda *_: None).errors == 0

    assert manual_rows(tags) == stored
    root = session_id(tags, FIXTURE_ROOT)
    assert manual_view(tags) == [("claude", FIXTURE_ROOT, "", "project:widget", "manual", root)]
    assert found(tags, None, "project:widget") == [(FIXTURE_ROOT, "")]


def test_a_child_indexed_before_its_root_tags_the_recorded_root_or_is_refused(tags):
    tags.execute(
        "INSERT INTO ah.session (agent, session_uid, is_stub, namespace, profile, is_subagent, "
        "root_session_uid, parent_session_uid) VALUES "
        "('codex', 'child-known', false, 'codex-synthetic', 'synthetic', true, 'root-later', "
        "'root-later'), "
        "('codex', 'child-orphan', false, 'codex-synthetic', 'synthetic', true, NULL, 'parent-later')"
    )
    tags.commit()
    assert tagging.add(tags, "child-known", "project:widget")["session_uid"] == "root-later"
    with pytest.raises(tagging.TagError, match="root is not indexed"):
        tagging.add(tags, "child-orphan", "project:widget")
    tags.rollback()
    assert [row[:2] for row in manual_rows(tags)] == [("codex", "root-later")]
    # Once the root arrives and links, the child still reaches the tag through it.
    root = tags.execute(
        "INSERT INTO ah.session (agent, session_uid, is_stub, namespace, profile) "
        "VALUES ('codex', 'root-later', false, 'codex-synthetic', 'synthetic') RETURNING id"
    ).fetchone()[0]
    tags.execute(
        "UPDATE ah.session SET root_session_id = %s WHERE session_uid IN ('root-later', 'child-known')",
        (root,),
    )
    tags.commit()
    _, rows = tagging.listing(tags, "child-known")
    assert [row[:3] for row in rows] == [("codex", "root-later", "project:widget")]
    assert tagging.remove(tags, "child-known", "project:widget")["removed"] == 1


# --- format ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad", ["", "Project:widget", "-widget", "project:widget\n", "a" * 65, "a b", "project/widget"]
)
def test_the_table_refuses_a_malformed_tag(tags, bad):
    with pytest.raises(errors.CheckViolation):
        tags.execute(
            "INSERT INTO ah.session_manual_tag (agent, session_uid, tag) VALUES ('claude', 'u', %s)",
            (bad,),
        )
    tags.rollback()
    with pytest.raises(tagging.TagError):
        tagging.add(tags, "u", bad, agent="claude")
    tags.rollback()


def test_the_table_takes_key_value_tags_and_refuses_sub_agent_keys(tags):
    for good in ("project:example-iac", "a" * 64, "v1.2_x"):
        tagging.add(tags, "u", good, agent="claude")
    assert len(manual_rows(tags)) == 3
    with pytest.raises(errors.CheckViolation):
        tags.execute(
            "INSERT INTO ah.session_manual_tag (agent, session_uid, agent_id, tag) "
            "VALUES ('claude', 'u', 'agent-1', 'x')"
        )
    tags.rollback()


# --- reading ---------------------------------------------------------------------------------------


@pytest.fixture
def tagged(tags):
    """A tagged root with a child, a root with a strong Decisions tag and one with a weak one."""
    root = make_session(tags, "tagged-root")
    child = make_session(tags, "tagged-child", subagent=True)
    decided = make_session(tags, "decided")
    weak = make_session(tags, "weak")
    roots(tags, (root, root), (child, root), (decided, decided), (weak, weak))
    if not tags.execute("SELECT to_regclass('ah.message_search_idx') IS NOT NULL").fetchone()[0]:
        load.create_post_load_indexes(tags)
    tags.commit()
    # A child's uid resolves to its root.
    assert tagging.add(tags, "tagged-child", "project:widget")["session_uid"] == "tagged-root"
    topic(tags, "decided", "alpha", 0.92)
    topic(tags, "weak", "alpha", 0.6)  # above the old 0.5 threshold, below 0.9
    return tags


def test_find_sessions_matches_manual_tags_outright_and_decisions_at_the_threshold(tagged):
    assert found(tagged, None, "project:widget") == [("tagged-root", "")]
    assert found(tagged, "", "alpha") == [("decided", "")]
    assert found(tagged, None, "absent") == []
    everything = found(tagged, "frobnicator", None)
    assert {uid for uid, _ in everything} == {"tagged-root", "tagged-child", "decided", "weak"}
    # With a phrase the tag keeps the hits whose root carries it, sub-agents included.
    assert found(tagged, "frobnicator", "project:widget") == [
        ("tagged-child", "agent-1"),
        ("tagged-root", ""),
    ]
    assert found(tagged, "frobnicator", "alpha") == [("decided", "")]


def test_the_session_timeline_lists_both_tag_sources_first(tagged):
    tagging.add(tagged, "decided", "project:widget")

    def tag_rows(uid):
        rows = tagged.execute(
            "SELECT kind, detail FROM ah.session_timeline(%s, '', 400, 200)", (uid,)
        ).fetchall()
        tagged.commit()
        return rows

    rows = tag_rows("decided")
    assert rows[:2] == [("tag", "alpha decisions 0.92"), ("tag", "project:widget manual")]
    assert all(kind != "tag" for kind, _ in rows[2:]) and len(rows) > 2
    assert all(kind != "tag" for kind, _ in tag_rows("weak"))


def test_mcp_find_sessions_and_session_read_tags(tagged, monkeypatch, tmp_path):
    pytest.importorskip("mcp")
    if not READER_DSN:
        pytest.skip("AGENT_HISTORY_TEST_READER_DSN not set")
    from agent_history import mcp_server

    config = tmp_path / "config.toml"
    config.write_text(f'[contexts]\nsynthetic = ["{NS}"]\n')
    monkeypatch.setenv("AGENT_HISTORY_CONFIG", str(config))
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", READER_DSN)
    monkeypatch.delenv("AGENT_HISTORY_CONTEXT", raising=False)

    def body(text):
        return json.loads(text.partition("\n")[2])

    rows = body(mcp_server.find_sessions(tag="Project:Widget", context="synthetic"))
    assert [(r["session_uid"], r["root_session_uid"]) for r in rows] == [
        ("tagged-root", "tagged-root")
    ]
    rows = body(mcp_server.find_sessions("frobnicator", context="synthetic", tag="alpha"))
    assert [r["session_uid"] for r in rows] == ["decided"]
    timeline = body(mcp_server.session("tagged-root"))
    assert timeline[0] == {"ts": None, "kind": "tag", "detail": "project:widget manual"}
    with pytest.raises(mcp_server.ToolError, match="query or a tag"):
        mcp_server.find_sessions(context="synthetic")


# --- the enricher never touches them -----------------------------------------------------------


def test_enrich_and_retag_leave_manual_tags_alone(tags):
    make_session(tags, "s1")
    tagging.add(tags, "s1", "project:widget", note="kept", by="cc-mod")
    stored = manual_rows(tags)
    client = FakeClient()
    assert enrich_run(tags, client).tagged == 1
    assert manual_rows(tags) == stored
    for retag in (
        lambda: enrich.retag(tags),
        lambda: enrich.retag(tags, topic="alpha"),
        lambda: enrich.retag(tags, summaries=True),
    ):
        retag()
        tags.commit()
    assert enrich_run(tags, client).sessions == 1
    assert manual_rows(tags) == stored
    view = tags.execute(
        "SELECT tag, source FROM ah.v_session_tags WHERE session_uid = 's1' ORDER BY tag"
    ).fetchall()
    tags.commit()
    assert view == [("alpha", "decisions"), ("beta", "decisions"), ("project:widget", "manual")]


# --- cost over time ----------------------------------------------------------------------------


PRICED, UNPRICED = "synthetic-manual-tag", "synthetic-manual-tag-unpriced"


def call(conn, sid: int, response: str, model: str, output: int) -> None:
    source = conn.execute("SELECT min(id) FROM ah.source_file").fetchone()[0]
    conn.execute(
        "INSERT INTO ah.llm_call (agent, response_id, session_id, ts, model, output, source_id, "
        "byte_offset) VALUES ('claude', %s, %s, now(), %s, %s, %s, 0)",
        (response, sid, model, output, source),
    )
    conn.commit()


def test_the_cost_view_sums_a_root_and_its_sub_agents_once_per_tag(tags):
    # One cent per output token for PRICED (removed with the other synthetic prices); none for UNPRICED.
    tags.execute("DELETE FROM ah.model_pricing WHERE model IN (%s, %s)", (PRICED, UNPRICED))
    tags.execute(
        "INSERT INTO ah.model_pricing (model, effective_from, input_per_mtok, output_per_mtok, source) "
        "VALUES (%s, '2000-01-01', 0, 10000, 'synthetic')",
        (PRICED,),
    )
    a = make_session(tags, "cost-a")
    a_child = make_session(tags, "cost-a-child", subagent=True)
    b = make_session(tags, "cost-b")
    c = make_session(tags, "cost-c")
    roots(tags, (a, a), (a_child, a), (b, b), (c, c))
    # Both on 2 January (UTC): b's first event is just after midnight at +01:00.
    tags.execute(
        "UPDATE ah.session SET first_event_at = '2030-01-02 23:30+00' WHERE id IN (%s, %s)", (a, c)
    )
    tags.execute("UPDATE ah.session SET first_event_at = '2030-01-03 00:30+01' WHERE id = %s", (b,))
    tags.commit()
    call(tags, a, "r-a", PRICED, 100)
    call(tags, a_child, "r-a-child", PRICED, 25)
    call(tags, a_child, "r-a-child-unpriced", UNPRICED, 10)
    call(tags, b, "r-b", PRICED, 50)
    call(tags, c, "r-c", PRICED, 900)
    tagging.add(tags, "cost-a", "project:widget")
    tagging.add(tags, "cost-a", "client:example")
    tagging.add(tags, "cost-b", "project:widget")
    topic(tags, "cost-c", "alpha", 0.9)  # Decisions tags stay out of the cost view

    rows = tags.execute(
        "SELECT tag, day, sessions, priced_cost_usd, unpriced_calls FROM ah.v_manual_tag_cost_daily "
        "ORDER BY tag, day"
    ).fetchall()
    tags.commit()
    assert rows == [
        ("client:example", date(2030, 1, 2), 1, Decimal("1.25"), 1),
        ("project:widget", date(2030, 1, 2), 2, Decimal("1.75"), 1),
    ]


# --- the ah_tagger role --------------------------------------------------------------------------


def run_role_script() -> None:
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute(cast(LiteralString, ROLE_SCRIPT.read_text()))


def drop_tagger() -> None:
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = 'ah_tagger'").fetchone():
            admin.execute("DROP OWNED BY ah_tagger")
            admin.execute("DROP ROLE ah_tagger")


@pytest.fixture
def tagger(tags):
    if "agent_history_test" not in ADMIN_DSN:
        pytest.skip("AGENT_HISTORY_TEST_ADMIN_DSN not set")
    drop_tagger()
    run_role_script()
    run_role_script()  # re-running the shipped script is harmless
    password = conninfo_to_dict(ADMIN_DSN).get("password")
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute(sql.SQL("ALTER ROLE ah_tagger PASSWORD {}").format(sql.Literal(password)))
    yield make_conninfo(ADMIN_DSN, user="ah_tagger")
    drop_tagger()


DENIED = (
    "SELECT 1 FROM ah.message LIMIT 1",
    "SELECT 1 FROM ah.session_topic LIMIT 1",
    "SELECT 1 FROM ah.session_summary LIMIT 1",
    "SELECT 1 FROM ah.v_session_tags LIMIT 1",
    "SELECT 1 FROM ah.v_manual_tag_cost_daily LIMIT 1",
    "INSERT INTO ah.session_topic (journal_conversation_id, topic) VALUES ('x', 'y')",
    "INSERT INTO ah.meta (key, value) VALUES ('x', 'y')",
    "UPDATE ah.session_manual_tag SET note = 'x'",
    "TRUNCATE ah.session_manual_tag",
    "UPDATE ah.session SET title = 'x'",
    "DELETE FROM ah.session",
)


def test_ah_tagger_reaches_only_the_tag_table_and_sessions(tagger, tags):
    make_session(tags, "s-role")
    with psycopg.connect(tagger) as conn:
        assert tagging.add(conn, "s-role", "project:widget")["indexed"] is True
        _, rows = tagging.listing(conn)
        assert [r[:2] for r in rows] == [("project:widget", 1)]
        assert tagging.remove(conn, "s-role", "project:widget")["removed"] == 1
        for statement in DENIED:
            with pytest.raises(errors.InsufficientPrivilege):
                conn.execute(statement)
            conn.rollback()


def test_tag_cli_connects_through_the_tagger_env_file(tagger, tags, tmp_path, monkeypatch, capsys):
    make_session(tags, "s-cli")
    params = conninfo_to_dict(tagger)
    env = tmp_path / "tagger.env"
    env.write_text(
        "# synthetic\n"
        + "".join(
            f"{name}={params[key]}\n"
            for name, key in (
                ("PGHOST", "host"),
                ("PGPORT", "port"),
                ("PGDATABASE", "dbname"),
                ("PGUSER", "user"),
                ("PGPASSWORD", "password"),
            )
        )
    )
    monkeypatch.setenv("AGENT_HISTORY_TAGGER_ENV", str(env))
    assert cli.main(["tag", "add", "s-cli", "project:widget", "--by", "cc-mod"]) == 0
    assert json.loads(capsys.readouterr().out)["added"] is True
    assert cli.main(["tag", "add", "s-cli", "client:example", "--note", "synthetic"]) == 0
    capsys.readouterr()
    assert cli.main(["--format", "json", "tag", "ls"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [(r["tag"], r["sessions"]) for r in listed] == [
        ("client:example", 1),
        ("project:widget", 1),
    ]
    assert cli.main(["tag", "ls", "s-cli"]) == 0
    out = capsys.readouterr().out
    assert "client:example\tsynthetic\tcli" in out and "project:widget\t\tcc-mod" in out
    assert cli.main(["tag", "rm", "s-cli", "client:example"]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] == 1
    assert manual_rows(tags)[0][:4] == ("claude", "s-cli", "", "project:widget")


def test_role_script_refuses_a_role_that_can_reach_another_relation(tagger):
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        admin.execute("GRANT SELECT ON ah.session_topic TO PUBLIC")
    try:
        with pytest.raises(errors.RaiseException, match="session_topic"):
            run_role_script()
    finally:
        with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
            admin.execute("REVOKE SELECT ON ah.session_topic FROM PUBLIC")

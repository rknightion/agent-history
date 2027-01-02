"""pi ingestion through the loader against a disposable ParadeDB database (see test_loader_pg.py).

Skipped unless AGENT_HISTORY_TEST_DSN names a *_test database. Needs the schema to accept
agent 'pi' in ah.source_file and ah.session (their agent CHECK constraints).
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import time
from decimal import Decimal
from pathlib import Path

import pytest
from test_loader_pg import DSN, clean, conn  # noqa: F401  (fixtures)

pytestmark = pytest.mark.skipif(not DSN or "agent_history_test" not in DSN,
                                reason="AGENT_HISTORY_TEST_DSN (a *_test database) not set")

from agent_history import load  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "pi"
ROOT_UID = "01900000-0000-7000-8000-00000000a001"


def test_pi_header_family_is_coherent_across_independently_arriving_parents(clean, tmp_path):  # noqa: F811
    fixture = _lineage_fixture()
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    base = hot / "pi-local" / "sessions" / "-synthetic-"
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    fixture.initial(base)

    def refresh():
        stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
        assert stats.errors == 0
        return stats

    def family(uid):
        return clean.execute(
            "SELECT c.parent_session_uid, p.session_uid, c.root_session_uid, r.session_uid, c.spawn_depth "
            "FROM ah.session c LEFT JOIN ah.session p ON p.id=c.parent_session_id "
            "LEFT JOIN ah.session r ON r.id=c.root_session_id WHERE c.agent='pi' AND c.session_uid=%s",
            (uid,)).fetchone()

    assert refresh().files_parsed == 6
    for uid in (fixture.CHILD, fixture.NESTED_PARENT):
        assert family(uid) == (fixture.HEADER_PARENT, None, None, None, None)
    assert family(fixture.NESTED_CHILD) == (None, fixture.NESTED_PARENT, None, None, None)
    for uid in (fixture.MISSING, fixture.FIXED):
        assert family(uid) == (fixture.DIRECTORY_ROOT, fixture.DIRECTORY_ROOT,
                               fixture.DIRECTORY_ROOT, fixture.DIRECTORY_ROOT, 1)
    # Historical v10 rows carry the old mixed family and may have no dirty transcript. Repair
    # their existing metadata without a parser upgrade, content replay or a source append.
    clean.execute("UPDATE ah.session SET root_session_uid=%s, root_session_id="
                  "(SELECT id FROM ah.session WHERE session_uid=%s), spawn_depth=1 "
                  "WHERE session_uid IN (%s,%s)",
                  (fixture.DIRECTORY_ROOT, fixture.DIRECTORY_ROOT, fixture.CHILD, fixture.NESTED_PARENT))
    _as_older_indexer(clean)
    assert refresh().files_parsed == 0
    for uid in (fixture.CHILD, fixture.NESTED_PARENT):
        assert family(uid) == (fixture.HEADER_PARENT, None, None, None, None)
    fixture.parent_arrives(base)
    assert refresh().files_parsed == 1
    for uid in (fixture.CHILD, fixture.NESTED_PARENT):
        assert family(uid) == (fixture.HEADER_PARENT, fixture.HEADER_PARENT, None, None, None)
    assert family(fixture.NESTED_CHILD) == (None, fixture.NESTED_PARENT, None, None, None)
    fixture.root_arrives(base)
    assert refresh().files_parsed == 1
    for uid in (fixture.CHILD, fixture.NESTED_PARENT):
        assert family(uid) == (fixture.HEADER_PARENT, fixture.HEADER_PARENT,
                               fixture.ACTUAL_ROOT, fixture.ACTUAL_ROOT, 2)
    assert family(fixture.NESTED_CHILD) == (None, fixture.NESTED_PARENT,
                                          fixture.ACTUAL_ROOT, fixture.ACTUAL_ROOT, 3)
    assert family(fixture.HEADER_PARENT) == (fixture.ACTUAL_ROOT, fixture.ACTUAL_ROOT,
                                           fixture.ACTUAL_ROOT, fixture.ACTUAL_ROOT, 1)
    before = {uid: family(uid) for uid in (fixture.CHILD, fixture.NESTED_PARENT, fixture.NESTED_CHILD)}
    assert refresh().files_parsed == 0
    assert {uid: family(uid) for uid in before} == before
    assert clean.execute("SELECT count(*) FROM ah.subagent_spawn").fetchone()[0] == 0
    assert clean.execute("SELECT count(*) FROM ah.message").fetchone()[0] == 0
    # A real retained foreground spawn under the directory root must not override the usable
    # header parent, even though its recorded sessionFile matches the child's physical path.
    fixture.path_spawn(base)
    assert refresh().files_parsed == 1
    assert clean.execute("SELECT count(*), count(child_session_id) FROM ah.subagent_spawn").fetchone() == (1, 0)
    assert family(fixture.CHILD) == before[fixture.CHILD]
    assert clean.execute("SELECT agent_type FROM ah.session WHERE session_uid=%s",
                         (fixture.CHILD,)).fetchone() == (None,)
    clean.rollback()


def _as_older_indexer(db):
    """Leave planted rows as an upgrade finds them: nothing dirty, and no record of a full lineage pass."""
    db.execute("DELETE FROM ah.dirty_session")
    db.execute("DELETE FROM ah.meta WHERE key='pi_lineage_converged_v1'")
    db.commit()


def _lineage_fixture():
    spec = importlib.util.spec_from_file_location("pi_lineage_fixture", FIX / "lineage.py")
    assert spec is not None and spec.loader is not None
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    return fixture


def _pi_lineage_snapshot(db):
    """Every session and spawn column the lineage repair may touch, keyed by stable uids."""
    sessions = db.execute(
        "SELECT c.session_uid, p.session_uid, c.root_session_uid, r.session_uid, c.spawn_depth, "
        "c.parent_call_uid, c.agent_type, c.agent_type_source FROM ah.session c "
        "LEFT JOIN ah.session p ON p.id=c.parent_session_id LEFT JOIN ah.session r ON r.id=c.root_session_id "
        "WHERE c.agent='pi' ORDER BY c.session_uid").fetchall()
    spawns = db.execute(
        "SELECT s.spawn_uid, p.session_uid, c.session_uid, s.requested_type FROM ah.subagent_spawn s "
        "LEFT JOIN ah.session p ON p.id=s.parent_session_id LEFT JOIN ah.session c ON c.id=s.child_session_id "
        "ORDER BY s.spawn_uid").fetchall()
    return sessions, spawns


def test_pi_upgrade_from_stale_spawn_links_equals_a_fresh_index(clean, tmp_path):  # noqa: F811
    fixture = _lineage_fixture()
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    base = hot / "pi-local" / "sessions" / "-synthetic-"
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    fixture.initial(base)
    fixture.parent_arrives(base)
    fixture.root_arrives(base)
    fixture.path_spawn(base)

    def refresh():
        stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
        assert stats.errors == 0
        return stats

    assert refresh().files_parsed == 8
    fresh = _pi_lineage_snapshot(clean)
    # The directory-root spawn names the child by path, but the child's header names another
    # parent: a fresh index leaves the spawn unlinked and the child untyped.
    assert fresh[1] == [("lineage-spawn:0", fixture.DIRECTORY_ROOT, None, "mapper")]
    # Reproduce the catalogue an older indexer left behind: it linked that spawn to the child,
    # took parent/root/depth from the directory, and copied the spawn's call and type onto it.
    clean.execute(
        "UPDATE ah.session SET parent_session_id=(SELECT id FROM ah.session WHERE session_uid=%s), "
        "root_session_uid=%s, root_session_id=(SELECT id FROM ah.session WHERE session_uid=%s), spawn_depth=1, "
        "parent_call_uid='lineage-spawn:0', agent_type='mapper', agent_type_source='explicit' "
        "WHERE agent='pi' AND session_uid=%s",
        (fixture.DIRECTORY_ROOT, fixture.DIRECTORY_ROOT, fixture.DIRECTORY_ROOT, fixture.CHILD))
    clean.execute("UPDATE ah.subagent_spawn SET child_session_id=(SELECT id FROM ah.session WHERE session_uid=%s) "
                  "WHERE spawn_uid='lineage-spawn:0'", (fixture.CHILD,))
    _as_older_indexer(clean)
    assert _pi_lineage_snapshot(clean) != fresh
    assert refresh().files_parsed == 0
    assert _pi_lineage_snapshot(clean) == fresh
    assert refresh().files_parsed == 0
    assert _pi_lineage_snapshot(clean) == fresh
    clean.rollback()


def test_pi_chain_stops_at_its_root_and_stored_depth_stays_within_the_walk_bound(clean, tmp_path):  # noqa: F811
    fixture = _lineage_fixture()
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    base = hot / "pi-local" / "sessions" / "-synthetic-"
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    fixture.initial(base)
    fixture.parent_arrives(base)
    fixture.root_arrives(base)
    # A headerless child 18 run directories below the root: no parent row can exist for it, so
    # only its directory depth is evidence, and the loader never stores more than its walk bound.
    deep = "/".join(f"30000000-0000-4000-8000-{n:012d}/run-0" for n in range(18))
    deep_uid = "10000000-0000-4000-8000-0000000000ff"
    fixture.write(base, f"{fixture.basename(fixture.DIRECTORY_ROOT)}/{deep}/session.jsonl", deep_uid)

    def refresh():
        stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
        assert stats.errors == 0

    refresh()
    fresh = _pi_lineage_snapshot(clean)
    depths = {row[0]: row[4] for row in fresh[0]}
    assert depths[deep_uid] == 16
    assert depths[fixture.CHILD] == 2
    # An older indexer could give a root a parent. The walk ends at the first root it reaches
    # instead of also treating that row's ancestors as roots of the same child.
    for _ in range(3):
        clean.execute("UPDATE ah.session SET parent_session_id=(SELECT id FROM ah.session WHERE session_uid=%s), "
                      "root_session_uid=NULL, root_session_id=NULL, spawn_depth=NULL "
                      "WHERE agent='pi' AND session_uid=%s", (fixture.DIRECTORY_ROOT, fixture.ACTUAL_ROOT))
        clean.execute("UPDATE ah.session SET root_session_uid=NULL, root_session_id=NULL, spawn_depth=NULL "
                      "WHERE agent='pi' AND session_uid IN (%s,%s,%s,%s)",
                      (fixture.CHILD, fixture.HEADER_PARENT, fixture.NESTED_PARENT, fixture.NESTED_CHILD))
        _as_older_indexer(clean)
        refresh()
        got = _pi_lineage_snapshot(clean)
        assert [r for r in got[0] if r[0] in (fixture.CHILD, fixture.NESTED_CHILD, deep_uid)] == \
            [r for r in fresh[0] if r[0] in (fixture.CHILD, fixture.NESTED_CHILD, deep_uid)]
    clean.rollback()


def test_pi_cyclic_headers_and_ambiguous_directory_parents_do_not_invent_a_family(clean, tmp_path):  # noqa: F811
    fixture = _lineage_fixture()
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    base = hot / "pi-local" / "sessions" / "-synthetic-"
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    fixture.initial(base)
    # Two headers identify each other, but the path still misleadingly names a real root.
    fixture.write(base, f"{fixture.basename(fixture.DIRECTORY_ROOT)}/{fixture.RUNS[0]}/run-0/session.jsonl",
                  fixture.CHILD, f"/tmp/synthetic/{fixture.HEADER_PARENT}.jsonl")
    fixture.write(base, f"{fixture.basename(fixture.DIRECTORY_ROOT)}/{fixture.RUNS[5]}/session.jsonl",
                  fixture.HEADER_PARENT, f"/tmp/synthetic/{fixture.CHILD}.jsonl")
    # Two real session headers at the same parent agent_path make the nested path fallback
    # ambiguous. No basename, source order or surrogate id may choose between them.
    fixture.write(base, f"{fixture.basename(fixture.DIRECTORY_ROOT)}/{fixture.RUNS[3]}/run-0/other.jsonl",
                  fixture.ACTUAL_ROOT)
    stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    assert stats.errors == 0
    for uid in (fixture.CHILD, fixture.HEADER_PARENT, fixture.NESTED_PARENT):
        assert clean.execute("SELECT root_session_uid, root_session_id, spawn_depth FROM ah.session "
                             "WHERE session_uid=%s", (uid,)).fetchone() == (None, None, None)
    assert clean.execute("SELECT parent_session_id FROM ah.session WHERE session_uid=%s",
                         (fixture.NESTED_CHILD,)).fetchone() == (None,)
    assert clean.execute("SELECT count(*) FROM ah.subagent_spawn").fetchone()[0] == 0
    assert load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None).errors == 0
    clean.rollback()


def _pi_session(db, uid, *, parent=None, path=None):
    """One indexed pi session: a child when it has a header parent or a directory path."""
    sid = db.execute(
        "INSERT INTO ah.session (agent, session_uid, namespace, is_stub, is_subagent, parent_session_uid, agent_path) "
        "VALUES ('pi', %s, 'pi-test', false, %s, %s, %s) RETURNING id",
        (uid, bool(parent or path), parent, path)).fetchone()[0]
    db.execute("INSERT INTO ah.dirty_session VALUES (%s) ON CONFLICT DO NOTHING", (sid,))
    return sid


def _settle_lineage(db):
    """Run one pass, then show that a full recomputation of every pi child finds nothing left to change."""
    load.post_passes(db)
    db.commit()
    settled = _pi_lineage_snapshot(db)
    _as_older_indexer(db)
    load.post_passes(db)
    db.commit()
    assert _pi_lineage_snapshot(db) == settled
    return {row[0]: row[1:5] for row in settled[0]}


@pytest.mark.parametrize("busy", [False, True], ids=["quiet", "other-family"])
def test_pi_lineage_pass_reads_only_the_affected_families(clean, busy):  # noqa: F811
    roots, children = 200, 2000
    clean.execute("INSERT INTO ah.session (agent, session_uid, namespace, is_stub, is_subagent, root_session_uid) "
                  "SELECT 'pi', 'root-' || n, 'pi-test', false, false, 'root-' || n FROM generate_series(0, %s) n",
                  (roots - 1,))
    clean.execute("INSERT INTO ah.session (agent, session_uid, namespace, is_stub, is_subagent, parent_session_uid) "
                  "SELECT 'pi', 'child-' || n, 'pi-test', false, true, 'root-' || n %% %s FROM generate_series(1, %s) n",
                  (roots, children))
    _as_older_indexer(clean)
    clean.execute("ANALYZE ah.session")
    clean.execute("CREATE TEMP TABLE IF NOT EXISTS dirty_now (session_id bigint PRIMARY KEY) ON COMMIT DELETE ROWS")
    load._link_pi_lineage(clean)
    assert clean.execute("SELECT count(*) FROM ah.session c JOIN ah.session r ON r.id=c.root_session_id "
                         "WHERE c.is_subagent AND c.spawn_depth=1 AND r.session_uid=c.parent_session_uid"
                         ).fetchone() == (children,)
    clean.commit()
    clean.execute("ANALYZE ah.session")
    if busy:
        clean.execute("INSERT INTO dirty_now SELECT id FROM ah.session WHERE session_uid='root-7'")
    # Whole-table scans and hash joins are still cheap on a table this small, and would count every row.
    # Turn them off so that the count shows what the statements ask for, as on a large table.
    for method in ("seqscan", "hashjoin", "mergejoin"):
        clean.execute(f"SET LOCAL enable_{method} = off")

    def rows_read():
        return clean.execute("SELECT seq_tup_read + COALESCE(idx_tup_fetch, 0) FROM pg_stat_xact_user_tables "
                             "WHERE schemaname='ah' AND relname='session'").fetchone()[0]

    before = rows_read()
    load._link_pi_lineage(clean)
    read = rows_read() - before
    clean.rollback()
    assert read < children, f"{read} session rows read beside {children} settled children"


@pytest.mark.parametrize("evidence", ["header-parent", "directory-parent", "second-directory-match", "relaunch-undone"])
def test_pi_lineage_follows_evidence_that_arrives_after_its_children(clean, evidence):  # noqa: F811
    if evidence == "header-parent":
        _pi_session(clean, "child", parent="root")
        _pi_session(clean, "grandchild", parent="child")
        got = _settle_lineage(clean)
        assert got["child"] == (None, None, None, None) and got["grandchild"] == ("child", None, None, None)
        _pi_session(clean, "root")
        got = _settle_lineage(clean)
        assert got["child"] == ("root", "root", "root", 1) and got["grandchild"] == ("child", "root", "root", 2)
        return
    if evidence == "relaunch-undone":
        owner = _pi_session(clean, "owner")
        root = _pi_session(clean, "root")
        _pi_session(clean, "child", parent="root")
        clean.execute("UPDATE ah.session SET root_session_id=%s, loop_link_method='relaunch' WHERE id=%s", (owner, root))
        assert _settle_lineage(clean)["child"] == ("root", "root", "owner", 1)
        # Withdrawing the run clears the link of its relaunched root and marks nothing dirty.
        clean.execute("UPDATE ah.session SET loop_link_method=NULL WHERE id=%s", (root,))
        assert _settle_lineage(clean)["child"] == ("root", "root", "root", 1)
        return
    _pi_session(clean, "root")
    child = _pi_session(clean, "child", path="root/a/run-0/b/run-0")
    assert _settle_lineage(clean)["child"] == (None, None, None, None)
    lane = _pi_session(clean, "lane", parent="root", path="root/a/run-0")
    assert _settle_lineage(clean)["child"] == ("lane", "root", "root", 2)
    if evidence == "second-directory-match":
        clean.execute("INSERT INTO ah.subagent_spawn (agent, spawn_uid, parent_session_id, child_session_id, source_id, "
                      "byte_offset) VALUES ('pi', 'spawn', %s, %s, 0, 0)", (lane, child))
        _pi_session(clean, "other", parent="root", path="root/a/run-0")
        assert _settle_lineage(clean)["child"][0] is None
        assert clean.execute("SELECT child_session_id FROM ah.subagent_spawn").fetchone() == (None,)


def build(root: Path) -> tuple[Path, Path]:
    hot, cold = root / "hot", root / "cold"
    shutil.copytree(FIX, hot / "pi-local")
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    return hot, cold


def test_pi_tree_loads_links_children_and_tags_the_launch(clean, tmp_path):  # noqa: F811
    hot, cold = build(tmp_path)
    stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    assert stats.errors == 0 and stats.files_parsed == 9
    rows = clean.execute(
        "SELECT c.agent_type, p.session_uid, r.session_uid, c.spawn_depth "
        "FROM ah.session c JOIN ah.session p ON p.id = c.parent_session_id "
        "JOIN ah.session r ON r.id = c.root_session_id "
        "WHERE c.agent = 'pi' AND c.is_subagent ORDER BY c.agent_path").fetchall()
    # The artifact transcripts pair each run id with its child's response id: an exact link that
    # also supplies the child type.
    assert rows == [("mapper", ROOT_UID, ROOT_UID, 1), ("lane-worker", ROOT_UID, ROOT_UID, 1)]
    assert clean.execute("SELECT count(*) FROM ah.subagent_spawn WHERE agent='pi' "
                         "AND child_session_id IS NOT NULL").fetchone()[0] == 2
    orphans = clean.execute("SELECT count(*) FROM ah.session WHERE agent = 'pi' AND NOT is_stub "
                            "AND root_session_id IS NULL").fetchone()[0]
    assert orphans == 0
    loop = clean.execute("SELECT loop_number, status FROM ah.loop_run").fetchall()
    assert loop == [(1, "resolved")]   # the loop root's launch prompt
    clean.rollback()


def test_pi_compaction_projects_session_event_without_inventing_after(clean, tmp_path):  # noqa: F811
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    base = hot / "pi-local" / "sessions" / "-synthetic-"
    base.mkdir(parents=True)
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    at = "2026-10-01T10:00:00Z"
    records = [
        {"type": "session", "id": ROOT_UID, "timestamp": at, "cwd": "/tmp/synthetic", "version": 3},
        {
            "type": "compaction",
            "id": "compact",
            "timestamp": at,
            "tokensBefore": 600000,
            "firstKeptEntryId": "kept",
            "summary": "Synthetic retained compaction summary.",
            # This is the summary-generation call, not the post-compaction context.
            "usage": {"input": 500000, "output": 4000, "cacheRead": 0, "cacheWrite": 0},
        },
    ]
    (base / f"2026-10-01T10-00-00-000Z_{ROOT_UID}.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in records)
    )
    stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    assert stats.errors == 0 and stats.files_parsed == 1
    assert clean.execute("SELECT pre_tokens, post_tokens FROM ah.compaction").fetchall() == [(600000, None)]
    assert clean.execute("SELECT text FROM ah.message WHERE message_class='compaction_summary'").fetchall() == [
        ("Synthetic retained compaction summary.",)
    ]
    assert clean.execute("SELECT compactions, llm_calls FROM ah.session_rollup").fetchall() == [(1, 1)]
    events = clean.execute("SELECT event_uid, detail FROM ah.session_event WHERE kind='compaction'").fetchall()
    assert events == [
        (
            f"{ROOT_UID}:compact",
            {
                "before_tokens": 600000,
                "before_tokens_source": "compaction.tokensBefore",
                "after_tokens": None,
                "after_tokens_source": None,
            },
        )
    ]
    assert load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None).errors == 0
    assert clean.execute("SELECT event_uid, detail FROM ah.session_event WHERE kind='compaction'").fetchall() == events
    assert clean.execute("SELECT input_uncached, output, stop_reason FROM ah.llm_call").fetchall() == [
        (500000, 4000, "compaction")]
    # Replay the same real parser rows through Writer to exercise the event natural-key conflict,
    # not just the unchanged-file fast path above. No source metadata or catalogue reset is needed.
    from agent_history.model import FileContext, LinePos
    from agent_history.parse_pi import PiParser

    source_id, rel_path = clean.execute("SELECT id, rel_path FROM ah.source_file").fetchone()
    ctx = FileContext(str(hot / rel_path), rel_path, "pi-local", "pi", "local", None, "main")
    parser, offset = PiParser(ctx, {}), 0
    writer = load.Writer(clean)
    for number, record in enumerate(records, 1):
        raw = (json.dumps(record) + "\n").encode()
        writer.write(list(parser.line(record, LinePos(offset, len(raw), number))), source_id, ctx)
        offset += len(raw)
    assert clean.execute("SELECT event_uid, detail FROM ah.session_event WHERE kind='compaction'").fetchall() == events
    assert clean.execute("SELECT count(*), min(pre_tokens), min(post_tokens) FROM ah.compaction").fetchone() == (1, 600000, None)
    assert clean.execute("SELECT count(*), min(input_uncached), min(output) FROM ah.llm_call").fetchone() == (1, 500000, 4000)
    clean.rollback()


def test_pi_compaction_sql_keeps_zero_and_unknown_measurements(clean, tmp_path):  # noqa: F811
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    base = hot / "pi-local" / "sessions" / "-synthetic-"
    base.mkdir(parents=True)
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    at = "2026-10-01T10:00:00Z"
    records = [{"type": "session", "id": ROOT_UID, "timestamp": at, "cwd": "/tmp/synthetic", "version": 3}]
    values = [0, None, -1, True, False, 12.5, 12.0, "12", {"tokens": 12}, [12]]
    for index, value in enumerate(values):
        record = {"type": "compaction", "id": f"compact-{index}", "timestamp": at,
                  "tokensBefore": value, "firstKeptEntryId": "kept"}
        if value is None:
            record.pop("tokensBefore")
        records.append(record)
    records.append({"type": "branch_summary", "id": "branch", "timestamp": at,
                    "summary": "Synthetic branch summary.", "tokensBefore": 600000})
    (base / f"2026-10-01T10-00-00-000Z_{ROOT_UID}.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in records))
    stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    assert stats.errors == 0 and stats.files_parsed == 1
    events = clean.execute("SELECT event_uid, detail FROM ah.session_event WHERE kind='compaction' "
                           "ORDER BY byte_offset").fetchall()
    assert events == [(f"{ROOT_UID}:compact-{index}", {
        "before_tokens": 0 if index == 0 else None,
        "before_tokens_source": "compaction.tokensBefore" if index == 0 else None,
        "after_tokens": None, "after_tokens_source": None,
    }) for index in range(len(values))]
    # Legacy compaction values stay byte-for-byte compatible with their existing conversion rules.
    assert clean.execute("SELECT pre_tokens FROM ah.compaction ORDER BY byte_offset").fetchall() == [
        (0,), (None,), (-1,), (None,), (None,), (12,), (12,), (12,), (None,), (None,)]
    assert clean.execute("SELECT compactions, llm_calls FROM ah.session_rollup").fetchone() == (10, 0)
    assert clean.execute("SELECT text FROM ah.message WHERE message_class='compaction_summary'").fetchall() == [
        ("Synthetic branch summary.",)]
    assert load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None).errors == 0
    assert clean.execute("SELECT count(*) FROM ah.session_event WHERE kind='compaction'").fetchone()[0] == 10
    clean.rollback()


def test_pi_refresh_is_idempotent(clean, tmp_path):  # noqa: F811
    hot, cold = build(tmp_path)
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    counts = [clean.execute(f"SELECT count(*) FROM ah.{t}").fetchone()[0] for t in ("llm_call", "message", "turn")]
    time.sleep(0.01)
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    assert [clean.execute(f"SELECT count(*) FROM ah.{t}").fetchone()[0] for t in ("llm_call", "message", "turn")] == counts
    clean.rollback()


def test_async_pi_child_type_uses_exact_run_and_response_evidence(clean, tmp_path):  # noqa: F811
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    base = hot / "pi-local" / "sessions" / "-synthetic-"
    base.mkdir(parents=True)
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    root_uid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    runs = ("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "cccccccc-cccc-4ccc-8ccc-cccccccccccc")
    dirs = ("dddddddd-dddd-4ddd-8ddd-dddddddddddd", "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
            "ffffffff-ffff-4fff-8fff-ffffffffffff")
    types = ("mapper", "lane-worker")
    root_base = f"2026-09-28T07-27-09-000Z_{root_uid}"
    at = "2026-09-28T07:27:09Z"

    def write(path, records):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in records))

    root_records = [{"type": "session", "id": root_uid, "timestamp": at, "cwd": "/tmp/synthetic", "version": 3}]
    for index, (run, directory, agent_type) in enumerate(zip(runs, dirs, types)):
        root_records.extend([
            {"type": "message", "id": f"a{index}", "timestamp": at,
             "message": {"role": "assistant", "timestamp": at, "model": "test", "responseId": f"root-{index}",
                         "stopReason": "toolUse", "usage": {"input": 1, "output": 1},
                         "content": [{"type": "toolCall", "id": f"call-{index}", "name": "subagent",
                                      "arguments": {"agent": agent_type, "task": "synthetic brief", "async": True}}]}},
            {"type": "message", "id": f"r{index}", "timestamp": at,
             "message": {"role": "toolResult", "timestamp": at, "toolCallId": f"call-{index}",
                         "toolName": "subagent", "isError": False, "content": [],
                         "details": {"mode": "async", "runId": run, "results": []}}},
            {"type": "custom_message", "id": f"n{index}", "timestamp": at,
             "customType": "subagent-notify",
             "content": (f"run {run} at /{directory}/run-0/session.jsonl"
                         if index == 0 else f"run {run} finished")},
        ])
    write(base / f"{root_base}.jsonl", root_records)
    for index, directory in enumerate(dirs):
        write(base / root_base / directory / "run-0" / "session.jsonl", [
            {"type": "session", "id": f"00000000-0000-4000-8000-00000000000{index}",
             "timestamp": at, "cwd": "/tmp/synthetic", "version": 3},
            {"type": "session_info", "id": f"i{index}", "timestamp": at,
             "name": "WIRE-HARNESS: display label"},
            {"type": "message", "id": f"m{index}", "timestamp": at,
             "message": {"role": "assistant", "timestamp": at, "model": "test",
                         "responseId": f"child-{index}", "stopReason": "stop",
                         "usage": {"input": 1, "output": 1}, "content": []}},
        ])
    for index, (run, agent_type) in enumerate(zip(runs, types)):
        write(base / "subagent-artifacts" / f"{run}_{agent_type}_transcript.jsonl", [
            {"version": 1, "recordType": "message", "runId": run, "agent": agent_type,
             "timestamp": at, "message": {"role": "assistant", "responseId": f"child-{index}"}},
        ])
    stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    assert stats.errors == 0 and stats.files_parsed == 6
    rows = clean.execute("SELECT agent_type, agent_type_source FROM ah.session "
                         "WHERE agent='pi' AND spawn_kind='pi_subagent' ORDER BY agent_type NULLS LAST").fetchall()
    assert rows == [("lane-worker", "explicit"), ("mapper", "explicit"), (None, None)]
    assert clean.execute("SELECT count(*), count(child_session_id) FROM ah.subagent_spawn "
                         "WHERE agent='pi'").fetchone() == (2, 2)
    assert clean.execute("SELECT count(*) FROM ah.pi_run_response").fetchone()[0] == 2
    assert clean.execute("SELECT count(*) FROM ah.llm_call WHERE agent='pi'").fetchone()[0] == 5
    conflicting_run = "99999999-9999-4999-8999-999999999999"
    for agent_type in ("mapper", "reviewer"):
        write(base / "subagent-artifacts" / f"{conflicting_run}_{agent_type}_transcript.jsonl", [
            {"version": 1, "recordType": "message", "runId": conflicting_run, "agent": agent_type,
             "timestamp": at, "message": {"role": "assistant", "responseId": "child-2"}},
        ])
    assert load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None).errors == 0
    assert clean.execute("SELECT count(*) FROM ah.session WHERE agent='pi' AND spawn_kind='pi_subagent' "
                         "AND agent_type IS NULL").fetchone()[0] == 1
    assert clean.execute("SELECT count(*) FROM ah.subagent_spawn WHERE agent='pi'").fetchone()[0] == 2
    assert clean.execute("SELECT count(*) FROM ah.dirty_session").fetchone()[0] == 0
    clean.rollback()


def test_pi_loop_keeps_cache_write_and_priced_cost(clean, tmp_path):  # noqa: F811
    # pi reports one cacheWrite (5m price) and often 0; the loop totals must stay known, not NULL
    hot, cold = build(tmp_path)
    added = clean.execute("INSERT INTO ah.model_pricing (model, effective_from, input_per_mtok, cached_input_per_mtok, "
                          "cache_write_per_mtok, output_per_mtok) VALUES ('model-large','2000-01-01',1,1,1,1), "
                          "('model-small','2000-01-01',1,1,1,1) ON CONFLICT DO NOTHING "
                          "RETURNING model, effective_from").fetchall()
    clean.commit()
    try:
        load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
        load.post_passes(clean)
        row = clean.execute("SELECT cache_write, priced_cost_usd, llm_calls FROM ah.loops").fetchone()
        assert row[2] > 0 and row[0] == 0 and row[1] is not None
    finally:
        clean.rollback()
        for model, effective_from in added:  # only the rows this test inserted
            clean.execute("DELETE FROM ah.model_pricing WHERE model = %s AND effective_from = %s",
                          (model, effective_from))
        clean.commit()


def test_notify_lag_counts_steered_and_idle_notifications(clean, tmp_path):  # noqa: F811
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    base = hot / "pi-local" / "sessions" / "--x--"
    base.mkdir(parents=True)
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    usage = {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0}

    def ts(sec):
        return f"2026-10-01T10:00:{sec:02d}.000Z"

    def assistant(entry, sec, stop, content):
        return {"type": "message", "id": entry, "timestamp": ts(sec),
                "message": {"role": "assistant", "model": "m", "responseId": f"resp-{entry}", "stopReason": stop,
                            "usage": usage, "content": content}}

    def notify(entry, sec):
        return {"type": "custom_message", "id": entry, "timestamp": ts(sec), "customType": "subagent-notify",
                "content": "Background task completed: **lane-worker**\n\ndone"}

    records = [
        {"type": "session", "version": 3, "id": "lag1", "timestamp": ts(0), "cwd": "/p"},
        {"type": "message", "id": "e1", "timestamp": ts(0), "message": {"role": "user", "content": "go"}},
        assistant("a2", 1, "toolUse", [{"type": "toolCall", "id": "c1", "name": "bash", "arguments": {"command": "ls"}}]),
        notify("n3", 2),   # steered into the running turn: opens no task_notification turn
        {"type": "message", "id": "t4", "timestamp": ts(3),
         "message": {"role": "toolResult", "toolCallId": "c1", "toolName": "bash", "isError": False,
                     "content": [{"type": "text", "text": "ok"}]}},
        assistant("a5", 5, "stop", []),
        notify("n6", 10),  # idle: opens its own turn
        assistant("a7", 14, "stop", []),
    ]
    (base / "2026-10-01T10-00-00-000Z_lag1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    rows = clean.execute("SELECT source, steered, lag_s::int FROM ah.v_notify_lag ORDER BY notified_at").fetchall()
    assert rows == [("subagent-notify", True, 3), ("subagent-notify", False, 4)]
    clean.rollback()


def test_pi_child_of_a_fixed_name_session_file_resolves_its_parent_from_the_header_path(clean, tmp_path):  # noqa: F811
    """A lane's own session file is `<run dir>/run-0/session.jsonl`, so its basename carries no uid.
    A child whose header `parentSession` is that file is linked to the session that file indexes,
    whatever its directory suggests, and a UUID-named parent keeps the existing handling."""
    root, lane, other = (f"30000000-0000-4000-8000-00000000000{i}" for i in (1, 2, 3))
    child, stray, unmatched = (f"30000000-0000-4000-8000-00000000001{i}" for i in (1, 2, 3))
    runs = [f"40000000-0000-4000-8000-00000000000{i}" for i in range(1, 7)]
    at = "2026-10-09T00:00:00Z"
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    base = hot / "pi-local" / "sessions" / "-synthetic-"
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    root_dir = base / f"2026-10-09T00-00-00-000Z_{root}"
    recorded = "/synthetic/home/pi-local/sessions/-synthetic-/" + root_dir.name   # the writer's absolute path

    def write(path, uid, parent=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        header = {"type": "session", "version": 3, "id": uid, "timestamp": at, "cwd": "/tmp/synthetic"}
        if parent is not None:
            header["parentSession"] = parent
        path.write_text(json.dumps(header) + "\n")

    lane_dir, other_dir = root_dir / runs[0] / "run-0", root_dir / runs[1] / "run-0"
    write(base / (root_dir.name + ".jsonl"), root)
    write(lane_dir / "session.jsonl", lane, f"{recorded}.jsonl")
    write(other_dir / "session.jsonl", other, f"{recorded}.jsonl")
    # Directory-nested under the lane, header names the lane's fixed-name file: the common case.
    write(lane_dir / "session" / runs[2] / "run-0" / "session.jsonl", child,
          f"{recorded}/{runs[0]}/run-0/session.jsonl")
    # Directory-nested under the lane, header names a different lane's file: the header wins.
    write(lane_dir / "session" / runs[3] / "run-0" / "session.jsonl", stray,
          f"{recorded}/{runs[1]}/run-0/session.jsonl")
    # Header names a path no indexed file matches: no parent uid is invented from the header.
    write(lane_dir / "session" / runs[4] / "run-0" / "session.jsonl", unmatched,
          "/elsewhere/sessions/-synthetic-/not-indexed/run-0/session.jsonl")

    def refresh():
        stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
        assert stats.errors == 0

    def family(uid):
        return clean.execute(
            "SELECT c.parent_session_uid, p.session_uid, r.session_uid, c.spawn_depth "
            "FROM ah.session c LEFT JOIN ah.session p ON p.id=c.parent_session_id "
            "LEFT JOIN ah.session r ON r.id=c.root_session_id WHERE c.agent='pi' AND c.session_uid=%s",
            (uid,)).fetchone()

    refresh()
    assert family(lane) == (root, root, root, 1)      # UUID-named parent: unchanged
    assert family(child) == (lane, lane, root, 2)
    assert family(stray) == (other, other, root, 2)
    assert family(unmatched)[0] is None               # the directory fallback still supplies parent_session_id
    snapshot = {uid: family(uid) for uid in (root, lane, other, child, stray, unmatched)}
    refresh()                                          # idempotent
    assert {uid: family(uid) for uid in snapshot} == snapshot
    clean.rollback()


def test_pi_header_path_parent_resolves_when_the_parent_file_arrives_later(clean, tmp_path):  # noqa: F811
    root, lane, child = (f"31000000-0000-4000-8000-00000000000{i}" for i in (1, 2, 3))
    run, inner = "41000000-0000-4000-8000-000000000001", "41000000-0000-4000-8000-000000000002"
    at = "2026-10-09T00:00:00Z"
    hot, cold = tmp_path / "hot", tmp_path / "cold"
    base = hot / "pi-local" / "sessions" / "-synthetic-"
    (cold / ".archive-receipts").mkdir(parents=True)
    (cold / ".archive-receipts" / "receipt.json").write_text("{}")
    root_name = f"2026-10-09T00-00-00-000Z_{root}"
    lane_file = base / root_name / run / "run-0" / "session.jsonl"

    def write(path, uid, parent):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "session", "version": 3, "id": uid, "timestamp": at,
                                    "cwd": "/tmp/synthetic", "parentSession": parent}) + "\n")

    recorded = f"/synthetic/home/pi-local/sessions/-synthetic-/{root_name}"
    write(base / root_name / run / "run-0" / "session" / inner / "run-0" / "session.jsonl", child,
          f"{recorded}/{run}/run-0/session.jsonl")

    def refresh():
        assert load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None).errors == 0

    def parent_uid(uid):
        return clean.execute("SELECT parent_session_uid FROM ah.session WHERE session_uid=%s", (uid,)).fetchone()[0]

    refresh()
    assert parent_uid(child) is None
    write(lane_file, lane, f"{recorded}.jsonl")
    refresh()
    assert parent_uid(child) == lane
    clean.rollback()


def test_pi_parser_upgrade_reparses_each_file_and_equals_a_fresh_index(clean, tmp_path):  # noqa: F811
    hot, cold = build(tmp_path)
    assert load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None).errors == 0
    tables = ("llm_call", "message", "turn", "tool_call")
    fresh = [clean.execute(f"SELECT count(*) FROM ah.{t}").fetchone()[0] for t in tables]
    pi_files = clean.execute("SELECT count(*) FROM ah.source_file WHERE agent='pi' "
                             "AND file_role IN ('main','subagent')").fetchone()[0]
    # Indexed under an older pi parser: an upgrade reparses each session and lane file.
    clean.execute("UPDATE ah.source_file SET parser_version='older' WHERE agent='pi' AND file_role IN ('main','subagent')")
    clean.commit()
    stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    assert stats.errors == 0 and stats.files_rewritten == pi_files
    assert [clean.execute(f"SELECT count(*) FROM ah.{t}").fetchone()[0] for t in tables] == fresh
    assert clean.execute("SELECT count(*) FROM ah.source_file WHERE agent='pi' AND file_role IN ('main','subagent') "
                         "AND (parser_version='older' OR status<>'indexed')").fetchone()[0] == 0
    assert clean.execute("SELECT count(*) FROM ah.parse_issue WHERE kind='parser_reparsed'").fetchone()[0] == pi_files
    clean.rollback()


def test_pi_bash_exit_code_survives_catalogue_load_and_v12_replay(clean, tmp_path):  # noqa: F811
    from test_parse_pi import AT, bash_pair

    home = tmp_path / "pi"
    path = home / "sessions" / "-synthetic-" / f"{ROOT_UID}.jsonl"
    path.parent.mkdir(parents=True)
    records = [
        {"type": "session", "version": 3, "id": ROOT_UID, "timestamp": AT},
        *bash_pair(1, "exit 7", "(no output)\n\nCommand exited with code 7", error=True),
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))

    def refresh():
        stats = load.refresh(clean, None, None, sources={"pi-local": home}, textfile=None, log=lambda *_: None)
        assert stats.errors == 0
        return stats

    def outcome():
        return clean.execute(
            "SELECT exit_code, is_error, outcome, error_class FROM ah.tool_call WHERE agent='pi' AND call_uid='c1'"
        ).fetchone()

    assert refresh().files_parsed == 1
    assert outcome() == (7, True, "error", "nonzero_exit")
    clean.execute("UPDATE ah.source_file SET parser_version='12' WHERE agent='pi'")
    clean.execute("UPDATE ah.tool_call SET exit_code=NULL, error_class='tool_error' WHERE agent='pi'")
    clean.commit()
    assert refresh().files_rewritten == 1
    assert outcome() == (7, True, "error", "nonzero_exit")
    assert refresh().files_parsed == 0
    clean.rollback()


def test_pi_parser_upgrade_keeps_rows_when_the_source_cannot_be_read(clean, tmp_path, monkeypatch):  # noqa: F811
    hot, cold = build(tmp_path)
    assert load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None).errors == 0
    before = clean.execute("SELECT count(*) FROM ah.message").fetchone()[0]
    clean.execute("UPDATE ah.source_file SET parser_version='older' WHERE agent='pi' AND file_role IN ('main','subagent')")
    clean.commit()
    monkeypatch.setattr(load, "_readable_through", lambda *_: False)
    stats = load.refresh(clean, hot, cold, textfile=None, log=lambda *_: None)
    assert stats.files_rewritten == 0 and stats.errors > 0
    assert clean.execute("SELECT count(*) FROM ah.message").fetchone()[0] == before
    clean.rollback()


def test_pi_lane_usage_metadata_survives_incremental_load(clean, tmp_path):  # noqa: F811
    home = tmp_path / "pi"
    path = home / "sessions" / "synthetic" / f"{ROOT_UID}.jsonl"
    path.parent.mkdir(parents=True)
    at = "2024-01-02T03:04:05Z"
    path.write_text(json.dumps({"type": "session", "version": 3, "id": ROOT_UID, "timestamp": at}) + "\n")

    def refresh():
        stats = load.refresh(clean, None, None, sources={"pi-local": home}, textfile=None, log=lambda *_: None)
        assert stats.errors == 0
        return stats

    assert refresh().files_parsed == 1
    with path.open("a") as f:
        for step in (0, 2):
            f.write(json.dumps({
                "type": "usage", "kind": "subagent", "id": f"summary-{step}", "timestamp": at,
                "note": f"run example-attempt step {step}", "provider": "example-provider", "model": "example-model",
                "usage": {"input": 30, "output": 20, "cacheRead": 15, "cacheWrite": 1, "cost": {"total": 0.25}},
            }) + "\n")
    assert refresh().files_parsed == 1
    assert refresh().files_parsed == 0
    assert clean.execute(
        "SELECT response_id, pi_lane_run_id, pi_lane_step, provider, service_tier, "
        "input_uncached, output, cache_read, cache_write_5m, cost_usd "
        "FROM ah.llm_call WHERE agent = 'pi' AND stop_reason = 'usage:subagent' ORDER BY response_id"
    ).fetchall() == [
        (f"pi:{ROOT_UID}:summary-{step}", "example-attempt", step, "example-provider", None,
         30, 20, 15, 1, Decimal("0.25"))
        for step in (0, 2)
    ]
    clean.rollback()


def test_pi_speed_metrics_from_indexed_calls(clean, tmp_path):  # noqa: F811
    home = tmp_path / "pi"
    path = home / "sessions" / "synthetic" / f"{ROOT_UID}.jsonl"
    path.parent.mkdir(parents=True)
    start_ms = 1790848800000
    records = [{"type": "session", "version": 3, "id": ROOT_UID, "timestamp": "2026-10-01T10:00:00Z"}]
    for i, (tier, end, first) in enumerate(((None, 10, 2304), ("priority", 20, 14808), ("ultrafast", 30, 29021))):
        timing = {"firstTokenAt": start_ms + first}
        if tier is not None:
            timing["requestedServiceTier"] = tier
        records.append(
            {
                "type": "message",
                "id": f"perf-{i}",
                "timestamp": f"2026-10-01T10:00:{end}Z",
                "message": {
                    "role": "assistant",
                    "responseId": f"perf-{i}",
                    "timestamp": start_ms,
                    "model": "gpt-6.2-sol",
                    "stopReason": "stop",
                    "thinkingLevel": "high",
                    "content": [],
                    "usage": {"input": 1, "output": 376, "reasoning": 76},
                    "loopPiTiming": timing,
                },
            }
        )
    path.write_text("".join(json.dumps(record) + "\n" for record in records))

    stats = load.refresh(clean, sources={"pi-local": home}, textfile=None, log=lambda *_: None)
    assert stats.errors == 0 and stats.files_parsed == 1
    results = clean.execute(
        "SELECT namespace, effort, service_tier, role, generation_ms, round(output_tps, 2) "
        "FROM ah.llm_call_perf ORDER BY ts"
    ).fetchall()
    assert [(ns, effort, tier, role, ms, float(tps)) for ns, effort, tier, role, ms, tps in results] == [
        ("pi-local", "high", None, "root", 7696, 48.86),
        ("pi-local", "high", "priority", "root", 5192, 72.42),
        ("pi-local", "high", "ultrafast", "root", 979, 384.07),
    ]

    if clean.execute("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_ivm')").fetchone()[0]:
        assert clean.execute(
            "SELECT ispopulated FROM pgivm.pg_ivm_immv WHERE immvrelid = 'ah.llm_call_perf_daily_immv'::regclass"
        ).fetchone() == (True,)
        writes_sql = (
            "SELECT n_tup_ins, n_tup_upd, n_tup_del FROM pg_stat_xact_user_tables "
            "WHERE relid = 'ah.llm_call_perf_daily_immv'::regclass"
        )
        writes_before = clean.execute(writes_sql).fetchone()
        clean.execute("UPDATE ah.session SET last_event_at = last_event_at + interval '1 second'")
        assert clean.execute(writes_sql).fetchone() == writes_before

    # A lane link discovered after calls were loaded moves the rollup rows with the session.
    clean.execute("UPDATE ah.session SET is_subagent = true, agent_type = 'synthetic-worker'")
    clean.execute("UPDATE ah.llm_call SET service_tier = 'priority', ttft_ms = -1 WHERE response_id = 'perf-0'")
    clean.execute("UPDATE ah.llm_call SET ttft_ms = duration_ms WHERE response_id = 'perf-2'")
    assert clean.execute(
        "SELECT generation_ms, output_tps FROM ah.llm_call_perf WHERE response_id IN ('perf-0', 'perf-2') ORDER BY ts"
    ).fetchall() == [(None, None), (0, None)]
    assert clean.execute(
        "SELECT role, call_count, ttft_count, generation_count, output_tps_count, "
        "ttft_ms_sum, generation_ms_min, generation_ms_max "
        "FROM ah.llm_call_perf_daily WHERE service_tier = 'priority'"
    ).fetchall() == [("synthetic-worker", 2, 1, 1, 1, 14808, 5192, 5192)]

    assert clean.execute(
        "SELECT service_tier, p50_ttft_ms, p90_ttft_ms, round(p50_output_tps::numeric, 2), "
        "round(p90_output_tps::numeric, 2) FROM ah.llm_call_perf_percentiles("
        "'2026-10-01T10:00:10Z', '2026-10-01T10:00:30Z')"
    ).fetchone() == ("priority", 14808, 14808, Decimal("72.42"), Decimal("72.42"))

    clean.execute("DELETE FROM ah.llm_call WHERE response_id = 'perf-1'")
    assert clean.execute(
        "SELECT call_count, ttft_count, ttft_ms_sum, generation_ms_min "
        "FROM ah.llm_call_perf_daily WHERE service_tier = 'priority'"
    ).fetchall() == [(1, 0, None, None)]
    clean.rollback()


@pytest.fixture
def indexed_pi_tiers(clean, tmp_path):  # noqa: F811
    home = tmp_path / "pi"
    path = home / "sessions" / "synthetic" / f"{ROOT_UID}.jsonl"
    path.parent.mkdir(parents=True)
    model = "gpt-6.2-sol"

    def assistant(i, timing):
        return {
            "type": "message", "id": f"upgrade-{i}", "timestamp": f"2026-10-01T10:00:{i:02d}Z",
            "message": {
                "role": "assistant", "responseId": f"upgrade-{i}", "model": model,
                "stopReason": "stop", "content": [], "usage": {"input": 1, "output": 1},
                "loopPiTiming": timing,
            },
        }

    def refresh():
        return load.refresh(clean, None, None, sources={"pi-local": home}, textfile=None, log=lambda *_: None)

    records = [
        {"type": "session", "version": 3, "id": ROOT_UID, "timestamp": "2026-10-01T10:00:00Z"},
        {"type": "custom", "customType": "loop-pi-runtime", "timestamp": "2026-10-01T10:00:00Z",
         "data": {"v": 1, "models": {model: {"service_tier": "priority"}}}},
        assistant(1, {}),
        assistant(2, {"requestedServiceTier": "ultrafast", "headers": {"service-tier": "default"}}),
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    assert refresh().errors == 0

    # Old v12 used the runtime tier when no response header was recorded, and preferred the
    # response header even when the request tier was recorded. Its resume state had this map.
    clean.execute("UPDATE ah.llm_call SET service_tier = 'priority' WHERE response_id = 'upgrade-1'")
    clean.execute("UPDATE ah.llm_call SET service_tier = 'default' WHERE response_id = 'upgrade-2'")
    clean.execute("UPDATE ah.source_file SET parser_state = parser_state || %s::jsonb",
                  (json.dumps({"tiers": {model: "priority"}}),))
    clean.commit()

    def append():
        with path.open("a") as handle:
            for record in (assistant(3, {}), assistant(4, {"requestedServiceTier": "ultrafast"})):
                handle.write(json.dumps(record) + "\n")

    return path, refresh, append


INDEXED_PI_TIERS = [("upgrade-1", "priority"), ("upgrade-2", "default")]
APPENDED_PI_TIERS = [("upgrade-3", None), ("upgrade-4", "ultrafast")]


def _pi_tiers(db):
    return db.execute("SELECT response_id, service_tier FROM ah.llm_call ORDER BY ts").fetchall()


def _mark_pi_v12(db):
    db.execute("UPDATE ah.source_file SET parser_version = '12' WHERE agent = 'pi'")
    db.commit()


def test_pi_speed_upgrade_keeps_indexed_tiers_and_applies_to_appends(clean, indexed_pi_tiers):  # noqa: F811
    _, refresh, append = indexed_pi_tiers
    # Leave the stored parser version unchanged: this is the original same-version speed upgrade.
    append()
    stats = refresh()
    assert stats.errors == 0 and stats.files_parsed == 1 and stats.files_rewritten == 0
    assert stats.lines == 2
    assert _pi_tiers(clean) == INDEXED_PI_TIERS + APPENDED_PI_TIERS
    clean.rollback()


def test_pi_v12_replay_preserves_indexed_tiers_and_uses_current_rules_for_appends(clean, indexed_pi_tiers):  # noqa: F811
    path, refresh, append = indexed_pi_tiers
    _mark_pi_v12(clean)
    before = path.stat().st_size
    append()
    stats = refresh()
    assert stats.errors == 0 and stats.files_parsed == 1 and stats.files_rewritten == 1
    assert stats.lines == 6 and stats.bytes == path.stat().st_size > before
    assert _pi_tiers(clean) == INDEXED_PI_TIERS + APPENDED_PI_TIERS
    assert clean.execute("SELECT service_tier, call_count FROM ah.llm_call_perf_daily "
                         "ORDER BY service_tier NULLS FIRST").fetchall() == [
        (None, 1), ("default", 1), ("priority", 1), ("ultrafast", 1),
    ]
    assert refresh().files_parsed == 0
    assert _pi_tiers(clean) == INDEXED_PI_TIERS + APPENDED_PI_TIERS
    clean.rollback()


def test_pi_v12_replay_does_not_keep_tiers_from_a_rewritten_prefix(clean, indexed_pi_tiers):  # noqa: F811
    path, refresh, _ = indexed_pi_tiers
    _mark_pi_v12(clean)
    # Replace content without moving the original response IDs or their byte offsets.
    path.write_text(path.read_text().replace('"input": 1', '"input": 2', 1))
    stats = refresh()
    assert stats.errors == 0 and stats.files_rewritten == 1
    assert _pi_tiers(clean) == [("upgrade-1", None), ("upgrade-2", "ultrafast")]
    clean.rollback()


def test_pi_v12_replay_keeps_tiers_if_writing_fails(clean, indexed_pi_tiers, monkeypatch):  # noqa: F811
    _, refresh, append = indexed_pi_tiers
    _mark_pi_v12(clean)
    append()

    def fail_write(*_):
        raise RuntimeError("synthetic write failure")

    with monkeypatch.context() as patch:
        patch.setattr(load.Writer, "write", fail_write)
        assert refresh().errors == 1
    assert _pi_tiers(clean) == INDEXED_PI_TIERS
    assert clean.execute("SELECT parser_version FROM ah.source_file WHERE agent = 'pi'").fetchone() == ("12",)
    assert refresh().files_rewritten == 1
    assert _pi_tiers(clean) == INDEXED_PI_TIERS + APPENDED_PI_TIERS
    clean.rollback()

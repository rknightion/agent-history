"""Real catalogue -> exporter -> Prometheus proof text and local OTLP receiver."""

import time
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from scratch_catalogue import (  # noqa: F401 - guarded fixtures
    Clock,
    flush_stats,
    scratch_catalogue,
    table_fault,
)
from scratch_catalogue import scratch_conn as conn  # noqa: F401 - pytest fixture alias
from test_loop_identity_pg import clean  # noqa: F401 - cleanup uses the locally bound conn fixture
from test_otlp_bridge import receiver  # noqa: F401 - loopback OTLP, never a real endpoint

from agent_history import load, telemetry
from agent_history.metrics import otlp, otlp_parity
from agent_history.metrics.catalogue import CatalogueCollector
from agent_history.metrics.collection import Collection, State
from agent_history.metrics.loop_health import DEPENDENCY_QUERY, PREFIX, QUERY
from agent_history.metrics.self import SelfCollector

AT = datetime(2030, 1, 1, tzinfo=UTC)


def seed(connection, *, key="first", at=AT, tasks=2, cost=1.25, status="finished"):
    source = connection.execute(
        "INSERT INTO ah.source_file (rel_path,namespace,agent,profile,file_role,tier) "
        "VALUES (%s,'pi-test','pi','test','main','hot') RETURNING id",
        (key,),
    ).fetchone()[0]
    root = connection.execute(
        "INSERT INTO ah.session (agent,session_uid,namespace,profile,is_stub) "
        "VALUES ('pi',%s,'pi-test','test',false) RETURNING id",
        (key,),
    ).fetchone()[0]
    run = connection.execute(
        "INSERT INTO ah.loop_run (launch_uid,root_session_id,launch_ts,end_ts,report_path) "
        "VALUES (%s,%s,%s,%s,%s) RETURNING id",
        (key, root, at, at + timedelta(seconds=600), key),
    ).fetchone()[0]
    connection.execute(
        "INSERT INTO ah.loops (launch_uid,repo,status,launch_ts,end_ts,observed_at,tasks_done,priced_cost_usd) "
        "VALUES (%s,'example/project',%s,%s,%s,%s,%s,%s)",
        (key, status, at, at + timedelta(seconds=600), at, tasks, cost),
    )
    return root, run, source


def message(connection, root, source, key, text, seconds=100, cls="assistant_text"):
    connection.execute(
        "INSERT INTO ah.message (agent,event_uid,session_id,namespace,profile,ts,role,message_class,text,"
        "content_sha256,source_id,byte_offset,byte_length) "
        "VALUES ('pi',%s,%s,'pi-test','test',%s,'assistant',%s,%s,'synthetic',%s,0,0)",
        (key, root, AT + timedelta(seconds=seconds), cls, text, source),
    )


def call(connection, root, source, key, start, end, *, reason=None):
    connection.execute(
        "INSERT INTO ah.llm_call (agent,response_id,session_id,ts,source_id,byte_offset,stop_reason) "
        "VALUES ('pi',%s,%s,%s,%s,0,%s)",
        (key, root, AT + timedelta(seconds=end), source, reason),
    )
    connection.execute(
        "INSERT INTO ah.request_progress (session_id,request_uid,source_id,byte_offset,namespace,started_at,"
        "written_at,state,producer_version,provenance,ended_at,response_id) "
        "VALUES (%s,%s,%s,0,'pi-test',%s,%s,'ended',1,'loopPiProgress.v1',%s,%s)",
        (
            root,
            key,
            source,
            AT + timedelta(seconds=start),
            AT + timedelta(seconds=end),
            AT + timedelta(seconds=end),
            key,
        ),
    )


def test_exporter_latest_completed_health_and_otlp(clean, scratch_catalogue, tmp_path, receiver):  # noqa: F811
    root, run, source = seed(clean)
    for i, text in enumerate(
        ("Owner question: which option?", "Parked pending review. For-ratification: proceed.", "Working.", "Finished.")
    ):
        message(clean, root, source, f"text-{i}", text)
    message(clean, root, source, "reasoning", "owner question parked for-ratification", cls="reasoning")
    message(clean, root, source, "brief", "owner question parked for-ratification", cls="subagent_brief")
    message(clean, root, source, "later", "owner question parked for-ratification", seconds=601)
    call(clean, root, source, "clipped", -30, 60)
    call(clean, root, source, "second", 180, 300)
    call(clean, root, source, "compact", 300, 400, reason="compaction")
    for i, status in enumerate(("complete", "failed", None)):
        child = clean.execute(
            "INSERT INTO ah.session (agent,session_uid,loop_run_id,loop_link_method) "
            "VALUES ('pi',%s,%s,'lineage') RETURNING id",
            (f"child-{i}", run),
        ).fetchone()[0]
        clean.execute(
            "INSERT INTO ah.lane (loop_run_id,session_id,link_method,return_status) VALUES (%s,%s,'lineage',%s)",
            (run, child, status),
        )
        message(clean, child, source, f"child-text-{i}", "Owner question parked for-ratification")
        call(clean, child, source, f"child-call-{i}", 1, 500)
    relaunch = clean.execute(
        "INSERT INTO ah.session (agent,session_uid,loop_run_id,loop_link_method) "
        "VALUES ('pi','relaunch',%s,'relaunch') RETURNING id",
        (run,),
    ).fetchone()[0]
    message(clean, relaunch, source, "relaunch-text", "Continuing.")
    call(clean, relaunch, source, "relaunch-call", 400, 460)
    # A later stale loop is not a completion and cannot replace the observation.
    seed(clean, key="stale", at=AT + timedelta(hours=1), status="stale")
    clean.execute("INSERT INTO ah.parse_issue (source_id,byte_offset,kind) VALUES (%s,0,'json_error')", (source,))
    clean.commit()

    telemetry.setup("agent-history-index")
    bridge = otlp.Bridge.create()
    assert bridge is not None
    clock = Clock()
    collector = CatalogueCollector(scratch_catalogue.writer, clock=clock)
    collection = Collection([collector], State(tmp_path), refresh=0, bridge=bridge)
    text = collection.metrics()
    decoded = receiver.flush()
    parity = otlp_parity.compare(text, decoded, rejected=bridge.rejected)
    assert parity["ok"], parity
    expected = {
        "root_model_time_share": 0.4,
        "root_model_calls": 3,
        "root_model_timed_calls": 3,
        "root_messages": 5,
        "owner_questions_per_1k_root_messages": 200,
        "owner_parks_per_1k_root_messages": 200,
        "ratification_rulings": 1,
        "lane_complete_rate": 1 / 3,
        "tasks_done": 2,
        "estimated_cost_usd": 1.25,
    }
    for field, value in expected.items():
        points = decoded[PREFIX + field]["points"]
        assert len(points) == 1
        assert next(iter(points.values())) == pytest.approx(value)
        assert dict(next(iter(points))) == {"repo": "example/project", "harness": "pi"}

    # Lost timing is unknown, never a zero or a partial full-loop share. The real exporter
    # and the OTLP callback must retire the previous known gauge without a restart.
    clean.execute("DELETE FROM ah.request_progress WHERE request_uid = 'second'")
    flush_stats(clean)
    clean.commit()
    clock.advance(61)  # Past the minimum recompute interval; the changed token then decides.
    text = collection.metrics()
    assert PREFIX + "root_model_time_share{" not in text
    assert PREFIX + "root_model_time_share" not in receiver.flush()
    assert PREFIX + 'root_model_timed_calls{harness="pi",repo="example/project"} 2' in text
    # A newer completed loop with missing evidence must replace every old field, not select
    # the latest known value separately per family. No messages/lanes/cost means unknown.
    seed(clean, key="newest", at=AT + timedelta(hours=2), tasks=None, cost=None)
    flush_stats(clean)
    clean.commit()
    clock.advance(61)
    text = collection.metrics()
    for field in (
        "tasks_done",
        "estimated_cost_usd",
        "lane_complete_rate",
        "owner_questions_per_1k_root_messages",
        "ratification_rulings",
    ):
        assert PREFIX + field + "{" not in text
    clean.execute("INSERT INTO ah.meta (key,value) VALUES ('rebuild_in_progress','synthetic')")
    flush_stats(clean)
    clean.commit()
    clock.advance(61)
    assert all(not family.samples for family in collector.collect() if family.name.startswith(PREFIX))
    assert collector.section_health["catalogue_loop_health"][1] is False
    clean.execute("DELETE FROM ah.meta WHERE key='rebuild_in_progress'")
    clean.commit()


@pytest.fixture
def synthetic_refresh_log(clean):  # noqa: F811
    """The fault test seeds refresh_log with id 1, which the shared refresh sequence hands out next to
    whichever test refreshes first; leave no synthetic row behind, whatever ran before this file."""
    yield
    clean.rollback()
    clean.execute("DELETE FROM ah.refresh_log")
    clean.commit()


# Stands in for the health section's 60s budget: far enough above the ordinary 5s to tell them apart.
SHORT_HEALTH_BUDGET = 8


@pytest.fixture
def short_health_budget(monkeypatch):
    """Keep the real server timeout, but do not wait out all 60s of the health section's budget.

    Only a request for exactly 60s is shortened, so a different product budget is left alone and
    fails the elapsed bounds. The list records that the substitution happened.
    """
    shortened = []
    execute = psycopg.Connection.execute

    def shorten(self, query, params=None, **kwargs):
        if "set_config('statement_timeout'" in str(query) and params == ("60s",):
            shortened.append(params)
            params = (f"{SHORT_HEALTH_BUDGET}s",)
        return execute(self, query, params, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "execute", shorten)
    return shortened


@pytest.mark.usefixtures("synthetic_refresh_log")
@pytest.mark.parametrize("fault", ["permission", "lock"])
def test_health_fault_isolation_and_recovery(
    clean,  # noqa: F811
    scratch_catalogue,  # noqa: F811
    tmp_path,
    receiver,  # noqa: F811
    short_health_budget,
    fault,
):
    """A real health-query failure retires only health; its 60s budget stays local."""
    _, _, source = seed(clean)
    clean.execute("INSERT INTO ah.parse_issue (source_id,byte_offset,kind) VALUES (%s,0,'json_error')", (source,))
    clean.execute("DELETE FROM ah.refresh_log")
    clean.execute("DELETE FROM ah.embed_failure")
    clean.execute(
        "INSERT INTO ah.refresh_log (refresh_id,kind,finished_at,ok) VALUES (1,'refresh',to_timestamp(100),true)"
    )
    clean.commit()
    telemetry.setup("agent-history-index")
    bridge = otlp.Bridge.create()
    assert bridge is not None
    health = SelfCollector()
    clock = Clock()
    collector = CatalogueCollector(scratch_catalogue.reader, clock=clock)
    collection = Collection([collector, health], State(tmp_path), refresh=0, bridge=bridge)

    def collect():
        clock.advance(61)  # Past the minimum recompute interval; gating stays on and tokens decide.
        text = collection.metrics()
        decoded = receiver.flush()
        parity = otlp_parity.compare(text, decoded, rejected=bridge.rejected)
        assert parity["ok"], parity
        return text, decoded

    before, _ = collect()
    assert PREFIX + 'tasks_done{harness="pi",repo="example/project"} 2' in before
    clean.execute("UPDATE ah.refresh_log SET finished_at=to_timestamp(200)")
    clean.execute("UPDATE ah.loops SET tasks_done=3")
    flush_stats(clean)
    clean.commit()
    vectors = clean.execute("SELECT count(*) FROM ah.embedding").fetchone()[0]
    clean.commit()
    with table_fault(scratch_catalogue, "loop_run", fault):
        started = time.monotonic()
        failed, decoded = collect()
        elapsed = time.monotonic() - started
        assert elapsed < (SHORT_HEALTH_BUDGET + 10 if fault == "lock" else 10)
        if fault == "lock":
            # Health asked for its intended 60s, not the ordinary 5s, and waited out the stand-in.
            assert short_health_budget
            assert elapsed >= SHORT_HEALTH_BUDGET - 1
        assert PREFIX not in failed
        assert not any(name.startswith(PREFIX) for name in decoded)
        assert "agent_history_last_success_timestamp_seconds 200" in failed
        assert "agent_history_sources{" in failed
        assert f"agent_history_embed_vectors {vectors}\n" in failed  # Independent current cache observation.
        assert health.success["catalogue_loop_health"] == 0
        assert health.errors["catalogue_loop_health"] == 1
        assert "agent_sessions_metrics_collection_success 0" in failed
        assert 'agent_sessions_metrics_section_success{section="catalogue_loop_health"} 0' in failed
        assert "permission denied" not in failed
        assert "statement timeout" not in failed

    recovered, _ = collect()
    assert PREFIX + 'tasks_done{harness="pi",repo="example/project"} 3' in recovered
    assert health.success["catalogue_loop_health"] == 1
    assert health.errors["catalogue_loop_health"] == 1
    assert not health.collection_failed
    # A later embedding fault must still use 5s after the health transaction used 60s.
    if fault == "lock":
        with table_fault(scratch_catalogue, "embed_failure", "lock"):
            started = time.monotonic()
            failed, decoded = collect()
            assert 4 <= time.monotonic() - started < 10
            assert "agent_history_embed_failed_inputs" not in failed
            assert "agent_history_embed_failed_inputs" not in decoded
            assert PREFIX + 'tasks_done{harness="pi",repo="example/project"} 3' in failed
            assert health.success["catalogue_embed_failures"] == 0
            assert health.success["catalogue_loop_health"] == 1
        final, _ = collect()
        assert "agent_history_embed_failed_inputs 0" in final
        assert not health.collection_failed


def test_health_query_is_read_only_and_clips_before_capping(clean):  # noqa: F811
    root, _, source = seed(clean)
    call(clean, root, source, "one", -100, 500)
    call(clean, root, source, "two", 0, 500)
    clean.commit()
    with clean.transaction():
        clean.execute("SET TRANSACTION READ ONLY")
        row = clean.execute(QUERY).fetchone()
    assert row[3] == 1  # SUM overlaps, not interval union; clamp only the share.


def test_completed_health_ignores_unrelated_writes_but_tracks_scoped_changes(clean, scratch_catalogue, monkeypatch):  # noqa: F811
    """Observe real query reuse, then relevant inserts, edits, deletes and window changes."""
    from agent_history.metrics import loop_health

    clean.execute("DELETE FROM ah.meta WHERE key IN ('unrelated_counter','git_repo_aliases')")
    root, run, source = seed(clean)
    message(clean, root, source, "finished-text", "Finished work.")
    call(clean, root, source, "finished-call", 10, 30)
    active, _, active_source = seed(clean, key="active", at=AT + timedelta(hours=2), status="stale")
    clean.execute("UPDATE ah.loops SET status='running',end_ts=NULL WHERE launch_uid='active'")
    flush_stats(clean)
    clean.commit()
    calls = []
    original = loop_health.collect

    def measured(connection):
        calls.append(1)
        return original(connection)

    monkeypatch.setattr(loop_health, "collect", measured)
    clock = Clock()
    collector = CatalogueCollector(scratch_catalogue.reader, clock=clock)

    def observe():
        flush_stats(clean)
        clean.commit()
        clock.advance(61)
        return {f.name: f.samples for f in collector.collect() if f.name.startswith(PREFIX)}

    first = observe()
    assert len(calls) == 1
    message(clean, active, active_source, "active-text", "Owner question: continue?", seconds=7400)
    call(clean, active, active_source, "active-call", 7400, 7410)
    clean.execute("UPDATE ah.session SET title='active title changed' WHERE id=%s", (active,))
    clean.execute("INSERT INTO ah.meta(key,value) VALUES ('unrelated_counter','1')")
    assert observe() == first
    assert len(calls) == 1  # red before scoped dependencies: table writes rerun the full query

    message(clean, root, source, "late-text", "Owner question: continue?", seconds=200)
    changed = observe()
    assert len(calls) == 2 and changed != first
    clean.execute("UPDATE ah.message SET text='Parked for-ratification.' WHERE event_uid='late-text'")
    assert observe() != changed
    assert len(calls) == 3
    clean.execute("DELETE FROM ah.message WHERE event_uid='late-text'")
    assert observe() == first
    assert len(calls) == 4

    clean.execute("UPDATE ah.request_progress SET started_at=%s WHERE response_id='finished-call'", (AT,))
    assert observe() != first
    assert len(calls) == 5
    clean.execute("UPDATE ah.llm_call SET stop_reason='compaction' WHERE response_id='finished-call'")
    assert observe()[PREFIX + "root_model_calls"][0].value == 0
    assert len(calls) == 6

    relaunch = clean.execute(
        "INSERT INTO ah.session(agent,session_uid,loop_run_id,loop_link_method) "
        "VALUES ('pi','late-relaunch',%s,'lineage') RETURNING id",
        (run,),
    ).fetchone()[0]
    message(clean, relaunch, source, "relaunch-text", "Owner question: resume?", seconds=300)
    observe()
    assert len(calls) == 6
    clean.execute("UPDATE ah.session SET loop_link_method='relaunch' WHERE id=%s", (relaunch,))
    observe()
    assert len(calls) == 7
    clean.execute(
        "INSERT INTO ah.lane(loop_run_id,session_id,link_method,return_status) VALUES(%s,%s,'lineage','complete')",
        (run, active),
    )
    observe()
    assert len(calls) == 8

    clean.execute(
        "INSERT INTO ah.loop_run(launch_uid,root_session_id,launch_ts,report_path) VALUES ('next-window',%s,%s,'first')",
        (root, AT + timedelta(seconds=250)),
    )
    narrowed = observe()
    assert len(calls) == 9
    assert narrowed[PREFIX + "root_messages"][0].value == 1
    clean.execute(
        "INSERT INTO ah.meta(key,value) VALUES ('git_repo_aliases','{\"example/project\":\"example/renamed\"}')"
    )
    renamed = observe()
    assert len(calls) == 10
    assert ("repo", "example/renamed") in renamed[PREFIX + "root_messages"][0].labels

    # Even unchanged dependencies have the original bounded maximum age.
    clock.advance(collector.max_age)
    observe()
    assert len(calls) == 11
    clean.execute(
        "UPDATE ah.loops SET status='finished',end_ts=%s WHERE launch_uid='active'", (AT + timedelta(hours=3),)
    )
    latest = observe()
    assert len(calls) == 12
    assert latest[PREFIX + "root_messages"][0].value == 1
    clean.execute("DELETE FROM ah.meta WHERE key IN ('unrelated_counter','git_repo_aliases')")
    clean.commit()


PROGRESS_INDEX = "request_progress_session_response_idx"
PROGRESS_MIGRATION = "088_request_progress_session_response_idx.sql"


def _plan_nodes(node):
    nodes = [node]
    for child in node.get("Plans", ()):
        nodes.extend(_plan_nodes(child))
    return nodes


def _progress_index_definition(connection):
    return connection.execute(
        "SELECT i.indisvalid, array_agg(a.attname ORDER BY k.ord), pg_get_expr(i.indpred, i.indrelid) "
        "FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
        "JOIN LATERAL unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord) ON true "
        "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
        "WHERE c.relname = %s AND c.relnamespace = 'ah'::regnamespace "
        "AND i.indrelid = 'ah.request_progress'::regclass "
        "GROUP BY i.indisvalid, i.indpred, i.indrelid",
        (PROGRESS_INDEX,),
    ).fetchone()


def test_progress_lookup_uses_session_response_index(clean):  # noqa: F811
    """Both loop-health queries must probe ah.request_progress by (session_id, response_id), not scan the session."""
    root, _, source = seed(clean)
    # Seed enough progress rows in one session (ended + null-response active rows) so the planner
    # prefers the partial (session_id, response_id) index over request_progress_pkey under default settings.
    clean.execute(
        "INSERT INTO ah.request_progress (session_id,request_uid,source_id,byte_offset,namespace,started_at,"
        "written_at,state,producer_version,provenance,ended_at,response_id) "
        "SELECT %s,'req-' || n,%s,n,'pi-test',%s + make_interval(secs => (n %% 500)),"
        "%s + make_interval(secs => (n %% 500) + 1),"
        "CASE WHEN n <= 1500 THEN 'ended' ELSE 'active' END,1,'loopPiProgress.v1',"
        "CASE WHEN n <= 1500 THEN %s + make_interval(secs => (n %% 500) + 1) END,"
        "CASE WHEN n <= 1500 THEN 'resp-' || n END "
        "FROM generate_series(1, 2000) AS n",
        (root, source, AT, AT, AT),
    )
    clean.execute(
        "INSERT INTO ah.llm_call (agent,response_id,session_id,ts,source_id,byte_offset) "
        "SELECT 'pi','resp-' || n,%s,%s + make_interval(secs => (n %% 500) + 1),%s,n "
        "FROM generate_series(1, 50) AS n",
        (root, AT, source),
    )
    for table in ("loops", "loop_run", "session", "llm_call", "request_progress"):
        clean.execute(f"ANALYZE ah.{table}")
    clean.commit()

    def assert_uses_progress_index(label, sql):
        plan = clean.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + sql).fetchone()[0][0]["Plan"]
        scans = [n for n in _plan_nodes(plan) if n.get("Relation Name") == "request_progress"]
        assert scans, f"{label} plan did not scan ah.request_progress: {plan}"
        used_indexes = set()
        discarded = 0
        for scan in scans:
            assert scan["Node Type"] != "Seq Scan", f"{label} used Seq Scan on ah.request_progress: {scan}"
            if scan["Node Type"] == "Bitmap Heap Scan":
                child_indexes = {
                    child.get("Index Name")
                    for child in _plan_nodes(scan)
                    if child.get("Node Type") == "Bitmap Index Scan"
                }
                used_indexes.update(child_indexes)
            else:
                used_indexes.add(scan.get("Index Name"))
            discarded += (
                scan.get("Rows Removed by Filter", 0) + scan.get("Rows Removed by Index Recheck", 0)
            ) * scan.get("Actual Loops", 1)
        assert used_indexes == {PROGRESS_INDEX}, (
            f"{label} scanned ah.request_progress via {sorted(str(i) for i in used_indexes)}, expected {PROGRESS_INDEX}"
        )
        assert discarded == 0, f"{label} discarded {discarded} ah.request_progress rows by filter"

    assert_uses_progress_index("loop_health QUERY", QUERY)
    assert_uses_progress_index("loop_health DEPENDENCY_QUERY", DEPENDENCY_QUERY)

    row = clean.execute(QUERY).fetchone()
    assert row is not None and row[4] == 50 and row[5] == 50
    deps = clean.execute(DEPENDENCY_QUERY).fetchone()[0]
    assert len(deps["progress"]) == 50


def test_request_progress_response_index_upgrade_and_replay(clean):  # noqa: F811
    """Fresh init, upgrade from a pre-088 ledger over populated rows, and DDL replay leave the partial index valid."""
    expected_cols = ["session_id", "response_id"]

    def check_present():
        defn = _progress_index_definition(clean)
        assert defn is not None, f"{PROGRESS_INDEX} is missing on ah.request_progress"
        valid, cols, predicate = defn
        assert valid is True
        assert cols == expected_cols
        assert predicate == "(response_id IS NOT NULL)"
        assert clean.execute(
            "SELECT count(*) FROM ah.meta WHERE key = %s", ("migration:" + PROGRESS_MIGRATION,)
        ).fetchone() == (1,)

    check_present()
    root, _, source = seed(clean)
    call(clean, root, source, "pre-upgrade-ended", 10, 20)
    clean.execute(
        "INSERT INTO ah.request_progress (session_id,request_uid,source_id,byte_offset,namespace,started_at,"
        "written_at,state,producer_version,provenance) "
        "VALUES (%s,'pre-upgrade-active',%s,1,'pi-test',%s,%s,'active',1,'loopPiProgress.v1')",
        (root, source, AT + timedelta(seconds=30), AT + timedelta(seconds=31)),
    )
    try:
        clean.execute(f"DROP INDEX ah.{PROGRESS_INDEX}")
        clean.execute("DELETE FROM ah.meta WHERE key = %s", ("migration:" + PROGRESS_MIGRATION,))
        clean.commit()
        assert _progress_index_definition(clean) is None
        assert load.apply_schema(clean, force=True)
        check_present()
        clean.execute((load.SQL_DIR / "migrations" / PROGRESS_MIGRATION).read_text())
        clean.commit()
        check_present()
    finally:
        clean.rollback()
        load.apply_schema(clean, force=True)
        clean.commit()

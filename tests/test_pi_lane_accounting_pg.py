"""pi lane accounting through normal indexing and the real read-only exporter."""

import json
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from test_loop_usage_pg import DSN, PRICED, READER, clean, conn, pytestmark, session  # noqa: F401

from agent_history import cli, load, loops, reader

AT = datetime(2026, 10, 4, 23, 55, tzinfo=UTC)
RUN = "20000000-0000-4000-8000-000000000001"
REVIVAL = "20000000-0000-4000-8000-000000000002"
OWNER = "10000000-0000-4000-8000-000000000001"
OTHER = "10000000-0000-4000-8000-000000000002"
CHILD = "10000000-0000-4000-8000-000000000003"
NAMESPACE = "pi-synthetic"
LAUNCH = "/synthetic/project/codex/launch-accounting-loop1.txt"


def append(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as out:
        for row in rows:
            out.write(json.dumps(row) + "\n")


def entry(record_type, uid, minutes, **fields):
    return {
        "type": record_type,
        "id": uid,
        "timestamp": (AT + timedelta(minutes=minutes)).isoformat(),
        **fields,
    }


def summary(uid, run, step, minutes=6):
    return entry(
        "usage",
        uid,
        minutes,
        kind="subagent",
        note=f"run {run} step {step}",
        model=PRICED,
        provider="synthetic-provider",
        usage={
            "input": 2_000_000,
            "output": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "cost": {"total": 17},
        },
    )


def launch(uid, minutes):
    return entry("message", uid, minutes, message={"role": "user", "content": LAUNCH})


def detail(uid, minutes):
    return entry(
        "message",
        uid,
        minutes,
        message={
            "role": "assistant",
            "model": PRICED,
            "stopReason": "stop",
            "loopPiTiming": {"requestedServiceTier": "priority"},
            "usage": {"input": 1_000_000, "output": 0, "cacheRead": 0, "cacheWrite": 0},
        },
    )


def test_exact_pi_lane_detail_wins_on_arrival_and_fallback_returns_on_rewrite(
    clean,  # noqa: F811
    tmp_path,
    monkeypatch,
    capfd,
):
    db = clean
    sources = {NAMESPACE: tmp_path}
    base = tmp_path / "sessions" / "-synthetic-"
    root, other = base / f"session_{OWNER}.jsonl", base / f"session_{OTHER}.jsonl"
    child = root.with_suffix("") / RUN / "run-0" / "session.jsonl"
    header = entry("session", CHILD, 1)
    append(
        root,
        entry("session", OWNER, 0),
        launch("first", 0),
        detail("root-call", 1),
        launch("second", 5),
        summary("matched", RUN, 0),
        summary("wrong-step", RUN, 1),
        summary("revived", REVIVAL, 0),
        entry("session_info", "tail", 15, name="synthetic"),
    )
    append(other, entry("session", OTHER, 0), summary("wrong-owner", RUN, 0))
    db.execute(
        "INSERT INTO ah.model_pricing (model,effective_from,input_per_mtok,output_per_mtok) "
        "VALUES (%s,'2026-01-01',1,2)",
        (PRICED,),
    )
    db.commit()

    def refresh():
        stats = load.refresh(
            db, sources=sources, cold_sources={}, textfile=None, log=lambda *_: None
        )
        assert stats.errors == 0
        return stats.files_parsed

    def stored():
        return db.execute(
            "SELECT r.llm_calls,r.input_uncached,r.priced_cost_usd FROM ah.session_rollup r "
            "JOIN ah.session s ON s.id=r.session_id WHERE s.session_uid=%s",
            (OWNER,),
        ).fetchone()

    def tree():
        return db.execute(
            "SELECT llm_calls,input_uncached FROM ah.v_session_tree WHERE session_uid=%s", (OWNER,)
        ).fetchone()

    assert refresh() == 2
    assert stored() == (4, 7_000_000, Decimal(8))
    first, second = (row[0] for row in db.execute("SELECT id FROM ah.loop_run ORDER BY launch_ts"))
    db.rollback()

    # Even the right path is not sufficient when the child's explicit lineage names another owner.
    append(child, header | {"parentSession": str(other)}, detail("child-wrong-parent", 2))
    assert refresh() == 1
    assert stored() == (4, 7_000_000, Decimal(8))
    db.rollback()

    # The earlier member arrives with only one of the two calls in its summary. No more owner
    # bytes arrive. The indexer must accept the producer's direct child path via configured sources.
    child.write_text("")
    append(child, header, detail("child-first", 2))
    assert refresh() == 1
    assert stored() == (3, 5_000_000, Decimal(6))
    assert tree() == (4, 6_000_000)
    assert db.execute(
        "SELECT r.llm_calls,r.input_uncached,r.priced_cost_usd FROM ah.session_rollup r "
        "JOIN ah.session s ON s.id=r.session_id WHERE s.session_uid=%s",
        (OTHER,),
    ).fetchone() == (1, 2_000_000, Decimal(2))
    assert db.execute(
        "SELECT count(*) FROM ah.llm_call WHERE stop_reason='usage:subagent'"
    ).fetchone() == (4,)
    assert db.execute(
        "SELECT day::date, llm_calls,input_uncached,priced_cost_usd FROM ah.v_daily_usage "
        "WHERE model=%s ORDER BY day",
        (PRICED,),
    ).fetchall() == [
        (AT.date(), 2, 2_000_000, Decimal(4)),
        ((AT + timedelta(days=1)).date(), 3, 6_000_000, Decimal(6)),
    ]

    def selected(loop_id):
        view = db.execute(
            "SELECT llm_calls,input_uncached,priced_cost_usd FROM ah.v_loop_summary "
            "WHERE loop_run_id=%s",
            (loop_id,),
        ).fetchone()
        progress = db.execute(
            "SELECT p.llm_calls,p.input_uncached,p.priced_cost_usd FROM ah.loops p "
            "JOIN ah.loop_run l USING (launch_uid) WHERE l.id=%s",
            (loop_id,),
        ).fetchone()
        assert progress == view
        return view

    assert db.execute(
        "SELECT loop_run_id FROM ah.session WHERE session_uid=%s", (CHILD,)
    ).fetchone() == (first,)
    assert selected(first) == (2, 2_000_000, Decimal(4))
    assert selected(second) == (3, 6_000_000, Decimal(6))  # this window does not select the child
    monkeypatch.setenv("AGENT_HISTORY_READER_DSN", READER)
    assert reader.main(["loop", str(second), "--usage"]) == 0
    assert "- LLM calls: 3" in capfd.readouterr().out.splitlines()
    closeout = db.execute("SELECT report_path FROM ah.loop_run WHERE id=%s", (second,)).fetchone()[
        0
    ]
    assert reader.main(["loop", closeout, "--usage"]) == 0
    output = capfd.readouterr().out.splitlines()
    assert "- LLM calls: 4" in output and "- List-price cost: $8.00" in output
    assert reader.main(["--format", "json", "cost", "--ns", NAMESPACE, "--days", "3650"]) == 0
    daily = json.loads(capfd.readouterr().out, parse_float=Decimal)
    assert [(row["llm_calls"], row["priced_usd"]) for row in daily if row["model"] == PRICED] == [
        (3, Decimal(6)),
        (2, Decimal(4)),
    ]
    assert reader.main(["--format", "json", "usage", "--ns", NAMESPACE, "--days", "3650"]) == 0
    daily = json.loads(capfd.readouterr().out)
    assert [(row["llm_calls"], row["input_uncached"]) for row in daily] == [
        (3, 6_000_000),
        (2, 2_000_000),
    ]
    spend = reader.query(
        reader.SPEND_BY_ROLE_SQL.format(ids=reader.loop_id_array([first, second])), {}
    )
    assert sum(int(row["input_uncached"]) for row in spend) == 6_000_000

    append(child, detail("child-second", 7))
    assert refresh() == 1
    assert tree() == (5, 7_000_000)
    assert selected(first) == (3, 3_000_000, Decimal(6))  # lane sessions count whole
    assert refresh() == 0
    assert tree() == (5, 7_000_000)

    # No recognised model request in the exact child after this rewrite. A header alone is not
    # sufficient, and the already indexed owner must regain its fallback without a source replay.
    child.write_text(json.dumps(header) + "\n")
    assert refresh() == 1
    assert stored() == (4, 7_000_000, Decimal(8))
    assert tree() == (4, 7_000_000)
    assert selected(first) == (1, 1_000_000, Decimal(2))
    assert selected(second) == (3, 6_000_000, Decimal(6))
    assert db.execute(
        "SELECT count(*) FROM ah.llm_call WHERE stop_reason='usage:subagent'"
    ).fetchone() == (4,)
    db.rollback()


def test_scoped_pi_lane_backfill_repairs_legacy_rows_without_replay(
    clean,  # noqa: F811
    tmp_path,
    monkeypatch,
    capsys,
):
    db = clean
    base = tmp_path / "sessions" / "synthetic"
    root, other = base / f"session_{OWNER}.jsonl", base / f"session_{OTHER}.jsonl"
    child = root.with_suffix("") / RUN / "run-0" / "session.jsonl"
    append(
        root,
        entry("session", OWNER, 0),
        launch("first", 0),
        detail("root-call", 1),
        summary("matched", RUN, 0, minutes=3),
        summary("wrong-step", RUN, 1, minutes=4),
        entry("session_info", "tail", 15, name="synthetic"),
    )
    append(other, entry("session", OTHER, 0), summary("outside-scope", RUN, 0))
    append(child, entry("session", CHILD, 1), detail("child-first", 2))
    db.execute(
        "INSERT INTO ah.model_pricing (model,effective_from,input_per_mtok,output_per_mtok) "
        "VALUES (%s,'2026-01-01',1,2)",
        (PRICED,),
    )
    db.commit()
    assert (
        load.refresh(db, sources={NAMESPACE: tmp_path}, textfile=None, log=lambda *_: None).errors
        == 0
    )
    # Reproduce pre-upgrade storage: the source was indexed but its run, step and provider were lost.
    db.execute(
        "UPDATE ah.llm_call SET pi_lane_run_id=NULL,pi_lane_step=NULL,provider=NULL "
        "WHERE stop_reason='usage:subagent'"
    )
    root_id = db.execute("SELECT id FROM ah.session WHERE session_uid=%s", (OWNER,)).fetchone()[0]
    db.execute("INSERT INTO ah.dirty_session VALUES (%s) ON CONFLICT DO NOTHING", (root_id,))
    load.post_passes(db)
    db.commit()

    def custody():
        return (
            db.execute(
                "SELECT to_jsonb(c)-'provider'-'pi_lane_run_id'-'pi_lane_step' "
                "FROM ah.llm_call c ORDER BY id"
            ).fetchall(),
            db.execute("SELECT * FROM ah.source_file ORDER BY id").fetchall(),
            db.execute(
                "SELECT id, event_uid, source_id, byte_offset, seq FROM ah.message ORDER BY id"
            ).fetchall(),
        )

    def projected():
        return [
            db.execute(query).fetchone()
            for query in (
                "SELECT llm_calls,input_uncached,priced_cost_usd FROM ah.v_loop_summary",
                "SELECT llm_calls,input_uncached,priced_cost_usd FROM ah.loops",
            )
        ]

    before = custody()
    assert projected() == [(4, 6_000_000, Decimal(8))] * 2
    db.rollback()
    monkeypatch.setenv("AGENT_HISTORY_DSN", DSN)
    args = [
        "backfill-pi-lane-usage",
        "--namespace",
        NAMESPACE,
        "--session",
        OWNER,
        "--source",
        f"{NAMESPACE}={tmp_path}",
    ]
    assert cli.main([*args, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["eligible_rows"] == 2
    assert projected() == [(4, 6_000_000, Decimal(8))] * 2
    assert custody() == before
    db.rollback()

    saved = root.with_suffix(".saved")
    root.rename(saved)
    assert cli.main(args) == 1
    assert json.loads(capsys.readouterr().out)["refused_sources"] == 1
    assert custody() == before
    db.rollback()
    saved.rename(root)

    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["updated_rows"] == 2
    assert projected() == [(3, 4_000_000, Decimal(6))] * 2
    assert custody() == before
    assert db.execute(
        "SELECT s.session_uid,c.pi_lane_run_id,c.pi_lane_step,c.provider FROM ah.llm_call c "
        "JOIN ah.session s ON s.id=c.session_id WHERE c.stop_reason='usage:subagent' "
        "ORDER BY s.session_uid,c.pi_lane_step"
    ).fetchall() == [
        (OWNER, RUN, 0, "synthetic-provider"),
        (OWNER, RUN, 1, "synthetic-provider"),
        (OTHER, None, None, None),
    ]
    db.rollback()
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["updated_rows"] == 0
    assert projected() == [(3, 4_000_000, Decimal(6))] * 2
    assert custody() == before
    db.rollback()


def test_chained_single_resumes_account_only_native_detail(clean, tmp_path):  # noqa: F811
    root = tmp_path / "sessions" / "-synthetic-" / f"session_{OWNER}.jsonl"
    child = root.with_suffix("") / RUN / "run-0" / "session.jsonl"
    again = "20000000-0000-4000-8000-000000000003"
    append(root, entry("session", OWNER, 0), summary("original", RUN, 0))
    for n, (prior, current) in enumerate(((RUN, REVIVAL), (REVIVAL, again)), 1):
        uid = f"resume-{n}"
        append(
            root,
            entry(
                "message",
                uid,
                10 * n,
                message={
                    "role": "assistant",
                    "stopReason": "toolUse",
                    "content": [
                        {
                            "type": "toolCall",
                            "id": uid,
                            "name": "subagent",
                            "arguments": {"action": "resume", "id": prior},
                        }
                    ],
                },
            ),
            entry(
                "message",
                uid + "-result",
                10 * n + 1,
                message={
                    "role": "toolResult",
                    "toolName": "subagent",
                    "toolCallId": uid,
                    "content": [],
                    "isError": False,
                    "details": {"mode": "single", "runId": current},
                },
            ),
            summary(uid + "-usage", current, 0, 10 * n + 2),
        )
    append(root, summary("wrong-step", again, 1, 24))

    def accounted():
        stats = load.refresh(
            clean,
            sources={NAMESPACE: tmp_path},
            cold_sources={},
            textfile=None,
            log=lambda *_: None,
        )
        assert stats.errors == 0
        result = clean.execute(
            "SELECT count(*) FILTER (WHERE stop_reason='usage:subagent'), count(*), "
            "(SELECT sum(llm_calls) FROM ah.session_rollup) FROM ah.v_accounted_llm_call"
        ).fetchone()
        clean.rollback()
        return result

    assert accounted() == (4, 4, 4)
    header = entry("session", CHILD, 1)
    append(child, header, detail("initial", 2), detail("resume", 11), detail("again", 21))
    assert accounted() == (1, 4, 4)

    # Simulate the previous stored total with no new transcript bytes to trigger a refresh.
    clean.execute(
        "UPDATE ah.session_rollup SET llm_calls=3 WHERE session_id IN "
        "(SELECT id FROM ah.session WHERE NOT is_subagent)"
    )
    clean.execute("DELETE FROM ah.dirty_session")
    clean.execute("DROP INDEX ah.tool_call_pi_resume_idx")
    clean.execute("DELETE FROM ah.meta WHERE key='migration:086_pi_resume_accounting.sql'")
    load.apply_schema(clean, force=True)
    assert accounted() == (1, 4, 4)

    # A malformed or cyclic request cannot identify the reused child.
    for bad in ("{", json.dumps({"action": "resume", "id": again})):
        clean.execute(
            "UPDATE ah.tool_io SET input_text=%s WHERE call_uid='resume-1' AND kind='call'", (bad,)
        )
        assert clean.execute(
            "SELECT count(*) FROM ah.v_accounted_llm_call WHERE stop_reason='usage:subagent'"
        ).fetchone() == (3,)
        clean.rollback()

    child.write_text(json.dumps(header) + "\n")
    assert accounted() == (4, 4, 4)


def test_long_resume_ids_survive_migration_and_new_writes(clean):  # noqa: F811
    owner = session(clean, OWNER, agent="pi")
    # An incompressible id exceeds a B-tree entry. Two alike prefixes must stay distinct.
    prefix = random.Random(7).randbytes(2500).hex()

    def insert(uid, prior):
        meta = {"action": "resume", "mode": "single", "run_id": prefix + uid}
        clean.execute(
            "INSERT INTO ah.tool_call(agent,call_uid,session_id,tool_name,outcome,source_id,byte_offset,meta) "
            "VALUES ('pi',%s,%s,'subagent','ok',0,0,%s)",
            (uid, owner, json.dumps(meta)),
        )
        clean.execute(
            "INSERT INTO ah.tool_io(agent,io_uid,session_id,namespace,profile,kind,tool_name,call_uid,"
            "ts,input_text,source_id,byte_offset) VALUES ('pi',%s,%s,'synthetic','test','call',"
            "'subagent',%s,%s,%s,0,0)",
            (uid, owner, uid, AT, json.dumps({"action": "resume", "id": prior})),
        )

    clean.execute("DROP INDEX ah.tool_call_pi_resume_idx")
    clean.execute("DELETE FROM ah.meta WHERE key='migration:086_pi_resume_accounting.sql'")
    insert("before", RUN)
    load.apply_schema(clean, force=True)
    insert("after", REVIVAL)
    for uid, prior in (("before", RUN), ("after", REVIVAL)):
        assert clean.execute(
            "SELECT ah.pi_lane_origin(%s,0,%s)", (owner, prefix + uid)
        ).fetchone() == (prior,)


def test_progress_resolves_each_lane_summary_once_not_once_per_lane(clean, tmp_path):  # noqa: F811
    """Cost discriminator: 41 summaries over 40 lanes must not mean 1,640 source file lookups."""
    lanes = 40
    root = tmp_path / "sessions" / "-synthetic-" / f"session_{OWNER}.jsonl"
    runs = [f"20000000-0000-4000-8000-0000000001{n:02d}" for n in range(lanes)]
    append(
        root,
        entry("session", OWNER, 0),
        launch("first", 0),
        detail("root-call", 1),
        *(summary(f"usage-{n}", run, 0) for n, run in enumerate(runs)),
        summary("no-detail", REVIVAL, 0),
    )
    for n, run in enumerate(runs):
        append(
            root.with_suffix("") / run / "run-0" / "session.jsonl",
            entry("session", f"10000000-0000-4000-8000-0000000001{n:02d}", 1),
            detail(f"child-{n}", 2),
        )
    stats = load.refresh(
        clean, sources={NAMESPACE: tmp_path}, cold_sources={}, textfile=None, log=lambda *_: None
    )
    assert stats.errors == 0
    # Unrelated history: the planner must see this loop as a small part of large tables.
    clean.execute(
        "INSERT INTO ah.source_file (rel_path,namespace,agent,profile,file_role,tier,parser_state) "
        "SELECT 'sessions/filler/' || n,%s,'pi','test','subagent','hot',"
        "jsonb_build_object('sid','synthetic-filler-' || n) FROM generate_series(1,4000) n",
        (NAMESPACE,),
    )
    clean.execute(
        "INSERT INTO ah.session (agent,session_uid,is_stub,is_subagent,namespace) "
        "SELECT 'pi','synthetic-filler-' || n,false,true,%s FROM generate_series(1,4000) n",
        (NAMESPACE,),
    )
    # One call in 40 is another owner's lane summary, about the share a real catalogue holds.
    clean.execute(
        "INSERT INTO ah.llm_call (agent,response_id,session_id,ts,model,stop_reason,pi_lane_run_id,"
        "pi_lane_step,source_id,byte_offset) SELECT 'pi',f.rel_path || '/' || n,s.id,%s,%s,"
        "CASE WHEN own THEN 'usage:subagent' ELSE 'stop' END,CASE WHEN own THEN 'synthetic-filler' END,"
        "CASE WHEN own THEN n END,f.id,n FROM ah.source_file f "
        "JOIN ah.session s ON s.session_uid = f.parser_state->>'sid', generate_series(1,20) n, "
        "LATERAL (SELECT f.id %% 40 = 0 AS own) o WHERE f.rel_path LIKE 'sessions/filler/%%'",
        (AT, PRICED),
    )
    for table in ("llm_call", "session", "source_file"):
        clean.execute(f"ANALYZE ah.{table}")
    clean.commit()

    def reads():
        return clean.execute(
            "SELECT seq_tup_read + idx_tup_fetch FROM pg_stat_xact_user_tables "
            "WHERE relid = 'ah.source_file'::regclass"
        ).fetchone()[0]

    launch_uid = clean.execute("SELECT launch_uid FROM ah.loops").fetchone()[0]
    clean.execute("UPDATE ah.loops SET llm_calls=NULL, input_uncached=NULL")
    before = reads()
    loops._refresh_progress(clean, [launch_uid])
    read = reads() - before
    # The root's own call, one call per lane, and the one summary without a native child.
    assert clean.execute("SELECT llm_calls,input_uncached FROM ah.loops").fetchone() == (
        lanes + 2,
        (lanes + 1) * 1_000_000 + 2_000_000,
    )
    # A summary needs its own source file and its lane's, whatever the number of lanes.
    assert 0 < read <= 10 * (lanes + 1), f"read {read} source files for {lanes + 1} summaries"
    clean.rollback()


def seed_loop_history(db, loops_total=300, lanes=3, calls=10):
    """Loops of one owner and its lanes, each lane with native detail and a summary in the owner."""
    db.execute(
        "INSERT INTO ah.model_pricing (model,effective_from,input_per_mtok,output_per_mtok) "
        "VALUES (%s,'2026-01-01',1,2)",
        (PRICED,),
    )
    names = {"ns": NAMESPACE, "at": AT, "model": PRICED, "loops": loops_total, "lanes": lanes}
    # Loop l owns session o<l>; lane 0 is the owner and lanes 1..n are its children.
    db.execute(
        "INSERT INTO ah.session (agent,session_uid,is_stub,is_subagent,namespace,first_event_at,last_event_at) "
        "SELECT 'pi','o' || l || '-' || n,false,n > 0,%(ns)s,%(at)s::timestamptz + l * interval '1 day',"
        "%(at)s::timestamptz + l * interval '1 day' + interval '2 hours' "
        "FROM generate_series(1,%(loops)s) l, generate_series(0,%(lanes)s) n",
        names,
    )
    db.execute(
        "INSERT INTO ah.source_file (rel_path,namespace,agent,profile,file_role,tier,parser_state) "
        "SELECT CASE WHEN n = 0 THEN 'sessions/o' || l || '.jsonl' "
        "ELSE 'sessions/o' || l || '/run' || n || '/run-1/session.jsonl' END,%(ns)s,'pi','test',"
        "CASE WHEN n = 0 THEN 'main' ELSE 'subagent' END,'hot',jsonb_build_object('sid','o' || l || '-' || n) "
        "FROM generate_series(1,%(loops)s) l, generate_series(0,%(lanes)s) n",
        names,
    )
    db.execute(
        "INSERT INTO ah.loop_run (launch_uid,root_session_id,repo_slug,mode,launch_ts,end_ts,end_evidence) "
        "SELECT 'synthetic-history-' || s.id,s.id,"
        "'example/' || CASE WHEN split_part(s.session_uid,'-',1) IN ('o1','o2') THEN 'old' ELSE 'new' END,"
        "'v3',s.first_event_at,s.last_event_at,'closeout' FROM ah.session s WHERE NOT s.is_subagent"
    )
    db.execute(
        "INSERT INTO ah.loops (launch_uid,status,launch_ts,end_ts,observed_at) "
        "SELECT launch_uid,'finished',launch_ts,end_ts,now() FROM ah.loop_run"
    )
    db.execute(
        "UPDATE ah.session s SET root_session_id=o.id,parent_session_id=nullif(o.id,s.id),loop_run_id=l.id,"
        "loop_link_method='lineage' FROM ah.session o JOIN ah.loop_run l ON l.root_session_id=o.id "
        "WHERE o.session_uid=split_part(s.session_uid,'-',1) || '-0'"
    )
    db.execute(
        "INSERT INTO ah.session_rollup (session_id,computed_at) SELECT id,now() FROM ah.session"
    )
    db.execute(
        "INSERT INTO ah.lane (loop_run_id,session_id,lane_name,role,link_method) "
        "SELECT loop_run_id,id,session_uid,'worker','lineage' FROM ah.session WHERE is_subagent"
    )
    db.execute(
        "INSERT INTO ah.subagent_spawn (agent,spawn_uid,parent_session_id,child_session_id,spawned_at,"
        "source_id,byte_offset) SELECT 'pi','spawn-' || session_uid,parent_session_id,id,"
        "first_event_at + interval '1 minute',0,0 FROM ah.session WHERE is_subagent"
    )
    db.execute(
        "INSERT INTO ah.llm_call (agent,response_id,session_id,ts,model,stop_reason,input_uncached,"
        "cache_read,cache_write_5m,cache_write_1h,output,source_id,byte_offset) "
        "SELECT 'pi',s.session_uid || '/' || n,s.id,s.first_event_at + n * interval '1 minute',%s,'stop',"
        "1000000,0,0,0,0,f.id,n FROM ah.session s JOIN ah.source_file f "
        "ON f.parser_state->>'sid'=s.session_uid, generate_series(1,%s) n",
        (PRICED, calls),
    )
    # Step lanes + 1 names a lane that was never indexed, so that summary still counts.
    db.execute(
        "INSERT INTO ah.llm_call (agent,response_id,session_id,ts,model,stop_reason,pi_lane_run_id,pi_lane_step,"
        "input_uncached,cache_read,cache_write_5m,cache_write_1h,output,source_id,byte_offset) "
        "SELECT 'pi',s.session_uid || '/usage-' || n,s.id,s.first_event_at + interval '1 hour',%s,"
        "'usage:subagent','run' || n,1,7000000,0,0,0,0,f.id,1000 + n FROM ah.session s JOIN ah.source_file f "
        "ON f.parser_state->>'sid'=s.session_uid, generate_series(1,%s) n WHERE NOT s.is_subagent",
        (PRICED, lanes + 1),
    )
    for table in load.DATA_TABLES:
        db.execute(f"ANALYZE ah.{table}")
    db.commit()


def test_recent_loops_reads_the_listed_loops_not_all_history(clean):  # noqa: F811
    """Cost discriminator: listing two loops must not read the calls and lanes of the other 298."""
    seed_loop_history(clean)
    tables = ("llm_call", "session", "source_file", "subagent_spawn")

    def reads():
        return dict(
            clean.execute(
                "SELECT relname, seq_tup_read + idx_tup_fetch FROM pg_stat_xact_user_tables "
                "WHERE schemaname = 'ah' AND relname = ANY(%s)",
                (list(tables),),
            ).fetchall()
        )

    def listed(repo):
        before = reads()
        rows = clean.execute("SELECT * FROM ah.recent_loops(%s, 2)", (repo,)).fetchall()
        after = reads()
        return rows, {table: after[table] - before[table] for table in tables}

    for repo, newest in ((None, 300), ("example/old", 2)):
        rows, read = listed(repo)
        assert (
            rows
            == clean.execute(
                "SELECT * FROM ah.v_loop_summary WHERE %s::text IS NULL OR repo_slug = %s "
                "ORDER BY launch_ts DESC LIMIT 2",
                (repo, repo),
            ).fetchall()
        )
        # Ten calls in each of four sessions, plus the one summary without native detail.
        assert clean.execute(
            "SELECT root_session_uid,lanes,subagents,llm_calls,input_uncached,priced_cost_usd "
            "FROM ah.recent_loops(%s, 2)",
            (repo,),
        ).fetchall() == [
            (f"o{n}-0", 3, 3, 41, 47_000_000, Decimal(47)) for n in (newest, newest - 1)
        ]
        # The two loops hold 88 calls, 8 sessions, 8 files and 6 spawns. History holds 150 times that.
        total = {t: clean.execute(f"SELECT count(*) FROM ah.{t}").fetchone()[0] for t in tables}
        over = {t: (read[t], total[t]) for t in tables if read[t] >= total[t] / 4}
        assert not over, f"listing two loops read (rows, table rows) {over}"

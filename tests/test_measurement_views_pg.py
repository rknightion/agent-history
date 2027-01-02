"""Read-side measurement: synthetic model calls, squash-merged pull requests, run protocol and run time.

Database tests against a disposable catalogue (just ci). Every row is synthetic.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import md5

import pytest
from test_loop_identity_pg import DSN, conn  # noqa: F401 - real disposable catalogue fixture

from agent_history import load, structure
from agent_history.efficiency import parser as rules
from agent_history.metrics.loop_health import QUERY as HEALTH_QUERY

pytestmark = pytest.mark.skipif(
    not DSN or "agent_history_test" not in DSN, reason="scratch database not available"
)

AT = datetime(2031, 3, 3, 9, tzinfo=UTC)
SYN = "<synthetic>"
PRICED = "synthetic-measure-priced"
REPO = "github.com/example-org/measure"
OTHER_REPO = "github.com/example-org/measure-other"
REPORT = "/synthetic/measure/codex/run-20310303-1/CLOSEOUT.md"


@pytest.fixture
def clean(conn):  # noqa: F811
    def wipe():
        conn.execute(
            "TRUNCATE "
            + ", ".join(f"ah.{t}" for t in load.DATA_TABLES)
            + " RESTART IDENTITY CASCADE"
        )
        conn.execute(
            "DELETE FROM ah.git_commit WHERE lower(repo_slug) = ANY(%s)", ([REPO, OTHER_REPO],)
        )
        conn.execute("DELETE FROM ah.loop_run_metadata WHERE path = %s", (REPORT,))
        conn.execute("DELETE FROM ah.model_pricing WHERE model = %s", (PRICED,))
        conn.commit()

    wipe()
    conn.execute(
        "INSERT INTO ah.model_pricing (model,effective_from,input_per_mtok,output_per_mtok) VALUES (%s,'2000-01-01',1,2)",
        (PRICED,),
    )
    conn.commit()
    yield conn
    conn.rollback()
    wipe()


def session(db, uid, *, agent="claude", loop_id=None, remote=None):
    sid = db.execute(
        "INSERT INTO ah.session (agent,session_uid,is_stub,loop_run_id,loop_link_method,git_remote_url,"
        "first_event_at,last_event_at) VALUES (%s,%s,false,%s,%s,%s,%s,%s) RETURNING id",
        (agent, uid, loop_id, "lineage" if loop_id else None, remote, AT, AT + timedelta(hours=4)),
    ).fetchone()[0]
    db.execute("UPDATE ah.session SET root_session_id = id WHERE id = %s", (sid,))
    return sid


def call(db, sid, uid, at, model=PRICED, *, api_error=False, stop="end_turn", output=1000):
    db.execute(
        "INSERT INTO ah.llm_call (agent,response_id,session_id,ts,model,input_uncached,cache_read,cache_write_5m,"
        "cache_write_1h,output,is_api_error,stop_reason,source_id,byte_offset) "
        "VALUES ('claude',%s,%s,%s,%s,%s,0,0,0,%s,%s,%s,0,0)",
        (
            uid,
            sid,
            at,
            model,
            0 if model == SYN else 1000,
            0 if model == SYN else output,
            api_error,
            stop,
        ),
    )


def rollup(db, *ids):
    db.execute("CREATE TEMP TABLE IF NOT EXISTS dirty_now (session_id bigint PRIMARY KEY)")
    db.execute("DELETE FROM dirty_now")
    db.execute("INSERT INTO dirty_now SELECT unnest(%s::bigint[])", (list(ids),))
    structure.prepare_rollup(db)
    db.execute(structure.ROLLUP_SQL)
    db.execute("DROP TABLE rollup_now, dirty_now")


def one(db, sql, params=()):
    cur = db.execute(sql, params)
    names = [d.name for d in cur.description]
    row = cur.fetchone()
    return dict(zip(names, row)) if row else None


def synthetic_session(db, uid="measure-session"):
    sid = session(db, uid)
    call(db, sid, "real-a", AT + timedelta(minutes=1))
    call(db, sid, "real-b", AT + timedelta(minutes=2), stop=None)
    call(db, sid, "syn-a", AT + timedelta(minutes=3), SYN)
    call(db, sid, "syn-b", AT + timedelta(minutes=4), SYN, stop=None)
    call(db, sid, "syn-error", AT + timedelta(minutes=5), SYN, api_error=True)
    return sid


def test_rollup_counts_synthetic_records_apart_from_model_calls(clean):
    db = clean
    sid = synthetic_session(db)
    rollup(db, sid)
    r = one(db, "SELECT * FROM ah.session_rollup WHERE session_id = %s", (sid,))
    total = db.execute("SELECT count(*) FROM ah.llm_call WHERE session_id = %s", (sid,)).fetchone()[
        0
    ]
    # Invariant: llm_calls + synthetic_calls is every llm_call row (the old llm_calls).
    assert (r["llm_calls"], r["synthetic_calls"]) == (2, 3) and r["llm_calls"] + r[
        "synthetic_calls"
    ] == total
    # api_errors keeps the synthetic API error; snapshot_calls and models never hold a synthetic row.
    assert r["api_errors"] == 1 and r["snapshot_calls"] == 1 and r["models"] == [PRICED]
    summary = one(
        db,
        "SELECT llm_calls, synthetic_calls FROM ah.v_session_summary WHERE session_id = %s",
        (sid,),
    )
    assert summary == {"llm_calls": 2, "synthetic_calls": 3}
    tree = one(
        db,
        "SELECT llm_calls, synthetic_calls FROM ah.v_session_tree WHERE root_session_id = %s",
        (sid,),
    )
    assert tree == {"llm_calls": 2, "synthetic_calls": 3}


def test_session_rollup_materialises_all_fields(clean):
    db = clean
    measured = synthetic_session(db)
    empty = session(db, "measure-empty", agent="codex")
    unpriced = session(db, "measure-unpriced", agent="codex")
    db.execute(
        f"""
        INSERT INTO ah.repo (local_root, slug) VALUES ('/synthetic/measure', 'example-org/measure');
        UPDATE ah.session SET namespace = 'claude-measure', git_branch = 'topic',
            repo_id = (SELECT id FROM ah.repo WHERE local_root = '/synthetic/measure'),
            cli_version_first = '1.0', cli_version_last = '1.1' WHERE id = {measured};
        INSERT INTO ah.price_adjustment (namespace, effective_from, multiplier, source)
        VALUES ('claude-measure', '2030-01-01', 1.5, 'fixture');
        UPDATE ah.llm_call SET service_tier = 'fast' WHERE response_id = 'real-b';
        INSERT INTO ah.llm_call (agent,response_id,session_id,ts,model,output,cost_usd,source_id,byte_offset)
        VALUES ('codex','unknown-a',{unpriced},'2031-03-03 09:00Z','fixture-unknown',3,0.25,0,0),
               ('codex','unknown-b',{unpriced},'2031-03-03 09:00Z','fixture-unknown',4,NULL,0,1);
        INSERT INTO ah.turn (session_id,turn_key,origin,started_at,status)
        VALUES ({measured},'first','human','2031-03-03 09:00Z','open'),
               ({measured},'second',NULL,'2031-03-03 09:05Z','completed'),
               ({measured},'untimed','automation',NULL,'open');
        INSERT INTO ah.message (agent,event_uid,session_id,ts,namespace,profile,role,message_class,prompt_origin,
                                text,content_sha256,source_id,byte_offset,byte_length)
        VALUES ('claude','owner',{measured},'2031-03-03 09:00Z','claude-measure','measure','user','human_prompt',
                'typed','Measure these rows',repeat('a',64),0,1,18),
               ('claude','context',{measured},'2031-03-03 09:01Z','claude-measure','measure','system','system_prompt',
                NULL,'Fixture context',repeat('b',64),0,2,15);
        INSERT INTO ah.tool_call (agent,call_uid,session_id,tool_name,tool_family,started_at,ended_at,outcome,
                                  source_id,byte_offset)
        VALUES ('claude','error',{measured},'Read','read','2031-03-03 09:06Z','2031-03-03 09:06:02Z','error',0,0),
               ('claude','denied',{measured},'Read','read',NULL,NULL,'denied',0,1),
               ('claude','interrupted',{measured},'Write',NULL,NULL,NULL,'interrupted',0,2);
        INSERT INTO ah.tool_op (agent,item_uid,session_id,item_type,status,source_id,byte_offset)
        VALUES ('claude','failed-op',{measured},'shell','failed',0,0);
        INSERT INTO ah.subagent_spawn (agent,spawn_uid,parent_session_id,source_id,byte_offset)
        VALUES ('claude','spawn',{measured},0,0);
        INSERT INTO ah.compaction (agent,event_uid,session_id,ts,source_id,byte_offset)
        VALUES ('claude','compact',{measured},'2031-03-03 09:07Z',0,0);
        INSERT INTO ah.git_event (agent,event_uid,session_id,ts,op,sha_short,branch,evidence,source_id,byte_offset)
        VALUES ('claude','commit',{measured},'2031-03-03 09:00Z','cherry_pick',NULL,'topic','fixture',0,0),
               ('claude','push-a',{measured},'2031-03-03 09:01Z','push','abc123','topic','fixture',0,1),
               ('claude','push-b',{measured},'2031-03-03 09:02Z','push','abc123','topic','fixture',0,2),
               ('claude','push-c',{measured},'2031-03-03 09:03Z','push',NULL,'topic','fixture',0,3);
        INSERT INTO ah.session_event (agent,event_uid,session_id,ts,kind,source_id,byte_offset)
        VALUES ('claude','interrupt-event',{measured},'2031-03-03 09:06Z','interrupt',0,0);
        INSERT INTO ah.cost_state (agent,event_uid,session_id,ts,total_cost_usd,source_id,byte_offset)
        VALUES ('claude','cost-a',{measured},'2031-03-03 09:00Z',1.25,0,0),
               ('claude','cost-b',{measured},'2031-03-03 09:01Z',1.75,0,1);
        INSERT INTO ah.session_rollup (session_id, computed_at) VALUES ({measured}, '2031-01-01');
        INSERT INTO ah.dirty_session (session_id) VALUES ({measured}), ({empty}), ({unpriced}) ON CONFLICT DO NOTHING;
        CREATE TEMP TABLE rollup_changes (session_id bigint);
        CREATE FUNCTION pg_temp.capture_session_rollup() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO rollup_changes VALUES (NEW.session_id);
            RETURN NEW;
        END $$;
        CREATE TRIGGER capture_session_rollup AFTER INSERT OR UPDATE ON ah.session_rollup
        FOR EACH ROW EXECUTE FUNCTION pg_temp.capture_session_rollup();
        """
    )
    at = db.execute("SELECT now()").fetchone()[0]
    load.post_passes(db)

    empty_row = {
        "session_id": empty,
        "computed_at": at,
        "turns_human": 0,
        "turns_other": 0,
        "messages": 0,
        "llm_calls": 0,
        "synthetic_calls": 0,
        "input_uncached": None,
        "cache_read": None,
        "cache_write": None,
        "output": None,
        "reasoning": None,
        "peak_context_tokens": None,
        "tool_calls": 0,
        "tool_errors": 0,
        "tool_denials": 0,
        "tool_interrupts": 0,
        "subagents": 0,
        "compactions": 0,
        "commits": 0,
        "pushes": 0,
        "api_errors": 0,
        "interrupts": 0,
        "models": None,
        "cli_versions": [],
        "duration_s": 14400,
        "claude_cost_usd": None,
        "snapshot_calls": None,
        "active_s": 0,
        "human_prompts": 0,
        "tool_calls_by_family": None,
        "error_count": 0,
        "priced_cost_usd": None,
        "repo_slug": None,
        "git_branch": None,
        "final_turn_status": None,
        "content_fingerprint": md5(b"||").hexdigest(),
    }
    measured_row = empty_row | {
        "session_id": measured,
        "turns_human": 1,
        "turns_other": 2,
        "messages": 1,
        "llm_calls": 2,
        "synthetic_calls": 3,
        "input_uncached": 2000,
        "cache_read": 0,
        "cache_write": 0,
        "output": 2000,
        "peak_context_tokens": 1000,
        "tool_calls": 3,
        "tool_errors": 1,
        "tool_denials": 1,
        "tool_interrupts": 1,
        "subagents": 1,
        "compactions": 1,
        "commits": 1,
        "pushes": 2,
        "api_errors": 1,
        "interrupts": 1,
        "models": [PRICED],
        "cli_versions": ["1.0", "1.1"],
        "claude_cost_usd": Decimal("1.75"),
        "snapshot_calls": 1,
        "active_s": 362,
        "human_prompts": 1,
        "tool_calls_by_family": {"read": 2, "unknown": 1},
        "error_count": 4,
        "priced_cost_usd": Decimal("0.0135"),
        "repo_slug": "example-org/measure",
        "git_branch": "topic",
        "final_turn_status": "completed",
        "content_fingerprint": md5(f"context:{'b' * 64},owner:{'a' * 64}||".encode()).hexdigest(),
    }
    unpriced_row = empty_row | {
        "session_id": unpriced,
        "llm_calls": 2,
        "cache_write": 0,
        "output": 7,
        "peak_context_tokens": 0,
        "models": ["fixture-unknown"],
    }
    for expected in (measured_row, empty_row, unpriced_row):
        assert (
            one(
                db,
                "SELECT * FROM ah.session_rollup WHERE session_id = %s",
                (expected["session_id"],),
            )
            == expected
        )
    assert one(
        db,
        "SELECT final_turn_status, content_fingerprint FROM ah.v_session_state WHERE session_id = %s",
        (measured,),
    ) == {key: measured_row[key] for key in ("final_turn_status", "content_fingerprint")}
    writes = db.execute("SELECT session_id FROM rollup_changes ORDER BY session_id").fetchall()
    assert writes == [(measured,), (empty,), (unpriced,)], (
        "expected one rollup write per dirty session"
    )


def test_cost_usage_and_efficiency_views_do_not_count_synthetic_records(clean):
    db = clean
    sid = synthetic_session(db)
    db.commit()
    cost = one(db, "SELECT * FROM ah.v_session_cost WHERE session_id = %s", (sid,))
    # The unpriced '<synthetic>' group adds no unpriced call; the priced total is unchanged.
    assert (cost["llm_calls"], cost["synthetic_calls"], cost["unpriced_calls"]) == (2, 3, None)
    assert cost["snapshot_calls"] == 1 and cost["priced_cost_usd"] is not None
    usage = {
        r[0]: r[1:]
        for r in db.execute(
            "SELECT model, llm_calls, synthetic_calls FROM ah.v_daily_usage WHERE agent = 'claude'"
        ).fetchall()
    }
    # The synthetic model keeps its row, with no model calls.
    assert usage == {PRICED: (2, 0), SYN: (0, 3)}
    models = [
        r[0]
        for r in db.execute("SELECT model FROM ah.efficiency_calls(NULL, 'measure-session', '')")
    ]
    assert sorted(models) == [PRICED, PRICED]


def loop(db, *, protocol="v5", mode="run", end=AT + timedelta(hours=2)):
    root = session(db, "measure-root")
    run = db.execute(
        "INSERT INTO ah.loop_run (launch_uid,root_session_id,mode,protocol,report_path,launch_ts,end_ts,end_evidence) "
        "VALUES ('measure:run',%s,%s,%s,%s,%s,%s,'root_last_event') RETURNING id",
        (root, mode, protocol, REPORT, AT, end),
    ).fetchone()[0]
    db.execute(
        "INSERT INTO ah.loops (launch_uid,repo,status,launch_ts,end_ts,observed_at,tasks_admitted,tasks_landed,"
        "tasks_done,parks_total) VALUES ('measure:run','example-org/measure','finished',%s,%s,now(),5,3,3,1)",
        (AT, end),
    )
    return root, run


def test_loop_summary_protocol_counters_and_synthetic_calls(clean):
    db = clean
    root, run = loop(db)
    call(db, root, "root-before", AT - timedelta(minutes=5))
    call(db, root, "root-a", AT + timedelta(minutes=1))
    call(db, root, "root-syn", AT + timedelta(minutes=2), SYN)
    lane = session(db, "measure-lane", loop_id=run)
    db.execute(
        "INSERT INTO ah.lane (loop_run_id,session_id,link_method) VALUES (%s,%s,'lineage')",
        (run, lane),
    )
    call(db, lane, "lane-a", AT + timedelta(minutes=3))
    call(db, lane, "lane-syn", AT + timedelta(minutes=4), SYN)
    rollup(db, lane)
    db.commit()
    s = one(db, "SELECT * FROM ah.v_loop_summary WHERE loop_run_id = %s", (run,))
    assert (s["mode"], s["protocol"]) == ("run", "v5")
    # Root calls inside the window plus the lane whole; the old count was 4.
    assert (s["llm_calls"], s["synthetic_calls"]) == (2, 2) and s["llm_calls"] + s[
        "synthetic_calls"
    ] == 4
    assert (s["tasks_admitted"], s["tasks_landed"], s["tasks_done"], s["parks_total"]) == (
        5,
        3,
        3,
        1,
    )
    lanes = one(db, "SELECT llm_calls, synthetic_calls, model FROM ah.loop_lanes(%s)", (run,))
    assert lanes == {"llm_calls": 1, "synthetic_calls": 1, "model": PRICED}


@pytest.mark.parametrize("protocol", ["v5.5", "v5.6"])
def test_efficiency_loop_map_reads_the_declared_protocol(clean, protocol):
    """The collector treats a failing map query as no map, so run its SQL against the real schema."""
    db = clean
    now = datetime.now(UTC)
    _, run = loop(db, protocol=protocol)
    worker = session(db, "measure-orca", agent="codex", loop_id=run)
    db.execute("UPDATE ah.session SET loop_link_method = 'orca' WHERE id = %s", (worker,))
    db.execute(
        "UPDATE ah.loop_run SET launch_ts = %s, end_ts = NULL, end_evidence = NULL",
        (now - timedelta(hours=1),),
    )
    db.commit()
    rows = db.execute(rules.LOOP_ROOTS_SQL).fetchall()
    members = db.execute(rules.LOOP_MEMBERS_SQL).fetchall()
    loops = rules.LoopMap(rules.build_loop_map(rows, members, now.timestamp()))
    key = rules.loop_session_key("claude", "measure-root", "")
    worker_key = rules.loop_session_key("codex", "measure-orca", "")
    assert loops.protocol(key, now.timestamp()) == protocol
    assert loops.protocol(key, (now - timedelta(hours=2)).timestamp()) is None
    assert loops.label(worker_key, None, now.timestamp()) != rules.LOOP_NONE
    assert loops.orca_root(worker_key) == key


def test_loop_summary_closeout_time_and_active_time(clean):
    db = clean
    root, run = loop(db, protocol=None, mode="v3")
    lane = session(db, "measure-lane", loop_id=run)
    # Active spans: 0:01 to 0:10 (calls 9 minutes apart join), a 30-minute tool call from 0:40 to 1:10
    # with a call at 1:20 joining it, and a lone call at 1:50. Gaps of 30 and 40 minutes are idle; the
    # call before launch and the tool call running past the end are clipped to the window.
    call(db, root, "before", AT - timedelta(minutes=30))
    call(db, root, "a", AT + timedelta(minutes=1))
    call(db, lane, "b", AT + timedelta(minutes=10))
    call(db, root, "syn", AT + timedelta(minutes=25), SYN)
    db.execute(
        "INSERT INTO ah.tool_call (agent,call_uid,session_id,tool_name,started_at,ended_at,source_id,byte_offset) "
        "VALUES ('claude','t1',%s,'Bash',%s,%s,0,0), ('claude','t2',%s,'Bash',%s,%s,0,0)",
        (
            lane,
            AT + timedelta(minutes=40),
            AT + timedelta(minutes=70),
            root,
            AT + timedelta(minutes=110),
            AT + timedelta(hours=3),
        ),
    )
    call(db, lane, "c", AT + timedelta(minutes=80))
    db.execute(
        "INSERT INTO ah.loop_run_metadata (machine,path,kind,sha256,file_mtime) VALUES "
        "('m1',%s,'closeout','a',%s), ('m2',%s,'closeout','a',%s), ('m3',%s,'closeout','b',%s)",
        (
            REPORT,
            AT + timedelta(minutes=95),
            REPORT,
            AT + timedelta(minutes=100),
            REPORT,
            AT - timedelta(days=1),
        ),
    )
    db.commit()
    s = one(db, "SELECT * FROM ah.v_loop_summary WHERE loop_run_id = %s", (run,))
    assert s["protocol"] is None and s["mode"] == "v3"
    assert s["wall_s"] == 7200 and s["end_ts"] == AT + timedelta(hours=2)  # end_ts is unchanged
    # Earliest collected closeout at or after launch; the stale copy from before launch is ignored.
    assert s["closeout_ts"] == AT + timedelta(minutes=95) and s["closeout_wall_s"] == 95 * 60
    # 9 min (0:01 to 0:10) + 40 min (0:40 to 1:20) + 10 min (1:50 to 2:00, the tool clipped at the end).
    assert s["active_s"] == (9 + 40 + 10) * 60
    assert 0 <= s["active_s"] <= s["wall_s"]


def test_squash_merged_pull_request_resolves_to_the_session(clean):
    db = clean
    sid = session(db, "measure-pr", remote="git@github.com:example-org/measure.git")

    def event(uid, op, at, **kw):
        db.execute(
            "INSERT INTO ah.git_event (agent,event_uid,session_id,ts,op,sha_short,pr_number,pr_url,pr_repo,evidence,"
            "source_id,byte_offset) VALUES ('claude',%s,%s,%s,%s,%s,%s,%s,%s,'gitOperation',0,0)",
            (uid, sid, at, op, kw.get("sha"), kw.get("pr"), kw.get("url"), kw.get("repo")),
        )

    def commit(sha, at, subject, lines=(10, 2)):
        db.execute(
            "INSERT INTO ah.git_commit (repo_slug,sha,context,committed_at,subject,insertions,deletions,on_default) "
            "VALUES (%s,%s,'local',%s,%s,%s,%s,true)",
            (REPO, sha, at, subject, *lines),
        )

    # Two branch commits, then PR 42 opened and squash-merged; the branch shas never reach main.
    event("c1", "commit", AT, sha="aaaaaaa1111")
    event("c2", "commit", AT + timedelta(minutes=5), sha="aaaaaaa2222")
    event(
        "p42",
        "pr",
        AT + timedelta(minutes=6),
        pr=42,
        url="https://github.com/example-org/measure/pull/42",
    )
    commit("f" * 40, AT + timedelta(minutes=30), "Add widget (#42)")
    commit(
        "e" * 40, AT + timedelta(minutes=20), "Unrelated change (#421)"
    )  # a longer number is not #42
    # A later commit, PR 43 closed unmerged: no squash commit, so it stays unresolved.
    event("c3", "commit", AT + timedelta(hours=1), sha="bbbbbbb3333")
    event("p43", "pr", AT + timedelta(hours=1, minutes=1), pr=43, repo="example-org/measure")
    # A commit that reached main by its own sha keeps resolving by sha.
    commit("c" * 40, AT + timedelta(hours=2, minutes=1), "Direct (#44)", lines=(1, 1))
    event("c4", "commit", AT + timedelta(hours=2), sha="c" * 12)
    db.commit()
    got = {
        r[0]: r[1:]
        for r in db.execute(
            "SELECT sha_short, resolved, resolved_by, pr_number, sha, lines_changed FROM ah.v_agent_commit_quality "
            "WHERE session_uid = 'measure-pr'"
        ).fetchall()
    }
    assert got == {
        "aaaaaaa1111": (True, "pr_number", 42, "f" * 40, 12),
        "aaaaaaa2222": (True, "pr_number", 42, "f" * 40, 12),
        "bbbbbbb3333": (False, None, None, None, 0),
        "c" * 12: (True, "sha", None, "c" * 40, 2),
    }
    # One row per commit event, none dropped; resolved = by sha + by pr; the squash commit's lines once.
    week = one(
        db,
        "SELECT sum(agent_commits) AS commits, sum(resolved) AS resolved, sum(resolved_by_sha) AS by_sha, "
        "sum(resolved_by_pr) AS by_pr, sum(pr_merge_commits) AS merges, sum(lines_changed) AS lines "
        "FROM ah.v_agent_commit_quality_weekly WHERE repo_slug = %s",
        (REPO,),
    )
    assert week == {"commits": 4, "resolved": 3, "by_sha": 1, "by_pr": 2, "merges": 1, "lines": 14}


def squash_fallback(db, *pull_requests):
    """What one commit resolves to. Each later (action, evidence, repository, number) is a pull request
    event of the same session, a minute apart; every pull request is squash-merged after all of them."""
    sid = session(
        db, "measure-lookup", agent="codex", remote="https://github.com/example-org/measure.git"
    )
    db.execute(
        "INSERT INTO ah.git_event (agent,event_uid,session_id,ts,op,sha_short,evidence,source_id,byte_offset) "
        "VALUES ('codex','lookup-commit',%s,%s,'commit','abababa1111','output_regex',0,0)",
        (sid, AT),
    )
    for n, (action, evidence, repo, number) in enumerate(pull_requests, 1):
        db.execute(
            "INSERT INTO ah.git_event (agent,event_uid,session_id,ts,op,pr_action,evidence,pr_number,pr_url,"
            "source_id,byte_offset) VALUES ('codex',%s,%s,%s,'pr',%s,%s,%s,%s,0,0)",
            (
                f"lookup-{n}",
                sid,
                AT + timedelta(minutes=n),
                action,
                evidence,
                number,
                f"https://{repo}/pull/{number}",
            ),
        )
        db.execute(
            "INSERT INTO ah.git_commit (repo_slug,sha,context,committed_at,subject,on_default) "
            "VALUES (%s,%s,'local',%s,%s,true) ON CONFLICT DO NOTHING",
            (
                repo,
                md5(f"{repo}#{number}".encode()).hexdigest() + "0" * 8,
                AT + timedelta(hours=1, minutes=n),
                f"Synthetic change (#{number})",
            ),
        )
    db.commit()
    return db.execute(
        "SELECT resolved_by, repo_slug, pr_number FROM ah.v_agent_commit_quality "
        "WHERE session_uid = 'measure-lookup'"
    ).fetchall()


# The stored forms of a session's own pull request: a command, the harness's record and its link.
@pytest.mark.parametrize(
    "own", [("create", "output_regex"), ("created", "gitOperation"), (None, "pr_link")]
)
@pytest.mark.parametrize("looked_at", [REPO, OTHER_REPO])
def test_squash_fallback_passes_over_a_pull_request_only_looked_at(clean, looked_at, own):
    got = squash_fallback(clean, ("view", "output_regex", looked_at, 51), (*own, REPO, 52))
    assert got == [("pr_number", REPO, 52)]


def test_squash_fallback_leaves_a_session_with_only_lookups_unresolved(clean):
    # gh pr list, gh api and gh search print pull request URLs too; they are stored with no action.
    got = squash_fallback(
        clean, ("view", "output_regex", REPO, 51), (None, "output_regex", REPO, 52)
    )
    assert got == [(None, REPO, None)]


@pytest.mark.parametrize(
    "remark",
    [("comment", "output_regex"), ("commented", "gitOperation"), ("review", "output_regex")],
)
# The second case is another repository's pull request with the same number as the session's own.
@pytest.mark.parametrize(("repo", "number"), [(REPO, 51), (OTHER_REPO, 52)])
def test_squash_fallback_passes_over_a_pull_request_only_commented_on(clean, repo, number, remark):
    got = squash_fallback(clean, (*remark, repo, number), ("create", "output_regex", REPO, 52))
    assert got == [("pr_number", REPO, 52)]


def test_squash_fallback_leaves_a_session_with_only_comments_unresolved(clean):
    got = squash_fallback(
        clean, ("comment", "output_regex", REPO, 51), ("review", "output_regex", REPO, 52)
    )
    assert got == [(None, REPO, None)]


@pytest.mark.parametrize(
    "own",
    [
        ("create", "output_regex"),
        ("edited", "gitOperation"),
        ("merged", "gitOperation"),
        ("auto-merge-enabled", "gitOperation"),
        ("ready", "gitOperation"),
        (None, "pr_link"),
    ],
)
def test_squash_fallback_counts_a_comment_on_the_sessions_own_pull_request(clean, own):
    # The comment on 51 is nearest the commit; 51's own event is further away than 52's.
    got = squash_fallback(
        clean,
        ("comment", "output_regex", REPO, 51),
        ("create", "output_regex", REPO, 52),
        (*own, REPO, 51),
    )
    assert got == [("pr_number", REPO, 51)]


def test_squash_fallback_reads_a_comment_stored_without_a_url_as_the_session_remote(clean):
    squash_fallback(
        clean,
        ("commented", "gitOperation", REPO, 51),
        ("created", "gitOperation", REPO, 52),
        ("created", "gitOperation", REPO, 51),
    )
    clean.execute("UPDATE ah.git_event SET pr_url = NULL WHERE event_uid = 'lookup-1'")
    clean.commit()
    got = one(
        clean,
        "SELECT resolved_by, repo_slug, pr_number FROM ah.v_agent_commit_quality "
        "WHERE session_uid = 'measure-lookup'",
    )
    assert got == {"resolved_by": "pr_number", "repo_slug": REPO, "pr_number": 51}


def test_squash_fallback_accepts_a_pull_request_outside_the_session_remote(clean):
    got = squash_fallback(clean, ("create", "output_regex", OTHER_REPO, 53))
    assert got == [("pr_number", OTHER_REPO, 53)]


def test_loop_health_root_calls_exclude_synthetic_records(clean):
    db = clean
    root, _run = loop(db)
    call(db, root, "a", AT + timedelta(minutes=1))
    call(db, root, "b", AT + timedelta(minutes=2))
    for i in range(3):
        call(db, root, f"syn-{i}", AT + timedelta(minutes=3 + i), SYN)
    db.commit()
    cur = db.execute(HEALTH_QUERY)
    names = [d.name for d in cur.description]
    rows = [dict(zip(names, r)) for r in cur.fetchall()]
    assert [(r["harness"], r["root_model_calls"]) for r in rows] == [("claude", 2)]


def test_loop_health_window_is_not_ended_by_another_dialects_launch(clean):
    db = clean
    root, _run = loop(db, protocol=None, mode="v3")
    # A run-folder run starting on the same root half an hour in does not end the v3 window.
    db.execute(
        "INSERT INTO ah.loop_run (launch_uid,root_session_id,mode,protocol,launch_ts) VALUES ('measure:folder',%s,'run','v5',%s)",
        (root, AT + timedelta(minutes=30)),
    )
    call(db, root, "early", AT + timedelta(minutes=1))
    call(db, root, "late", AT + timedelta(minutes=60))
    db.commit()
    cur = db.execute(HEALTH_QUERY)
    names = [d.name for d in cur.description]
    assert [dict(zip(names, r))["root_model_calls"] for r in cur.fetchall()] == [2]


def test_squash_resolution_matches_a_mixed_case_stored_slug(clean):
    db = clean
    sid = session(db, "measure-case", remote="https://github.com/Example-Org/Measure.git")
    db.execute(
        "INSERT INTO ah.git_event (agent,event_uid,session_id,ts,op,sha_short,pr_number,pr_url,evidence,source_id,"
        "byte_offset) VALUES ('claude','k1',%s,%s,'commit','ddddddd1111',NULL,NULL,'gitOperation',0,0),"
        "('claude','k2',%s,%s,'pr',NULL,7,'https://github.com/Example-Org/Measure/pull/7','gitOperation',0,0)",
        (sid, AT, sid, AT + timedelta(minutes=1)),
    )
    # The sha path compares lower(repo_slug); the pull request path must too.
    db.execute(
        "INSERT INTO ah.git_commit (repo_slug,sha,context,committed_at,subject,on_default) "
        "VALUES ('github.com/Example-Org/Measure',%s,'local',%s,'Fix (#7)',true)",
        ("d" * 40, AT + timedelta(minutes=9)),
    )
    db.commit()
    got = db.execute(
        "SELECT resolved_by, pr_number, sha FROM ah.v_agent_commit_quality WHERE session_uid = 'measure-case'"
    ).fetchall()
    assert got == [("pr_number", 7, "d" * 40)]


def test_migration_054_requeues_sessions_rolled_up_before_synthetic_calls(clean):
    db = clean
    sid = synthetic_session(db, "measure-stale")
    plain = session(db, "measure-plain")
    call(db, plain, "plain-a", AT)
    # As a catalogue that applied 053 with the old rollup: marks consumed, counts inflated.
    db.execute(
        "INSERT INTO ah.session_rollup (session_id,computed_at,llm_calls) VALUES (%s,now(),5), (%s,now(),1)",
        (sid, plain),
    )
    db.execute("DELETE FROM ah.dirty_session")
    db.execute("DELETE FROM ah.meta WHERE key = 'migration:054_requeue_synthetic_rollups.sql'")
    db.commit()
    load.apply_schema(db, force=True)
    db.commit()
    queued = [r[0] for r in db.execute("SELECT session_id FROM ah.dirty_session ORDER BY 1")]
    assert sid in queued and plain not in queued  # only sessions holding a synthetic record
    rollup(db, sid)
    r = one(
        db, "SELECT llm_calls, synthetic_calls FROM ah.session_rollup WHERE session_id = %s", (sid,)
    )
    assert r == {"llm_calls": 2, "synthetic_calls": 3}


def test_migration_055_drops_code_mode_model_calls_and_keeps_other_synthetic_records(clean):
    db = clean
    sid = session(db, "measure-codemode")
    call(db, sid, "real-a", AT + timedelta(minutes=1))
    call(db, sid, "inner-a", AT + timedelta(minutes=2), SYN, stop="stop_sequence")
    call(db, sid, "inner-b", AT + timedelta(minutes=3), SYN, stop="stop_sequence")
    call(db, sid, "syn-error", AT + timedelta(minutes=4), SYN, api_error=True)
    call(
        db, sid, "syn-notice", AT + timedelta(minutes=5), SYN, stop="stop_sequence"
    )  # no tool call: kept
    for uid, response in (
        ("repl_aaaaaaaa-0000-4000-8000-000000000001", "inner-a"),
        ("repl_aaaaaaaa-0000-4000-8000-000000000002", "inner-b"),
        ("toolu_real_repl", "real-a"),
    ):
        db.execute(
            "INSERT INTO ah.tool_call (agent, call_uid, session_id, response_id, tool_name, started_at, source_id, "
            "byte_offset) VALUES ('claude', %s, %s, %s, 'Read', %s, 0, 0)",
            (uid, sid, response, AT),
        )
    call(
        db, sid, "inner-text", AT + timedelta(minutes=6), SYN, stop="stop_sequence"
    )  # real text: kept
    db.execute(
        "INSERT INTO ah.tool_call (agent, call_uid, session_id, response_id, tool_name, started_at, source_id, "
        "byte_offset) VALUES ('claude', 'repl_aaaaaaaa-0000-4000-8000-000000000003', %s, 'inner-text', 'Read', %s, 0, 0)",
        (sid, AT),
    )
    offset = 77
    db.execute(
        "UPDATE ah.llm_call SET byte_offset = %s WHERE session_id = %s AND response_id = 'inner-text'",
        (offset, sid),
    )
    db.execute(
        "INSERT INTO ah.message (agent, event_uid, session_id, namespace, profile, ts, role, message_class, text, "
        "content_sha256, source_id, byte_offset, byte_length) "
        "VALUES ('claude', 'u-text', %s, 'ns', 'p', %s, 'assistant', 'assistant_text', 'hello', 'x', 0, %s, 1)",
        (sid, AT, offset),
    )
    db.execute("DELETE FROM ah.dirty_session")
    db.execute("DELETE FROM ah.meta WHERE key = 'migration:055_drop_code_mode_model_calls.sql'")
    db.commit()
    load.apply_schema(db, force=True)
    db.commit()
    left = [
        r[0]
        for r in db.execute(
            "SELECT response_id FROM ah.llm_call WHERE session_id = %s ORDER BY ts", (sid,)
        )
    ]
    assert left == ["real-a", "syn-error", "syn-notice", "inner-text"]
    kept = dict(
        db.execute(
            "SELECT call_uid, response_id FROM ah.tool_call WHERE session_id = %s", (sid,)
        ).fetchall()
    )
    assert kept == {
        "repl_aaaaaaaa-0000-4000-8000-000000000001": None,
        "repl_aaaaaaaa-0000-4000-8000-000000000002": None,
        "repl_aaaaaaaa-0000-4000-8000-000000000003": None,
        "toolu_real_repl": "real-a",
    }
    assert [r[0] for r in db.execute("SELECT session_id FROM ah.dirty_session")] == [sid]
    # A second run finds nothing more to do.
    db.execute("DELETE FROM ah.meta WHERE key = 'migration:055_drop_code_mode_model_calls.sql'")
    db.commit()
    load.apply_schema(db, force=True)
    db.commit()
    assert (
        db.execute("SELECT count(*) FROM ah.llm_call WHERE session_id = %s", (sid,)).fetchone()[0]
        == 4
    )


def test_migration_061_reclassifies_auto_mode_unchecked_refusals(clean):
    db = clean
    sid = session(db, "measure-automode")
    unchecked = (
        "This code was NOT run. Auto mode could not check it, because it contains a \\uXXXX escape."
    )
    rows = (
        ("toolu_unchecked", "REPL", unchecked),
        ("toolu_rule", "Bash", "Permission to use Bash has been denied."),
    )
    for uid, tool, text in rows:
        db.execute(
            "INSERT INTO ah.tool_call (agent, call_uid, session_id, tool_name, started_at, outcome, denial_kind, "
            "source_id, byte_offset) VALUES ('claude', %s, %s, %s, %s, 'denied', 'permission-rule', 0, 0)",
            (uid, sid, tool, AT),
        )
        db.execute(
            "INSERT INTO ah.tool_io (agent, io_uid, session_id, namespace, profile, kind, tool_name, call_uid, ts, "
            "output_text, source_id, byte_offset) VALUES ('claude', %s, %s, 'ns', 'p', 'call', %s, %s, %s, %s, 0, 0)",
            (uid, sid, tool, uid, AT, text),
        )
        db.execute(
            "INSERT INTO ah.session_event (agent, event_uid, session_id, ts, kind, value, source_id, byte_offset) "
            "VALUES ('claude', %s, %s, %s, 'denial', 'permission-rule', 0, 0)",
            (uid + ":denial", sid, AT),
        )
    db.execute("DELETE FROM ah.meta WHERE key = 'migration:061_automode_unchecked_denial.sql'")
    db.commit()
    load.apply_schema(db, force=True)
    db.commit()
    kinds = dict(
        db.execute(
            "SELECT call_uid, denial_kind FROM ah.tool_call WHERE session_id = %s", (sid,)
        ).fetchall()
    )
    assert kinds == {"toolu_unchecked": "automode-unchecked", "toolu_rule": "permission-rule"}
    events = dict(
        db.execute(
            "SELECT event_uid, value FROM ah.session_event WHERE session_id = %s AND kind = 'denial'",
            (sid,),
        ).fetchall()
    )
    assert events == {
        "toolu_unchecked:denial": "automode-unchecked",
        "toolu_rule:denial": "permission-rule",
    }

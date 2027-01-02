"""Loop/campaign tagging post-pass.

Runs inside load.post_passes' transaction over the roots of dirty sessions. Launches are found in
the root's operator text (human/queued prompts) with `loop_launch.parse_launch`. The indexer
never reads launch or report files (they may live on another machine), so:
- a bare `launch-*.txt|md` path is retained, and resolved only from a complete successful recorded
  read of that exact file, never the indexer's filesystem;
- exact path-only relaunches and successful final loop-state append invocations can join a root to
  an existing run, but never supply identity or terminal evidence;
- a loop is finished by a wave-notify completion receipt collected into ah.loop_receipt, else
  by the next launch in the same root session; the root session's last event is only a fallback
  timestamp. An exactly attributed valid collected state close can replace that analytical fallback
  and establish lifecycle completion. Transcript text and shell commands are never
  interpreted for completion or identity, with one exception: a quoted heredoc that creates a run
  folder's AUTHORITY.md can start its run when nothing better does (`_open_heredoc_runs`).
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Any, NamedTuple

import psycopg
from psycopg.types.json import Jsonb

from . import _loop_identity_store, loop_identity_run, loop_v3_state, telemetry
from .common import MAX_SHELL_TEXT
from .loop_launch import REPORT_HEADER, identity_fields, parse_launch, report_lane_counts
from .model import CLAUDE_FAMILY

ACTIVATED_AT = "1970-01-01T00:00:00Z"  # launches before this instant are ignored
BARE_LAUNCH = re.compile(r"^`?\s*(\S*launch-[^\s`/]*\.(?:txt|md))\s*`?$")
LANE_LINE = re.compile(r"^\s*Lane:\s*(\S+)", re.MULTILINE)
# A lane-return block opens on a line of its own. Its JSON is decoded, so a fence quoted in a field's
# text (a gate tail) never ends it early; the closing fence may follow the JSON on the same line.
LANE_OPEN = re.compile(r"^ {0,3}```lane-return[ \t]*\r?\n", re.MULTILINE)
LANE_CLOSE = re.compile(r"\s*```")
FENCE_LINE_END = re.compile(r"```[ \t]*\r?$", re.MULTILINE)
UNPARSED = object()
LANE_STATUS_V2 = ("complete", "partial", "blocked", "failed")
LANE_STATUS_V3 = (*LANE_STATUS_V2, "candidate")
# The plain return a lane gives without a fenced block: its first non-empty line, exactly this.
STATUS_LINE = re.compile(r"Status: (complete|partial|blocked|failed)[ \t]*")
CAMPAIGN = re.compile(r"^(?:report|closeout)-(.*?)-(?:loop|wave)\d+\.md$")
# wave-notify completion receipts by kind. `.notified` (no longer written): `sha256:<64 hex> request
# <id>`, or the legacy `request <id>`. `.posted`, written once the receiver accepted the report:
# `sha256:<64 hex> receiver <JSON object>`, always with a digest.
COMPLETION = {
    "notified": re.compile(r"(?:sha256:([0-9a-f]{64}) )?request \S+\n?"),
    "posted": re.compile(r"sha256:([0-9a-f]{64}) receiver \{[^\n]*\}\n?"),
}
# wave-notify start receipt: `<owner>/<repo>#loop<N>#<goal sha256>`.
# The identity a completion receipt's report first line carries (the repo name in it is never used).
HEADER_IDENTITY = re.compile(r"# Loop: [A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)? (loop[0-9]+) · Goal: ([0-9a-f]{64})")
START = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(loop[0-9]+)#([0-9a-f]{64})\n?")
# Evidence values that end a loop. `report_write` only survives on rows tagged before receipts.
START_SKEW = timedelta(seconds=120)  # a start ping may be stamped slightly before its launch message
FINISHED_EVIDENCE = ("completion_receipt", "next_launch", "report_write", "closeout")


def _one_row(cursor: psycopg.Cursor) -> tuple[Any, ...]:
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError("expected a single database row")
    return row


def _no_read(path: Any) -> str:
    raise OSError("the indexer does not read launch files")


def _launch(text: str, cwd: str | None, ts_iso: str) -> dict[str, Any] | None:
    # Handle paths before the shared file-backed parser, so even existence checks cannot consult
    # the indexer's filesystem. Only captured transcript reads resolve their contents below.
    bare = BARE_LAUNCH.match(text.strip())
    if bare:
        path = bare.group(1)
        if not os.path.isabs(path) and cwd:
            path = os.path.normpath(os.path.join(cwd, path))
        # Unread launches default to the v3 terminal path. A complete captured read below can
        # still establish a same-stem v2 report without consulting the indexer's filesystem.
        stem = PurePosixPath(path).stem.removeprefix("launch-")
        report = str(PurePosixPath(path).parent / f"closeout-{stem}.md")
        loop = re.search(r"-(?:loop|wave)(\d+)$", stem)
        return {
            "status": "unresolved_path",
            "launch_path": path,
            "report": report,
            "loop": int(loop.group(1)) if loop else None,
            "mode": "v3",
            "launch_sha256": None,
            "budget": None,
        }
    try:
        found = parse_launch(text, cwd, ts_iso, ACTIVATED_AT, read_file=_no_read)
    except Exception:  # noqa: BLE001 - Untrusted transcript text must never abort loop tagging.
        found = None
    if found:
        found["status"] = "resolved"
    return found


def _report_meta(report: str | None) -> dict[str, Any]:
    if not report:
        return {}
    p = PurePosixPath(report)
    out: dict[str, Any] = {"naming": "wave" if "-wave" in p.name else "loop"}
    if p.parent.name == "codex":
        out["repo_slug"] = p.parent.parent.name
        prefix, replacement = ("closeout-", "charter-") if p.name.startswith("closeout-") else ("report-", "goal-")
        out["goal_path"] = str(p.parent / p.name.replace(prefix, replacement, 1))
    m = CAMPAIGN.match(p.name)
    if m:
        out["campaign_slug"] = m.group(1)
    return out


def enqueue_backfill(conn: psycopg.Connection) -> None:
    """Visit at most 128 retained sessions per refresh, atomically with their projections.

    No schema change is needed: ah.meta already holds transactional projection cursors. Rebuild
    explicitly resets this cursor with the derived session rows.
    """
    # A new evidence policy needs a new bounded historical pass, not a reset of the old cursor.
    key = "loops_links_projection_v3"
    saved = conn.execute("SELECT value FROM ah.meta WHERE key = %s", (key,)).fetchone()
    cursor = saved[0] if saved else "0"
    if cursor == "complete":
        return
    ids = [r[0] for r in conn.execute("SELECT id FROM ah.session WHERE id > %s ORDER BY id LIMIT 128", (int(cursor),))]
    if ids:
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO dirty_now VALUES (%s) ON CONFLICT DO NOTHING", [(sid,) for sid in ids])
    conn.execute(
        "INSERT INTO ah.meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (key, str(ids[-1]) if len(ids) == 128 else "complete"),
    )


def repair_pi_spawns(conn: psycopg.Connection) -> None:
    """Re-project missing foreground paths from retained, exact structured tool results.

    Session content need not be reparsed just to fill this additive metadata. Names and timings
    never choose a child; the same parent/call/index and recorded sessionFile supply its run path.
    """
    from .parse_pi import SESSION_PATH_RE

    # Foreground spawn ids end in :<index>. Background calls can have no path forever.
    # Read only matching calls, then require the exact index, agent and path before writing.
    pending = {
        (parent, uid, agent)
        for parent, uid, agent in conn.execute(
            "SELECT s.parent_session_id, s.spawn_uid, s.requested_type FROM dirty_now d "
            "JOIN ah.subagent_spawn s ON s.parent_session_id = d.session_id "
            "WHERE s.agent = 'pi' AND s.child_task_name IS NULL AND s.requested_type IS NOT NULL "
            "AND s.spawn_uid ~ ':-?[0-9]+$'"
        )
    }
    if not pending:
        return
    calls = {uid.rsplit(":", 1)[0] for _, uid, _ in pending}
    for parent, call, raw in conn.execute(
        "SELECT i.session_id, i.call_uid, i.result_json FROM dirty_now d "
        "JOIN ah.tool_io i ON i.session_id = d.session_id "
        "WHERE i.agent = 'pi' AND i.tool_name = 'subagent' AND i.result_json IS NOT NULL "
        "AND NOT COALESCE(i.output_truncated, false) AND i.call_uid = ANY(%s)",
        (list(calls),),
    ):
        try:
            details = json.loads(raw)
        except ValueError, RecursionError:
            continue
        results = details.get("results") if isinstance(details, dict) else None
        if not isinstance(results, list):
            continue
        for n, result in enumerate(results):
            if not isinstance(result, dict) or not isinstance(result.get("sessionFile"), str):
                continue
            path = SESSION_PATH_RE.search(result["sessionFile"])
            index = result.get("index")
            uid = f"{call}:{index if type(index) is int else n}"
            agent = result.get("agent")
            if path and isinstance(agent, str) and (parent, uid, agent) in pending:
                conn.execute(
                    "UPDATE ah.subagent_spawn SET child_task_name = %s WHERE agent = 'pi' "
                    "AND parent_session_id = %s AND spawn_uid = %s AND requested_type = %s "
                    "AND child_task_name IS NULL",
                    (
                        "/".join(p for p in path.groups() if p),
                        parent,
                        uid,
                        agent,
                    ),
                )


def _captured_launch(
    conn: psycopg.Connection, root_id: int, hit: dict[str, Any], start: Any, following: Any = None
) -> str | None:
    """Complete successful structured reads of the exact launch file, never local file I/O.

    Partial, failed and truncated reads do not resolve a path. Conflicting observed contents remain
    unknown. A captured launch must name the same-stem closeout or legacy report target.
    """
    path = hit.get("launch_path")
    if not path:
        return None
    from .parse_pi import source_output_truncated

    cwd = _one_row(conn.execute("SELECT cwd FROM ah.session WHERE id = %s", (root_id,)))[0]
    texts = set()
    for raw, output, result in conn.execute(
        "SELECT i.input_text, i.output_text, i.result_json FROM ah.tool_io i JOIN ah.tool_call t "
        "ON t.agent = i.agent AND t.call_uid = i.call_uid "
        "WHERE i.session_id = %s AND lower(i.tool_name) = 'read' "
        "AND t.outcome = 'ok' AND t.ended_at IS NOT NULL "
        "AND NOT COALESCE(i.input_truncated, false) AND NOT COALESCE(i.output_truncated, false) "
        "AND i.ts >= %s AND (%s::timestamptz IS NULL OR i.ts < %s)",
        (root_id, start, following, following),
    ):
        try:
            args = json.loads(raw or "")
            details = json.loads(result) if result else None
        except ValueError, RecursionError:
            continue
        if source_output_truncated("read", output, details):
            continue
        recorded_path = args.get("path", args.get("file_path")) if isinstance(args, dict) else None
        if not isinstance(recorded_path, str) or os.path.normpath(os.path.join(cwd or "", recorded_path)) != path:
            continue
        if args.get("offset") not in (None, 1) or args.get("limit") is not None:
            continue
        if output:
            texts.add(output)
    if len(texts) != 1:
        return None
    text = next(iter(texts))
    parsed = _launch(text, str(PurePosixPath(path).parent.parent), start.isoformat())
    expected = {hit.get("report")}
    terminal = PurePosixPath(hit["report"])
    if terminal.name.startswith("closeout-"):
        expected.add(str(terminal.with_name(terminal.name.replace("closeout-", "report-", 1))))
    return text if parsed and parsed.get("report") in expected and parsed["status"] == "resolved" else None


def _resume_targets(conn: psycopg.Connection, root_id: int, cwd: str | None) -> set[str]:
    """Exact path-only first prompts and successful loop-state append invocations.

    Command text is linkage evidence only. It never supplies identity or a terminal outcome.
    Do not interpret shell expansions, quoted text printed by echo, pipelines or substitutions.
    """
    observations: list[set[str]] = []

    def terminal_paths(path: PurePosixPath, prefix: str) -> set[str]:
        stem = path.stem.removeprefix(prefix + "-")
        # Charter/goal are version-specific; launch/state names alone are ambiguous. Existing
        # catalogue rows, not a date or a preference for one version, resolve those alternatives.
        versions = ("closeout",) if prefix == "charter" else ("report",) if prefix == "goal" else ("report", "closeout")
        return {str(path.with_name(f"{version}-{stem}.md")) for version in versions}

    first = conn.execute(
        "SELECT text FROM ah.message WHERE session_id = %s "
        "AND message_class IN ('human_prompt', 'queued_prompt') ORDER BY ts, id LIMIT 1",
        (root_id,),
    ).fetchone()
    if first:
        path = first[0].strip().strip("`")
        if re.fullmatch(r"\S*/(?:launch|goal|charter)-[^/\s]+\.(?:txt|md)", path):
            path = os.path.normpath(os.path.join(cwd or "", path))
            p = PurePosixPath(path)
            if p.parent.name == "codex":
                observations.append(terminal_paths(p, p.name.split("-", 1)[0]))
    for raw in conn.execute(
        "SELECT i.input_text FROM ah.tool_io i JOIN ah.tool_call t "
        "ON t.agent = i.agent AND t.call_uid = i.call_uid "
        "WHERE i.session_id = %s AND lower(i.tool_name) = 'bash' AND t.outcome = 'ok' "
        "AND t.ended_at IS NOT NULL AND NOT COALESCE(i.input_truncated, false) "
        "AND position('loop-state' in i.input_text) > 0",
        (root_id,),
    ):
        try:
            args = json.loads(raw[0] or "")
            command = args.get("command") if isinstance(args, dict) else None
            if (not isinstance(command, str) or "loop-state" not in command or len(command) > MAX_SHELL_TEXT
                    or any(c in command for c in ("$", "`", "|", "&", "(", ")", "<", ">"))):
                continue
            lexer = shlex.shlex(command.replace("\n", "\n;"), posix=True, punctuation_chars=";")
            lexer.whitespace += "\n"
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError, RecursionError:
            continue
        for i in range(len(tokens) - 2):
            if i and tokens[i - 1] != ";":
                continue
            if PurePosixPath(tokens[i]).name != "loop-state" or tokens[i + 1] != "append":
                continue
            # Whole-command success proves only the final simple invocation, not an earlier
            # failure hidden by a later semicolon command.
            if ";" in tokens[i + 3 :]:
                continue
            recorded_path = tokens[i + 2]
            if any(c in recorded_path for c in "~*?[]"):
                continue
            # A preceding command can change the effective directory. Do not reconstruct shell
            # state from text or resolve a relative final append against the session's old cwd.
            if not os.path.isabs(recorded_path) and (i != 0 or not cwd or not os.path.isabs(cwd)):
                continue
            path = os.path.normpath(os.path.join(cwd or "", recorded_path))
            p = PurePosixPath(path)
            if p.parent.name == "codex" and re.fullmatch(r"state-.+-(?:loop|wave)\d+\.jsonl", p.name):
                observations.append(terminal_paths(p, "state"))
    # All exact observations must agree; a later append cannot override a contradictory prompt.
    return set.intersection(*observations) if observations else set()


def _link_relaunch(conn: psycopg.Connection, root_id: int, evidence: dict[int, set[str]]) -> bool:
    """Link a root that continues one existing run. `evidence` keeps each root's targets for the pass."""
    root = conn.execute(
        "SELECT cwd, first_event_at, session_uid, is_subagent FROM ah.session WHERE id = %s",
        (root_id,),
    ).fetchone()
    if not root or root[3]:
        return False
    cwd, first_at, uid, _ = root
    if (
        first_at is None
        or conn.execute(
            "SELECT 1 FROM ah.loop_run WHERE root_session_id = %s LIMIT 1",
            (root_id,),
        ).fetchone()
    ):
        return False
    if root_id not in evidence:
        # An explicit new root launch is not a continuation merely because it uses the same state log.
        prompts = conn.execute(
            "SELECT text FROM ah.message WHERE session_id = %s AND message_class IN ('human_prompt','queued_prompt')",
            (root_id,),
        )
        launched = any(
            _launch(text, cwd, first_at.isoformat()) and not BARE_LAUNCH.match(text.strip()) for (text,) in prompts
        )
        evidence[root_id] = set() if launched else _resume_targets(conn, root_id, cwd)
    targets = evidence[root_id]
    if not targets:
        return False
    matches = conn.execute(
        "SELECT id, root_session_id, launch_ts FROM ah.loop_run "
        "WHERE report_path = ANY(%s) AND root_session_id <> %s AND launch_ts <= %s",
        (sorted(targets), root_id, first_at),
    ).fetchall()
    if len(matches) != 1:
        return False
    loop_id, owner, start = matches[0]
    conn.execute(
        "UPDATE ah.session SET loop_run_id = %s, root_session_id = %s, loop_link_method = 'relaunch' "
        "WHERE id = %s AND (loop_run_id IS NULL OR loop_run_id = %s)",
        (loop_id, owner, root_id, loop_id),
    )
    conn.execute(
        "UPDATE ah.session SET root_session_id = %s WHERE agent = 'pi' AND root_session_uid = %s AND id <> %s",
        (owner, uid, root_id),
    )
    _tag_tree(conn, loop_id, owner, start, None)
    return True


def retract_unproven_relaunches(conn: psycopg.Connection) -> None:
    """Remove only retained relaunch memberships contradicted by the current evidence policy.

    The bounded historical cursor makes these roots dirty. Their exact pi root uid identifies
    descendants that inherited the same false membership; unrelated lanes and content are untouched.
    Re-enqueue the former owner so progress and lifecycle no longer attribute the rejected root.
    """
    candidates = conn.execute(
        "SELECT s.id, s.cwd, s.session_uid, s.loop_run_id, l.root_session_id, l.report_path, s.first_event_at "
        "FROM dirty_now d JOIN ah.session s ON s.id = d.session_id "
        "JOIN ah.loop_run l ON l.id = s.loop_run_id WHERE s.loop_link_method = 'relaunch'",
    ).fetchall()
    for sid, cwd, uid, loop_id, owner, report, started in candidates:
        targets = _resume_targets(conn, sid, cwd)
        matches = conn.execute(
            "SELECT id FROM ah.loop_run WHERE report_path = ANY(%s) AND root_session_id <> %s AND launch_ts <= %s",
            (sorted(targets), sid, started),
        ).fetchall()
        if report in targets and matches == [(loop_id,)]:
            continue
        descendants = [
            r[0]
            for r in conn.execute(
                "UPDATE ah.session SET root_session_id = %s, loop_run_id = NULL, loop_link_method = NULL "
                "WHERE agent = 'pi' AND root_session_uid = %s AND root_session_id = %s "
                "AND loop_run_id = %s AND id <> %s RETURNING id",
                (sid, uid, owner, loop_id, sid),
            )
        ]
        if descendants:
            conn.execute("DELETE FROM ah.lane WHERE loop_run_id = %s AND session_id = ANY(%s)", (loop_id, descendants))
            conn.execute("INSERT INTO dirty_now SELECT unnest(%s::bigint[]) ON CONFLICT DO NOTHING", (descendants,))
        conn.execute(
            "UPDATE ah.session SET root_session_id = id, loop_run_id = NULL, loop_link_method = NULL WHERE id = %s",
            (sid,),
        )
        conn.execute("INSERT INTO dirty_now VALUES (%s) ON CONFLICT DO NOTHING", (owner,))


def run(conn: psycopg.Connection) -> dict[str, int]:
    roots = [
        r[0]
        for r in conn.execute(
            "WITH roots AS (SELECT DISTINCT COALESCE(s.root_session_id, s.id) AS id FROM dirty_now d "
            "JOIN ah.session s ON s.id = d.session_id) "
            "SELECT r.id FROM roots r JOIN ah.session s ON s.id = r.id "
            "ORDER BY s.first_event_at NULLS LAST, r.id"
        )
    ]
    found = 0
    evidence: dict[int, set[str]] = {}
    for root_id in roots:
        if not _link_relaunch(conn, root_id, evidence):
            found += _tag_root(conn, root_id)
    # A root and its continuation may arrive together with either source order.
    for root_id in roots:
        _link_relaunch(conn, root_id, evidence)
    # The written run of the same root was tagged while its sessions still belonged to the withdrawn one.
    # A heredoc run gives way the same way, then the handover rules see the ones that remain.
    withdrawn = _retract_prepared_runs(conn) + _open_heredoc_runs(conn, roots)
    for root_id in dict.fromkeys(withdrawn):
        _tag_root(conn, root_id)
    _bind_run_executors(conn, roots)
    found += _tag_prepared_runs(conn, roots)
    if withdrawn := _settle_heredoc_runs(conn, roots):
        for root_id in withdrawn:
            _tag_root(conn, root_id)
        _tag_prepared_runs(conn, withdrawn)
    found += _tag_batches(conn, roots)
    return {"loop_roots": len(roots), "launches": found}


def refresh_live(conn: psycopg.Connection, previous_loops: Sequence[str] = ()) -> dict[str, int]:
    """Refresh lifecycle state even without dirty transcripts (silence ages on every pass).

    A completion receipt or replacement launch is terminal evidence. Otherwise, root activity
    within 24 hours is evidence of running, not proof of a live process. A silent root is stale and
    may resume. Do not reuse loop_run's fallback end timestamp as evidence of completion.
    """
    from .loop_identity_v3 import projections

    with telemetry.operation("postpass.loops_refresh_live"):
        with telemetry.operation("postpass.loops_v3_projections"):
            v3_projected = projections(conn)
            finished = _refresh_completion_receipts(conn, v3_projected)
            retracted_survivors = _retract_authority_rewrites(conn)
            retracted_uids = [row[0] for row in retracted_survivors]
        with telemetry.operation("postpass.loops_run_projections"):
            # Run-folder runs are finished by their own closeout before lifecycle status.
            run_projected = loop_identity_run.projections(conn, also=retracted_uids)
            loop_identity_run.refresh_completion(conn, run_projected)
            executors = _refresh_executor_runs(conn, run_projected)
            planner_runs = _refresh_planner_runs(conn, run_projected, set(executors))
            retagged = set(executors) | set(planner_runs)
            for uid, loop_id, root_id, launch_ts in retracted_survivors:
                if uid not in retagged:
                    value = run_projected.get(uid)
                    _tag_tree(
                        conn,
                        loop_id,
                        root_id,
                        launch_ts,
                        (value.end or value.following) if value else None,
                    )
            detached = _retract_late_orca_lanes(conn, list(run_projected))
        with telemetry.operation("postpass.loops_lifecycle"):
            result = conn.execute("""
                INSERT INTO ah.loops (launch_uid, status, launch_ts, end_ts, observed_at)
                SELECT l.launch_uid,
                       CASE WHEN l.end_evidence IN ('completion_receipt', 'next_launch', 'report_write', 'closeout')
                            AND l.end_ts IS NOT NULL
                            THEN 'finished'
                            WHEN greatest(s.last_event_at, l.launch_ts) >= now() - interval '24 hours'
                            THEN 'running' ELSE 'stale' END,
                       l.launch_ts,
                       CASE WHEN l.end_evidence IN ('completion_receipt', 'next_launch', 'report_write', 'closeout')
                            AND l.end_ts IS NOT NULL
                            THEN l.end_ts
                            WHEN greatest(s.last_event_at, l.launch_ts) >= now() - interval '24 hours'
                            THEN NULL ELSE greatest(s.last_event_at, l.launch_ts) END,
                       now()
                FROM ah.loop_run l LEFT JOIN LATERAL (
                    SELECT max(last_event_at) AS last_event_at FROM ah.session
                    WHERE id = l.root_session_id OR (loop_run_id = l.id AND loop_link_method = 'relaunch')
                ) s ON true
                WHERE l.launch_ts IS NOT NULL
                ON CONFLICT (launch_uid) DO UPDATE SET status = EXCLUDED.status,
                    launch_ts = EXCLUDED.launch_ts, end_ts = EXCLUDED.end_ts,
                    observed_at = EXCLUDED.observed_at
            """)
            count = result.rowcount
            from .loop_v3_status import refresh as refresh_status

            refresh_status(conn)
        with telemetry.operation("postpass.loops_identity"):
            _refresh_identity(conn, finished, v3_projected)
            loop_identity_run.refresh_identity(conn, run_projected)
            loop_identity_run.refresh_protocol(conn)
            conn.execute("""
                UPDATE ah.loops live SET loop=split_part(l.goal_path, '/', -2)
                FROM ah.loop_run l WHERE l.mode='batch' AND l.launch_uid=live.launch_uid
                AND live.loop IS DISTINCT FROM split_part(l.goal_path, '/', -2)
            """)
            _loop_identity_store.refresh_repo_fallback(conn)
        with telemetry.operation("postpass.loops_progress"):
            lane_returns = _refresh_lane_returns(conn)
            _refresh_progress(
                conn, list(previous_loops) + executors + planner_runs + detached + retracted_uids + lane_returns
            )
        with telemetry.operation("postpass.loops_state_counts"):
            _refresh_state_counts(conn)
            conn.execute(
                "UPDATE ah.loops SET waiting_until=NULL WHERE status='finished' AND waiting_until IS NOT NULL"
            )
        return {"live_loops": count}


COMPLETION_SQL = """
    WITH cand AS (
        SELECT l.id, l.launch_uid, l.root_session_id, l.loop_number, l.naming, l.launch_ts, l.report_path
        FROM ah.loop_run l
        WHERE l.launch_ts IS NOT NULL AND l.report_path IS NOT NULL
          AND {scope}
          AND EXISTS (SELECT 1 FROM ah.loop_receipt r
                      WHERE r.kind IN ('notified', 'posted') AND r.path = l.report_path)
    ), windows AS (
        SELECT s.launch_uid,
               lead(s.launch_ts) OVER (PARTITION BY s.report_path ORDER BY s.launch_ts, s.launch_uid) AS following,
               count(*) OVER (PARTITION BY s.report_path, s.launch_ts) > 1 AS tied
        FROM ah.loop_run s
        WHERE s.launch_ts IS NOT NULL AND s.report_path IN (SELECT report_path FROM cand)
    )
    SELECT c.launch_uid, c.loop_number, c.naming, r.kind, r.receipt_mtime, r.content,
           r.target_exists, r.target_sha256, r.target_line1, r.repo_origin
    FROM cand c
    JOIN windows w USING (launch_uid)
    JOIN ah.loop_receipt r ON r.kind IN ('notified', 'posted') AND r.path = c.report_path
    WHERE NOT w.tied
      AND r.receipt_mtime >= c.launch_ts
      AND (w.following IS NULL OR r.receipt_mtime < w.following)
      AND NOT EXISTS (
          SELECT 1 FROM ah.session s
          WHERE s.id <> c.root_session_id
            AND (s.root_session_id = c.root_session_id OR s.loop_run_id = c.id)
            AND s.loop_link_method IS DISTINCT FROM 'relaunch'
            AND s.first_event_at >= c.launch_ts
            AND (w.following IS NULL OR s.first_event_at < w.following)
            AND s.first_event_at > r.receipt_mtime)
"""


def _valid_completions(conn: psycopg.Connection, uid: str | None = None) -> dict[str, list[tuple]]:
    """Valid completion receipts as {launch_uid: [(mtime, repo_origin, target_line1, has_digest)]}.

    Without `uid`, only launches not already finished; with it, that one launch whatever its state.
    A receipt is valid when it names the launch's exact report path inside the launch's window (at or
    after launch, before the next launch of that report path, no lane of the loop starting after
    it) and, when it carries a digest, the collected report exists, matches it, and its first line
    names the launch's loop number. A legacy `notified` receipt is valid on the exact path alone; a
    `posted` receipt always carries a digest and is checked the same way as a digest `notified` one.
    """
    if uid is None:
        scope, params = (
            (
                "l.mode IS DISTINCT FROM 'v3' AND l.mode IS DISTINCT FROM 'run' "
                "AND NOT COALESCE(l.end_evidence = ANY(%s), false)"
            ),
            (list(FINISHED_EVIDENCE),),
        )
    else:
        scope, params = "l.mode IS DISTINCT FROM 'v3' AND l.mode IS DISTINCT FROM 'run' AND l.launch_uid = %s", (uid,)
    found: dict[str, list[tuple]] = {}
    for row in conn.execute(COMPLETION_SQL.format(scope=scope), params):
        uid_, number, naming, kind, when, content, exists, digest, line1, origin = row
        match = COMPLETION[kind].fullmatch(content)
        if not match:
            continue
        if match[1]:
            # A digest receipt vouches for a report it can be checked against.
            if not exists:
                continue
            head = REPORT_HEADER.fullmatch(line1 or "")
            if match[1] != digest or not head or head[1] != naming or int(head[2]) != number:
                continue
        found.setdefault(uid_, []).append((when, origin, line1, bool(match[1])))
    return found


def _refresh_completion_receipts(conn: psycopg.Connection, v3_projected: dict[str, Any] | None = None) -> list[str]:
    """Finish unfinished launches that have a valid wave-notify completion receipt.

    See `_valid_completions` for validity. The earliest valid mtime across machines is the end.
    Only launches with a receipt are read, and nothing here reads transcript or command text.
    Returns the launches finished by this call.
    """
    ends = {uid: min(r[0] for r in receipts) for uid, receipts in _valid_completions(conn).items()}
    if ends:
        with conn.cursor() as cur:
            cur.executemany(
                "UPDATE ah.loop_run SET end_ts = %s, end_evidence = 'completion_receipt' WHERE launch_uid = %s "
                "AND (end_ts, end_evidence) IS DISTINCT FROM (%s::timestamptz, 'completion_receipt')",
                [(when, uid, when) for uid, when in ends.items()],
            )
    from .loop_identity_v3 import refresh_completion

    return list(ends) + refresh_completion(conn, v3_projected)


UNKNOWN = {"repo": None, "loop": None, "goal_sha256": None}

def _start_identity(
    conn: psycopg.Connection, goal_path: str | None, label: str | None, launch_ts: Any
) -> tuple[str, dict[str, Any] | None]:
    """The identity a wave-notify start receipt for the exact goal path carries.

    Returns ("none", None) when no receipt applies, ("unknown", None) when receipts apply but
    cannot be trusted, else ("ok", identity).

    The receipt row is keyed by goal path, so a relaunch overwrites it. A receipt therefore belongs
    to a launch only when its mtime is within START_SKEW before that launch and before the next
    launch of the same goal path; outside that window it is not evidence about this launch. A
    receipt inside the window of more than one launch cannot be attributed (unknown). A receipt
    naming another loop is ignored. Every remaining receipt, on every machine, must parse, name the
    repository its own checkout's origin names (case-insensitively) and agree with the others.
    """
    if not goal_path or launch_ts is None:
        return "none", None
    receipts = conn.execute(
        "SELECT content, repo_origin, receipt_mtime FROM ah.loop_receipt "
        "WHERE kind = 'started' AND path = %s ORDER BY machine",
        (goal_path,),
    ).fetchall()
    if not receipts:
        return "none", None
    launches = sorted(
        r[0]
        for r in conn.execute(
            "SELECT launch_ts FROM ah.loop_run WHERE goal_path = %s AND launch_ts IS NOT NULL", (goal_path,)
        )
    )

    def inside(when: Any, start: Any) -> bool:
        later = [t for t in launches if t > start]
        return start - START_SKEW <= when and (not later or when < later[0])

    applicable = []
    for content, origin, when in receipts:
        if not inside(when, launch_ts):
            continue
        if sum(inside(when, t) for t in launches) > 1:
            return "unknown", None
        match = START.fullmatch(content)
        if match and label is not None and match[2] != label:
            continue
        if not match or label is None or not origin or match[1].lower() != origin.lower():
            return "unknown", None
        applicable.append(match.groups())
    if not applicable:
        return "none", None
    if len({(repo.lower(), loop, digest) for repo, loop, digest in applicable}) != 1:
        return "unknown", None
    repo, loop, digest = applicable[0]
    return "ok", {"repo": repo, "loop": loop, "goal_sha256": digest}


def _completion_identity(conn: psycopg.Connection, uid: str, label: str | None) -> tuple[str, dict[str, Any] | None]:
    """The identity a finished launch's valid completion receipts carry, same return shape.

    Only a launch finished by a receipt qualifies; a running loop has none. repo is the receipt's
    checkout origin, never the name in the report header. loop and goal digest come from the
    receipt's report first line, which must name the launch's own loop label. Only a digest receipt
    binds that line to the posted or notified bytes; a legacy receipt, or one without an origin or a usable
    header, or naming another loop, contributes nothing. Valid receipts that
    disagree with one another make the result unknown.
    """
    evidence = conn.execute("SELECT end_evidence FROM ah.loop_run WHERE launch_uid = %s", (uid,)).fetchone()
    if not evidence or evidence[0] != "completion_receipt" or label is None:
        return "none", None
    seen = set()
    for _, origin, line1, has_digest in _valid_completions(conn, uid).get(uid, []):
        match = HEADER_IDENTITY.fullmatch(line1 or "")
        if not has_digest or not match or match[1] != label or not origin:
            continue
        seen.add((origin.lower(), match[1], match[2]))
    if not seen:
        return "none", None
    if len(seen) != 1:
        return "unknown", None
    ((origin, loop, digest),) = seen
    return "ok", {"repo": origin, "loop": loop, "goal_sha256": digest}


def _receipt_identity(
    conn: psycopg.Connection, uid: str, goal_path: str | None, label: str | None, fields: dict[str, Any], launch_ts: Any
) -> dict[str, Any]:
    """Overlay receipt identity on what the launch and report recorded.

    A valid start-receipt identity wins over the completion receipt's; if both exist and disagree on
    any field the result is all NULL. Neither contradicts identity already recorded: that is NULL
    too. No applicable receipt leaves `fields` untouched.
    """
    start, started_id = _start_identity(conn, goal_path, label, launch_ts)
    if start == "unknown":
        return dict(UNKNOWN)
    done, done_id = _completion_identity(conn, uid, label)
    if done == "unknown":
        return dict(UNKNOWN)
    if (
        started_id
        and done_id
        and (
            started_id["repo"].lower() != done_id["repo"].lower()
            or started_id["loop"] != done_id["loop"]
            or started_id["goal_sha256"] != done_id["goal_sha256"]
        )
    ):
        return dict(UNKNOWN)
    found = started_id or done_id
    if not found:
        return fields
    if (fields["repo"] and fields["repo"].lower() != found["repo"].lower()) or (
        fields["goal_sha256"] and fields["goal_sha256"] != found["goal_sha256"]
    ):
        return dict(UNKNOWN)
    return found


def _refresh_identity(
    conn: psycopg.Connection, finished: Sequence[str] = (), v3_projected: dict[str, Any] | None = None
) -> None:
    """Re-project exact identity on every pass, including previously indexed launches.

    Only recorded metadata is authoritative: never read the current checkout or goal/report files.
    Report contents come from completed successful structured writes of the exact report path.
    Shell command strings are not interpreted. Keep this independent of terminal-evidence tagging.
    """
    initial = _one_row(
        conn.execute(
            "SELECT (SELECT count(*) FROM ah.meta WHERE key IN "
            "('loops_identity_projection_v1', 'loops_lanes_projection_v1')) < 2"
        )
    )[0]
    # Start receipts first seen since the last pass re-project their launch even when it is finished.
    mark = conn.execute("SELECT value FROM ah.meta WHERE key = 'loops_receipt_identity_seen'").fetchone()
    newest = _one_row(conn.execute("SELECT max(seen_at) FROM ah.loop_receipt WHERE kind = 'started'"))[0]
    rows = conn.execute(
        """
        WITH ordered_launches AS (
            SELECT l.launch_uid, l.root_session_id, l.mode,
                   CASE WHEN l.naming = 'loop' THEN l.loop_number END AS number,
                   l.goal_path, l.report_path, l.launch_ts, m.text,
                   lead(l.launch_ts) OVER (
                       PARTITION BY l.root_session_id ORDER BY l.launch_ts, m.id
                   ) AS following,
                   bool_and(COALESCE(m.ts = l.launch_ts, false)) OVER (
                       PARTITION BY l.root_session_id
                   ) AS window_known,
                   count(*) OVER (PARTITION BY l.root_session_id, l.launch_ts) > 1 AS tied_start
            FROM ah.loop_run l JOIN ah.session s ON s.id = l.root_session_id
            LEFT JOIN ah.message m ON m.session_id = s.id
                AND l.launch_uid = s.agent || '/' || s.session_uid || '/' || s.agent_id || ':' || m.event_uid
            WHERE l.launch_ts IS NOT NULL AND l.mode IS DISTINCT FROM 'run' AND l.mode IS DISTINCT FROM 'batch'
        )
        SELECT l.launch_uid, l.root_session_id, l.number, l.goal_path, l.report_path,
               l.launch_ts, l.text, l.following, l.window_known, l.tied_start
        FROM ordered_launches l JOIN ah.loops live ON live.launch_uid = l.launch_uid
        WHERE l.mode IS DISTINCT FROM 'v3' AND l.mode IS DISTINCT FROM 'run' AND (%s OR live.status IN ('running', 'waiting', 'paused') OR EXISTS (
            SELECT 1 FROM dirty_now d JOIN ah.session changed ON changed.id = d.session_id
            WHERE COALESCE(changed.root_session_id, changed.id) = l.root_session_id
        ) OR EXISTS (
            SELECT 1 FROM ah.loop_receipt r WHERE r.kind = 'started' AND r.path = l.goal_path
              AND r.seen_at >= %s::timestamptz - interval '2 hours'
        ) OR l.launch_uid = ANY(%s))
    """,
        (initial, mark[0] if mark else "-infinity", list(finished)),
    ).fetchall()
    for uid, root, number, goal_path, report_path, started, launch_text, following, window_known, tied_start in rows:
        fields = identity_fields(launch_text or "", number, goal_path)
        lane_counts = None  # no captured report yet
        # Match _tag_root's (ts, id) order before filtering refresh candidates. Missing
        # launch messages make report ownership uncertain, not permission to guess it.
        if report_path and window_known:
            for tool, raw in conn.execute(
                """
                SELECT i.tool_name, i.input_text FROM ah.tool_io i
                JOIN ah.tool_call t ON t.agent = i.agent AND t.call_uid = i.call_uid
                JOIN ah.session s ON s.id = i.session_id
                WHERE (s.id = %s OR s.root_session_id = %s) AND i.ts >= %s
                  AND (NOT %s OR i.ts > %s)
                  AND (%s::timestamptz IS NULL OR i.ts < %s)
                  AND t.outcome = 'ok' AND t.ended_at IS NOT NULL
                  AND lower(i.tool_name) ~ '(^|[.])write$'
                  AND NOT COALESCE(i.input_truncated, false)
                ORDER BY i.ts, i.id
            """,
                (root, root, started, tied_start, started, following, following),
            ):
                # Tool IO ids and message ids have no shared ordering. A write at a
                # tied launch timestamp may precede the final launch; ignore it.
                if (tool or "").rsplit(".", 1)[-1].lower() != "write":
                    continue
                try:
                    args = json.loads(raw or "")
                except ValueError, RecursionError:
                    continue
                if not isinstance(args, dict):
                    continue
                path = args.get("file_path", args.get("path"))
                content = args.get("content")
                if path == report_path and isinstance(content, str) and content.startswith("# Loop: "):
                    # Latest observed report identity supersedes launch metadata, including null
                    # for a conflicting Data block or a legacy basename without an owner.
                    fields = identity_fields(content, number, report=True)
                    lane_counts = report_lane_counts(content) or (None, None)
        fields = _receipt_identity(
            conn, uid, goal_path, f"loop{number}" if number is not None else None, fields, started
        )
        _loop_identity_store.write_identity(
            conn, uid, repo=fields["repo"], loop=fields["loop"], goal_sha256=fields["goal_sha256"]
        )
        if lane_counts is not None:  # the latest captured report's Data, NULL when it has no exact count
            conn.execute(
                "UPDATE ah.loops SET lanes_reported = %s WHERE launch_uid = %s AND lanes_reported IS DISTINCT FROM %s",
                (lane_counts[1], uid, lane_counts[1]),
            )
    if initial:
        conn.execute(
            "INSERT INTO ah.meta (key, value) VALUES ('loops_identity_projection_v1', '1'), "
            "('loops_lanes_projection_v1', '1') ON CONFLICT (key) DO NOTHING"
        )
    if newest is not None:
        conn.execute(
            "INSERT INTO ah.meta (key, value) VALUES ('loops_receipt_identity_seen', %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (newest.isoformat(),),
        )
    from .loop_identity_v3 import refresh_identity

    refresh_identity(conn, v3_projected)


PROGRESS_SELECTION_SQL = """
    WITH changed AS MATERIALIZED (
        SELECT s.id, s.root_session_id, s.loop_run_id
        FROM dirty_now d CROSS JOIN LATERAL (
            SELECT id, root_session_id, loop_run_id FROM ah.session WHERE id = d.session_id OFFSET 0
        ) s
    ), dirty_owners AS (
        SELECT owned.launch_uid FROM changed c CROSS JOIN LATERAL (
            SELECT launch_uid FROM ah.loop_run
            WHERE root_session_id = COALESCE(c.root_session_id, c.id) OFFSET 0
        ) owned
        UNION
        SELECT owned.launch_uid FROM changed c CROSS JOIN LATERAL (
            SELECT launch_uid FROM ah.loop_run WHERE id = c.loop_run_id OFFSET 0
        ) owned
        UNION
        SELECT owned.launch_uid FROM changed c CROSS JOIN LATERAL (
            SELECT l.launch_uid FROM ah.session parent JOIN ah.loop_run l ON l.id = parent.loop_run_id
            WHERE parent.id = c.root_session_id OFFSET 0
        ) owned
    )
    SELECT launch_uid FROM ah.loops WHERE status IN ('running', 'waiting', 'paused')
    UNION
    SELECT launch_uid FROM dirty_owners
"""


def _refresh_progress(conn: psycopg.Connection, also: Sequence[str] = ()) -> None:
    """Refresh active/dirty loops plus at most 128 historical rows per transaction.

    The cursor is transactional with the projection. Existing catalogues therefore backfill on
    scheduled passes without rebuild, but never repeatedly aggregate all historical transcripts.
    Root calls use the launch window; linked lane sessions contribute whole, as v_loop_summary does.
    Unlike that view's display defaults, unknown totals remain null and costs must be fully priced.
    """
    key = "loops_progress_projection_v1"
    saved = conn.execute("SELECT value FROM ah.meta WHERE key = %s", (key,)).fetchone()
    cursor = saved[0] if saved else ""
    historical = []
    if cursor != "complete":
        historical = [
            r[0]
            for r in conn.execute(
                "SELECT launch_uid FROM ah.loops WHERE launch_uid > %s ORDER BY launch_uid LIMIT 128",
                (cursor,),
            )
        ]
    active = [r[0] for r in conn.execute(PROGRESS_SELECTION_SQL)]
    # The planner's cost estimate is far above the real work, so each loop would pay more to compile
    # its query than to run it.
    conn.execute("SET LOCAL jit = off")
    for uid in dict.fromkeys(historical + active + list(also)):
        conn.execute(
            """
            WITH target AS (
                SELECT l.id, l.root_session_id, l.launch_ts,
                       CASE WHEN live.status = 'finished' THEN l.end_ts END AS end_ts
                FROM ah.loop_run l JOIN ah.loops live USING (launch_uid) WHERE l.launch_uid = %s
            ), members AS MATERIALIZED (
                SELECT s.id, s.last_event_at, s.agent, s.namespace,
                       (s.id = l.root_session_id OR s.loop_link_method = 'relaunch') AS is_root,
                       l.launch_ts, l.end_ts
                FROM target l JOIN ah.session s ON s.id = l.root_session_id OR
                    (s.loop_run_id = l.id AND s.id <> l.root_session_id)
            ), calls AS (
                SELECT c.*, s.namespace FROM members s JOIN ah.llm_call c ON c.session_id = s.id
                WHERE (NOT s.is_root OR (c.ts >= s.launch_ts AND c.ts < COALESCE(s.end_ts, 'infinity')))
                  AND (c.pi_lane_run_id IS NULL OR NOT EXISTS (
                      -- OFFSET 0 looks up each summary by id. Joined from the members instead, the view
                      -- reads every summary of the owner once per lane.
                      SELECT 1 FROM (SELECT d.detail_session_id FROM ah.v_pi_lane_usage_detail d
                                     WHERE d.summary_id = c.id OFFSET 0) d
                      JOIN members detail ON detail.id = d.detail_session_id
                      WHERE NOT detail.is_root))
            ), usage AS (
                -- Claude Code's client-written '<synthetic>' records are not model calls: they are left
                -- out of the call count and the token totals (r), but an API error they record counts.
                SELECT NULLIF(count(*) FILTER (WHERE r), 0) AS llm_calls,
                       CASE WHEN count(input_uncached) FILTER (WHERE r) = count(*) FILTER (WHERE r)
                            THEN sum(input_uncached) FILTER (WHERE r) END AS input_uncached,
                       CASE WHEN count(cache_read) FILTER (WHERE r) = count(*) FILTER (WHERE r)
                            THEN sum(cache_read) FILTER (WHERE r) END AS cache_read,
                       CASE WHEN count(cache_write_5m) FILTER (WHERE r) = count(*) FILTER (WHERE r)
                                 AND count(cache_write_1h) FILTER (WHERE r) = count(*) FILTER (WHERE r)
                            THEN sum(cache_write_5m + cache_write_1h) FILTER (WHERE r) END AS cache_write,
                       CASE WHEN count(output) FILTER (WHERE r) = count(*) FILTER (WHERE r)
                            THEN sum(output) FILTER (WHERE r) END AS output,
                       CASE WHEN count(*) > 0 THEN count(*) FILTER (WHERE is_api_error) END AS api_errors
                FROM (SELECT c.*, c.model IS DISTINCT FROM '<synthetic>' AS r FROM calls c) calls
            ), priced AS (
                -- One price per model, day and tier. One unpriced call leaves its group, and the total, unknown.
                SELECT CASE WHEN count(input_uncached) = count(*) AND count(cache_read) = count(*)
                                 AND count(cache_write_5m) = count(*) AND count(cache_write_1h) = count(*)
                                 AND count(output) = count(*)
                            THEN ah.cost_usd(namespace, model, ts::date, service_tier, sum(input_uncached),
                                             sum(cache_read), sum(cache_write_5m), sum(cache_write_1h), sum(output),
                                             CASE WHEN count(cost_usd) = count(*) THEN sum(cost_usd) END)
                       END AS cost FROM calls
                -- A '<synthetic>' record is no model call and has no price: it never makes the cost unknown.
                WHERE model IS DISTINCT FROM '<synthetic>'
                GROUP BY namespace, model, ts::date, service_tier
            ), costs AS (
                SELECT CASE WHEN count(cost) = count(*) THEN sum(cost) END AS cost FROM priced
            ), tools AS (
                SELECT CASE WHEN count(*) > 0 AND count(t.outcome) = count(*)
                            THEN count(*) FILTER (WHERE t.outcome = 'error') END AS errors
                FROM members s JOIN ah.tool_call t ON t.session_id = s.id
                WHERE NOT s.is_root OR (t.started_at >= s.launch_ts AND
                                       t.started_at < COALESCE(s.end_ts, 'infinity'))
            ), git AS (
                SELECT NULLIF(count(*) FILTER (WHERE g.op IN ('commit','cherry_pick')), 0) AS commits,
                       -- One pushed range reported by two calls (or two collector copies) is one
                       -- push; a quiet push without a range is its own event.
                       NULLIF(count(DISTINCT CASE WHEN g.op = 'push' THEN
                           CASE WHEN g.sha_short IS NOT NULL THEN 'sha:' || g.sha_short || ':' || COALESCE(g.branch, '')
                                ELSE 'event:' || g.id END END), 0) AS pushes
                FROM members s JOIN ah.git_event g ON g.session_id = s.id
                WHERE NOT s.is_root OR (g.ts >= s.launch_ts AND g.ts < COALESCE(s.end_ts, 'infinity'))
            ), lanes AS (
                SELECT NULLIF(count(*), 0) AS total,
                       NULLIF(count(*) FILTER (WHERE lane_return IS NOT NULL), 0) AS returned
                FROM ah.lane WHERE loop_run_id = (SELECT id FROM target)
            ), proj AS (
                SELECT lanes.total AS lanes_total, lanes.returned AS lanes_returned,
                       (SELECT max(last_event_at) FROM members) AS last_activity_at,
                       usage.llm_calls, usage.input_uncached, usage.cache_read, usage.cache_write,
                       usage.output, costs.cost AS priced_cost_usd, tools.errors AS tool_errors,
                       usage.api_errors, git.commits, git.pushes,
                       (SELECT agent FROM ah.session WHERE id = (SELECT root_session_id FROM target)) AS root_agent
                FROM usage, costs, tools, git, lanes
            )
            UPDATE ah.loops l SET lanes_total = proj.lanes_total, lanes_returned = proj.lanes_returned,
                last_activity_at = proj.last_activity_at,
                llm_calls = proj.llm_calls, input_uncached = proj.input_uncached,
                cache_read = proj.cache_read, cache_write = proj.cache_write, output = proj.output,
                priced_cost_usd = proj.priced_cost_usd, tool_errors = proj.tool_errors,
                api_errors = proj.api_errors, commits = proj.commits, pushes = proj.pushes,
                root_agent = proj.root_agent
            FROM proj WHERE l.launch_uid = %s
              AND (l.lanes_total, l.lanes_returned, l.last_activity_at, l.llm_calls, l.input_uncached,
                   l.cache_read, l.cache_write, l.output, l.priced_cost_usd, l.tool_errors, l.api_errors,
                   l.commits, l.pushes, l.root_agent) IS DISTINCT FROM
                  (proj.lanes_total, proj.lanes_returned, proj.last_activity_at, proj.llm_calls,
                   proj.input_uncached, proj.cache_read, proj.cache_write, proj.output,
                   proj.priced_cost_usd, proj.tool_errors, proj.api_errors, proj.commits, proj.pushes,
                   proj.root_agent)
        """,
            (uid, uid),
        )
    conn.execute("SET LOCAL jit = DEFAULT")
    _refresh_tasks_done(conn)
    if cursor != "complete":
        following = historical[-1] if len(historical) == 128 else "complete"
        conn.execute(
            "INSERT INTO ah.meta (key,value) VALUES (%s,%s) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
            (key, following),
        )


def _refresh_tasks_done(conn: psycopg.Connection) -> None:
    """Distinct backlog tasks that moved to Done in the loop's repo within [launch_ts, end_ts).

    Whatever session made the change: the evidence is the repo's own history, collected into
    ah.backlog_done_event. Only a running loop's window is open; a stale loop's ends at its end_ts, the
    root's last observed activity. NULL when the loop's repo is unknown or the collector has not yet
    finished that repo's first Done scan (ah.backlog_done_scan); a scanned repo gets 0, not NULL.
    Collector rows can arrive after a loop finishes, so every pass recomputes every loop.
    """
    conn.execute("""
        -- DISTINCT within each large UNION arm also keeps the estimated map small, so
        -- the correlated lookup can use the collector's raw slug and time index cheaply.
        WITH names AS MATERIALIZED (
            SELECT slug, ah.canonical_repo(slug) AS canon FROM (
                SELECT repo_slug AS slug FROM ah.backlog_done_scan
                UNION SELECT DISTINCT repo_slug FROM ah.backlog_done_event
                UNION SELECT DISTINCT repo FROM ah.loops WHERE repo IS NOT NULL
            ) raw
        ), tracked AS (
            SELECT DISTINCT n.canon FROM ah.backlog_done_scan s JOIN names n ON n.slug = s.repo_slug
        ), counted AS (
            SELECT l.launch_uid,
                   CASE WHEN EXISTS (SELECT 1 FROM tracked r WHERE r.canon = owner.canon)
                        THEN (SELECT count(DISTINCT d.task_key) FROM names n
                              JOIN ah.backlog_done_event d ON d.repo_slug = n.slug
                              WHERE n.canon = owner.canon AND d.done_at >= l.launch_ts
                                AND d.done_at < COALESCE(l.end_ts, 'infinity'))
                   END AS n
            FROM ah.loops l JOIN names owner ON owner.slug = l.repo WHERE l.launch_ts IS NOT NULL
        )
        UPDATE ah.loops l SET tasks_done = c.n
        FROM counted c WHERE l.launch_uid = c.launch_uid AND l.tasks_done IS DISTINCT FROM c.n
    """)
    # A v3 or run-folder run whose identity is later withdrawn (for example a revoked closeout) has no repo to
    # count in, so a count kept from a previous pass, including closeout counts, must not linger.
    # Historical runs keep their existing behaviour.
    conn.execute("""
        UPDATE ah.loops l SET tasks_done = NULL FROM ah.loop_run r
        WHERE r.launch_uid = l.launch_uid AND r.mode IN ('v3', 'run') AND l.repo IS NULL AND l.tasks_done IS NOT NULL
    """)


def _state_blocks_trailer_lands(cohorts) -> bool:
    """Absent v3 lands permit independent trailers; invalid/conflicting authority does not."""
    if not cohorts:
        return False
    return (
        any(getattr(events, "dialect", "v1") != "v3" for _, events in cohorts)
        or any(event["ev"] == "invalid" for _, events in cohorts for event in events)
        or bool(_state_conflicts(cohorts) & {"open", "land"})
        or _state_kind_known(cohorts, "land")
    )


def _refresh_trailer_lands(conn: psycopg.Connection, state_qualified: list[str]) -> None:
    """Count observed Task trailers for v3 only, after authoritative state outcomes.

    The observed repository set is explicit loop identity plus captured in-window git-event
    remotes on the root or linked sessions. It is not a claim of complete charter coverage.
    Collector slugs lose exactly their first component; host is not part of loop identity.
    No commits, or any matching commit with uncollected trailers, means unknown, not zero.
    """
    with telemetry.operation("postpass.loops_trailer_lands"):
        conn.execute(
            """
            WITH target AS (
                SELECT l.launch_uid, r.id, r.root_session_id, l.repo, l.launch_ts,
                       least(l.end_ts, (
                           SELECT min(n.launch_ts) FROM ah.loop_run n
                           WHERE n.launch_ts > l.launch_ts AND n.mode IS DISTINCT FROM 'run'
                             AND (n.root_session_id = r.root_session_id OR
                                  (r.report_path IS NOT NULL AND n.report_path = r.report_path))
                       )) AS cutoff
                FROM ah.loops l JOIN ah.loop_run r USING (launch_uid)
                WHERE r.mode = 'v3' AND NOT (l.launch_uid = ANY(%s))
                  AND NOT EXISTS (
                      SELECT 1 FROM ah.loop_run n WHERE n.id <> r.id AND n.launch_ts = l.launch_ts
                        AND n.mode IS DISTINCT FROM 'run' AND (n.root_session_id = r.root_session_id OR
                             (r.report_path IS NOT NULL AND n.report_path = r.report_path))
                  )
            ), repos AS (
                SELECT launch_uid, ah.canonical_repo(repo) AS repo FROM target
                WHERE repo ~ '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'
                UNION
                SELECT t.launch_uid, ah.canonical_repo(ah.remote_slug(g.remote_url))
                FROM target t JOIN ah.session s ON s.id = t.root_session_id OR s.loop_run_id = t.id
                JOIN ah.git_event g ON g.session_id = s.id
                WHERE g.ts >= t.launch_ts AND g.ts < COALESCE(t.cutoff, 'infinity')
                  AND ah.remote_slug(g.remote_url) ~ '^[^/]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'
            ), commit_repos AS MATERIALIZED (
                SELECT repo_slug, ah.canonical_repo(repo_slug) AS canon
                FROM (SELECT DISTINCT repo_slug FROM ah.git_commit WHERE on_default) raw
            ), observed AS (
                SELECT t.launch_uid, c.task_ids FROM target t JOIN repos p USING (launch_uid)
                JOIN commit_repos cr ON cr.canon = p.repo
                JOIN ah.git_commit c ON c.repo_slug = cr.repo_slug
                WHERE c.on_default AND c.committed_at >= t.launch_ts
                  AND c.committed_at < COALESCE(t.cutoff, 'infinity')
            ), counted AS (
                -- Neutral `loop<N>-<lane>` aliases on public commits are not tasks: the consuming private
                -- commit names each delivered task. Rows collected before the collector dropped them
                -- still carry them, so exclude them here too.
                SELECT o.launch_uid,
                       CASE WHEN NOT bool_or(o.task_ids IS NULL) THEN
                           count(DISTINCT task) FILTER (WHERE task !~* '^loop[0-9]+-') END AS n
                FROM observed o LEFT JOIN LATERAL unnest(o.task_ids) AS task ON true
                GROUP BY o.launch_uid
            )
            UPDATE ah.loops l SET tasks_landed = c.n
            FROM target t LEFT JOIN counted c USING (launch_uid)
            WHERE l.launch_uid = t.launch_uid AND l.tasks_landed IS DISTINCT FROM c.n
            """,
            (state_qualified,),
        )


# Frozen loop-state v1 validate_event schema, from public bin/loop-state.
# Frozen base source SHA-256: f44713f19942be7296feb377c79c6e9db4310c0796a0f4869dcd5ecadba00561.
# The optional return artifact path is additive; every other v1 field remains strict.
# No runtime checkout/CLI dependency. Retained framing also requires real timestamps,
# an exact goal hash and one open. Invalid heartbeat activity is independently unknown.
_STATE_TIER = ("routine", "guarded")
_STATE_SCHEMA = {
    "open": (
        {
            "goal_sha256": "str",
            "tier": _STATE_TIER,
            "root": ("llm", "dispatcher"),
            "root_model": "str",
            "envelope": "strlist",
        },
        {},
    ),
    "admit": (
        {"task": "str", "source": ("envelope", "loop-created"), "owned": "owned", "accept": "str"},
        {"tier": _STATE_TIER, "surfaces": "strlist"},
    ),
    "dispatch": (
        {"lane": "str", "task": "str", "agent": "str", "run": "str", "base": "str"},
        {
            "deadline": "str",
            "model": "str",
            "effort": "str",
            "surface": "str",
            "tier": _STATE_TIER,
            "tasks": "strlist",
            "kind": ("work", "gate", "triage", "review"),
            "recovery_of": "str",
        },
    ),
    "return": (
        {"lane": "str", "run": "str", "status": ("complete", "partial", "blocked", "failed")},
        {
            "sha": "str?",
            "landed": "bool",
            "check": "str",
            "exit": "int?",
            "ci": "str?",
            "coderabbit": "coderabbit",
            "base": "str",
            "questions": "strlist",
            "artifact": "artifact",
        },
    ),
    "gate": (
        {"scope": ("lane", "composed"), "sha": "str", "cmd": "str", "exit": "int?"},
        {"lane": "str", "base": "str"},
    ),
    "accept": ({"task": "str", "accepted": "bool", "reason": "str"}, {"lane": "str"}),
    "park": (
        {
            "task": "str",
            "reason": "str",
            "needs": ("owner", "authority", "evidence-later", "dependency", "defect", "budget"),
        },
        {"lane": "str", "until": "str"},
    ),
    "land": (
        {"task": "str", "sha": "str", "gate": "str", "mode": ("after-green", "pre-green")},
        {"lane": "str", "ci": "str"},
    ),
    "revert": (
        {"sha": "str", "reverted_by": "str", "reason": ("ci-red", "ci-timeout", "composed-red", "root-decision")},
        {"task": "str"},
    ),
    "watch": ({"op": ("start", "stop"), "what": "str", "deadline": "str"}, {}),
    "heartbeat": ({"at": "str"}, {}),
    "judgement": ({"text": "str"}, {"task": "str", "lane": "str"}),
    "close": ({"reason": ("nothing-admissible", "owner-stop", "blocked", "budget")}, {}),
}


def _state_value_valid(kind, value) -> bool:
    if isinstance(kind, tuple):
        return isinstance(value, str) and value in kind
    if kind.endswith("?"):
        return value is None or _state_value_valid(kind[:-1], value)
    if kind == "artifact":
        return isinstance(value, str) and value.startswith("/") and "\x00" not in value
    if kind == "str":
        return isinstance(value, str) and bool(value)
    if kind == "int":
        return type(value) is int
    if kind == "bool":
        return type(value) is bool
    if kind == "strlist":
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    if kind == "owned":
        return _state_value_valid("str", value) or _state_value_valid("strlist", value)
    if kind == "coderabbit":
        return value is None or (
            isinstance(value, dict)
            and type(value.get("ran")) is bool
            and type(value.get("major")) is int
            and type(value.get("unreviewed")) is int
        )
    return False


def _state_body_valid(event, *, schema=None) -> bool:
    body = (_STATE_SCHEMA if schema is None else schema).get(event["ev"])
    if body is None:
        return False
    required, optional = body
    if set(event) - required.keys() - optional.keys() - {"ev", "v", "seq", "ts", "by"}:
        return False
    # An invalid/missing heartbeat at does not erase independent complete count evidence.
    if event["ev"] == "heartbeat":
        return True
    if any(key not in event or not _state_value_valid(kind, event[key]) for key, kind in required.items()):
        return False
    if any(key in event and not _state_value_valid(kind, event[key]) for key, kind in optional.items()):
        return False
    if event["ev"] == "judgement":
        try:
            return len(event["text"].encode("utf-8")) <= 4096
        except UnicodeEncodeError:
            return False
    return True


class _StateEvents(list[dict[str, Any]]):
    """Projected observations with a complete pre-filter framed-event fingerprint ledger."""

    def __init__(self, events=(), *, ledger=None, dialect="v1"):
        super().__init__(events)
        self.ledger = {} if ledger is None else ledger
        self.dialect = dialect


def _state_conflicts(cohorts) -> set[str]:
    """Event kinds involved in disagreement at the same frozen open/sequence position."""
    observed = {}
    conflicts = set()
    for opened, events in cohorts:
        ledger = getattr(events, "ledger", None)
        if ledger is None:
            ledger = {e["seq"]: (e["ev"], json.dumps(e, sort_keys=True, default=str)) for e in events}
        for seq, value in ledger.items():
            copies = observed.setdefault((opened, seq), set())
            copies.add(value)
            if len(copies) > 1:
                conflicts.update(kind for kind, _ in copies)
    return conflicts


def state_progress(content: str) -> tuple[str, datetime, list[dict[str, Any]]] | None:
    """Read either frozen state dialect, count evidence and recorded root heartbeats.

    Preserve source bytes in the collector. A torn JSON object has no event and is ignored, as
    by loop-state check. Other invalid framing or malformed count evidence leaves counts unknown.
    """
    return _read_state_progress(content)


def _read_state_progress(content: str, *, identity_only: bool = False):
    """Share full validation with the prefix identity used only to invalidate bad copies."""

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate state member")
            result[key] = value
        return result

    def string(event, key):
        return isinstance(event.get(key), str) and bool(event[key])

    events = _StateEvents()
    opened = None
    previous = 0
    frames = []

    def valid_frames():
        schema = loop_v3_state.SCHEMA if events.dialect == "v3" else _STATE_SCHEMA
        return all(
            _state_body_valid(frame, schema=schema)
            and (events.dialect != "v3" or frame["by"] in loop_v3_state.BY_VALUES)
            for frame in frames
        )

    for raw in content.splitlines():
        if not raw.strip():
            continue
        try:
            event = json.loads(raw, object_pairs_hook=unique)
        except ValueError, RecursionError:
            # A cut-short object is not an observed event. A complete malformed object is invalid.
            if raw.lstrip().startswith("{") and not raw.rstrip().endswith("}"):
                continue
            return None
        if not isinstance(event, dict):
            return None
        seq, ts = event.get("seq"), event.get("ts")
        if (
            type(event.get("v")) is not int
            or event["v"] != 1
            or type(seq) is not int
            or seq != previous + 1
            or event.get("by") not in ("root", "dispatcher", "ext", "daemon")
            or not isinstance(ts, str)
            or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", ts)
            or not string(event, "ev")
        ):
            return None
        try:
            at = datetime.fromisoformat(ts)
        except ValueError:
            return None
        previous = seq
        ev = event["ev"]
        frames.append(event)
        # Validate against the open-selected dialect, including frames preceding open.
        # Capture every frame, including return, open, non-root close and invalid
        # heartbeat activity, before any projection, actor or launch-window filter.
        events.ledger[seq] = (ev, json.dumps(event, sort_keys=True))
        if ev == "open":
            events.dialect = "v3" if "charter_sha256" in event else "v1"
            goal = event.get("charter_sha256" if events.dialect == "v3" else "goal_sha256")
            if opened is not None or not isinstance(goal, str) or not re.fullmatch(r"[0-9a-f]{64}", goal):
                return None
            opened = (goal, at)
            if identity_only:
                # Never expose prefix counts, but retain the dialect for invalid-copy attribution.
                return (*opened, _StateEvents(dialect=events.dialect)) if valid_frames() else None
        elif ev == "heartbeat":
            activity = event.get("at")
            # loop-state framing ts is append observation time. Root activity is the
            # separate UTC at member, preserving the producer's subsecond precision.
            if not isinstance(activity, str) or not re.fullmatch(
                r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", activity
            ):
                continue
            try:
                activity_at = datetime.fromisoformat(activity)
            except ValueError:
                continue
            events.append({**event, "at": activity_at, "_observed_at": at})
        elif ev in ("dispatch", "accept", "land", "admit", "park"):
            events.append({**event, "at": at})
        elif ev in ("return", "watch", "judgement", "gate"):
            # Live structure only (lanes, watches, the latest judgement); no outcome counts these.
            events.append({**event, "at": at})
        elif ev == "close" and opened is not None and event["by"] in ("root", "dispatcher"):
            # Neither a pre-open close nor a worker/daemon observation establishes an end.
            events.append({**event, "at": at})
    return (*opened, events) if opened and valid_frames() else None


def _state_kind_known(cohorts, kind):
    """Only legacy opens establish zeros without explicit outcome observations."""
    return any(
        getattr(events, "dialect", "v1") == "v1"
        or any(e["ev"] == kind and (kind != "land" or e["by"] == "root") for e in events)
        for _, events in cohorts
    )


def _state_event_counts(cohorts: list[tuple[datetime, list[dict[str, Any]]]]) -> tuple[int | None, int | None]:
    """Correlate exact tasks using preceding recorded dispatches, never return status or role.

    Copies sharing an open timestamp share the same frozen sequence. Union their dispatch evidence
    before resolving accepts so identical copies deduplicate and conflicting copies stay ambiguous.
    Different opens do not supply each other's sequence ordering.
    """
    if any(e["ev"] == "invalid" for _, events in cohorts for e in events):
        return None, None
    dispatches: dict[datetime, dict[str, dict[int, set[str]]]] = {}
    for opened, events in cohorts:
        for event in events:
            if event["ev"] == "dispatch":
                task_dispatches = dispatches.setdefault(opened, {}).setdefault(event["task"], {})
                task_dispatches.setdefault(event["seq"], set()).add(event["lane"])
    conflicts = _state_conflicts(cohorts)
    accepted, landed = set(), set()
    unresolved = bool(conflicts & {"open", "accept", "dispatch"})
    for opened, events in cohorts:
        for event in events:
            if event["ev"] == "accept" and event["accepted"] is True:
                if lane := event.get("lane"):
                    accepted.add(lane)
                    continue
                candidates = set()
                for seq, lanes in dispatches.get(opened, {}).get(event["task"], {}).items():
                    if seq < event["seq"]:
                        candidates.update(lanes)
                if len(candidates) == 1:
                    accepted.update(candidates)
                else:
                    unresolved = True
            elif event["ev"] == "land" and (getattr(events, "dialect", "v1") != "v3" or event["by"] == "root"):
                landed.add(event["task"])
    return (
        None if unresolved or not _state_kind_known(cohorts, "accept") else len(accepted),
        None if conflicts & {"open", "land"} or not _state_kind_known(cohorts, "land") else len(landed),
    )


def state_cohorts(
    conn: psycopg.Connection, launch_uid: str | None = None
) -> dict[str, list[tuple[datetime, list[dict[str, Any]]]]]:
    """Existing exact origin/loop/open-goal attribution, shared by counts and heartbeats.

    Identity must already be observed. Local paths, proximity and collector mtimes do not
    select a root. Compute competing launch windows before selecting an optional target.
    """
    rows = conn.execute(
        """
        SELECT launch_uid, ah.canonical_repo(repo), loop, goal_sha256, launch_ts,
               lead(launch_ts) OVER (
                   PARTITION BY ah.canonical_repo(repo), loop, goal_sha256 ORDER BY launch_ts, launch_uid
               ) AS following,
               count(*) OVER (PARTITION BY ah.canonical_repo(repo), loop, goal_sha256, launch_ts) > 1 AS tied
        FROM ah.loops WHERE repo IS NOT NULL AND loop IS NOT NULL AND goal_sha256 IS NOT NULL
          AND (%s::text IS NULL OR (ah.canonical_repo(repo), loop, goal_sha256) = (
              SELECT ah.canonical_repo(repo), loop, goal_sha256 FROM ah.loops WHERE launch_uid = %s
          ))
        """,
        (launch_uid, launch_uid),
    ).fetchall()
    windows = {}
    for uid, repo, label, goal, started, following, _ in rows:
        if started is not None:
            windows.setdefault((repo, label, goal), []).append((uid, started - START_SKEW, following))
    snapshots = {}
    result: dict[str, list[tuple[datetime, list[dict[str, Any]]]]] = {}
    for uid, repo, label, goal, started, following, tied in rows:
        if tied or started is None or launch_uid is not None and uid != launch_uid:
            continue
        key = (repo, label)
        if key not in snapshots:
            snapshots[key] = []
            for (content,) in conn.execute(
                "SELECT content FROM ah.loop_state WHERE ah.canonical_repo(repo_origin) = %s AND loop = %s",
                key,
            ):
                parsed = state_progress(content)
                if parsed is not None:
                    snapshots[key].append(parsed)
                    continue
                # A valid prefix through the first open can attribute a later-invalid snapshot.
                # Do not silently use a stale valid machine copy as complete outcome proof.
                prefix = _read_state_progress(content, identity_only=True)
                if prefix is not None:
                    digest, opened, prefix_events = prefix
                    snapshots[key].append(
                        (
                            digest,
                            opened,
                            _StateEvents([{"ev": "invalid", "seq": 0, "at": opened}], dialect=prefix_events.dialect),
                        )
                    )
        cohorts: list[tuple[datetime, list[dict[str, Any]]]] = []
        for digest, opened, events in snapshots[key]:
            if digest != goal:
                continue
            attributed = [
                candidate
                for candidate, earliest, cutoff in windows[(repo, label, goal)]
                if opened >= earliest and (cutoff is None or opened < cutoff)
            ]
            if attributed != [uid]:
                continue
            cohorts.append(
                (
                    opened,
                    _StateEvents(
                        [
                            event
                            for event in events
                            if (event["ev"] == "invalid" or event["at"] >= started)
                            and (not following or event["at"] < following)
                            and (
                                event["ev"] != "heartbeat"
                                or event["_observed_at"] >= started
                                and (not following or event["_observed_at"] < following)
                            )
                        ],
                        ledger=getattr(events, "ledger", {}),
                        dialect=getattr(events, "dialect", "v1"),
                    ),
                )
            )
        if cohorts:
            result[uid] = cohorts
    return result


TRACKER_ID = re.compile(r"[A-Za-z][A-Za-z0-9]*-[0-9]+(?:\.[0-9]+)*")


def state_outcomes(cohorts: list[tuple[datetime, list[dict[str, Any]]]]) -> tuple[int | None, int | None, int | None]:
    """Explicit tracker admission/publication and cumulative parks, not the digest's live fold.

    Sequence and open timestamp identify an event across machine snapshots. Repeated parks at
    different sequence positions count separately. Conflicting observations of a relevant event
    leave that outcome unknown rather than selecting a newer machine or adding both copies.
    """
    if not cohorts or any(e["ev"] == "invalid" for _, events in cohorts for e in events):
        return None, None, None
    conflicts = _state_conflicts(cohorts)
    result = []
    for kind in ("admit", "land", "park"):
        if kind in conflicts or "open" in conflicts or not _state_kind_known(cohorts, kind):
            result.append(None)
        elif kind == "park":
            result.append(len({(opened, e["seq"]) for opened, events in cohorts for e in events if e["ev"] == kind}))
        else:
            tasks = {
                event["task"]
                for _, events in cohorts
                for event in events
                if event["ev"] == kind
                and TRACKER_ID.fullmatch(event["task"])
                and (kind != "land" or event["by"] in ("root", "dispatcher"))
            }
            result.append(len(tasks))
    return result[0], result[1], result[2]


def _refresh_state_counts(conn: psycopg.Connection) -> None:
    """Project qualified state outcomes on every pass, even closed collector-only updates.

    Missing evidence is NULL, never a report/transcript fallback. Lifecycle is refreshed before
    this function, so loss or invalidation of a state snapshot cannot retain a guessed close.
    """
    qualified = state_cohorts(conn)
    conn.execute(
        "UPDATE ah.loops SET lanes_accepted=NULL,tasks_admitted=NULL,tasks_landed=NULL,parks_total=NULL "
        "WHERE NOT (launch_uid = ANY(%s)) AND "
        "(lanes_accepted IS NOT NULL OR tasks_admitted IS NOT NULL OR tasks_landed IS NOT NULL OR parks_total IS NOT NULL)",
        (list(qualified),),
    )
    for uid, cohorts in qualified.items():
        accepted, _ = _state_event_counts(cohorts)
        admitted, published, parks = state_outcomes(cohorts)
        conn.execute(
            "UPDATE ah.loops SET lanes_accepted=%s,tasks_admitted=%s,tasks_landed=%s,parks_total=%s "
            "WHERE launch_uid=%s AND (lanes_accepted,tasks_admitted,tasks_landed,parks_total) IS DISTINCT FROM "
            "(%s::bigint,%s::bigint,%s::bigint,%s::bigint)",
            (accepted, admitted, published, parks, uid, accepted, admitted, published, parks),
        )
        # All copies must agree at shared sequence positions before a close is terminal.
        closes = []
        for opened, events in cohorts:
            for event in events:
                if event["ev"] == "close" and event["at"] >= opened:
                    closes.append(event["at"])
        if (
            closes
            and not any(e["ev"] == "invalid" for _, events in cohorts for e in events)
            and not _state_conflicts(cohorts)
        ):
            # Only a valid closed log supersedes the separately recomputed Done-flip fallback.
            # Share exact tracker/root publication semantics with tasks_landed, not alias lands
            # or worker observations. Receipt/replacement lifecycle precedence is independent.
            conn.execute(
                "UPDATE ah.loops SET tasks_done=%s WHERE launch_uid=%s AND tasks_done IS DISTINCT FROM %s::bigint",
                (published, uid, published),
            )
            closed = min(closes)
            conn.execute(
                "UPDATE ah.loop_run SET end_ts=%s,end_evidence='state_close' "
                "WHERE launch_uid=%s AND end_evidence IN ('root_last_event','state_close') "
                "AND (end_ts,end_evidence) IS DISTINCT FROM (%s::timestamptz,'state_close')",
                (closed, uid, closed),
            )
            # An already finished row keeps its end_ts, so only a row that is not yet finished changes.
            conn.execute(
                "UPDATE ah.loops SET status='finished',end_ts=CASE WHEN status='finished' THEN end_ts ELSE %s END "
                "WHERE launch_uid=%s AND status IS DISTINCT FROM 'finished'",
                (closed, uid),
            )
    _refresh_trailer_lands(conn, [uid for uid, cohorts in qualified.items() if _state_blocks_trailer_lands(cohorts)])
    _refresh_closeout_counts(conn)
    loop_identity_run.refresh_counts(conn)


def _refresh_closeout_counts(conn: psycopg.Connection) -> None:
    """A v3 run finished by its own closeout takes its delivery counts from that closeout.

    Runs last among the count refreshes on every pass, so it supersedes the Done-flip, state and
    Task-trailer values for that run without being undone by them. Only a run whose recorded end
    is the closeout qualifies; the identity projection has already applied the exact-path,
    half-open window, tie and single-snapshot rules to that end. The counted rows are the same
    in-window exact-path snapshots, which must still share one hash. A NULL count (an old
    collector row, an absent section, an oversize file) leaves that column as computed above.
    """
    conn.execute("""
        WITH target AS (
            SELECT l.launch_uid, r.report_path, r.launch_ts,
                   (SELECT min(n.launch_ts) FROM ah.loop_run n
                    WHERE n.launch_ts > r.launch_ts AND n.mode IS DISTINCT FROM 'run'
                      AND (n.report_path = r.report_path OR n.root_session_id = r.root_session_id)) AS following
            FROM ah.loops l JOIN ah.loop_run r USING (launch_uid)
            WHERE r.mode = 'v3' AND r.end_evidence = 'closeout' AND r.end_ts IS NOT NULL
              AND l.status = 'finished' AND r.report_path IS NOT NULL
        ), counted AS (
            SELECT t.launch_uid, max(m.landed_count) AS landed, max(m.parked_count) AS parked
            FROM target t JOIN ah.loop_run_metadata m
              ON m.kind = 'closeout' AND m.path = t.report_path AND m.line1 IS NOT NULL
             AND m.file_mtime >= t.launch_ts AND m.file_mtime < COALESCE(t.following, 'infinity')
            GROUP BY t.launch_uid
            HAVING count(DISTINCT m.sha256) = 1
        )
        UPDATE ah.loops l SET tasks_landed = COALESCE(c.landed, l.tasks_landed),
                              tasks_done = COALESCE(c.landed, l.tasks_done),
                              parks_total = COALESCE(c.parked, l.parks_total)
        FROM counted c
        WHERE l.launch_uid = c.launch_uid
          AND (c.landed IS NOT NULL OR c.parked IS NOT NULL)
          AND (l.tasks_landed, l.tasks_done, l.parks_total) IS DISTINCT FROM
              (COALESCE(c.landed, l.tasks_landed), COALESCE(c.landed, l.tasks_done), COALESCE(c.parked, l.parks_total))
    """)


def _tag_root(conn: psycopg.Connection, root_id: int) -> int:
    root = conn.execute(
        "SELECT cwd, last_event_at, agent, session_uid, agent_id FROM ah.session WHERE id = %s", (root_id,)
    ).fetchone()
    if root is None:
        return 0
    cwd, root_last, agent, session_uid, agent_id = root
    root_key = f"{agent}/{session_uid}/{agent_id}"  # natural key: launch_uid survives rebuild
    launches: list[tuple[str, Any, dict[str, Any]]] = []
    for event_uid, ts, text in conn.execute(
        "SELECT event_uid, ts, text FROM ah.message WHERE session_id = %s "
        "AND message_class IN ('human_prompt','queued_prompt') ORDER BY ts, id",
        (root_id,),
    ):
        if "root" not in text and "launch-" not in text:
            continue
        hit = _launch(text, cwd, ts.isoformat().replace("+00:00", "Z"))
        if hit:
            launches.append((event_uid, ts, hit))
    for index, (event_uid, ts, hit) in enumerate(launches):
        next_ts = launches[index + 1][1] if index + 1 < len(launches) else None
        captured = _captured_launch(conn, root_id, hit, ts, next_ts)
        if captured:
            base = str(PurePosixPath(hit["launch_path"]).parent.parent)
            resolved = _launch(captured, base, ts.isoformat())
            if resolved:
                hit = {**resolved, "launch_path": hit["launch_path"]}
        meta = _report_meta(hit.get("report"))
        end_ts, evidence = None, None
        if end_ts is None and next_ts is not None:
            end_ts, evidence = next_ts, "next_launch"
        if end_ts is None:
            end_ts, evidence = root_last, "root_last_event"
        loop_id = _one_row(
            conn.execute(
                "INSERT INTO ah.loop_run (launch_uid, root_session_id, status, repo_slug, campaign_slug, loop_number, "
                "naming, mode, report_path, goal_path, launch_path, launch_sha256, launch_ts, end_ts, end_evidence, budget_s) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (launch_uid) DO UPDATE SET end_ts = EXCLUDED.end_ts, end_evidence = EXCLUDED.end_evidence, "
                "status = EXCLUDED.status, report_path = EXCLUDED.report_path, loop_number = EXCLUDED.loop_number, "
                "repo_slug = EXCLUDED.repo_slug, campaign_slug = EXCLUDED.campaign_slug, naming = EXCLUDED.naming, "
                "goal_path = EXCLUDED.goal_path, launch_path = EXCLUDED.launch_path, "
                "launch_sha256 = EXCLUDED.launch_sha256, mode = EXCLUDED.mode, budget_s = EXCLUDED.budget_s RETURNING id",
                (
                    f"{root_key}:{event_uid}",
                    root_id,
                    hit["status"],
                    meta.get("repo_slug"),
                    meta.get("campaign_slug"),
                    hit.get("loop"),
                    meta.get("naming"),
                    hit.get("mode"),
                    hit.get("report"),
                    meta.get("goal_path"),
                    hit.get("launch_path"),
                    hit.get("launch_sha256"),
                    ts,
                    end_ts,
                    evidence,
                    hit.get("budget"),
                ),
            )
        )[0]
        _tag_tree(conn, loop_id, root_id, ts, next_ts)
    return len(launches) + _tag_runs(conn, root_id, root_key, root_last)


_ROOT_ALIASES = {"claude code": "claude", "agy": "antigravity"}


def _declared_root(body: str) -> tuple[bool, str | None]:
    """(has_declaration, normalised harness or None when blank or ambiguous)."""
    declarations = re.findall(r"(?im)^Root:[ \t]*([^\r\n]*)", body)
    if not declarations:
        return False, None
    if len(declarations) != 1:
        return True, None
    name = declarations[0].strip().casefold()
    return True, (_ROOT_ALIASES.get(name, name) if name else None)


# A shell call that is `ok` may still have failed or be running: only a recorded process result proves it.
# Codex keeps that in the output frame (`run_refusals.CODEX_FRAME`); other harnesses mark a failure.
SHELL_RAN_SQL = r"""(
    (i.kind = 'call' AND t.is_error IS NOT TRUE AND t.background IS NOT TRUE AND t.timed_out IS NOT TRUE
     AND t.interrupted IS NOT TRUE AND t.deadline_hit IS NOT TRUE AND COALESCE(t.exit_code, 0) = 0
     AND (i.agent <> 'codex' OR t.exit_code = 0 OR COALESCE(i.output_text COLLATE "C" ~
          '^Chunk ID: [A-Za-z0-9]+\r?\nWall time: [0-9]+([.][0-9]+)? seconds\r?\nProcess exited with code 0\r?\n', false)))
    OR (i.kind = 'op' AND (i.agent <> 'codex' OR o.exit_code = 0)))"""

RUN_WRITES_SQL = f"""
    SELECT i.id, i.io_uid, i.tool_name, i.input_text, s.cwd, i.ts, i.output_text
    FROM ah.tool_io i JOIN ah.session s ON s.id = i.session_id
    LEFT JOIN ah.tool_call t ON t.agent = i.agent AND t.call_uid = i.call_uid AND t.session_id = i.session_id
    LEFT JOIN ah.tool_op o ON o.agent = i.agent AND o.item_uid = i.item_uid AND o.session_id = i.session_id
    WHERE i.session_id = %s AND position('AUTHORITY.md' in i.input_text) > 0
      AND (lower(i.tool_name) ~ '(^|[.])(write|write_file|apply_patch|filechange)$'
           OR (lower(i.tool_name) ~ '(^|[.])(bash|exec_command|shell|run_command)$'
               AND position('# Authority: ' in i.input_text) > 0 AND {SHELL_RAN_SQL}))
      AND NOT COALESCE(i.input_truncated, false) AND NOT COALESCE(i.output_truncated, false)
      AND ((i.kind = 'call' AND t.outcome = 'ok' AND t.ended_at IS NOT NULL) OR
           (i.kind = 'op' AND o.status = 'completed' AND o.completed_at IS NOT NULL
            AND o.is_error IS FALSE AND (o.exit_code IS NULL OR o.exit_code = 0)))
    ORDER BY i.ts, i.id
"""

# Every shell call seen to create a qualified AUTHORITY.md from a heredoc, as {launch uid: tool I/O uid}.
# It only says where to look: each pass reads the call again. The uids come from the transcripts, so a
# rebuild leaves them valid. Structured writes and prepared reads never carry one of these uids.
HEREDOC_KEY = "loops_heredoc_writes_v1"
HEREDOC_MARKER = "loops_heredoc_copies_v1"  # the collected copies those calls were last settled against
NOT_HEREDOC_SQL = (
    "NOT EXISTS (SELECT 1 FROM ah.meta h WHERE h.key = 'loops_heredoc_writes_v1' AND h.value::jsonb ? l.launch_uid)"
)

PRIOR_AUTHORITY_TOUCH_SQL = """
    SELECT i.tool_name, i.input_text, i.output_text
    FROM ah.tool_io i
    LEFT JOIN ah.tool_call t ON t.agent = i.agent AND t.call_uid = i.call_uid AND t.session_id = i.session_id
    LEFT JOIN ah.tool_op o ON o.agent = i.agent AND o.item_uid = i.item_uid AND o.session_id = i.session_id
    WHERE i.session_id = %s AND position('AUTHORITY.md' in i.input_text) > 0
      AND (i.ts < %s OR (i.ts = %s AND i.id < %s))
      AND lower(i.tool_name) ~ '(^|[.])(read|read_file|edit|edit_file|multiedit|apply_patch|filechange)$'
      AND NOT COALESCE(i.input_truncated, false)
      AND ((i.kind = 'call' AND t.outcome = 'ok' AND t.ended_at IS NOT NULL) OR
           (i.kind = 'op' AND o.status = 'completed' AND o.completed_at IS NOT NULL
            AND o.is_error IS FALSE AND (o.exit_code IS NULL OR o.exit_code = 0)))
    ORDER BY i.ts, i.id
"""

EARLIER_RUN_SQL = f"""
    SELECT l.id, l.root_session_id, r.last_event_at,
           NOT starts_with(l.launch_uid, r.agent || '/' || r.session_uid || '/' || r.agent_id || ':') AS handed_over,
           (EXISTS (
               SELECT 1 FROM ah.session k
               WHERE k.root_session_id = r.id AND k.id <> r.id AND k.is_subagent
                 AND k.first_event_at >= l.launch_ts
           ) OR EXISTS (
               SELECT 1 FROM ah.lane ln WHERE ln.loop_run_id = l.id
           )) AS has_lanes,
           EXISTS (
               SELECT 1 FROM ah.session k
               WHERE k.root_session_id = r.id AND k.id <> r.id AND k.is_subagent
                 AND k.first_event_at >= %s
           ) AS has_later_lanes
    FROM ah.loop_run l
    JOIN ah.session r ON r.id = l.root_session_id
    WHERE l.mode = 'run' AND l.goal_path = %s AND l.launch_ts < %s
      AND r.profile IS NOT DISTINCT FROM %s
      AND (%s::bigint IS NULL OR l.id <> %s)
      AND NOT (l.id = ANY(%s::bigint[]))
      AND (l.end_evidence IS DISTINCT FROM 'closeout' OR l.end_ts > %s)
      AND {NOT_HEREDOC_SQL}
"""


def _apply_patch_failed(tool: str, output: str | None) -> bool:
    return tool.rsplit(".", 1)[-1].lower() == "apply_patch" and bool(
        re.match(r"\s*(?:apply_patch verification failed|error|failed|invalid patch)", output or "", re.IGNORECASE)
    )


def _has_prior_authority_touch(
    conn: psycopg.Connection,
    session_id: int,
    authority: str,
    cwd: str | None,
    before_ts: Any,
    before_io_id: int,
) -> bool:
    """Whether this session read or edited the exact AUTHORITY.md before its first full write."""
    from .loop_identity_v3 import structured_content

    for tool, raw, output in conn.execute(
        PRIOR_AUTHORITY_TOUCH_SQL, (session_id, before_ts, before_ts, before_io_id)
    ):
        if _apply_patch_failed(tool, output):
            continue
        short = tool.rsplit(".", 1)[-1].lower()
        if short in ("read", "read_file"):
            if _read_path(raw, cwd) == authority:
                return True
        else:
            touched, content = structured_content(tool, raw, authority, cwd)
            if touched and content is None:
                return True
    return False


def _session_wrote_closeout(
    conn: psycopg.Connection, session_id: int, authority: str, cwd: str | None, since_ts: Any
) -> bool:
    """Whether this session completed a structured mutation of the folder's sibling CLOSEOUT.md."""
    from .loop_identity_v3 import structured_content

    closeout = loop_identity_run.closeout_path(authority)
    for tool, raw, output in conn.execute(
        """
        SELECT i.tool_name, i.input_text, i.output_text
        FROM ah.tool_io i
        LEFT JOIN ah.tool_call t ON t.agent = i.agent AND t.call_uid = i.call_uid AND t.session_id = i.session_id
        LEFT JOIN ah.tool_op o ON o.agent = i.agent AND o.item_uid = i.item_uid AND o.session_id = i.session_id
        WHERE i.session_id = %s AND i.ts >= %s AND position('CLOSEOUT.md' in i.input_text) > 0
          AND lower(i.tool_name) ~ '(^|[.])(write|write_file|edit|edit_file|multiedit|apply_patch|filechange)$'
          AND NOT COALESCE(i.input_truncated, false) AND NOT COALESCE(i.output_truncated, false)
          AND ((i.kind = 'call' AND t.outcome = 'ok' AND t.ended_at IS NOT NULL) OR
               (i.kind = 'op' AND o.status = 'completed' AND o.completed_at IS NOT NULL
                AND o.is_error IS FALSE AND (o.exit_code IS NULL OR o.exit_code = 0)))
        """,
        (session_id, since_ts),
    ):
        if _apply_patch_failed(tool, output):
            continue
        touched, _ = structured_content(tool, raw, closeout, cwd)
        if touched:
            return True
    return False


def _is_secondary_authority_rewrite(
    conn: psycopg.Connection,
    *,
    session_id: int,
    session_agent: str | None,
    session_profile: str | None,
    session_cwd: str | None,
    authority: str,
    write_ts: Any,
    write_io_id: int,
    write_tool: str,
    write_raw: str | None,
    exclude_loop_id: int | None = None,
    ignored_loop_ids: set[int] | frozenset[int] = frozenset(),
) -> bool:
    """Whether an AUTHORITY.md write amends an existing run rather than starting a new one.

    A prior structured read or edit by the same session proves the file already existed. Without
    one, an earlier unclosed run on the exact folder in the same profile still vetoes a competing
    run when the writer is not the declared Root harness, is already that run's bound executor, or
    that earlier run has already dispatched lanes while this writer never closed out the folder.
    """
    if _has_prior_authority_touch(conn, session_id, authority, session_cwd, write_ts, write_io_id):
        return True
    earlier_rows = conn.execute(
        EARLIER_RUN_SQL,
        (
            write_ts,
            authority,
            write_ts,
            session_profile,
            exclude_loop_id,
            exclude_loop_id,
            list(ignored_loop_ids),
            write_ts,
        ),
    ).fetchall()
    if not earlier_rows:
        return False
    from .loop_identity_v3 import structured_content

    _, body = structured_content(write_tool, write_raw, authority, session_cwd)
    has_decl, declared = _declared_root(body or "")
    if has_decl and declared is not None and declared != session_agent:
        return True
    wrote_closeout: bool | None = None
    for _, earlier_root, earlier_last, handed_over, has_lanes, has_later_lanes in earlier_rows:
        if earlier_root == session_id:
            return True
        if has_lanes:
            if handed_over or has_later_lanes or (earlier_last is not None and earlier_last > write_ts):
                return True
            if wrote_closeout is None:
                wrote_closeout = _session_wrote_closeout(conn, session_id, authority, session_cwd, write_ts)
            if not wrote_closeout:
                return True
    return False


def _retract_authority_rewrites(conn: psycopg.Connection) -> list[tuple[str, int, int, Any]]:
    """Retract bogus run rows caused by coordinator/secondary rewrites of an existing AUTHORITY.md.

    Inspects every run sharing a duplicate folder path plus dirty run roots. Returns the surviving
    run rows on affected folders so refresh_live re-projects their windows, closeouts and lanes.
    """
    candidates = conn.execute(
        f"""
        WITH dup_paths AS (
            SELECT goal_path FROM ah.loop_run
            WHERE mode = 'run' AND goal_path IS NOT NULL
            GROUP BY goal_path HAVING count(*) > 1
        )
        SELECT l.id, l.goal_path, l.launch_ts,
               w_sess.id, w_sess.agent, w_sess.profile, w_sess.cwd,
               w.id, w.ts, w.tool_name, w.input_text
        FROM ah.loop_run l
        JOIN ah.session w_sess
          ON w_sess.agent = split_part(l.launch_uid, '/', 1)
         AND w_sess.session_uid = split_part(l.launch_uid, '/', 2)
         AND w_sess.agent_id = split_part(split_part(l.launch_uid, '/', 3), ':', 1)
        JOIN ah.tool_io w
          ON w.session_id = w_sess.id
         AND l.launch_uid = w_sess.agent || '/' || w_sess.session_uid || '/' || w_sess.agent_id || ':' || w.io_uid
        WHERE l.mode = 'run' AND l.goal_path IS NOT NULL AND {NOT_HEREDOC_SQL}
          AND (l.goal_path IN (SELECT goal_path FROM dup_paths)
               OR l.root_session_id IN (SELECT session_id FROM dirty_now)
               OR w_sess.id IN (SELECT session_id FROM dirty_now))
        ORDER BY l.goal_path, l.launch_ts, l.id
        """
    ).fetchall()
    if not candidates:
        return []
    retracted_ids: set[int] = set()
    affected_paths: set[str] = set()
    for (
        loop_id,
        goal_path,
        _launch_ts,
        writer_id,
        writer_agent,
        writer_profile,
        writer_cwd,
        write_io_id,
        write_ts,
        write_tool,
        write_raw,
    ) in candidates:
        if _is_secondary_authority_rewrite(
            conn,
            session_id=writer_id,
            session_agent=writer_agent,
            session_profile=writer_profile,
            session_cwd=writer_cwd,
            authority=goal_path,
            write_ts=write_ts,
            write_io_id=write_io_id,
            write_tool=write_tool,
            write_raw=write_raw,
            exclude_loop_id=loop_id,
            ignored_loop_ids=retracted_ids,
        ):
            retracted_ids.add(loop_id)
            affected_paths.add(goal_path)
    if not retracted_ids:
        return []
    ids = sorted(retracted_ids)
    conn.execute("UPDATE ah.session SET loop_run_id = NULL, loop_link_method = NULL WHERE loop_run_id = ANY(%s)", (ids,))
    conn.execute("DELETE FROM ah.loop_run WHERE id = ANY(%s)", (ids,))
    return conn.execute(
        "SELECT launch_uid, id, root_session_id, launch_ts FROM ah.loop_run "
        "WHERE mode = 'run' AND goal_path = ANY(%s) ORDER BY launch_ts, id",
        (sorted(affected_paths),),
    ).fetchall()


def _tag_runs(conn: psycopg.Connection, root_id: int, root_key: str, root_last: Any) -> int:
    """Runs of the run-folder dialect this root started by writing a run folder's AUTHORITY.md.

    One run per folder: the root's first complete successful structured write of a qualified
    AUTHORITY.md starts it, and its lanes are the root's sessions that start inside the window up to
    the root's next such run. Only this top-level session counts as the root; launch text is not read.
    A heredoc that creates one is only noted here, for `_open_heredoc_runs`.
    """
    top = conn.execute(
        "SELECT NOT COALESCE(is_subagent, false) AND (root_session_id IS NULL OR root_session_id = id), "
        "agent, profile, cwd FROM ah.session WHERE id = %s",
        (root_id,),
    ).fetchone()
    if not top or not top[0]:
        # A child indexed before its parent has no root yet; it is never a run's root.
        return 0
    _, session_agent, session_profile, session_cwd = top
    starts: dict[str, tuple[str, int, Any, str, str, str | None]] = {}
    for io_id, io_uid, tool, raw, cwd, ts, output in conn.execute(RUN_WRITES_SQL, (root_id,)):
        if _apply_patch_failed(tool, output):
            continue
        for authority, protocol in loop_identity_run.authority_targets(tool, raw, cwd):
            starts.setdefault(authority, (io_uid, io_id, ts, protocol, tool, raw))
        if loop_identity_run.authority_heredoc(tool, raw):
            conn.execute(
                "INSERT INTO ah.meta AS m (key, value) VALUES (%s, jsonb_build_object(%s::text, %s::text)::text) "
                "ON CONFLICT (key) DO UPDATE SET value = (m.value::jsonb || EXCLUDED.value::jsonb)::text "
                "WHERE NOT m.value::jsonb @> EXCLUDED.value::jsonb",
                (HEREDOC_KEY, f"{root_key}:{io_uid}", io_uid),
            )
    filtered = {
        authority: entry
        for authority, entry in starts.items()
        if not _is_secondary_authority_rewrite(
            conn,
            session_id=root_id,
            session_agent=session_agent,
            session_profile=session_profile,
            session_cwd=session_cwd,
            authority=authority,
            write_ts=entry[2],
            write_io_id=entry[1],
            write_tool=entry[4],
            write_raw=entry[5],
        )
    }
    runs = sorted(filtered.items(), key=lambda item: (item[1][2], item[0]))
    handed_over = (
        {
            r[0]
            for r in conn.execute(
                "SELECT launch_uid FROM ah.loop_run WHERE launch_uid = ANY(%s) AND root_session_id <> %s",
                ([f"{root_key}:{entry[0]}" for _, entry in runs], root_id),
            )
        }
        if runs
        else set()
    )
    for index, (authority, (io_uid, _io_id, ts, protocol, _tool, _raw)) in enumerate(runs):
        next_ts = next(
            (entry[2] for _, entry in runs[index + 1 :] if f"{root_key}:{entry[0]}" not in handed_over),
            None,
        )
        end_ts, evidence = (next_ts, "next_launch") if next_ts is not None else (root_last, "root_last_event")
        row = conn.execute(
            "INSERT INTO ah.loop_run (launch_uid, root_session_id, status, repo_slug, naming, mode, report_path, "
            "goal_path, launch_ts, end_ts, end_evidence, protocol) VALUES (%s,%s,'resolved',%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (launch_uid) DO UPDATE SET end_ts = EXCLUDED.end_ts, end_evidence = EXCLUDED.end_evidence, "
            "repo_slug = EXCLUDED.repo_slug, report_path = EXCLUDED.report_path, goal_path = EXCLUDED.goal_path, "
            "launch_ts = EXCLUDED.launch_ts, protocol = EXCLUDED.protocol "
            # A run handed to another root (see _bind_run_executors) is that root's to refresh.
            "WHERE ah.loop_run.mode = EXCLUDED.mode AND ah.loop_run.root_session_id = EXCLUDED.root_session_id "
            "RETURNING id",
            (
                f"{root_key}:{io_uid}",
                root_id,
                PurePosixPath(authority).parent.parent.parent.name,
                loop_identity_run.MODE,
                loop_identity_run.MODE,
                loop_identity_run.closeout_path(authority),
                authority,
                ts,
                end_ts,
                evidence,
                protocol,
            ),
        ).fetchone()
        if row:
            _tag_tree(conn, row[0], root_id, ts, next_ts)
    return len(runs)


def _retract_late_orca_lanes(conn: psycopg.Connection, projected: list[str]) -> list[str]:
    """A late closeout or successor can shorten an existing dispatch window."""
    rows = conn.execute(
        """
        WITH detached AS (
            UPDATE ah.session s SET loop_run_id=NULL, loop_link_method=NULL
            FROM ah.loop_run l WHERE l.launch_uid=ANY(%s) AND l.id=s.loop_run_id
              AND l.end_evidence IN ('next_launch','closeout') AND s.loop_link_method='orca'
              AND s.first_event_at >= l.end_ts
            RETURNING s.id, l.id AS run_id, l.launch_uid
        )
        DELETE FROM ah.lane ln USING detached d
        WHERE ln.loop_run_id=d.run_id AND ln.session_id=d.id RETURNING d.launch_uid
        """,
        (projected,),
    ).fetchall()
    return [row[0] for row in rows]


# Runs whose dispatch window can hold an Orca worker, and the workers still without a run in one.
# The search and the check for changes must select the same pairs.
ORCA_WINDOWS_SQL = """
    SELECT l.id, l.root_session_id, l.launch_ts,
           CASE WHEN l.end_evidence='root_last_event' THEN 'infinity'::timestamptz ELSE l.end_ts END AS cutoff,
           r.profile, r.cwd, split_part(l.goal_path, '/', -2) AS folder
    FROM ah.loop_run l JOIN ah.session r ON r.id=l.root_session_id
    WHERE l.mode='run' AND l.goal_path ~ '/codex/run-[0-9]{8}-[1-9][0-9]{0,3}/AUTHORITY[.]md$'
"""
ORCA_WORKER_SQL = """
    s.first_event_at >= w.launch_ts AND s.first_event_at < w.cutoff
    AND s.id<>w.root_session_id AND s.profile=w.profile AND NOT s.is_subagent
    AND (s.root_session_id IS NULL OR s.root_session_id=s.id)
    AND s.orca_task_id IS NOT NULL AND s.loop_run_id IS NULL
"""
# Everything the matching rules read, apart from transcript text. Rename it when those rules change.
ORCA_CHECKED_MARKER = "loops_orca_checked_v1"


def _unlinked_orca_workers(conn: psycopg.Connection) -> dict[str, int]:
    """A digest per unlinked worker of its own, its windows' and its task mapping's stored facts."""
    return {
        str(worker): digest
        for worker, digest in conn.execute(f"""
            WITH windows AS MATERIALIZED (
                SELECT w.*, hashtextextended(w::text, 0) AS digest FROM ({ORCA_WINDOWS_SQL}) w
            ), waiting AS MATERIALIZED (
                SELECT s.id, sum(w.digest) AS windows
                FROM windows w JOIN ah.session s ON {ORCA_WORKER_SQL} GROUP BY s.id
            )
            SELECT s.id, hashtextextended(ROW(
                       n.windows, s.orca_task_id, s.first_event_at, s.git_branch,
                       EXISTS (SELECT 1 FROM ah.loop_run own WHERE own.root_session_id=s.id),
                       c.id, c.is_subagent, c.profile, c.cwd,
                       s.first_event_at BETWEEN c.first_event_at AND c.last_event_at)::text, 0)
            FROM waiting n JOIN ah.session s ON s.id=n.id
            LEFT JOIN ah.orca_task_run tr ON tr.orca_task_id=s.orca_task_id
            LEFT JOIN ah.session c ON c.id=tr.source_session_id
        """)
    }


def refresh_orca_lanes(conn: psycopg.Connection) -> None:
    """Match dispatched roots after structure has resolved task IDs, in either arrival order.

    The first worker prompt must name its own task and this exact run folder. A coordinator
    separate from the root also needs the same checkout and a run-specific worker branch.
    Some task-only dispatches have no task/run pair: require the root's own output in that case.
    That search reads the root's whole window, so match the prompts first (`named`, materialised:
    otherwise the planner may run the search for every worker started in the window).

    A worker that stays unlinked is searched again only when its digest changes, its own session is
    dirty, or the root of a run that its prompt names is dirty. Changed transcript text always marks
    its session dirty.
    """
    with telemetry.operation("postpass.loops_refresh_orca_lanes"):
        saved = conn.execute("SELECT value FROM ah.meta WHERE key=%s", (ORCA_CHECKED_MARKER,)).fetchone()
        before = json.loads(saved[0]) if saved else {"digests": {}, "named_roots": {}}
        digests = _unlinked_orca_workers(conn)
        dirty = {r[0] for r in conn.execute("SELECT session_id FROM dirty_now")}
        search = [
            int(worker)
            for worker, digest in digests.items()
            if before["digests"].get(worker) != digest
            or int(worker) in dirty
            or not dirty.isdisjoint(before["named_roots"].get(worker, ()))
        ]
        named = _match_orca_workers(conn, search) if search else []
        rows: list[tuple[Any, ...]] = list(
            {(sid, loop_id, uid) for sid, _, loop_id, uid in named if loop_id is not None}
        )
        linked = {str(sid) for sid, _, _ in rows}
        searched = {str(sid) for sid in search}
        named_roots = {
            worker: roots
            for worker, roots in before["named_roots"].items()
            if worker in digests and worker not in searched
        }
        for sid, root_id, loop_id, _ in named:
            if loop_id is None:
                named_roots.setdefault(str(sid), []).append(root_id)
        after = {
            "digests": {worker: digest for worker, digest in digests.items() if worker not in linked},
            "named_roots": named_roots,
        }
        if after != before:
            conn.execute(
                "INSERT INTO ah.meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                (ORCA_CHECKED_MARKER, json.dumps(after)),
            )
        # A worker may finish on a later refresh, after the first task ID was linked.
        rows.extend(conn.execute(
            "SELECT s.id, l.id, l.launch_uid FROM dirty_now d JOIN ah.session s ON d.session_id=s.id "
            "JOIN ah.loop_run l ON l.id=s.loop_run_id WHERE s.loop_link_method='orca' "
            "AND NOT s.id=ANY(%s)",
            ([r[0] for r in rows],),
        ).fetchall())
        for sid, loop_id, _ in rows:
            _lane(conn, loop_id, sid, "orca")
        if rows:
            _refresh_progress(conn, [uid for _, _, uid in rows])


def _match_orca_workers(conn: psycopg.Connection, workers: list[int]) -> list[tuple[Any, ...]]:
    """Link these workers where one run owns them. Returns (worker, root, linked run id, launch uid)
    for every run that a worker's prompt names; the last two are NULL for a worker left unlinked."""
    return conn.execute(f"""
            WITH windows AS MATERIALIZED ({ORCA_WINDOWS_SQL}), named AS MATERIALIZED (
                SELECT s.id, s.orca_task_id, s.first_event_at, s.git_branch,
                       w.id AS loop_id, w.root_session_id, w.launch_ts, w.cutoff, w.profile, w.cwd, w.folder
                FROM windows w JOIN ah.session s ON {ORCA_WORKER_SQL} AND s.id=ANY(%s)
                CROSS JOIN LATERAL (
                    SELECT m.text FROM ah.message m WHERE m.session_id=s.id
                    AND m.message_class IN ('human_prompt','queued_prompt')
                    ORDER BY m.seq NULLS LAST,m.ts,m.event_uid LIMIT 1
                ) brief
                WHERE brief.text ~ ('(^|[^[:alnum:]_.-])' || w.folder || '/')
                  AND brief.text ~ ('(^|[^[:alnum:]_])' || s.orca_task_id || '([^[:alnum:]_]|$)')
            ), candidates AS (
                SELECT n.id AS worker, n.loop_id
                FROM named n
                LEFT JOIN ah.orca_task_run tr ON tr.orca_task_id=n.orca_task_id
                LEFT JOIN ah.session c ON c.id=tr.source_session_id
                WHERE NOT EXISTS (SELECT 1 FROM ah.loop_run own WHERE own.root_session_id=n.id)
                  AND (c.id=n.root_session_id
                       OR (c.id<>n.id AND NOT c.is_subagent AND c.profile=n.profile AND c.cwd=n.cwd
                           AND n.first_event_at BETWEEN c.first_event_at AND c.last_event_at
                           AND starts_with(n.git_branch,n.folder || '/'))
                       OR (tr.source_session_id IS NULL AND EXISTS (
                           SELECT 1 FROM ah.tool_io i WHERE i.session_id=n.root_session_id
                             AND i.ts>=n.launch_ts AND i.ts<n.cutoff
                             AND i.output_text ~ ('(^|[^[:alnum:]_])' || n.orca_task_id || '([^[:alnum:]_]|$)'))))
            ), owned AS (
                SELECT worker, min(loop_id) AS loop_id FROM candidates GROUP BY worker HAVING count(*)=1
            ), linked AS (
                UPDATE ah.session s SET loop_run_id=o.loop_id, loop_link_method='orca'
                FROM owned o JOIN ah.loop_run l ON l.id=o.loop_id WHERE s.id=o.worker
                RETURNING s.id, l.id AS loop_id, l.launch_uid
            )
            SELECT n.id, n.root_session_id, k.loop_id, k.launch_uid FROM named n LEFT JOIN linked k ON k.id=n.id
        """, (workers,)).fetchall()


def _tag_batches(conn: psycopg.Connection, roots: list[int]) -> int:
    """An unversioned batch requires both a linked plan and a spawned child's matching report."""
    found = 0
    for sid, key, plan, started, last in conn.execute(
        r"""
        SELECT s.id, s.agent || '/' || s.session_uid || '/' || s.agent_id, min(a.path),
               s.first_event_at, s.last_event_at
        FROM ah.session s JOIN ah.artifact a ON a.session_id=s.id
        WHERE s.id=ANY(%s) AND NOT s.is_subagent AND s.first_event_at IS NOT NULL
          AND (s.root_session_id IS NULL OR s.root_session_id=s.id)
          AND a.action='linked' AND a.kind='document' AND a.evidence_type='assistant_link'
          AND a.path=s.cwd || '/codex/' || split_part(a.path,'/',-2) || '/PLAN.md'
          AND a.path ~ '/codex/batch-[0-9]{8}-[1-9][0-9]{0,3}/PLAN[.]md$'
          AND NOT EXISTS (SELECT 1 FROM ah.loop_run l WHERE l.root_session_id=s.id
                          AND (l.mode IS DISTINCT FROM 'batch' OR l.goal_path<>a.path))
          AND EXISTS (
              SELECT 1 FROM ah.subagent_spawn sp JOIN ah.message m ON m.session_id=sp.child_session_id
              WHERE sp.parent_session_id=s.id AND m.message_class='subagent_report'
                AND m.text ~ ('(^|[^[:alnum:]_.-])' || split_part(a.path,'/',-2) || '([^[:alnum:]_.-]|$)'))
        GROUP BY s.id HAVING count(DISTINCT a.path)=1
        """,
        (roots,),
    ).fetchall():
        folder = PurePosixPath(plan).parent
        if not loop_identity_run.run_name(folder.name.replace("batch-", "run-", 1)):
            continue
        loop = _one_row(conn.execute(
            "INSERT INTO ah.loop_run(launch_uid,root_session_id,repo_slug,naming,mode,goal_path,"
            "launch_ts,end_ts,end_evidence) VALUES (%s,%s,%s,'batch','batch',%s,%s,%s,'root_last_event') "
            "ON CONFLICT (launch_uid) DO UPDATE SET launch_ts=EXCLUDED.launch_ts, end_ts=EXCLUDED.end_ts "
            "RETURNING id",
            (f"{key}:{folder.name}", sid, folder.parent.parent.name, plan, started, last),
        ))[0]
        _tag_tree(conn, loop, sid, started, None)
        found += 1
    return found


EXECUTOR_CANDIDATES_SQL = """
    WITH pairs AS MATERIALIZED (
        SELECT l.id, l.goal_path, l.launch_uid, l.launch_ts, l.end_ts, l.end_evidence,
               p.id AS planner_id, x.id AS executor_id
        FROM ah.loop_run l
        JOIN ah.session p ON p.id = l.root_session_id
        JOIN ah.session x ON NOT x.is_subagent AND x.profile IS NOT DISTINCT FROM p.profile
             AND (x.root_session_id IS NULL OR x.root_session_id = x.id) AND x.id <> p.id
             AND x.first_event_at >= l.launch_ts
             AND (l.end_evidence IS DISTINCT FROM 'closeout' OR x.first_event_at<l.end_ts)
             AND EXISTS (SELECT 1 FROM ah.session k WHERE k.root_session_id=x.id AND k.id<>x.id AND k.is_subagent
                         AND k.first_event_at >= l.launch_ts
                         AND (l.end_evidence IS DISTINCT FROM 'closeout' OR k.first_event_at < l.end_ts))
        WHERE l.mode = %s AND l.launch_ts IS NOT NULL AND l.goal_path IS NOT NULL
          AND (p.id=ANY(%s) OR x.id=ANY(%s))
    ), reads AS MATERIALIZED (
        -- One planner's many runs all meet the same few later sessions, so read each candidate's
        -- transcript once, before the join, and not once per run.
        SELECT i.id, i.session_id, i.agent, i.call_uid, i.ts, i.input_text
        FROM ah.tool_io i
        WHERE i.session_id IN (SELECT executor_id FROM pairs) AND lower(i.tool_name) IN ('read','read_file')
          AND position(%s in i.input_text) > 0 AND NOT COALESCE(i.input_truncated, false)
    )
    SELECT l.id, l.goal_path, x.id, x.agent, x.cwd, i.input_text, i.ts,
           p.id, p.agent, p.cwd, w.id, w.ts, COALESCE(w.call_uid, w.item_uid), w.tool_name, w.input_text,
           EXISTS (SELECT 1 FROM ah.session k
                   WHERE k.root_session_id=p.id AND k.id<>p.id AND k.is_subagent
                     AND k.first_event_at >= l.launch_ts AND k.first_event_at <= x.last_event_at)
    FROM pairs l
    JOIN ah.session p ON p.id = l.planner_id
    JOIN ah.session x ON x.id = l.executor_id
    JOIN reads i ON i.session_id=x.id
         AND (position(split_part(l.goal_path,'/',-2) in i.input_text)>0
              OR starts_with(x.cwd || '/',left(l.goal_path,-length('AUTHORITY.md'))))
    JOIN ah.tool_call t ON t.agent = i.agent AND t.call_uid = i.call_uid AND t.session_id = i.session_id
         AND t.outcome = 'ok' AND t.ended_at IS NOT NULL
         AND (l.end_evidence IS DISTINCT FROM 'closeout' OR t.ended_at < l.end_ts)
    JOIN ah.tool_io w ON w.session_id=p.id
         AND l.launch_uid=p.agent || '/' || p.session_uid || '/' || p.agent_id || ':' || w.io_uid
    ORDER BY l.id, x.first_event_at, x.id, i.ts, i.id
"""

AUTHORITY_EDITS_SQL = """
    SELECT CASE WHEN i.kind = 'call' THEN t.ended_at ELSE o.completed_at END AS completed_at,
           i.kind, COALESCE(i.call_uid, o.call_uid, i.item_uid),
           i.tool_name, i.input_text, i.output_text,
           COALESCE(i.input_truncated, false), COALESCE(i.output_truncated, false)
    FROM ah.tool_io i
    LEFT JOIN ah.tool_call t ON t.agent = i.agent AND t.call_uid = i.call_uid AND t.session_id = i.session_id
    LEFT JOIN ah.tool_op o ON o.agent = i.agent AND o.item_uid = i.item_uid AND o.session_id = i.session_id
    WHERE i.session_id = %s
      AND (COALESCE(position('AUTHORITY.md' in i.input_text) > 0, false) OR COALESCE(i.input_truncated, false))
      AND (i.ts > %s OR (i.ts = %s AND i.id > %s))
      AND lower(i.tool_name) ~ '(^|[.])(write|write_file|edit|edit_file|multiedit|apply_patch|filechange)$'
      AND ((i.kind = 'call' AND t.outcome = 'ok' AND t.ended_at IS NOT NULL) OR
           (i.kind = 'op' AND o.status = 'completed' AND o.completed_at IS NOT NULL
            AND o.is_error IS FALSE AND (o.exit_code IS NULL OR o.exit_code = 0)))
    ORDER BY completed_at, i.ts, i.id
"""


def _read_path(raw: str | None, cwd: str | None) -> str | None:
    """The normalised absolute path a read call's recorded arguments name, else None."""
    from .loop_identity_v3 import _unique

    try:
        args = json.loads(raw or "", object_pairs_hook=_unique)
    except ValueError, RecursionError:
        return None
    paths = [args[k] for k in ("path", "file_path", "Path") if isinstance(args, dict) and k in args]
    if len(paths) != 1 or not isinstance(paths[0], str) or not paths[0]:
        return None
    path = paths[0]
    if not path.startswith("/"):
        if not cwd:
            return None
        path = os.path.join(cwd, path)
    return os.path.normpath(path)


def _dedup_authority_mutations(
    mutations: Sequence[tuple[Any, str, str | None, str, str | None, str | None, bool, bool]],
    read_ts: Any,
    launch_uid: str | None,
) -> list[tuple[str, str | None, bool, bool]]:
    """Keep one representation per underlying mutation completed by `read_ts`, preferring executed ops."""
    ordered: list[str | int] = []
    chosen: dict[str | int, tuple[str, str, str | None, bool, bool]] = {}
    for index, (completed_at, kind, mut_uid, edit_tool, edit_raw, edit_out, in_trunc, out_trunc) in enumerate(
        mutations
    ):
        if completed_at > read_ts:
            break
        if _apply_patch_failed(edit_tool, edit_out):
            continue
        if launch_uid is not None and mut_uid == launch_uid:
            continue
        key: str | int = mut_uid if mut_uid is not None else index
        candidate = (kind, edit_tool, edit_raw, in_trunc, out_trunc)
        if key not in chosen:
            ordered.append(key)
            chosen[key] = candidate
            continue
        prev_kind, _, _, prev_in_trunc, prev_out_trunc = chosen[key]
        prev_trunc = prev_in_trunc or prev_out_trunc
        cur_trunc = in_trunc or out_trunc
        # Prefer a non-truncated record; when equal, prefer the executed FileChange op over the call.
        if (prev_trunc and not cur_trunc) or (prev_trunc == cur_trunc and kind == "op" and prev_kind != "op"):
            chosen[key] = candidate
    return [
        (edit_tool, edit_raw, in_trunc, out_trunc)
        for key in ordered
        for _, edit_tool, edit_raw, in_trunc, out_trunc in (chosen[key],)
    ]


def _effective_authority_body(
    initial_body: str,
    mutations: Sequence[tuple[Any, str, str | None, str, str | None, str | None, bool, bool]],
    authority: str,
    base: str | None,
    read_ts: Any,
    launch_uid: str | None = None,
) -> str | None:
    """Reconstruct `AUTHORITY.md` after the planner's completed structured updates up to `read_ts`."""
    current = initial_body
    for edit_tool, edit_raw, in_trunc, out_trunc in _dedup_authority_mutations(mutations, read_ts, launch_uid):
        if in_trunc or out_trunc:
            if loop_identity_run.truncated_authority_target(
                edit_tool, edit_raw, authority, base, input_truncated=in_trunc
            ):
                return None
            continue
        touched, updated = loop_identity_run.apply_authority_edit(current, edit_tool, edit_raw, authority, base)
        if touched:
            if updated is None:
                return None
            current = updated
    return current


def _bind_run_executors(conn: psycopg.Connection, roots: list[int]) -> None:
    """Prefer the named executing harness over the writer. Keep the original pi fallback."""
    chosen: dict[int, int] = {}
    edit_cache: dict[tuple[int, int], list[tuple[Any, str, str | None, str, str | None, str | None, bool, bool]]] = {}
    for (
        loop_id,
        authority,
        sid,
        agent,
        cwd,
        raw,
        read_ts,
        planner_id,
        writer,
        base,
        write_io_id,
        write_ts,
        write_mut_uid,
        tool,
        write,
        busy,
    ) in conn.execute(EXECUTOR_CANDIDATES_SQL, (loop_identity_run.MODE, roots, roots, "AUTHORITY.md")).fetchall():
        if loop_id in chosen or _read_path(raw, cwd) != authority:
            continue
        initial_body = loop_identity_run.authority_body(tool, write, authority, base)
        if not initial_body:
            continue
        key = (planner_id, write_io_id)
        if key not in edit_cache:
            edit_cache[key] = conn.execute(
                AUTHORITY_EDITS_SQL, (planner_id, write_ts, write_ts, write_io_id)
            ).fetchall()
        body = _effective_authority_body(initial_body, edit_cache[key], authority, base, read_ts, write_mut_uid)
        if not body:
            continue
        init_has_decl, init_declared = _declared_root(initial_body)
        has_decl, declared = _declared_root(body)
        amended = has_decl != init_has_decl or declared != init_declared
        if has_decl:
            if declared != agent or (writer == agent and busy):
                continue
            # A writer that declared itself Root (or left Root unset) and already ran lanes
            # executed the run; a later Root edit is a mid-run transfer, not a pre-run plan revision.
            if amended and (not init_has_decl or init_declared == writer) and busy:
                continue
        elif agent != "pi" or busy:
            continue
        chosen[loop_id] = sid
    # All handovers precede the completion pass, so one executor may take several run folders.
    for loop_id, session_id in chosen.items():
        planner = _one_row(conn.execute("SELECT root_session_id FROM ah.loop_run WHERE id=%s", (loop_id,)))[0]
        # What the planner's own tree tagged onto the run (its scouts, heuristic matches) is not the
        # executor's work: detach it, and the executor's tree is tagged on below.
        detached = [
            r[0]
            for r in conn.execute(
                "UPDATE ah.session SET loop_run_id = NULL, loop_link_method = NULL "
                "WHERE loop_run_id = %s AND id <> %s AND loop_link_method IN ('lineage', 'heuristic') "
                "AND COALESCE(root_session_id, 0) <> %s RETURNING id",
                (loop_id, planner, session_id),
            )
        ]
        if detached:
            conn.execute("DELETE FROM ah.lane WHERE loop_run_id = %s AND session_id = ANY(%s)", (loop_id, detached))
        conn.execute("UPDATE ah.loop_run SET root_session_id = %s WHERE id = %s", (session_id, loop_id))
        conn.execute(
            "UPDATE ah.session SET loop_link_method = 'plan' WHERE id = %s AND loop_run_id = %s", (planner, loop_id)
        )
        # Re-project both the new root and any earlier run still owned by the planner whose window
        # was previously bounded by this run's launch_ts.
        conn.execute("INSERT INTO dirty_now VALUES (%s), (%s) ON CONFLICT DO NOTHING", (session_id, planner))


# The operator's launch line for a run: "Run protocol v5.5: read ..., then ... in codex/run-<date>-<n>/."
_RUN_PROMPT = re.compile(r"\s*Run protocol (v[0-9]+(?:\.[0-9]+)?):")
_RUN_FOLDER = re.compile(r"(?<![\w.-])codex/(run-[0-9]{8}-[1-9][0-9]{0,3})(?![\w-])")

PREPARED_READS_SQL = """
    SELECT x.id, x.agent || '/' || x.session_uid || '/' || x.agent_id, x.cwd, x.last_event_at,
           p.text, i.io_uid, i.input_text, i.ts
    FROM ah.session x
    JOIN LATERAL (SELECT m.text, m.ts FROM ah.message m
                  WHERE m.session_id = x.id AND m.message_class = 'human_prompt'
                    AND m.text ~ '^\\s*Run protocol v[0-9]'
                  ORDER BY m.ts, m.id LIMIT 1) p ON true
    JOIN ah.tool_io i ON i.session_id = x.id AND i.ts >= p.ts AND lower(i.tool_name) IN ('read','read_file')
         AND position('AUTHORITY.md' in i.input_text) > 0 AND NOT COALESCE(i.input_truncated, false)
    JOIN ah.tool_call t ON t.agent = i.agent AND t.call_uid = i.call_uid AND t.session_id = i.session_id
         AND t.outcome = 'ok' AND t.ended_at IS NOT NULL
    WHERE x.id = ANY(%s) AND NOT x.is_stub AND NOT COALESCE(x.is_subagent, false)
      AND (x.root_session_id IS NULL OR x.root_session_id = x.id)
      AND EXISTS (SELECT 1 FROM ah.session k WHERE k.root_session_id = x.id AND k.id <> x.id AND k.is_subagent
                  AND k.first_event_at >= t.ended_at)
    ORDER BY x.first_event_at, x.id, i.ts, i.id
"""

# The runs of this dialect that a read started: their launch is a read's tool I/O, never a write's.
PREPARED_RUNS_SQL = """
    SELECT l.id, l.root_session_id, l.goal_path, l.launch_ts, l.protocol FROM ah.loop_run l
    JOIN ah.session s ON s.id = l.root_session_id
    JOIN ah.tool_io i ON i.agent = s.agent AND i.session_id = s.id AND lower(i.tool_name) IN ('read','read_file')
         -- Compared this way round so the unique (agent, io_uid) index answers it.
         AND i.io_uid = substr(l.launch_uid, length(s.agent || '/' || s.session_uid || '/' || s.agent_id || ':') + 1)
    WHERE l.mode = 'run'
"""

PREPARED_MARKER = "loops_prepared_runs_v1"
AMENDED_HANDOVER_MARKER = "loops_amended_handover_v1"


def _enqueue_amended_handover_roots(conn: psycopg.Connection) -> None:
    """Revisit retained unhanded-over runs whose writer mutated AUTHORITY.md after launch, once."""
    if conn.execute("SELECT 1 FROM ah.meta WHERE key = %s", (AMENDED_HANDOVER_MARKER,)).fetchone():
        return
    conn.execute(
        """
        INSERT INTO dirty_now (session_id)
        SELECT DISTINCT l.root_session_id
        FROM ah.loop_run l
        JOIN ah.session p ON p.id = l.root_session_id
        WHERE l.mode = 'run' AND l.launch_ts IS NOT NULL AND l.goal_path IS NOT NULL
          AND starts_with(l.launch_uid, p.agent || '/' || p.session_uid || '/' || p.agent_id || ':')
          AND EXISTS (
              SELECT 1 FROM ah.tool_io i
              WHERE i.session_id = p.id AND i.ts >= l.launch_ts
                AND l.launch_uid <> p.agent || '/' || p.session_uid || '/' || p.agent_id || ':' || i.io_uid
                AND (COALESCE(position('AUTHORITY.md' in i.input_text) > 0, false) OR COALESCE(i.input_truncated, false))
                AND lower(i.tool_name) ~ '(^|[.])(write|write_file|edit|edit_file|multiedit|apply_patch|filechange)$'
          )
        ON CONFLICT DO NOTHING
        """
    )
    conn.execute(
        "INSERT INTO ah.meta (key, value) VALUES (%s, '1') ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (AMENDED_HANDOVER_MARKER,),
    )


def _enqueue_heredoc_roots(conn: psycopg.Connection) -> None:
    """Revisit a heredoc whose copies now give another answer, for any collected value that decides it.

    That includes the saved time, which no other rule reads. Without a change nothing is revisited, so a
    heredoc nobody ran does not mark its session on every pass.
    """
    digest = _one_row(
        conn.execute(
            "SELECT md5(COALESCE(string_agg(concat_ws(chr(31), machine, path, COALESCE(line1, ''), "
            "COALESCE(protocol, ''), extract(epoch FROM file_mtime)), chr(30) ORDER BY machine, path), '')) "
            "FROM ah.loop_run_metadata WHERE kind = 'authority'"
        )
    )[0]
    changed = conn.execute(
        "INSERT INTO ah.meta AS m (key, value) VALUES (%s, %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value WHERE m.value <> EXCLUDED.value RETURNING 1",
        (HEREDOC_MARKER, digest),
    ).fetchone()
    if not changed:
        return
    runs = _heredoc_runs(conn)
    for write in _heredoc_writes(conn):
        authority = _heredoc_authority(conn, write)
        row = runs.get(write.uid)
        if (row.authority != authority) if row else (authority and not _run_on(conn, authority)):
            conn.execute("INSERT INTO dirty_now VALUES (%s) ON CONFLICT DO NOTHING", (write.session_id,))


def enqueue_prepared_roots(conn: psycopg.Connection) -> None:
    """Revisit unlinked launch sessions and prepared runs when the collected AUTHORITY.md headers change.

    The header can be collected after the root's last transcript line, which marks no session. The first
    pass has no marker and covers every session the catalogue holds; later ones read only the last week's.
    """
    _enqueue_amended_handover_roots(conn)
    _enqueue_heredoc_roots(conn)
    digest = _one_row(
        conn.execute(
            "SELECT md5(COALESCE(string_agg(concat_ws(chr(31), machine, path, COALESCE(line1, ''), "
            "COALESCE(protocol, '')), chr(30) ORDER BY machine, path), '')) "
            "FROM ah.loop_run_metadata WHERE kind = 'authority'"
        )
    )[0]
    saved = conn.execute("SELECT value FROM ah.meta WHERE key = %s", (PREPARED_MARKER,)).fetchone()
    if saved and saved[0] == digest:
        return
    conn.execute(
        r"""
        INSERT INTO dirty_now (session_id)
        SELECT DISTINCT s.id FROM ah.session s JOIN ah.message m ON m.session_id = s.id
        WHERE m.message_class = 'human_prompt' AND m.text ~ '^\s*Run protocol v[0-9]'
          AND s.loop_run_id IS NULL AND NOT s.is_stub AND NOT COALESCE(s.is_subagent, false)
          AND (s.root_session_id IS NULL OR s.root_session_id = s.id)
          AND (%s OR s.last_event_at >= now() - interval '7 days')
        ON CONFLICT DO NOTHING
        """,
        (saved is None,),
    )
    conn.execute(
        f"INSERT INTO dirty_now (session_id) SELECT DISTINCT root_session_id FROM ({PREPARED_RUNS_SQL}) p "
        "ON CONFLICT DO NOTHING"
    )
    conn.execute(
        "INSERT INTO ah.meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (PREPARED_MARKER, digest),
    )


def _authority_copies_agree(conn: psycopg.Connection, authority: str, protocol: str | None) -> bool | None:
    """Whether every collected copy has the folder's header and this protocol; None when there is no copy."""
    place = loop_identity_run.document(authority)
    copies = conn.execute(
        "SELECT line1, protocol FROM ah.loop_run_metadata WHERE kind = 'authority' AND path = %s", (authority,)
    ).fetchall()
    if not place or not copies:
        return None
    return all(p == protocol and loop_identity_run.qualified("authority", place[1], line) for line, p in copies)


def _tag_prepared_runs(conn: psycopg.Connection, roots: list[int]) -> int:
    """Runs whose folder no recorded write created: a planner's shell heredoc, or a file made by hand.

    The root's own transcript must show all of it: an operator launch prompt that names one run folder,
    a completed read of that folder's AUTHORITY.md, then lanes. The collected copies of that file only
    confirm its header and the prompt's protocol. A run with a recorded write always wins.
    """
    found = 0
    tagged: set[int] = set()
    for root_id, root_key, cwd, root_last, prompt, io_uid, raw, ts in conn.execute(
        PREPARED_READS_SQL, (roots,)
    ).fetchall():
        launch = _RUN_PROMPT.match(prompt)
        named = set(_RUN_FOLDER.findall(prompt))
        # A coordinator attaches to another session's run; its prompt names the coordinator protocol.
        if root_id in tagged or not launch or len(named) != 1 or "run-coordinator" in prompt:
            continue
        authority = _read_path(raw, cwd)
        place = loop_identity_run.document(authority)
        if not authority or not place or place[2] != "authority" or place[1] not in named:
            continue
        protocol = launch[1]
        if protocol not in loop_identity_run.RUN_PROTOCOLS or not _authority_copies_agree(conn, authority, protocol):
            continue
        uid = f"{root_key}:{io_uid}"
        if conn.execute(
            "SELECT 1 FROM ah.loop_run l WHERE mode = %s AND launch_uid <> %s AND (goal_path = %s "
            f"OR (root_session_id = %s AND split_part(goal_path, '/', -2) = %s)) AND {NOT_HEREDOC_SQL} LIMIT 1",
            (loop_identity_run.MODE, uid, authority, root_id, place[1]),
        ).fetchone():
            continue
        next_ts = _one_row(
            conn.execute(
                "SELECT min(launch_ts) FROM ah.loop_run WHERE mode = %s AND root_session_id = %s AND launch_ts > %s",
                (loop_identity_run.MODE, root_id, ts),
            )
        )[0]
        end_ts, evidence = (next_ts, "next_launch") if next_ts is not None else (root_last, "root_last_event")
        loop_id = _one_row(
            conn.execute(
                "INSERT INTO ah.loop_run (launch_uid, root_session_id, status, repo_slug, naming, mode, report_path, "
                "goal_path, launch_ts, end_ts, end_evidence, protocol) "
                "VALUES (%s,%s,'resolved',%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (launch_uid) DO UPDATE SET end_ts = EXCLUDED.end_ts, "
                "end_evidence = EXCLUDED.end_evidence, protocol = EXCLUDED.protocol RETURNING id",
                (
                    uid,
                    root_id,
                    PurePosixPath(authority).parent.parent.parent.name,
                    loop_identity_run.MODE,
                    loop_identity_run.MODE,
                    loop_identity_run.closeout_path(authority),
                    authority,
                    ts,
                    end_ts,
                    evidence,
                    protocol,
                ),
            )
        )[0]
        _tag_tree(conn, loop_id, root_id, ts, next_ts)
        tagged.add(root_id)
        found += 1
    return found


def _retract_prepared_runs(conn: psycopg.Connection) -> list[int]:
    """Drop a run started by a read once a collected copy contradicts it or its folder's write is indexed.

    Returns the roots of the dropped runs.

    After a late write its root is then bound to the written run as an ordinary handover.
    """
    dropped = [
        (loop_id, root_id)
        for loop_id, root_id, authority, protocol, written in conn.execute(
            f"SELECT p.id, p.root_session_id, p.goal_path, p.protocol, EXISTS (SELECT 1 FROM ah.loop_run w WHERE w.mode = 'run' "
            f"AND w.goal_path = p.goal_path AND w.id <> p.id AND w.launch_ts < p.launch_ts) "
            f"FROM ({PREPARED_RUNS_SQL}) p"
        ).fetchall()
        if written or _authority_copies_agree(conn, authority, protocol) is False
    ]
    return _drop_runs(conn, dropped)


def _drop_runs(conn: psycopg.Connection, dropped: list[tuple[int, int]]) -> list[int]:
    """Delete (run, root) pairs with their links; the roots, to be tagged again."""
    ids = [loop_id for loop_id, _ in dropped]
    if ids:
        conn.execute(
            "UPDATE ah.session SET loop_run_id = NULL, loop_link_method = NULL WHERE loop_run_id = ANY(%s)", (ids,)
        )
        conn.execute("DELETE FROM ah.loop_run WHERE id = ANY(%s)", (ids,))
    return sorted({root_id for _, root_id in dropped})


# Read by the unique (agent, io_uid) index, never by a scan of a transcript.
HEREDOC_WRITES_SQL = f"""
    SELECT u.uid, s.id, s.agent, s.cwd, s.last_event_at, i.id, i.tool_name, i.input_text, i.ts,
           COALESCE(t.ended_at, o.completed_at)
    FROM ah.meta h CROSS JOIN LATERAL jsonb_each_text(h.value::jsonb) u(uid, io_uid)
    JOIN ah.tool_io i ON i.agent = split_part(u.uid, '/', 1) AND i.io_uid = u.io_uid
    JOIN ah.session s ON s.id = i.session_id
         AND u.uid = s.agent || '/' || s.session_uid || '/' || s.agent_id || ':' || i.io_uid
    LEFT JOIN ah.tool_call t ON t.agent = i.agent AND t.call_uid = i.call_uid AND t.session_id = i.session_id
    LEFT JOIN ah.tool_op o ON o.agent = i.agent AND o.item_uid = i.item_uid AND o.session_id = i.session_id
    WHERE h.key = %s AND NOT s.is_stub AND NOT COALESCE(s.is_subagent, false)
      AND (s.root_session_id IS NULL OR s.root_session_id = s.id)
      AND NOT COALESCE(i.input_truncated, false) AND NOT COALESCE(i.output_truncated, false)
      AND ((i.kind = 'call' AND t.outcome = 'ok' AND t.ended_at IS NOT NULL) OR
           (i.kind = 'op' AND o.status = 'completed' AND o.completed_at IS NOT NULL
            AND o.is_error IS FALSE AND (o.exit_code IS NULL OR o.exit_code = 0)))
      AND {SHELL_RAN_SQL}
    ORDER BY i.ts, i.id
"""


class _HeredocWrite(NamedTuple):
    uid: str
    session_id: int
    agent: str
    cwd: str | None
    last_event_at: Any
    io_id: int
    ts: Any
    ended_at: Any
    found: loop_identity_run.AuthorityHeredoc


class _HeredocRun(NamedTuple):
    id: int
    root_id: int
    authority: str


def _heredoc_writes(conn: psycopg.Connection) -> list[_HeredocWrite]:
    """The noted heredoc writes that still qualify, earliest first."""
    return [
        _HeredocWrite(uid, sid, agent, cwd, last, io_id, ts, ended, found)
        for uid, sid, agent, cwd, last, io_id, tool, raw, ts, ended in conn.execute(
            HEREDOC_WRITES_SQL, (HEREDOC_KEY,)
        ).fetchall()
        if (found := loop_identity_run.authority_heredoc(tool, raw))
    ]


def _heredoc_runs(conn: psycopg.Connection) -> dict[str, _HeredocRun]:
    return {
        uid: _HeredocRun(*row)
        for uid, *row in conn.execute(
            "SELECT l.launch_uid, l.id, l.root_session_id, l.goal_path FROM ah.meta h "
            "CROSS JOIN LATERAL jsonb_object_keys(h.value::jsonb) u(uid) "
            "JOIN ah.loop_run l ON l.launch_uid = u.uid WHERE h.key = %s AND l.mode = 'run'",
            (HEREDOC_KEY,),
        ).fetchall()
    }


def _run_on(conn: psycopg.Connection, authority: str) -> bool:
    """Whether a structured write or a prepared read started a run on this path."""
    return bool(
        conn.execute(
            f"SELECT 1 FROM ah.loop_run l WHERE l.mode = 'run' AND l.goal_path = %s AND {NOT_HEREDOC_SQL} LIMIT 1",
            (authority,),
        ).fetchone()
    )


def _heredoc_authority(conn: psycopg.Connection, write: _HeredocWrite) -> str | None:
    """The one collected AUTHORITY.md this heredoc created, or None.

    The copy must have the body's first line and protocol, fit the target as written and have been
    saved no earlier than the call. Of several, only the one whose checkout holds the session's cwd.
    """
    paths = [
        path
        for (path,) in conn.execute(
            "SELECT path FROM ah.loop_run_metadata WHERE kind = 'authority' AND line1 = %s AND protocol = %s "
            "GROUP BY path HAVING max(file_mtime) >= date_trunc('second', %s::timestamptz)",
            (write.found.line1, write.found.protocol, write.ts),
        )
        if loop_identity_run.heredoc_names(write.found.target, path)
    ]
    if len(paths) > 1:
        cwd = PurePosixPath(write.cwd or "")
        paths = [p for p in paths if cwd.is_relative_to(PurePosixPath(p).parent.parent.parent)]
    if len(paths) != 1:
        return None
    disagrees = conn.execute(
        "SELECT 1 FROM ah.loop_run_metadata WHERE kind = 'authority' AND path = %s "
        "AND (line1 IS DISTINCT FROM %s OR protocol IS DISTINCT FROM %s) LIMIT 1",
        (paths[0], write.found.line1, write.found.protocol),
    ).fetchone()
    return None if disagrees else paths[0]


def _open_heredoc_runs(conn: psycopg.Connection, roots: list[int]) -> list[int]:
    """Runs whose AUTHORITY.md a shell heredoc created: the last resort, after a write and a prepared read.

    The earliest such call claims its folder. Its run is withdrawn once a better source or a
    contradicting copy is indexed. A new row is provisional until `_settle_heredoc_runs`. Returns the
    roots of withdrawn runs.
    """
    runs = _heredoc_runs(conn)
    claimed: dict[str, _HeredocWrite] = {}
    for write in _heredoc_writes(conn):
        authority = _heredoc_authority(conn, write)
        if not authority or authority in claimed or _run_on(conn, authority):
            continue
        # Reading or editing the file first proves that this call only rewrote it.
        if write.uid not in runs and _has_prior_authority_touch(
            conn, write.session_id, authority, write.cwd, write.ts, write.io_id
        ):
            continue
        claimed[authority] = write
    kept = {(write.uid, authority) for authority, write in claimed.items()}
    withdrawn = _drop_runs(
        conn, [(run.id, run.root_id) for uid, run in runs.items() if (uid, run.authority) not in kept]
    )
    for authority, write in claimed.items():
        if write.uid in runs:
            continue
        loop_id = _one_row(
            conn.execute(
                "INSERT INTO ah.loop_run (launch_uid, root_session_id, status, repo_slug, naming, mode, report_path, "
                "goal_path, launch_ts, end_ts, end_evidence, protocol) "
                "VALUES (%s,%s,'resolved',%s,%s,%s,%s,%s,%s,%s,'root_last_event',%s) RETURNING id",
                (
                    write.uid,
                    write.session_id,
                    PurePosixPath(authority).parent.parent.parent.name,
                    loop_identity_run.MODE,
                    loop_identity_run.MODE,
                    loop_identity_run.closeout_path(authority),
                    authority,
                    write.ts,
                    write.last_event_at,
                    write.found.protocol,
                ),
            )
        )[0]
        conn.execute(
            "UPDATE ah.session SET loop_run_id = %s, loop_link_method = 'launch' WHERE id = %s AND loop_run_id IS NULL",
            (loop_id, write.session_id),
        )
    return withdrawn


def _settle_heredoc_runs(conn: psycopg.Connection, roots: list[int]) -> list[int]:
    """Keep a heredoc run only with an executor, or with lanes of a writer that can be its root.

    A writer that names another harness as `Root:` only planned the run, whatever it dispatched.
    Returns the roots to tag again.
    """
    runs = _heredoc_runs(conn)
    dropped, again = [], []
    for write in _heredoc_writes(conn) if runs else ():
        if not (run := runs.get(write.uid)):
            continue
        if _run_on(conn, run.authority):  # a prepared read took the folder in this pass
            dropped.append((run.id, run.root_id))
            continue
        if run.root_id != write.session_id:
            continue
        has_decl, declared = _declared_root(write.found.body)
        dispatched = conn.execute(
            "SELECT 1 FROM ah.session WHERE root_session_id = %s AND id <> %s AND is_subagent AND first_event_at >= %s "
            "LIMIT 1",
            (write.session_id, write.session_id, write.ended_at),
        ).fetchone()
        if not dispatched or (has_decl and declared != write.agent):
            dropped.append((run.id, run.root_id))
            continue
        if write.session_id not in roots:
            continue
        following = _one_row(
            conn.execute(
                "SELECT min(launch_ts) FROM ah.loop_run WHERE mode = 'run' AND root_session_id = %s AND launch_ts > %s",
                (write.session_id, write.ts),
            )
        )[0]
        conn.execute(
            "UPDATE ah.loop_run SET end_ts = %s, end_evidence = %s WHERE id = %s "
            "AND end_evidence IN ('root_last_event', 'next_launch')",
            (following or write.last_event_at, "next_launch" if following else "root_last_event", run.id),
        )
        # The root's other runs were tagged without knowing this one: move the lanes to their windows.
        conn.execute(
            """
            WITH moved AS (
                UPDATE ah.session s SET loop_run_id = NULL, loop_link_method = NULL FROM ah.loop_run l
                WHERE l.id = s.loop_run_id AND l.mode = 'run' AND l.root_session_id = %s
                  AND s.root_session_id = %s AND s.id <> %s AND s.loop_link_method = 'lineage'
                  AND ((l.id <> %s AND l.launch_ts < %s AND s.first_event_at >= %s)
                       OR (l.id = %s AND s.first_event_at >= %s))
                RETURNING s.id, l.id AS run_id
            )
            DELETE FROM ah.lane ln USING moved m WHERE ln.loop_run_id = m.run_id AND ln.session_id = m.id
            """,
            (*[write.session_id] * 3, run.id, write.ts, write.ts, run.id, following),
        )
        _tag_tree(conn, run.id, write.session_id, write.ts, following)
        if following:
            again.append(write.session_id)
    return sorted({*_drop_runs(conn, dropped), *again})


def _refresh_executor_runs(conn: psycopg.Connection, projected: dict[str, loop_identity_run.RunProjection]) -> list[str]:
    """Re-tag a handed-over execution after its exact closeout and successor are known."""
    changed = []
    for uid, loop, owner, start in conn.execute(
        """
        SELECT l.launch_uid,l.id,l.root_session_id,l.launch_ts
        FROM ah.loop_run l JOIN ah.session x ON l.root_session_id=x.id
        WHERE l.launch_uid=ANY(%s) AND l.mode='run'
          AND NOT starts_with(l.launch_uid,x.agent || '/' || x.session_uid || '/' || x.agent_id || ':')
          AND (EXISTS (SELECT 1 FROM dirty_now d JOIN ah.session s ON s.id=d.session_id
                       WHERE COALESCE(s.root_session_id,s.id)=x.id)
               OR EXISTS (SELECT 1 FROM ah.session s WHERE s.loop_run_id=l.id
                          AND s.loop_link_method IN ('lineage','heuristic')
                          AND l.end_evidence IN ('closeout','next_launch') AND s.first_event_at>=l.end_ts)
               OR EXISTS (SELECT 1 FROM ah.session s WHERE s.root_session_id=x.id AND s.id<>x.id
                          AND s.loop_run_id IS NULL AND s.first_event_at>=l.launch_ts
                          AND (l.end_evidence='root_last_event' OR s.first_event_at<l.end_ts)))
        ORDER BY l.launch_ts, l.id
        """,
        (list(projected),),
    ).fetchall():
        value = projected[uid]
        end = value.end or value.following
        conn.execute(
            "UPDATE ah.loop_run l SET end_ts=COALESCE(%s, ("
            "SELECT greatest(max(s.last_event_at),l.launch_ts) FROM ah.session s "
            "WHERE s.id=l.root_session_id OR (s.loop_run_id=l.id AND s.loop_link_method='relaunch'))), "
            "end_evidence=CASE WHEN %s::timestamptz IS NULL THEN 'root_last_event' ELSE 'next_launch' END "
            "WHERE l.id=%s AND (l.end_evidence IS NULL OR l.end_evidence IN ('root_last_event','next_launch'))",
            (end, end, loop),
        )
        if end is not None:
            conn.execute(
                "WITH detached AS (UPDATE ah.session SET loop_run_id=NULL, loop_link_method=NULL "
                "WHERE loop_run_id=%s AND loop_link_method IN ('lineage','heuristic') AND first_event_at >= %s "
                "RETURNING id) DELETE FROM ah.lane WHERE loop_run_id=%s AND session_id IN (SELECT id FROM detached)",
                (loop, end, loop),
            )
        _tag_tree(conn, loop, owner, start, end)
        changed.append(uid)
    return changed


def _refresh_planner_runs(
    conn: psycopg.Connection,
    projected: dict[str, loop_identity_run.RunProjection],
    excluded: set[str],
) -> list[str]:
    """Re-tag a planner's own runs against their updated windows after a handover moves a sibling run."""
    candidates = [uid for uid in projected if uid not in excluded]
    if not candidates:
        return []
    changed = []
    for uid, loop, owner, start in conn.execute(
        """
        SELECT l.launch_uid, l.id, l.root_session_id, l.launch_ts
        FROM ah.loop_run l
        JOIN ah.session x ON l.root_session_id = x.id
        WHERE l.launch_uid = ANY(%s) AND l.mode = 'run'
          AND starts_with(l.launch_uid, x.agent || '/' || x.session_uid || '/' || x.agent_id || ':')
          AND EXISTS (
              SELECT 1 FROM ah.loop_run h
              WHERE h.mode = 'run' AND h.root_session_id <> x.id
                AND starts_with(h.launch_uid, x.agent || '/' || x.session_uid || '/' || x.agent_id || ':')
          )
          AND (EXISTS (SELECT 1 FROM dirty_now d JOIN ah.session s ON s.id = d.session_id
                       WHERE COALESCE(s.root_session_id, s.id) = x.id)
               OR EXISTS (SELECT 1 FROM ah.session s WHERE s.loop_run_id = l.id
                          AND s.loop_link_method IN ('lineage', 'heuristic')
                          AND l.end_evidence IN ('closeout', 'next_launch') AND s.first_event_at >= l.end_ts)
               OR EXISTS (SELECT 1 FROM ah.session s WHERE s.root_session_id = x.id AND s.id <> x.id
                          AND s.loop_run_id IS NULL AND s.first_event_at >= l.launch_ts
                          AND (l.end_evidence = 'root_last_event' OR s.first_event_at < l.end_ts)))
        ORDER BY l.launch_ts, l.id
        """,
        (candidates,),
    ).fetchall():
        value = projected[uid]
        end = value.end or value.following
        if end is not None:
            conn.execute(
                "WITH detached AS (UPDATE ah.session SET loop_run_id=NULL, loop_link_method=NULL "
                "WHERE loop_run_id=%s AND loop_link_method IN ('lineage','heuristic') AND first_event_at >= %s "
                "RETURNING id) DELETE FROM ah.lane WHERE loop_run_id=%s AND session_id IN (SELECT id FROM detached)",
                (loop, end, loop),
            )
        _tag_tree(conn, loop, owner, start, end)
        changed.append(uid)
    return changed


def _tag_tree(conn: psycopg.Connection, loop_id: int, root_id: int, start: Any, end: Any) -> None:
    conn.execute(
        "UPDATE ah.session SET loop_run_id = %s, loop_link_method = 'launch' WHERE id = %s "
        "AND (loop_run_id IS NULL OR loop_run_id = %s)",
        (loop_id, root_id, loop_id),
    )
    members = conn.execute(
        "UPDATE ah.session s SET loop_run_id = %s, loop_link_method = 'lineage' "
        "WHERE s.root_session_id = %s AND s.id <> %s AND s.first_event_at >= %s "
        "AND s.loop_link_method IS DISTINCT FROM 'relaunch' "
        "AND (%s::timestamptz IS NULL OR s.first_event_at < %s) "
        "AND (s.loop_run_id IS NULL OR s.loop_run_id = %s) RETURNING s.id",
        (loop_id, root_id, root_id, start, end, end, loop_id),
    ).fetchall()
    member_ids = [m[0] for m in members]
    # Heuristic: Codex exec sessions started while a lineage session ran a Codex command in the same
    # cwd tree and inside the loop window.
    heuristic = conn.execute(
        "UPDATE ah.session x SET loop_run_id = %s, loop_link_method = 'heuristic' "
        "FROM ah.tool_call t JOIN ah.session ts ON ts.id = t.session_id "
        "WHERE (ts.id = %s OR ts.root_session_id = %s) AND t.meta->>'cmd_verb' = 'codex' "
        "AND x.agent = 'codex' AND x.entrypoint = 'codex_exec' AND x.loop_run_id IS NULL "
        "AND x.first_event_at BETWEEN t.started_at AND COALESCE(t.ended_at, t.started_at + interval '2 hours') "
        "AND t.started_at >= %s AND (%s::timestamptz IS NULL OR t.started_at <= %s) "
        "AND (x.cwd = ts.cwd OR x.cwd LIKE ts.cwd || '/%%' OR ts.cwd LIKE x.cwd || '/%%') RETURNING x.id",
        (loop_id, root_id, root_id, start, end, end),
    ).fetchall()
    for sid, method in [(m, "lineage") for m in member_ids] + [(h[0], "heuristic") for h in heuristic]:
        _lane(conn, loop_id, sid, method)


def _lane_blocks(text: str) -> list[Any]:
    """Every ```lane-return block of a message, in order: a decoded JSON object or UNPARSED."""
    text = text or ""
    values: list[Any] = []
    pos = 0
    while opened := LANE_OPEN.search(text, pos):
        body = opened.end()
        start = len(text) - len(text[body:].lstrip())
        try:
            candidate, end = json.JSONDecoder().raw_decode(text, start)
            close = LANE_CLOSE.match(text, end)
        except ValueError, RecursionError:
            close = None
        if close is None:
            # not one JSON value then a fence: the block runs to the next fence that ends a line
            close = FENCE_LINE_END.search(text, body)
            if close is None:
                break
            candidate = None
        values.append(candidate if isinstance(candidate, dict) else UNPARSED)
        pos = close.end()
    return values


def lane_status(value: dict[str, Any]) -> str | None:
    """Read the declared status from a raw return, including one stored before v3 candidate support."""
    status = value.get("status")
    if "v" in value:
        # Only supported integer versions project status; unknown versions never fall back to the
        # free-form shape. Patch and committed-sha returns share the same status rules.
        valid = (
            type(value["v"]) is int
            and value["v"] in (2, 3)
            and isinstance(value.get("lane"), str)
            and value["lane"].strip()
            and status in (LANE_STATUS_V3 if value["v"] == 3 else LANE_STATUS_V2)
        )
        return status if valid else None
    return status if isinstance(status, str) else None


def _projected(value: Any) -> tuple[Any, str | None]:
    if value is UNPARSED:
        return {"unparsed": True}, None
    return value, lane_status(value)


def parse_lane_returns(text: str) -> list[tuple[Any, str | None]]:
    """(lane_return, return_status) of every ```lane-return block in a message, in order."""
    return [_projected(value) for value in _lane_blocks(text)]


def parse_status_line(text: str) -> tuple[dict[str, str], str] | None:
    """The plain return: a message whose first non-empty line is exactly `Status: <status>`.

    The status is one of complete|partial|blocked|failed. The stored return is only that stated
    status, `{"status": ..., "form": "status_line"}`; nothing else of the message is projected.
    """
    for line in (text or "").splitlines():
        if line.strip():
            match = STATUS_LINE.fullmatch(line)
            return ({"status": match[1], "form": "status_line"}, match[1]) if match else None
    return None


def parse_lane_return(text: str) -> tuple[Any, str | None]:
    """(lane_return, return_status) of the last ```lane-return block in a lane's final message.

    The earlier free-form object (no `v` key) keeps any string `status`. Versioned v2 and v3 objects
    (`"v"` the integer 2 or 3, with a non-blank `lane` and a status allowed by that version) are
    stored whole and give return_status only when both are valid. Other versions are stored whole
    with no return_status. A block that is not a JSON object is {"unparsed": true}. CRLF line endings
    and a closing fence on the JSON's last line are accepted.
    """
    values = _lane_blocks(text)
    return _projected(values[-1]) if values else (None, None)


def _hand_back_header(agent_id: str) -> re.Pattern[str]:
    """The harness frame around a subagent's report relayed to its parent as an agent message."""
    return re.compile(
        r'\A(?:[^\n<][^\n]*\n)?<agent-message from="' + re.escape(agent_id) + r'">\s*\[Subagent hand-back\][^\n]*\n'
    )


def lane_returns(
    conn: psycopg.Connection, session_id: int, agent: str | None, agent_id: str | None, parents: Sequence[int]
) -> list[dict[str, Any]]:
    """Every lane-return of one lane session, oldest first.

    Sources: the session's own final reports, then (Claude or OpenCode) the lane session's last assistant text,
    which is where a Claude subagent writes its final message, then (Claude or OpenCode) subagent hand-backs
    addressed from its agent id and relayed to a parent as an agent message or queued prompt, which
    is the only place a lane resumed after a one-shot hand-back returns again. A copy equal to a
    return already held is the same return, not another. A final report or final message without a
    fenced block gives a return only when its first non-empty line states the status.
    """
    found: list[tuple[Any, int, int, dict[str, Any]]] = []
    seen: set[str] = set()

    def add(source: str, ts: Any, uid: str, text: str, rank: int, keep_equal: bool, plain: bool = False) -> None:
        values = parse_lane_returns(text)
        if not values and plain and (stated := parse_status_line(text)):
            values = [stated]
        for index, (value, status) in enumerate(values):
            key = json.dumps(value, sort_keys=True)
            if not keep_equal and key in seen:
                continue
            seen.add(key)
            entry = {"at": ts.isoformat(), "source": source, "event_uid": uid, "status": status, "return": value}
            found.append((ts, rank, index, entry))

    for uid, ts, text in conn.execute(
        "SELECT event_uid, ts, text FROM ah.message WHERE session_id = %s AND message_class = 'subagent_report' "
        "AND (position('```lane-return' in text) > 0 OR ltrim(text, E' \\t\\r\\n') LIKE 'Status:%%') "
        "ORDER BY ts, byte_offset, id",
        (session_id,),
    ):
        add("report", ts, uid, text, 0, True, plain=True)
    if agent in CLAUDE_FAMILY:
        final = conn.execute(
            "SELECT event_uid, ts, text FROM ah.message WHERE session_id = %s AND message_class = 'assistant_text' "
            "ORDER BY ts DESC, byte_offset DESC, id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        if final:
            add("final_message", final[1], final[0], final[2], 2, False, plain=True)
    if agent in CLAUDE_FAMILY and agent_id and parents:
        header = _hand_back_header(agent_id)
        for uid, ts, text in conn.execute(
            "SELECT event_uid, ts, text FROM ah.message WHERE session_id = ANY(%s) AND agent = %s "
            "AND message_class IN ('agent_message', 'queued_prompt') AND position(%s in text) > 0 "
            "AND position('```lane-return' in text) > 0 ORDER BY ts, byte_offset, id",
            (list(parents), agent, f'<agent-message from="{agent_id}">'),
        ):
            framed = header.match(text)
            if framed:
                add("hand_back", ts, uid, text[framed.end() :], 1, False)
    found.sort(key=lambda item: item[:3])
    return [entry for *_, entry in found]


# A new return form needs a new bounded pass over every lane, not a reset of the old cursor.
LANE_RETURNS_MARKER = "loops_lane_returns_opencode_v3"
LANE_RETURNS_BATCH = 256


def _refresh_lane_returns(conn: psycopg.Connection) -> list[str]:
    """Re-read the returns of lanes indexed before the final-message and status-line sources, once.

    A bounded batch of lanes per pass, in id order behind a transactional cursor. Every lane is
    re-read, a lane that already has a return status included: a later plain return can supersede an
    earlier fenced one. New lanes are read when their sessions change. Returns the runs whose lanes'
    return status changed, so their progress counts are refreshed in the same pass.
    """
    saved = conn.execute("SELECT value FROM ah.meta WHERE key = %s", (LANE_RETURNS_MARKER,)).fetchone()
    if saved and saved[0] == "complete":
        return []
    cursor = int(saved[0]) if saved else 0
    lanes = conn.execute(
        "SELECT l.id, l.loop_run_id, l.session_id, l.link_method, r.launch_uid, l.return_status FROM ah.lane l "
        "JOIN ah.loop_run r ON r.id = l.loop_run_id WHERE l.id > %s ORDER BY l.id LIMIT %s",
        (cursor, LANE_RETURNS_BATCH),
    ).fetchall()
    changed = []
    for lane_id, loop_id, session_id, method, uid, status in lanes:
        _lane(conn, loop_id, session_id, method)
        if _one_row(conn.execute("SELECT return_status FROM ah.lane WHERE id = %s", (lane_id,)))[0] != status:
            changed.append(uid)
    following = str(lanes[-1][0]) if len(lanes) == LANE_RETURNS_BATCH else "complete"
    conn.execute(
        "INSERT INTO ah.meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (LANE_RETURNS_MARKER, following),
    )
    return list(dict.fromkeys(changed))


def _return_lane(entries: Sequence[dict[str, Any]]) -> str | None:
    """The lane a versioned lane-return names, taken from the latest return that names one."""
    for entry in reversed(entries):
        value = entry["return"]
        if (
            isinstance(value, dict)
            and type(value.get("v")) is int
            and value["v"] in (2, 3)
            and isinstance(value.get("lane"), str)
            and value["lane"].strip()
        ):
            return value["lane"].strip()
    return None


def _lane(conn: psycopg.Connection, loop_id: int, session_id: int, method: str) -> None:
    info = conn.execute(
        "SELECT s.agent_type, s.agent_role, s.agent_path, sp.name, sp.child_task_name, sp.requested_type, s.agent, "
        "s.agent_id, s.parent_session_id, s.root_session_id "
        "FROM ah.session s LEFT JOIN ah.subagent_spawn sp ON sp.child_session_id = s.id WHERE s.id = %s LIMIT 1",
        (session_id,),
    ).fetchone()
    agent_type, agent_role, agent_path, spawn_name, task_name, requested, agent, agent_id, parent, root = (
        info or (None,) * 10
    )
    if agent == "pi":
        # a pi child's agent_path and spawn child_task_name end in "<run dir>/run-<i>", never a
        # lane name: the spawn's workflow key or agent, else the child's own agent type
        name = spawn_name or agent_type
    else:
        name = spawn_name or task_name or (agent_path.rsplit("/", 1)[-1] if agent_path else None)
    if not name:
        brief = conn.execute(
            "SELECT m.text FROM ah.subagent_spawn sp JOIN ah.message m ON m.event_uid = sp.spawn_uid || ':brief' "
            "WHERE sp.child_session_id = %s LIMIT 1",
            (session_id,),
        ).fetchone()
        if brief:
            m = LANE_LINE.search(brief[0][:2000])
            name = m.group(1) if m else None
    parents = [p for p in dict.fromkeys((parent, root)) if p is not None and p != session_id]
    returns = lane_returns(conn, session_id, agent, agent_id, parents)
    # The lane's own return names it; a spawn name, agent path or agent type is only a fallback.
    name = _return_lane(returns) or name
    lane_return, return_status = (returns[-1]["return"], returns[-1]["status"]) if returns else (None, None)
    conn.execute(
        "INSERT INTO ah.lane (loop_run_id, session_id, lane_name, role, link_method, return_status, lane_return, returns) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (loop_run_id, session_id) DO UPDATE SET "
        "lane_name = COALESCE(EXCLUDED.lane_name, lane.lane_name), role = COALESCE(EXCLUDED.role, lane.role), "
        # A new invalid report clears the previous status. No report preserves the previous pair.
        "return_status = CASE WHEN EXCLUDED.lane_return IS NULL THEN lane.return_status ELSE EXCLUDED.return_status END, "
        "lane_return = COALESCE(EXCLUDED.lane_return, lane.lane_return), "
        "returns = COALESCE(EXCLUDED.returns, lane.returns)",
        (
            loop_id,
            session_id,
            name,
            agent_type or agent_role or requested,
            method,
            return_status,
            Jsonb(lane_return) if lane_return is not None else None,
            Jsonb(returns) if returns else None,
        ),
    )

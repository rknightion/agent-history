"""Compare declared handovers with observed call settings and explicit root evidence."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime

from . import run_refusals
from .loops import lane_status

# One snapshot for sessions, root dispatches and root tool output. Never send transcripts or
# command lines to the report. Read the recorded return, not the historical status projection.
SQL = r"""
WITH runs AS (
    -- An unfinished launch's fallback end is only the root's last observed event.
    SELECT r.id AS run, r.root_session_id AS root, r.launch_ts,
           COALESCE(CASE WHEN live.status='finished' THEN r.end_ts END,'infinity') AS end_ts,
           s.namespace, s.profile
    FROM ah.loop_run r JOIN ah.session s ON s.id=r.root_session_id
    LEFT JOIN ah.loops live USING (launch_uid)
    WHERE r.id=ANY({ids}) AND ({ns} IS NULL OR s.namespace=ANY({ns}))
), roots AS (
    SELECT * FROM runs
    UNION ALL
    SELECT r.run, s.id, r.launch_ts, r.end_ts, s.namespace, s.profile
    FROM runs r JOIN ah.session s ON s.loop_run_id=r.run AND s.loop_link_method='relaunch'
    WHERE s.id<>r.root AND ({ns} IS NULL OR s.namespace=ANY({ns}))
), members AS (
    SELECT r.run, r.root AS sid, r.launch_ts, r.end_ts, r.namespace, r.profile,
           'root' AS role, NULL::jsonb AS raw FROM roots r
    UNION ALL
    SELECT r.run, s.id, r.launch_ts, r.end_ts, s.namespace, s.profile, l.role, l.lane_return
    FROM runs r
    JOIN ah.lane l ON l.loop_run_id=r.run
    JOIN ah.session s ON s.id=l.session_id
    WHERE EXISTS (SELECT 1 FROM roots x WHERE x.run=r.run AND x.namespace=s.namespace)
      AND NOT EXISTS (SELECT 1 FROM roots x WHERE x.run=r.run AND x.root=s.id)
), spawns AS (
    SELECT r.run, p.child_session_id, p.spawned_at, p.requested_model, p.reasoning_effort
    FROM roots r JOIN ah.subagent_spawn p ON p.parent_session_id=r.root
    WHERE p.spawned_at>=r.launch_ts AND p.spawned_at<r.end_ts
      AND (p.child_session_id IS NOT NULL OR p.launch_status IN ('launched','async_launched'))
      AND (p.child_session_id IS NULL OR EXISTS (
        SELECT 1 FROM ah.session c WHERE c.id=p.child_session_id AND c.namespace=r.namespace))
      AND coalesce(p.launch_status,'') NOT IN ('error','failed')
), sessions AS (
    SELECT m.run, m.sid, m.namespace, m.profile, m.role, s.agent,
           (SELECT jsonb_object_agg(k,v) FROM jsonb_each(
               CASE WHEN jsonb_typeof(m.raw)='object' THEN m.raw END) AS raw(k,v)
            WHERE k IN ('v','lane','status','task','sha','patch_sha256')) AS raw,
           (SELECT jsonb_agg(DISTINCT jsonb_build_array(p.requested_model,p.reasoning_effort))
            FROM spawns p WHERE p.run=m.run AND p.child_session_id=m.sid) AS requests,
           (SELECT jsonb_agg(groups) FROM (
               SELECT c.model, c.effort, c.requested_model, count(*) AS calls
               FROM ah.llm_call c
               WHERE c.session_id=m.sid AND c.ts>=m.launch_ts AND c.ts<m.end_ts
                 AND c.model IS DISTINCT FROM '<synthetic>' AND NOT c.is_api_error
                 AND c.stop_reason IS DISTINCT FROM 'usage:subagent'
               GROUP BY 1,2,3 ORDER BY 1,2,3
           ) groups) AS settings
    FROM members m JOIN ah.session s ON s.id=m.sid
)
SELECT run, 'session' AS kind, NULL::timestamptz AS at, NULL::text AS args,
       row_to_json(s)::text AS payload, NULL::bigint AS sequence FROM sessions s
UNION ALL
SELECT run,'spawn',spawned_at,NULL,NULL,NULL FROM spawns
UNION ALL
SELECT r.run, io.agent, io.ts, io.input_text, o.body, io.id
FROM roots r JOIN ah.tool_io io ON io.session_id=r.root AND io.namespace=r.namespace
CROSS JOIN LATERAL (SELECT COALESCE(NULLIF(io.stdout_text,''),io.output_text) AS body) o
WHERE io.ts>=r.launch_ts AND io.ts<r.end_ts AND io.kind='call'
  AND io.tool_name IN (
      'bash','Bash','functions.bash','run_command','exec_command','shell','watch_process','watch_start'
  )
  AND io.input_truncated IS NOT TRUE AND io.output_truncated IS NOT TRUE
  AND octet_length(io.input_text)<=16384 AND octet_length(o.body)<=120000
  AND (o.body LIKE '%"outcomes"%' OR o.body LIKE '%"capacity"%')
UNION ALL
SELECT r.run, 'pi_watch', m.ts, NULL, (m.detail->'details'->'receipt')::text, m.id
FROM roots r JOIN ah.message m ON m.session_id=r.root AND m.namespace=r.namespace
WHERE m.ts>=r.launch_ts AND m.ts<r.end_ts AND m.agent='pi'
  AND m.message_class='hook_output' AND m.detail->>'source'='loop-watch'
  AND jsonb_typeof(m.detail->'details'->'receipt')='object'
  AND octet_length((m.detail->'details'->'receipt')::text)<=120000
  AND CASE
      WHEN jsonb_typeof(m.detail->'details'->'receipt'->'tail')='array' THEN EXISTS (
          SELECT 1 FROM jsonb_array_elements_text(m.detail->'details'->'receipt'->'tail') t(line)
          WHERE strpos(t.line, '"outcomes"') > 0 OR strpos(t.line, '"capacity"') > 0
      )
      ELSE FALSE
  END
UNION ALL
SELECT r.run, 'pi_watch_read', rd.ts,
       json_build_object('watch', ws.input_text, 'read', rd.input_text,
                         'id', substring(ws.output_text FROM 10))::text,
       rd.output_text, rd.id
FROM roots r
JOIN ah.tool_io ws ON ws.session_id=r.root AND ws.namespace=r.namespace
  AND ws.agent='pi' AND ws.kind='call' AND ws.tool_name='watch_start'
  AND ws.ts>=r.launch_ts AND ws.ts<r.end_ts
  AND ws.input_truncated IS NOT TRUE AND ws.output_truncated IS NOT TRUE
  AND octet_length(ws.input_text)<=16384
  AND ws.output_text ~ '^watch-id=[A-Za-z0-9_-]{{1,128}}$'
JOIN ah.tool_io rd ON rd.session_id=r.root AND rd.namespace=r.namespace
  AND rd.agent='pi' AND rd.kind='call' AND rd.tool_name='read'
  AND rd.ts>=ws.ts AND rd.ts<r.end_ts
  AND rd.input_truncated IS NOT TRUE AND rd.output_truncated IS NOT TRUE
  AND octet_length(rd.input_text)<=16384 AND octet_length(rd.output_text)<=120000
  AND position('/receipts/' || substring(ws.output_text FROM 10) || '.json' in rd.input_text) > 0
  AND (strpos(rd.output_text, '\"outcomes\"') > 0 OR strpos(rd.output_text, '\"capacity\"') > 0
       OR strpos(rd.output_text, '"outcomes"') > 0 OR strpos(rd.output_text, '"capacity"') > 0)
ORDER BY run, at NULLS FIRST, sequence
"""


def _setting(values):
    known = {value for value in values if value}
    if not known:
        return "unknown"
    if len(known) > 1 or not all(values):
        return "mixed"
    return known.pop()


def _digest(value, length=40):
    if isinstance(value, str) and re.fullmatch(f"[a-fA-F0-9]{{{length}}}", value):
        return value.lower()
    return None


def _session(record):
    groups = record.pop("settings") or []
    requests = record.pop("requests") or []
    raw = record.pop("raw") or {}
    model = _setting([g["model"] for g in groups])
    effort = _setting([g["effort"] for g in groups])
    requested = [m for m, _ in requests]
    if not any(requested):
        requested = [g["requested_model"] for g in groups]
    status = lane_status(raw)
    return dict(
        **record,
        calls=sum(g["calls"] for g in groups),
        settings=groups,
        requested_model=_setting(requested),
        requested_effort=_setting([e for _, e in requests]),
        model=model,
        effort=effort,
        status=status,
        task=raw.get("task") if isinstance(raw.get("task"), str) else None,
        sha=_digest(raw.get("sha")) if status else None,
        patch_sha256=_digest(raw.get("patch_sha256"), 64) if status else None,
    )


def _count(n):
    return type(n) is int and n >= 0


def _name(value):
    return value if isinstance(value, str) and value.strip() else None


def _capacity(run, data, event_at):
    cap = data.get("capacity")
    if not isinstance(cap, dict):
        return None
    when = data.get("at")
    try:
        at = datetime.fromisoformat(when)
    except ValueError, TypeError:
        return None
    if not at.tzinfo or abs((at - event_at).total_seconds()) > 120:
        return None
    return {
        "run": run,
        "at": when,
        "effective_ceiling": cap.get("effective_ceiling"),
        "ceiling_source": cap.get("ceiling_source"),
        "live": cap.get("live"),
        "runnable": cap.get("runnable"),
        "held_tasks": cap.get("held_tasks", data.get("held_tasks")),
        "hold_reasons": cap.get("hold_reasons", data.get("hold_reasons")),
        "dispatched_at": None,
        "dispatch_delay_s": None,
    }


def _exit_ok(exit_code, program, data):
    return exit_code == 0 or (
        exit_code == 124 and program == "run-drive" and data.get("verb") == "drain"
    )


def _decode_watch(raw_args, payload, *, require_match):
    try:
        receipt = json.loads(payload, object_pairs_hook=run_refusals._unique)
    except ValueError, RecursionError:
        return None
    if not isinstance(receipt, dict) or receipt.get("phase") not in ("done", "failed"):
        return None
    res = receipt.get("result")
    if not (
        isinstance(res, dict)
        and res.get("deadline_hit") is False
        and "signal" in res
        and res["signal"] is None
        and type(res.get("exit_code")) is int
    ):
        return None
    cmd_str = receipt.get("command")
    if not isinstance(cmd_str, str) or len(cmd_str) > run_refusals.MAX_INPUT:
        return None
    if require_match:
        if not isinstance(raw_args, str) or len(raw_args) > 2 * run_refusals.MAX_INPUT + 1024:
            return None
        try:
            meta = json.loads(raw_args, object_pairs_hook=run_refusals._unique)
        except ValueError, RecursionError:
            return None
        if not isinstance(meta, dict):
            return None
        watch_id = meta.get("id")
        watch_args = run_refusals._object(meta.get("watch"))
        read_args = run_refusals._object(meta.get("read"))
        paths = (
            [read_args[k] for k in ("path", "file_path") if k in read_args]
            if read_args is not None
            else []
        )
        read_path = paths[0] if len(paths) == 1 else None
        offset = read_args.get("offset") if read_args is not None else None
        if not (
            isinstance(watch_id, str)
            and watch_id
            and isinstance(read_path, str)
            and read_path.endswith(f"/receipts/{watch_id}.json")
            and read_args is not None
            and not isinstance(offset, bool)
            and offset in (None, 1)
            and read_args.get("limit") is None
            and run_refusals._command("pi", watch_args) == cmd_str
        ):
            return None
    command = run_refusals._invocation("pi", {"command": cmd_str})
    if not command or not command[1]:
        return None
    tail = receipt.get("tail")
    if not isinstance(tail, list) or not tail or not all(isinstance(line, str) for line in tail):
        return None
    try:
        data = json.loads("\n".join(tail), object_pairs_hook=run_refusals._unique)
    except ValueError, RecursionError:
        return None
    if not isinstance(data, dict) or not _exit_ok(res["exit_code"], command[0], data):
        return None
    try:
        finished = datetime.fromisoformat(receipt.get("last_observed_at"))
    except ValueError, TypeError:
        finished = None
    # A finished receipt is not rewritten, so its last observation is when the command finished.
    return command[0], data, finished if finished and finished.tzinfo else None


def _decode_shell(kind, raw_args, payload):
    command = run_refusals._invocation(kind, run_refusals._object(raw_args))
    if not command or not command[1]:
        return None
    body = payload
    exit_code = 0
    frame_re = {"codex": run_refusals.CODEX_FRAME, "pi": run_refusals.WATCH_FRAME}.get(kind)
    if frame_re and (frame := frame_re.match(body)):
        exit_code = int(frame[1])
        body = body[frame.end() :]
    try:
        data = json.loads(body, object_pairs_hook=run_refusals._unique)
    except ValueError, RecursionError:
        return None
    if not isinstance(data, dict) or not _exit_ok(exit_code, command[0], data):
        return None
    return command[0], data


def _evidence(events):
    latest = {}
    capacity = {}
    previous = {}
    timed = []
    for row in events:
        event_at, decoded = datetime.fromisoformat(row["at"]), None
        if row["kind"] in ("pi_watch", "pi_watch_read"):
            if watched := _decode_watch(
                row.get("args"), row["payload"], require_match=row["kind"] == "pi_watch_read"
            ):
                program, data, finished = watched
                decoded, event_at = (program, data), finished or event_at
        elif row["kind"] != "spawn":
            decoded = _decode_shell(row["kind"], row["args"], row["payload"])
        timed.append((int(row["run"]), event_at, row, decoded))
    # A receipt can be read long after its command finished, so order by the command's time.
    for run, event_at, row, decoded in sorted(timed, key=lambda item: item[:2]):
        if row["kind"] == "spawn":
            # Count one dispatch per observed interval. A later snapshot closes the interval
            # even if no work was dispatched, so elapsed time never crosses a known hold.
            if cap := previous.pop(run, None):
                live, limit, ready = (cap[k] for k in ("live", "effective_ceiling", "runnable"))
                delay = (event_at - datetime.fromisoformat(cap["at"])).total_seconds()
                if (
                    all(_count(n) for n in (live, limit, ready))
                    and ready
                    and live < limit
                    and delay >= 0
                ):
                    cap["dispatched_at"] = row["at"]
                    cap["dispatch_delay_s"] = delay
            continue
        if decoded is None:
            continue
        program, data = decoded
        if (
            program == "run-coordinator"
            and (cap := _capacity(run, data, event_at))
            and (run, cap["at"]) not in capacity
        ):
            previous[run] = capacity[run, cap["at"]] = cap
        if program != "run-drive" or not isinstance(data.get("outcomes"), list):
            continue
        # One observation can carry several origins for the same final head. Replace all
        # earlier origins for that PR together, so stale heads cannot survive a repair.
        observed = defaultdict(list)
        for item in data["outcomes"]:
            if not isinstance(item, dict):
                continue
            repo, pr = item.get("repo"), item.get("pr")
            if not (
                isinstance(repo, str)
                and re.fullmatch(r"[\w.-]+/[\w.-]+", repo)
                and _count(pr)
                and pr
            ):
                continue
            group = observed[run, repo.lower(), pr]
            if item not in group:
                group.append(item)
        latest.update(observed)
    return latest, list(capacity.values())


def _link(session, latest):
    """Only an unambiguous full commit or patch digest joins a task to a PR."""
    sha, patch = session["sha"], session["patch_sha256"]
    matches = []
    for (run, repo, pr), items in latest.items():
        if run != session["run"]:
            continue
        heads = {_digest(i.get("head")) for i in items}
        for item in items:
            commit, digest = _digest(item.get("sha")), _digest(item.get("patch_sha256"), 64)
            if (sha and sha == commit or patch and patch == digest) and not (
                sha and commit and sha != commit or patch and digest and patch != digest
            ):
                if len(heads) != 1:
                    return
                matches.append((repo, pr, item, len(items) > 1))
    if len(matches) != 1:
        return
    repo, pr, item, shared = matches[0]
    head, review = _digest(item.get("head")), _digest(item.get("review_head"))
    session.update(repo=repo, pr=pr, sha=sha or _digest(item.get("sha")), head=head, shared=shared)
    if head:
        session.update(
            review_head=review,
            review_changed=review != head if review else None,
            verdict=_name(item.get("verdict")) if review == head else None,
            checks=_name(item.get("checks")),
            merged=item.get("merged") if isinstance(item.get("merged"), bool) else None,
            repairs=item.get("repairs") if _count(item.get("repairs")) else None,
        )


def report(ids, ns, query):
    """Return scoped launch observations. Never substitute process completion for a result."""
    sessions, events = [], []
    for row in query(SQL.format(ids=ids, ns=ns), {}):
        if row["kind"] == "session":
            sessions.append(_session(json.loads(row["payload"])))
        else:
            events.append(row)
    latest, capacity = _evidence(events)
    heads = defaultdict(list)
    for s in sessions:
        _link(s, latest)
        if s.get("head"):
            heads["github.com/" + s["repo"], s["head"]].append(s)
    if heads:
        # CI context belongs to the repository collector, not the launching agent profile.
        targets = [{"repo_slug": r, "head_sha": h} for r, h in heads]
        counts = query(
            """
            SELECT t.*,count(c.run_id) AS runs
            FROM jsonb_to_recordset(:'targets'::jsonb) t(repo_slug text,head_sha text)
            LEFT JOIN ah.ci_run c USING(repo_slug,head_sha)
            GROUP BY 1,2
        """,
            {"targets": json.dumps(targets)},
        )
        for row in counts:
            linked = heads[row["repo_slug"], row["head_sha"]]
            for session in linked:
                session["ci_runs"] = int(row["runs"])
                session["shared"] |= len(linked) > 1
    sessions.sort(key=lambda s: (s["run"], s["role"] != "root", s["sid"]))
    lanes = [s for s in sessions if s["role"] != "root"]
    gaps = {
        field: sum(s.get(field) is None for s in lanes)
        for field in ("status", "task", "sha", "head", "checks", "verdict", "merged", "repairs")
    }
    gaps["ci_runs"] = sum(not s.get("ci_runs") for s in lanes)
    return {"sessions": sessions, "capacity": capacity, "missing": gaps}

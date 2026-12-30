-- Revisit the sessions that may have created a run's AUTHORITY.md from a shell heredoc. Start from the
-- collected paths that have no run and read only the sessions active around the folder's date, each
-- through tool_io_session_idx. The post-pass still checks the call, its body and the path.
INSERT INTO ah.dirty_session (session_id)
SELECT DISTINCT s.id
FROM ah.loop_run_metadata m
CROSS JOIN LATERAL (
    SELECT to_date(substring(m.line1 FROM 'run-([0-9]{8})-'), 'YYYYMMDD')::timestamptz AS day
) d
JOIN ah.session s ON NOT s.is_stub AND NOT COALESCE(s.is_subagent, false)
 AND (s.root_session_id IS NULL OR s.root_session_id = s.id)
 AND s.first_event_at < d.day + interval '2 days' AND s.last_event_at >= d.day - interval '1 day'
CROSS JOIN LATERAL (
    SELECT 1 FROM ah.tool_io i
    WHERE i.session_id = s.id AND i.ts >= d.day - interval '1 day' AND i.ts < d.day + interval '2 days'
      AND lower(i.tool_name) ~ '(^|[.])(bash|exec_command|shell|run_command)$'
      AND position('<<' IN i.input_text) > 0 AND position(m.line1 IN i.input_text) > 0
    LIMIT 1
) w
WHERE m.kind = 'authority' AND m.line1 IS NOT NULL AND m.protocol IN ('v5', 'v5.5')
  AND NOT EXISTS (SELECT 1 FROM ah.loop_run l WHERE l.mode = 'run' AND l.goal_path = m.path)
ON CONFLICT DO NOTHING;

-- Distinct merged pull requests in the run folder's census.csv, on its run_closeout row. The collector
-- fills it for every folder still on disk. That change refreshes seen_at, which selects the run again,
-- finished or not, so no run needs a requeue here.
ALTER TABLE ah.loop_run_metadata ADD COLUMN IF NOT EXISTS merged_count integer;
COMMENT ON COLUMN ah.loop_run.merged_prs IS
    'Merged pull requests: the explicit total of the last verified full closeout write, else the collected census count. NULL if unknown.';

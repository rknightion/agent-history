-- Requeue uncoded post-rollout candidates for the next refresh, as in migration 073.
-- The projector checks the executable and its allowlist before assigning a code.
INSERT INTO ah.error_classification_pending(row_type,row_id,session_id)
SELECT 1,c.id,c.session_id FROM ah.tool_call c JOIN ah.tool_io i
  ON i.agent=c.agent AND i.io_uid=c.call_uid AND i.session_id=c.session_id AND i.kind='call'
WHERE c.refusal_code IS NULL
  AND c.tool_name IN ('Bash','bash','functions.bash','exec_command','shell','watch_process','run_command')
  AND c.started_at >= timestamptz '2026-12-02 17:13:57+00'
  AND ah.in_run_refusal_scope(c.agent,c.tool_name,c.started_at)
  AND c.tool_family IS DISTINCT FROM 'mcp'
  AND c.denial_kind IS NULL
  AND c.outcome IS DISTINCT FROM 'denied'
  AND c.outcome IS DISTINCT FROM 'interrupted'
  AND c.outcome IS DISTINCT FROM 'timeout'
  AND c.timed_out IS NOT TRUE
  AND c.interrupted IS NOT TRUE
  AND c.deadline_hit IS NOT TRUE
  AND i.input_truncated IS NOT TRUE
  AND i.output_truncated IS NOT TRUE
  AND (strpos(left(i.stderr_text,1024),'refused:') > 0
       OR strpos(left(i.stdout_text,1024),'refused:') > 0
       OR strpos(left(i.output_text,1024),'refused:') > 0
       OR (c.agent='codex' AND strpos(left(i.result_json,16384),'refused:') > 0))
ON CONFLICT DO NOTHING;

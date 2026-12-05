-- Run-tool refusals inside a command sequence (a tool followed by other commands, a cd or timeout
-- before it, a tool at the head of a pipeline) are now attributed from the tool's own first output
-- line. Rows indexed before that change keep a NULL code, so queue every still uncoded candidate
-- for the next successful refresh. The candidate test is migration 065's, restricted to rows with
-- no code: a coded row is already requeued by any later change to its evidence. Idempotent.
INSERT INTO ah.error_classification_pending(row_type,row_id,session_id)
SELECT 1,c.id,c.session_id FROM ah.tool_call c JOIN ah.tool_io i
  ON i.agent=c.agent AND i.io_uid=c.call_uid AND i.session_id=c.session_id AND i.kind='call'
WHERE c.refusal_code IS NULL
  AND c.tool_name IN ('Bash','bash','functions.bash','exec_command','shell','watch_process')
  AND c.started_at >= timestamptz '2026-12-02 17:13:57+00'
  AND ah.in_run_refusal_scope(c.agent,c.tool_name,c.started_at)
  AND i.input_truncated IS NOT TRUE AND i.output_truncated IS NOT TRUE
  AND (strpos(left(i.stderr_text,1024),'refused:') > 0 OR strpos(left(i.stdout_text,1024),'refused:') > 0 OR
       strpos(left(i.output_text,1024),'refused:') > 0 OR
       (c.agent='codex' AND strpos(left(i.result_json,16384),'refused:') > 0))
ON CONFLICT DO NOTHING;

-- Admit newly added run-tool refusal codes (backfill uncoded post-rollout candidates) and add
-- separate deterministic `[guard:<id>]` projection storage, triggers, and bounded backfill.

ALTER TABLE ah.tool_call ADD COLUMN guard_code text;
COMMENT ON COLUMN ah.tool_call.guard_code IS
    'Allowlisted [guard:<id>] code from a verified harness guard-denial envelope. NULL means no attributable recognised guard denial.';

CREATE INDEX tool_call_guard_code_idx
    ON ah.tool_call (guard_code, started_at)
    WHERE guard_code IS NOT NULL;

-- Publish I/O and call updates relevant to `guard_code` that migration 051 does not already cover.
CREATE FUNCTION ah.guard_code_io_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE call record;
BEGIN
    SELECT id,session_id INTO call FROM ah.tool_call
    WHERE agent=NEW.agent AND call_uid=NEW.io_uid
      AND (guard_code IS NOT NULL
           OR (tool_family IS DISTINCT FROM 'mcp'
               AND exit_code IS NULL
               AND (strpos(left(NEW.output_text,16384),'[guard:') > 0
                    OR strpos(left(NEW.result_json,16384),'[guard:') > 0)));
    IF FOUND THEN
        PERFORM ah.queue_error_classification(1::smallint,call.id,call.session_id);
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER guard_code_io_changed
AFTER UPDATE OF session_id,kind,output_truncated,stdout_text,result_json ON ah.tool_io
FOR EACH ROW WHEN ((OLD.session_id,OLD.kind,OLD.output_truncated,OLD.stdout_text,OLD.result_json)
                   IS DISTINCT FROM (NEW.session_id,NEW.kind,NEW.output_truncated,NEW.stdout_text,NEW.result_json))
EXECUTE FUNCTION ah.guard_code_io_changed();

CREATE FUNCTION ah.guard_code_call_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM ah.queue_error_classification(1::smallint,NEW.id,NEW.session_id);
    RETURN NULL;
END $$;
CREATE TRIGGER guard_code_call_changed
AFTER UPDATE OF tool_family,deadline_hit ON ah.tool_call
FOR EACH ROW WHEN ((OLD.tool_family,OLD.deadline_hit) IS DISTINCT FROM (NEW.tool_family,NEW.deadline_hit)
   AND (OLD.guard_code IS NOT NULL
        OR (NEW.tool_family IS DISTINCT FROM 'mcp' AND NEW.exit_code IS NULL)))
EXECUTE FUNCTION ah.guard_code_call_changed();

-- Requeue still-uncoded post-2026-12-02 run-tool refusal candidates so newly admitted codes
-- (run-check: return-invalid, invalid-loop-md, invalid-state; run-coordinator: no-runnable,
-- at-ceiling) backfill on the next refresh. Idempotent.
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

-- Bounded backfill for any post-2026-12-02 tool calls that already carry a `[guard:<id>]` token:
-- (a) denied or errored calls across all tools and harnesses (uses tool_call_error_idx), and
-- (b) Codex direct PreToolUse hook blocks whose parsed outcome is `ok` (uses tool_call_name_idx).
INSERT INTO ah.error_classification_pending(row_type,row_id,session_id)
SELECT 1,c.id,c.session_id FROM ah.tool_call c JOIN ah.tool_io i
  ON i.agent=c.agent AND i.io_uid=c.call_uid AND i.session_id=c.session_id AND i.kind='call'
WHERE c.guard_code IS NULL
  AND c.error_class IN ('denied','validation_error','not_found','permission','network','tool_error','other')
  AND c.started_at >= timestamptz '2026-12-02 17:13:57+00'
  AND c.tool_family IS DISTINCT FROM 'mcp'
  AND c.exit_code IS NULL
  AND c.timed_out IS NOT TRUE
  AND c.interrupted IS NOT TRUE
  AND c.deadline_hit IS NOT TRUE
  AND i.output_truncated IS NOT TRUE
  AND (strpos(left(i.output_text,16384),'[guard:') > 0
       OR strpos(left(i.result_json,16384),'[guard:') > 0)
ON CONFLICT DO NOTHING;

INSERT INTO ah.error_classification_pending(row_type,row_id,session_id)
SELECT 1,c.id,c.session_id FROM ah.tool_call c JOIN ah.tool_io i
  ON i.agent=c.agent AND i.io_uid=c.call_uid AND i.session_id=c.session_id AND i.kind='call'
WHERE c.guard_code IS NULL
  AND c.agent = 'codex'
  AND c.tool_name IN ('exec_command','shell_command','shell','Bash','apply_patch','edit_file','write_file','request_user_input','ask_question')
  AND c.started_at >= timestamptz '2026-12-02 17:13:57+00'
  AND c.tool_family IS DISTINCT FROM 'mcp'
  AND c.exit_code IS NULL
  AND c.timed_out IS NOT TRUE
  AND c.interrupted IS NOT TRUE
  AND c.deadline_hit IS NOT TRUE
  AND i.output_truncated IS NOT TRUE
  AND strpos(left(i.output_text,16384),'[guard:') > 0
ON CONFLICT DO NOTHING;

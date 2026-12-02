ALTER TABLE ah.tool_call ADD COLUMN refusal_code text;
COMMENT ON COLUMN ah.tool_call.refusal_code IS
    'Allowlisted first-line run-tool refusal. NULL means no attributable recognised code; not proof of success.';

-- The retained backfill and incremental projection share this exact producer boundary. Use the
-- existing (tool_name, started_at) index for the one-time seed, not a parser version bump.
CREATE FUNCTION ah.in_run_refusal_scope(agent text, tool text, started timestamptz) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT started >= timestamptz '2026-12-02 17:13:57+00' AND CASE agent
        WHEN 'pi' THEN tool IN ('bash', 'functions.bash', 'watch_process')
        WHEN 'codex' THEN tool = 'exec_command'
        WHEN 'opencode' THEN tool IN ('shell', 'Bash')
        WHEN 'claude' THEN tool = 'Bash'
        WHEN 'antigravity' THEN tool = 'Bash'
        ELSE false
    END
$$;

-- Publish relevant I/O changes that the existing queue triggers do not already cover.
CREATE FUNCTION ah.run_refusal_io_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE call record;
BEGIN
    SELECT id,session_id INTO call FROM ah.tool_call
    WHERE agent=NEW.agent AND call_uid=NEW.io_uid
      AND (refusal_code IS NOT NULL OR ah.in_run_refusal_scope(agent,tool_name,started_at));
    IF FOUND THEN
        PERFORM ah.queue_error_classification(1::smallint,call.id,call.session_id);
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER run_refusal_io_changed
AFTER UPDATE OF session_id,kind,input_text,input_truncated,output_truncated,stdout_text,result_json ON ah.tool_io
FOR EACH ROW WHEN ((OLD.session_id,OLD.kind,OLD.input_text,OLD.input_truncated,
                    OLD.output_truncated,OLD.stdout_text,OLD.result_json)
                   IS DISTINCT FROM (NEW.session_id,NEW.kind,NEW.input_text,NEW.input_truncated,
                                     NEW.output_truncated,NEW.stdout_text,NEW.result_json))
EXECUTE FUNCTION ah.run_refusal_io_changed();

CREATE FUNCTION ah.run_refusal_call_changed() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM ah.queue_error_classification(1::smallint,NEW.id,NEW.session_id);
    RETURN NULL;
END $$;
CREATE TRIGGER run_refusal_call_changed
AFTER UPDATE OF started_at,tool_family,deadline_hit ON ah.tool_call
FOR EACH ROW WHEN ((OLD.started_at,OLD.tool_family,OLD.deadline_hit)
                   IS DISTINCT FROM (NEW.started_at,NEW.tool_family,NEW.deadline_hit)
   AND (OLD.refusal_code IS NOT NULL OR ah.in_run_refusal_scope(NEW.agent,NEW.tool_name,NEW.started_at)))
EXECUTE FUNCTION ah.run_refusal_call_changed();

INSERT INTO ah.error_classification_pending(row_type,row_id,session_id)
SELECT 1,c.id,c.session_id FROM ah.tool_call c JOIN ah.tool_io i
  ON i.agent=c.agent AND i.io_uid=c.call_uid AND i.session_id=c.session_id AND i.kind='call'
WHERE c.tool_name IN ('Bash','bash','functions.bash','exec_command','shell','watch_process')
  AND c.started_at >= timestamptz '2026-12-02 17:13:57+00'
  AND ah.in_run_refusal_scope(c.agent,c.tool_name,c.started_at)
  AND i.input_truncated IS NOT TRUE AND i.output_truncated IS NOT TRUE
  AND (strpos(left(i.stderr_text,1024),'refused:') > 0 OR strpos(left(i.stdout_text,1024),'refused:') > 0 OR
       strpos(left(i.output_text,1024),'refused:') > 0 OR
       (c.agent='codex' AND strpos(left(i.result_json,16384),'refused:') > 0))
ON CONFLICT DO NOTHING;

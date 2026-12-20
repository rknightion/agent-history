-- A single resume can itself target an earlier resume. Resolve each hop in its
-- owning transcript without rescanning every tool call for every usage record.
CREATE INDEX tool_call_pi_resume_idx ON ah.tool_call (session_id, source_id, left(meta->>'run_id', 64))
    WHERE agent = 'pi' AND tool_name = 'subagent' AND meta->>'action' = 'resume';

INSERT INTO ah.dirty_session (session_id)
SELECT DISTINCT session_id FROM ah.tool_call
WHERE agent = 'pi' AND tool_name = 'subagent' AND meta->>'action' = 'resume'
ON CONFLICT DO NOTHING;

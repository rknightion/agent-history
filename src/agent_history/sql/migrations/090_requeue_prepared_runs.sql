-- Revisit retained roots launched on a run folder that no recorded write created.
-- The normal post-pass still checks the prompt, the read, the collected header and the lanes.
SET search_path = ah, public;

INSERT INTO ah.dirty_session (session_id)
SELECT DISTINCT s.id
FROM ah.message m JOIN ah.session s ON s.id = m.session_id
WHERE m.message_class = 'human_prompt' AND m.text ~ '^\s*Run protocol v[0-9]'
  AND s.loop_run_id IS NULL AND NOT COALESCE(s.is_subagent, false)
  AND (s.root_session_id IS NULL OR s.root_session_id = s.id)
ON CONFLICT DO NOTHING;

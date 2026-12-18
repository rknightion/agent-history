-- Revisit potential run roots after adding protocol v5.5. Nested pi writes have tool I/O
-- without a file_touch row. Read input text only for the same tools as RUN_WRITES_SQL.
-- The normal post-pass still checks success, path, header and protocol.
SET search_path = ah, public;

INSERT INTO ah.dirty_session (session_id)
SELECT DISTINCT s.id
FROM ah.tool_io i JOIN ah.session s ON s.id = i.session_id
WHERE NOT COALESCE(s.is_subagent, false)
  AND (s.root_session_id IS NULL OR s.root_session_id = s.id)
  AND CASE WHEN lower(i.tool_name) ~ '(^|[.])(write|write_file|apply_patch|filechange)$'
           THEN position('AUTHORITY.md' in i.input_text) > 0
           ELSE false END
ON CONFLICT DO NOTHING;

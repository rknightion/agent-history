-- OpenCode native transcripts: the exporter's <session>.v2.jsonl and the plugin's <session>.hooks.jsonl
-- are their own source roles. Widens the file role check only; no data changes, defaults, backfill
-- or grants. A legacy <session>.jsonl superseded by a native export keeps its role 'main'.
ALTER TABLE ah.source_file DROP CONSTRAINT IF EXISTS source_file_file_role_check;
ALTER TABLE ah.source_file ADD CONSTRAINT source_file_file_role_check CHECK
    (file_role IN ('main','subagent','workflow_agent','workflow_journal','pi_artifact','pi_progress',
                   'claude_subagent_meta','opencode_v2','opencode_hooks'));

-- Antigravity raw transcripts: the capture's <conversationId>.agy.jsonl is its own source role,
-- 'antigravity_raw' (parse_antigravity). Widens the file role check only; no data changes, defaults,
-- backfill or grants. A legacy Claude-shaped file superseded by a raw sibling keeps its role.
ALTER TABLE ah.source_file DROP CONSTRAINT IF EXISTS source_file_file_role_check;
ALTER TABLE ah.source_file ADD CONSTRAINT source_file_file_role_check CHECK
    (file_role IN ('main','subagent','workflow_agent','workflow_journal','pi_artifact','pi_progress',
                   'claude_subagent_meta','opencode_v2','opencode_hooks','antigravity_raw'));

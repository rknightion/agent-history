-- Index source_id on every loader-owned table that lacks a leading source_id index, additive in
-- schema_version 1. purge_source() and retract_lines() delete rows by source_id across OWNED_TABLES,
-- and source_file triggers query message/tool_call/tool_op/tool_io by source_id; without these
-- btree indexes every source reparse or retraction sequentially scanned each table. parse_issue is
-- already covered by parse_issue_source_id_byte_offset_kind_detail_key. No CONCURRENTLY: migrations
-- run inside apply_schema's transaction, and btree indexes survive a rebuild cleanly.
SET search_path = ah, public;

CREATE INDEX IF NOT EXISTS message_source_id_idx ON ah.message (source_id);
CREATE INDEX IF NOT EXISTS llm_call_source_id_idx ON ah.llm_call (source_id);
CREATE INDEX IF NOT EXISTS tool_call_source_id_idx ON ah.tool_call (source_id);
CREATE INDEX IF NOT EXISTS tool_op_source_id_idx ON ah.tool_op (source_id);
CREATE INDEX IF NOT EXISTS subagent_spawn_source_id_idx ON ah.subagent_spawn (source_id);
CREATE INDEX IF NOT EXISTS pi_run_response_source_id_idx ON ah.pi_run_response (source_id);
CREATE INDEX IF NOT EXISTS hook_event_source_id_idx ON ah.hook_event (source_id);
CREATE INDEX IF NOT EXISTS compaction_source_id_idx ON ah.compaction (source_id);
CREATE INDEX IF NOT EXISTS git_event_source_id_idx ON ah.git_event (source_id);
CREATE INDEX IF NOT EXISTS artifact_source_id_idx ON ah.artifact (source_id);
CREATE INDEX IF NOT EXISTS session_event_source_id_idx ON ah.session_event (source_id);
CREATE INDEX IF NOT EXISTS rate_limit_sample_source_id_idx ON ah.rate_limit_sample (source_id);
CREATE INDEX IF NOT EXISTS cost_state_source_id_idx ON ah.cost_state (source_id);
CREATE INDEX IF NOT EXISTS turn_source_id_idx ON ah.turn (source_id);
CREATE INDEX IF NOT EXISTS tool_io_source_id_idx ON ah.tool_io (source_id);
CREATE INDEX IF NOT EXISTS attachment_source_id_idx ON ah.attachment (source_id);
CREATE INDEX IF NOT EXISTS file_touch_source_id_idx ON ah.file_touch (source_id);
CREATE INDEX IF NOT EXISTS session_continuation_source_id_idx ON ah.session_continuation (source_id);

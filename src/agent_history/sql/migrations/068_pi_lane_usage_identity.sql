-- Keep the identity claimed by a pi lane usage summary. It is not a child coverage witness.
ALTER TABLE ah.llm_call
    ADD COLUMN pi_lane_run_id text,
    ADD COLUMN pi_lane_step bigint;

-- Both the exact-detail lookup and the scoped metadata repair read only lane summaries.
CREATE INDEX llm_call_pi_lane_summary_idx ON ah.llm_call (source_id, id)
    WHERE agent = 'pi' AND stop_reason = 'usage:subagent';

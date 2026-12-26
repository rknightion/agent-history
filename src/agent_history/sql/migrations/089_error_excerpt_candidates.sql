-- Match the embedder's eligibility predicate and descending candidate order.
-- Keep excerpt text out of both indexes.
CREATE INDEX IF NOT EXISTS tool_call_error_candidate_idx ON ah.tool_call (id DESC)
    WHERE error_excerpt IS NOT NULL AND length(error_excerpt) >= 30;
CREATE INDEX IF NOT EXISTS tool_op_error_candidate_idx ON ah.tool_op (id DESC)
    WHERE error_excerpt IS NOT NULL AND length(error_excerpt) >= 30;

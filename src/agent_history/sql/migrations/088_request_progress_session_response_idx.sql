-- Index ah.request_progress by (session_id, response_id) for non-null responses, additive in
-- schema_version 1. The completed-loop health query and its dependency probe look up request
-- progress by (session_id, response_id); without this index each probe scans every progress row
-- for the session via request_progress_pkey and discards non-matching responses. No CONCURRENTLY:
-- migrations run inside apply_schema's transaction, and btree indexes survive a rebuild cleanly.
SET search_path = ah, public;

CREATE INDEX IF NOT EXISTS request_progress_session_response_idx
    ON ah.request_progress (session_id, response_id)
    WHERE response_id IS NOT NULL;

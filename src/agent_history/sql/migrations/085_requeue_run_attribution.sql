-- Revisit retained run-folder roots so duplicate authority rewrites are reconciled and
-- v5.5 Measures merge totals backfill without a rebuild.
INSERT INTO ah.dirty_session (session_id)
SELECT root_session_id FROM ah.loop_run WHERE mode = 'run' AND root_session_id IS NOT NULL
ON CONFLICT DO NOTHING;

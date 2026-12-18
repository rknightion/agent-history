-- A run's own closeout may report a merge total independently of its task count.
ALTER TABLE ah.loop_run ADD COLUMN IF NOT EXISTS merged_prs integer;
COMMENT ON COLUMN ah.loop_run.merged_prs IS
    'Explicit merged pull request count from the last verified full closeout write. NULL if unknown.';

-- Revisit only retained run folders and candidate batch plans. Refresh uses the existing
-- transactional dirty queue, so an upgrade needs neither raw transcripts nor a full rebuild.
INSERT INTO ah.dirty_session (session_id)
SELECT root_session_id FROM ah.loop_run WHERE mode = 'run' AND root_session_id IS NOT NULL
UNION
SELECT session_id FROM ah.artifact
WHERE action = 'linked' AND kind = 'document' AND evidence_type = 'assistant_link'
  AND path ~ '/codex/batch-[0-9]{8}-[1-9][0-9]{0,3}/PLAN[.]md$'
ON CONFLICT DO NOTHING;

-- Migration 078 (additive): cross-host Orca task -> run linking for remote dispatched workers.
--
-- Remote paired Orca workers receive `Your task ID is: task_<hex>` without a parent `run_<hex>` in
-- their own prompt; the coordinator's tool I/O (`orca orchestration worker-start` / `task-create` /
-- `worker-list`) records both IDs. `ah.orca_task_run` is a derived mapping populated incrementally
-- in `structure.refresh_orca_ids` so workers and coordinators link in either arrival order and
-- rebuild reproduces the same rows.
--
-- Safe on a live catalogue: a new table, two indexes and bounded dirty-session enqueues. Replayed
-- on fresh init (where sessions are empty so the enqueues are no-ops).
SET search_path = ah, public;

CREATE TABLE IF NOT EXISTS ah.orca_task_run (
    orca_task_id text PRIMARY KEY CHECK (orca_task_id ~ '^task_[0-9a-f]{8,64}$'),
    orca_run_id text NOT NULL CHECK (orca_run_id ~ '^run_[0-9a-f]{8,64}$'),
    source_session_id bigint REFERENCES ah.session(id) ON DELETE SET NULL
);
COMMENT ON TABLE ah.orca_task_run IS
    'Derived mapping from Orca task_id to parent orca_run_id, extracted from coordinator tool I/O and direct sessions.';
CREATE INDEX IF NOT EXISTS orca_task_run_run_id_idx ON ah.orca_task_run (orca_run_id);
CREATE INDEX IF NOT EXISTS session_orca_task_id_idx
    ON ah.session (orca_task_id) WHERE orca_task_id IS NOT NULL;

-- Enqueue existing sessions whose prompts used the `task ID is:` / `run ID is:` wording that
-- predated the widened regex, so orca_task_id and orca_run_id are projected without a rebuild.
INSERT INTO ah.dirty_session (session_id)
SELECT DISTINCT COALESCE(s.root_session_id, s.id)
FROM ah.message m
JOIN ah.session s ON s.id = m.session_id
WHERE (s.orca_task_id IS NULL OR s.orca_run_id IS NULL)
  AND (
      m.message_class IN ('human_prompt', 'queued_prompt', 'system_prompt', 'system_reminder', 'context_injection')
      OR (
          m.message_class = 'subagent_brief'
          AND (s.is_subagent OR s.parent_session_id IS NOT NULL)
          AND m.role = 'user'
          AND COALESCE(m.detail->>'source', '') <> 'subagent_tool'
          AND m.event_uid !~ ':brief(:|$)'
      )
  )
  AND (
      (m.text LIKE '%task_%' AND m.text ~* 'task(?:\s+id|_?id)?[*_`''"]*\s+is\y')
      OR (m.text LIKE '%run_%' AND m.text ~* 'run(?:\s+id|_?id)?[*_`''"]*\s+is\y')
  )
ON CONFLICT DO NOTHING;

-- Enqueue existing root coordinator sessions (both sessions already carrying an orca_run_id and
-- recent root sessions whose tool I/O invoked Orca orchestration) so ah.orca_task_run is populated
-- and linked onto existing remote worker sessions on the next refresh.
INSERT INTO ah.dirty_session (session_id)
SELECT s.id
FROM ah.session s
WHERE NOT s.is_subagent
  AND s.parent_session_id IS NULL
  AND (
      s.orca_run_id IS NOT NULL
      OR (
          s.last_event_at >= now() - interval '60 days'
          AND EXISTS (
              SELECT 1
              FROM ah.tool_io io
              WHERE io.session_id = s.id
                AND io.input_text LIKE '%orchestration%'
          )
      )
  )
ON CONFLICT DO NOTHING;

-- Enqueue every session, child sessions included, whose stored tool output names an Orca task. The
-- refresh reads the tool output of queued sessions only, so a link held by a child that never
-- changes again would otherwise be missed. The text filters match `extract_orca_task_run_links`.
INSERT INTO ah.dirty_session (session_id)
SELECT DISTINCT io.session_id
FROM ah.tool_io io
WHERE (io.output_text ~ 'task_?[iI]d' AND io.output_text ~* 'task_[0-9a-f]{8,}')
   OR (io.stdout_text ~ 'task_?[iI]d' AND io.stdout_text ~* 'task_[0-9a-f]{8,}')
ON CONFLICT DO NOTHING;

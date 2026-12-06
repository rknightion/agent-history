-- Leftovers of the legacy Antigravity converter once raw capture (069) superseded its files.
-- 1. Loop runs keyed by the converter's tool-call id (toolu_agy_...). The raw parser recorded each
--    launch again under its own key, so the same run was counted twice. Only a run with a raw
--    counterpart (same root and launch time) is removed; its sessions move to that counterpart.
-- 2. The converter's lane sessions, (antigravity, root, childId) with a non-empty agent_id, which own
--    no rows any more. Raw lanes are sessions of their own with an empty agent_id.
-- The affected roots are marked dirty so the next refresh re-tags their runs and lanes.
CREATE TEMP TABLE agy_legacy_run AS
    SELECT o.id AS old_id, min(n.id) AS new_id, o.root_session_id
    FROM ah.loop_run o
    JOIN ah.loop_run n ON n.root_session_id = o.root_session_id AND n.launch_ts = o.launch_ts
         AND n.launch_uid LIKE 'antigravity/%' AND n.launch_uid NOT LIKE '%:toolu\_agy\_%'
    WHERE o.launch_uid LIKE 'antigravity/%:toolu\_agy\_%'
    GROUP BY o.id, o.root_session_id;

CREATE TEMP TABLE agy_legacy_lane AS
    SELECT s.id, s.parent_session_id, s.root_session_id
    FROM ah.session s
    WHERE s.agent = 'antigravity' AND COALESCE(s.agent_id, '') <> ''
      AND NOT EXISTS (SELECT 1 FROM ah.message x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.llm_call x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.tool_call x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.tool_op x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.turn x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.hook_event x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.compaction x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.git_event x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.artifact x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.session_event x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.rate_limit_sample x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.cost_state x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.tool_io x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.attachment x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.file_touch x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.session_continuation x WHERE x.session_id = s.id)
      AND NOT EXISTS (SELECT 1 FROM ah.subagent_spawn x WHERE x.parent_session_id = s.id);

INSERT INTO ah.dirty_session (session_id)
    SELECT root_session_id FROM agy_legacy_run WHERE root_session_id IS NOT NULL
    UNION SELECT parent_session_id FROM agy_legacy_lane WHERE parent_session_id IS NOT NULL
    UNION SELECT root_session_id FROM agy_legacy_lane WHERE root_session_id IS NOT NULL
    EXCEPT SELECT id FROM agy_legacy_lane
ON CONFLICT DO NOTHING;

UPDATE ah.session s SET loop_run_id = r.new_id FROM agy_legacy_run r WHERE s.loop_run_id = r.old_id;
DELETE FROM ah.loop_run l USING agy_legacy_run r WHERE l.id = r.old_id;
DELETE FROM ah.session s USING agy_legacy_lane g WHERE s.id = g.id;

DROP TABLE agy_legacy_run;
DROP TABLE agy_legacy_lane;

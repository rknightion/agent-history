-- Automation prompts: a prompt that starts with a configured automation prefix has prompt_origin
-- 'automation' (config.toml [classification] automation_prefixes), and a root session whose first
-- human prompt is automation carries ah.session.launch_kind = 'automation' (its descendants inherit it).
--
-- Safe on a live catalogue: no table rewrite and no validation scan. Both CHECK constraints are
-- added NOT VALID, so they take only a brief metadata lock and still apply to every new or updated
-- row. The message check only widens the old one (every stored row already satisfied it), and the
-- new column is NULL everywhere until the post-pass sets it, so there is nothing to validate.
-- ADD COLUMN with no default is a catalogue-only change.
ALTER TABLE ah.message DROP CONSTRAINT IF EXISTS message_prompt_origin_check;
ALTER TABLE ah.message
    ADD CONSTRAINT message_prompt_origin_check CHECK (prompt_origin = ANY (ARRAY['typed'::text, 'pasted'::text, 'slash_command'::text, 'skill'::text, 'hook'::text, 'local_command'::text, 'launch_message'::text, 'compaction_continuation'::text, 'agent_message'::text, 'interrupt'::text, 'other'::text, 'automation'::text])) NOT VALID;

ALTER TABLE ah.session ADD COLUMN IF NOT EXISTS launch_kind text;
ALTER TABLE ah.session DROP CONSTRAINT IF EXISTS session_launch_kind_check;
ALTER TABLE ah.session
    ADD CONSTRAINT session_launch_kind_check CHECK (launch_kind IN ('automation')) NOT VALID;

SET search_path = ah, public;

-- How a pi compaction was made. 'native' is a loop-pi native OpenAI compaction, 'summary' is any other
-- pi compaction. NULL means not classified (every other agent). The checkpoint columns describe the
-- native checkpoint without storing its encrypted content: its id, the model it was made for, its
-- size in characters and how many messages were retained beside it.
ALTER TABLE ah.compaction
    ADD COLUMN IF NOT EXISTS method text,
    ADD COLUMN IF NOT EXISTS checkpoint_id text,
    ADD COLUMN IF NOT EXISTS checkpoint_model text,
    ADD COLUMN IF NOT EXISTS checkpoint_chars bigint,
    ADD COLUMN IF NOT EXISTS retained_messages integer;

ALTER TABLE ah.compaction DROP CONSTRAINT IF EXISTS compaction_method_check;
ALTER TABLE ah.compaction
    ADD CONSTRAINT compaction_method_check CHECK (method IS NULL OR method IN ('native', 'summary'));

-- Classify the retained pi rows without a parser version bump (a reparse would reread every transcript).
-- A native compaction's stored summary starts with its checkpoint marker. The model comes from the
-- compaction's own llm_call row (response_id 'pi:<event_uid>'). checkpoint_chars and retained_messages
-- stay NULL: the stored rows do not hold the encrypted content or the retained list.
UPDATE ah.compaction c
SET method = 'native',
    checkpoint_id = substring(m.text FROM '^\[loop-pi native checkpoint ([^\] ]+)\]'),
    checkpoint_model = (SELECT l.model FROM ah.llm_call l
                        WHERE l.agent = 'pi' AND l.response_id = 'pi:' || c.event_uid
                          AND l.session_id = c.session_id)
FROM ah.message m
WHERE c.agent = 'pi' AND c.method IS NULL
  AND m.agent = 'pi' AND m.event_uid = c.event_uid AND m.session_id = c.session_id
  AND m.message_class = 'compaction_summary'
  AND starts_with(m.text, '[loop-pi native checkpoint ');

UPDATE ah.compaction SET method = 'summary' WHERE agent = 'pi' AND method IS NULL;

SET search_path = ah, public;

-- Capture bounded, redacted action metadata on permission_log rows (including REPL inner tools
-- and shell command verbs) without storing raw target text or secrets.
ALTER TABLE ah.permission_log
    ADD COLUMN IF NOT EXISTS description text,
    ADD COLUMN IF NOT EXISTS agent_type text,
    ADD COLUMN IF NOT EXISTS session_uid text,
    ADD COLUMN IF NOT EXISTS inner_tools text[],
    ADD COLUMN IF NOT EXISTS cmd_verbs text[];

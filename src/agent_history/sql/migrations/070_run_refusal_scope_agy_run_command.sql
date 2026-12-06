-- Antigravity raw capture names its shell tool run_command (argument CommandLine); the legacy
-- Claude-shaped files called it Bash. Widen migration 065's producer boundary so both are in scope.
-- The function body is otherwise unchanged. Nothing to requeue: no run_command row exists before
-- raw capture is indexed, and rows indexed later are classified as they arrive.
CREATE OR REPLACE FUNCTION ah.in_run_refusal_scope(agent text, tool text, started timestamptz) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT started >= timestamptz '2026-12-02 17:13:57+00' AND CASE agent
        WHEN 'pi' THEN tool IN ('bash', 'functions.bash', 'watch_process')
        WHEN 'codex' THEN tool = 'exec_command'
        WHEN 'opencode' THEN tool IN ('shell', 'Bash')
        WHEN 'claude' THEN tool = 'Bash'
        WHEN 'antigravity' THEN tool IN ('Bash', 'run_command')
        ELSE false
    END
$$;

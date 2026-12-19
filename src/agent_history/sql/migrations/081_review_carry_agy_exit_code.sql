-- Antigravity marks non-zero run_command exits DONE, so outcome = 'ok' alone does not prove
-- exit 0. Replace migration 071's view so antigravity run_command requires explicit recorded exit 0
-- (tool_call.exit_code = 0, result_json.exit_code = '0', or anchored agy framing
-- "Command exited with code 0." in output_text or stdout_text). The column list, every other
-- predicate and the comment are unchanged; CREATE OR REPLACE keeps the view's grants.
CREATE OR REPLACE VIEW ah.v_review_carry WITH (security_invoker = true) AS
SELECT fields.m[1] AS repo, decoded.pr, fields.m[3] AS old_sha, fields.m[4] AS new_sha,
       decoded.reason, s.agent, s.session_uid, s.agent_id, c.ended_at AS ts
FROM ah.tool_call c
JOIN ah.session s ON s.id = c.session_id AND s.agent = c.agent
JOIN ah.tool_io i ON i.agent = c.agent AND i.session_id = c.session_id
                 AND i.io_uid = c.call_uid AND i.call_uid = c.call_uid AND i.kind = 'call'
CROSS JOIN LATERAL (
    SELECT CASE WHEN length(i.input_text) <= 16384 AND i.input_text IS JSON OBJECT WITH UNIQUE KEYS
                     AND pg_input_is_valid(i.input_text, 'jsonb') THEN i.input_text::jsonb END AS args,
           CASE WHEN (c.agent = 'codex' OR c.tool_name = 'watch_process'
                      OR (c.agent = 'antigravity' AND c.tool_name = 'run_command'))
                     AND length(i.result_json) <= 16384 AND i.result_json IS JSON OBJECT WITH UNIQUE KEYS
                     AND pg_input_is_valid(i.result_json, 'jsonb') THEN i.result_json::jsonb END AS details,
           CASE WHEN c.agent = 'codex' THEN (regexp_match(i.output_text COLLATE "C",
                     $re$^Chunk ID: [A-Za-z0-9]+\r?\nWall time: [0-9]+(?:\.[0-9]+)? seconds\r?\nProcess exited with code (-?[0-9]+)\r?\n(?:Original token count: [0-9]+\r?\nOutput:|Final output:)\r?\n$re$))[1]
                WHEN c.agent = 'antigravity' AND c.tool_name = 'run_command' THEN COALESCE(
                     (regexp_match(i.output_text COLLATE "C",
                         $re$^(?:Created At: [^\r\n]*\r?\nCompleted At: [^\r\n]*\r?\n(?:Duration: [^\r\n]*\r?\n)?){1,2}Command exited with code (-?[0-9]+)\.(?:\r?\n|$)$re$))[1],
                     (regexp_match(i.stdout_text COLLATE "C",
                         $re$^(?:Created At: [^\r\n]*\r?\nCompleted At: [^\r\n]*\r?\n(?:Duration: [^\r\n]*\r?\n)?){1,2}Command exited with code (-?[0-9]+)\.(?:\r?\n|$)$re$))[1])
           END AS framed_exit
) evidence
CROSS JOIN LATERAL (
    -- Capture whole lines across the recorded channels, not substrings or strings in JSON output.
    -- A duplicated line in two channels counts once; distinct carry lines are ambiguous.
    SELECT min(hit[1]) AS line
    FROM (VALUES (i.stdout_text), (i.stderr_text), (i.output_text),
          (CASE WHEN c.agent = 'codex' THEN evidence.details ->> 'aggregated_output' END)) stream(text)
    CROSS JOIN LATERAL regexp_matches(CASE WHEN strpos(stream.text, 'review-carry ') > 0 THEN stream.text END
                                      COLLATE "C", $re$^(review-carry [^\r\n]*)\r?$$re$, 'gn') hit
    HAVING count(DISTINCT hit[1]) = 1
) audit
CROSS JOIN LATERAL (
    SELECT regexp_match(audit.line COLLATE "C",
        $re$^review-carry repo=([A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+) pr=([1-9][0-9]*) old=([0-9a-f]{40}) new=([0-9a-f]{40}) reason=(".*")$$re$) AS m
) fields
CROSS JOIN LATERAL (
    SELECT CASE WHEN pg_input_is_valid(fields.m[2], 'bigint') THEN fields.m[2]::bigint END AS pr,
           CASE WHEN pg_input_is_valid(fields.m[5], 'jsonb')
                     THEN fields.m[5]::jsonb #>> '{}' END AS reason
) decoded
WHERE c.tool_name IN ('bash', 'functions.bash', 'watch_process', 'Bash', 'exec_command', 'shell', 'run_command')
  AND CASE c.agent
      WHEN 'pi' THEN c.tool_name IN ('bash', 'functions.bash', 'watch_process')
      WHEN 'claude' THEN c.tool_name = 'Bash'
      WHEN 'codex' THEN c.tool_name = 'exec_command'
      WHEN 'opencode' THEN c.tool_name IN ('shell', 'Bash')
      WHEN 'antigravity' THEN c.tool_name IN ('Bash', 'run_command')
      ELSE false END
  AND c.ended_at IS NOT NULL AND c.outcome = 'ok' AND c.is_error IS NOT TRUE
  AND c.tool_family IS DISTINCT FROM 'mcp' AND c.denial_kind IS NULL
  AND c.timed_out IS NOT TRUE AND c.interrupted IS NOT TRUE AND c.deadline_hit IS NOT TRUE
  AND c.background IS NOT TRUE AND (c.exit_code IS NULL OR c.exit_code = 0)
  AND i.input_truncated IS NOT TRUE AND i.output_truncated IS NOT TRUE
  -- Single literal command with the producer's verb. No wrappers, shell evaluation or
  -- compound commands. A final stderr merge is still the same command.
  AND (CASE WHEN c.agent = 'codex' AND NOT evidence.args ? 'command' AND jsonb_typeof(evidence.args->'cmd') = 'string'
            THEN evidence.args->>'cmd'
            -- run_command: a CommandLine beside a command or cmd is ambiguous, so nothing matches.
            WHEN c.agent = 'antigravity' AND c.tool_name = 'run_command' THEN
                CASE WHEN NOT evidence.args ?| array['command', 'cmd']
                          AND jsonb_typeof(evidence.args->'CommandLine') = 'string'
                     THEN evidence.args->>'CommandLine' END
            WHEN c.agent <> 'codex' AND NOT evidence.args ? 'cmd' AND jsonb_typeof(evidence.args->'command') = 'string'
            THEN evidence.args->>'command' END) COLLATE "C" ~
      $re$^[ \t]*(?:([A-Za-z0-9_./-]*/)?run-drive|'([A-Za-z0-9_./-]*/)?run-drive'|"([A-Za-z0-9_./-]*/)?run-drive")[ \t]+carry-review(?:[ \t]+(?:[A-Za-z0-9_./@%+=,:-]+|'[^'\r\n]*'|"(?:[^"\\$`\r\n]|\\["\\$`])*"))*(?:[ \t]+2>&1)?[ \t]*$$re$
  AND CASE WHEN c.agent = 'codex' THEN
      -- A successful function result alone does not establish process success.
      COALESCE(evidence.framed_exit, '0') = '0'
      AND COALESCE(evidence.details->'exit_code', '0'::jsonb) = '0'::jsonb
      AND (c.exit_code = 0 OR evidence.details->'exit_code' = '0'::jsonb OR evidence.framed_exit = '0')
    WHEN c.agent = 'antigravity' AND c.tool_name = 'run_command' THEN
      -- agy marks non-zero run_command exits DONE; require explicit recorded exit 0.
      COALESCE(evidence.framed_exit, '0') = '0'
      AND COALESCE(evidence.details -> 'exit_code', '0'::jsonb) = '0'::jsonb
      AND COALESCE(evidence.details ->> 'status', 'DONE') = 'DONE'
      AND (c.exit_code = 0 OR evidence.details -> 'exit_code' = '0'::jsonb OR evidence.framed_exit = '0')
    WHEN c.tool_name = 'watch_process' THEN
      starts_with(i.output_text, E'exit_code=0 deadline_hit=false signal=none\n--- tail ---\n')
      AND evidence.details @> '{"exit_code":0,"deadline_hit":false,"signal":null}'::jsonb
      AND CASE WHEN jsonb_typeof(evidence.details->'tail') = 'array'
                     AND jsonb_typeof(evidence.args->'tail_lines') = 'number'
               THEN jsonb_array_length(evidence.details->'tail') < (evidence.args->>'tail_lines')::numeric END
      AND (evidence.details->'tail') ? audit.line
    ELSE true END
  AND decoded.pr IS NOT NULL AND fields.m[3] <> fields.m[4]
  AND length(decoded.reason) BETWEEN 1 AND 500 AND btrim(decoded.reason) = decoded.reason
  AND decoded.reason COLLATE pg_catalog.pg_unicode_fast !~ '[^[:print:]]'
  AND replace(decoded.reason, ' ', '') COLLATE pg_catalog.pg_unicode_fast !~ '[[:space:][:cntrl:]]'
  -- POSIX print includes Unicode format (Cf) and private-use (Co) characters; Python does not.
  AND decoded.reason COLLATE "C" !~
      (U&'[\00AD\0600-\0605\061C\06DD\070F\0890-\0891\08E2\180E\200B-\200F\202A-\202E\2060-\2064\2066-\206F'
       || U&'\FEFF\FFF9-\FFFB\+0110BD\+0110CD\+013430-\+01343F\+01BCA0-\+01BCA3\+01D173-\+01D17A\+0E0001\+0E0020-\+0E007F'
       || U&'\E000-\F8FF\+0F0000-\+0FFFFD\+100000-\+10FFFD]');

COMMENT ON VIEW ah.v_review_carry IS
    'Retained run-drive carry-review attestations, timestamped at call completion. Reasons are producer-attested, not redacted.';

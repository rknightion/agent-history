COMMENT ON COLUMN ah.tool_call.duration_ms IS
    'Harness-specific milliseconds. Top-level pi: assistant call entry to matched result entry, including any queue time, not shell runtime. Pi Code Mode inner call: recorded durationMs. Claude: recorded tool result duration, else call-to-result timestamp interval.';

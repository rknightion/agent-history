-- Allow multiple distinct parse issues (by detail) on the same source line while keeping
-- NULL-detail idempotency and single-row sentinel upserts for loader bookkeeping.
ALTER TABLE ah.parse_issue
    DROP CONSTRAINT IF EXISTS parse_issue_source_id_byte_offset_kind_key,
    DROP CONSTRAINT IF EXISTS parse_issue_source_id_byte_offset_kind_detail_key;

DELETE FROM ah.parse_issue p
USING (
    SELECT id,
           row_number() OVER (
               PARTITION BY source_id, byte_offset, kind
               ORDER BY created_at DESC, id ASC
           ) AS rn
    FROM ah.parse_issue
    WHERE byte_offset = -1 OR kind = 'nul_tail'
) d
WHERE p.id = d.id AND d.rn > 1;

DELETE FROM ah.parse_issue p
USING (
    SELECT id,
           row_number() OVER (
               PARTITION BY source_id, byte_offset, kind, detail
               ORDER BY created_at DESC, id ASC
           ) AS rn
    FROM ah.parse_issue
) d
WHERE p.id = d.id AND d.rn > 1;

ALTER TABLE ah.parse_issue
    ADD CONSTRAINT parse_issue_source_id_byte_offset_kind_detail_key
        UNIQUE NULLS NOT DISTINCT (source_id, byte_offset, kind, detail);

CREATE UNIQUE INDEX IF NOT EXISTS parse_issue_loader_sentinel_key
    ON ah.parse_issue (source_id, byte_offset, kind)
    WHERE byte_offset = -1 OR kind = 'nul_tail';

-- A per-namespace price multiplier with an effective date, for a context billed at other than list
-- price (a negotiated discount, a promotion that billed nothing, a credit price above list). Empty by
-- default: every namespace then pays list price. Read through ah.price_factor and ah.cost_usd.
CREATE TABLE IF NOT EXISTS ah.price_adjustment (
    namespace text NOT NULL,
    effective_from date NOT NULL,
    multiplier numeric NOT NULL CHECK (multiplier >= 0),
    source text,
    PRIMARY KEY (namespace, effective_from)
);

-- Every cost now reads this table with the caller's rights: give it model_pricing's readers.
DO $$
DECLARE reader record;
BEGIN
    FOR reader IN
        SELECT DISTINCT acl.grantee
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        CROSS JOIN LATERAL aclexplode(c.relacl) acl
        WHERE n.nspname = 'ah' AND c.relname = 'model_pricing'
          AND acl.privilege_type = 'SELECT' AND acl.grantee <> c.relowner
    LOOP
        IF reader.grantee = 0 THEN
            GRANT SELECT ON ah.price_adjustment TO PUBLIC;
        ELSE
            EXECUTE format('GRANT SELECT ON ah.price_adjustment TO %I', pg_get_userbyid(reader.grantee));
        END IF;
    END LOOP;
END $$;

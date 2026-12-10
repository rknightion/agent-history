-- The narrow write role for manual session tags (ah.session_manual_tag, migration 077). ah_tagger may
-- connect, name schema `ah`, read ah.session (to find a session and resolve a sub-agent to its root)
-- and read, add and remove rows of ah.session_manual_tag. It holds no other privilege on any table,
-- view or sequence, so it cannot read message text or tool I/O, and it cannot change a tag in place
-- or write anything else. Run as a superuser in the catalogue database after roles.sql and after
-- migration 077 (any `agent-history init` or `index` applies it). Re-running it is harmless.
--
--   psql -X -v ON_ERROR_STOP=1 -d agent_history -f tagger_role.sql
--   psql -X -d agent_history -c '\password ah_tagger'
--
-- The role is created without a password: set one as above, or admit it through pg_hba another way.
-- The final block fails if the role can reach any other `ah` relation or column, or more than those
-- privileges on these two, for example through a grant to PUBLIC, so the script never leaves a wider
-- role in place silently.

DO $$
BEGIN
    IF to_regclass('ah.session_manual_tag') IS NULL THEN
        RAISE EXCEPTION 'apply migration 077 (agent-history index or init) before creating ah_tagger';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ah_tagger') THEN
        CREATE ROLE ah_tagger LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
    END IF;
END
$$;

ALTER ROLE ah_tagger SET statement_timeout = '30s';

DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO ah_tagger', current_database());
END
$$;
GRANT USAGE ON SCHEMA ah TO ah_tagger;
GRANT SELECT ON ah.session TO ah_tagger;
GRANT SELECT, INSERT, DELETE ON ah.session_manual_tag TO ah_tagger;

DO $$
DECLARE
    reachable text;
BEGIN
    SELECT string_agg(c.relname, ', ' ORDER BY c.relname) INTO reachable
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'ah'
      AND ((c.relkind IN ('r', 'v', 'm', 'p', 'f')
            AND CASE
                WHEN c.oid = 'ah.session'::regclass THEN
                    has_table_privilege('ah_tagger', c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE')
                    OR has_any_column_privilege('ah_tagger', c.oid, 'INSERT, UPDATE')
                WHEN c.oid = 'ah.session_manual_tag'::regclass THEN
                    has_table_privilege('ah_tagger', c.oid, 'UPDATE, TRUNCATE')
                    OR has_any_column_privilege('ah_tagger', c.oid, 'UPDATE')
                ELSE
                    has_table_privilege('ah_tagger', c.oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE')
                    OR has_any_column_privilege('ah_tagger', c.oid, 'SELECT, INSERT, UPDATE')
                END)
           OR (c.relkind = 'S' AND has_sequence_privilege('ah_tagger', c.oid, 'USAGE, SELECT, UPDATE')));
    IF reachable IS NOT NULL THEN
        RAISE EXCEPTION 'ah_tagger can reach more than its two relations: %', reachable;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_auth_members WHERE member = 'ah_tagger'::regrole) THEN
        RAISE EXCEPTION 'ah_tagger must not be a member of another role';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ah_tagger'
               AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)) THEN
        RAISE EXCEPTION 'ah_tagger must hold no administrative attribute';
    END IF;
END
$$;

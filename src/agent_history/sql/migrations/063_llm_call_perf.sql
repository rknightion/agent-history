CREATE FUNCTION ah.llm_call_session_role(is_subagent boolean, agent_type text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN is_subagent THEN COALESCE(agent_type, '(unknown lane)') ELSE 'root' END
$$;

CREATE FUNCTION ah.sync_llm_call_perf_session_role()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    session_role text := ah.llm_call_session_role(NEW.is_subagent, NEW.agent_type);
BEGIN
    IF TG_OP = 'UPDATE' AND session_role = ah.llm_call_session_role(OLD.is_subagent, OLD.agent_type) THEN
        RETURN NULL;
    END IF;
    INSERT INTO ah.llm_call_perf_session_role (session_id, role) VALUES (NEW.id, session_role)
    ON CONFLICT (session_id) DO UPDATE SET role = EXCLUDED.role;
    RETURN NULL;
END
$$;

-- Both readers use the same per-call projection. pg_ivm only accepts base tables in
-- its definition, so inline the projection when creating the incremental rollup.
DO $$
DECLARE
    calls constant text := $calls$
        SELECT c.call_id, c.response_id, c.session_id, c.ts, c.namespace, c.agent, c.model, c.effort,
               c.service_tier, c.role, c.duration_ms, c.ttft_ms, c.generation_ms,
               CASE WHEN c.output >= 0 AND c.generation_ms > 0
                    THEN c.output::numeric * 1000 / c.generation_ms END AS output_tps
        FROM (
            SELECT l.id AS call_id, l.response_id, l.session_id, l.ts, s.namespace, l.agent, l.model, l.effort,
                   l.service_tier, s.role,
                   l.duration_ms, CASE WHEN l.ttft_ms >= 0 THEN l.ttft_ms END AS ttft_ms,
                   CASE WHEN l.ttft_ms >= 0 AND l.duration_ms >= l.ttft_ms
                        THEN l.duration_ms - l.ttft_ms END AS generation_ms,
                   l.output
            FROM ah.llm_call l JOIN (%s) s ON s.session_id = l.session_id
            WHERE l.model IS DISTINCT FROM '<synthetic>'
              AND (l.stop_reason IS NULL OR (l.stop_reason NOT LIKE 'usage:%%'
                                           AND l.stop_reason NOT IN ('compaction', 'branch_summary')))
        ) c
    $calls$;
    daily constant text := $daily$
        SELECT (p.ts AT TIME ZONE 'UTC')::date AS day, p.model, p.service_tier, p.role,
               count(*) AS call_count,
               count(p.ttft_ms) AS ttft_count, sum(p.ttft_ms) AS ttft_ms_sum,
               min(p.ttft_ms) AS ttft_ms_min, max(p.ttft_ms) AS ttft_ms_max,
               count(p.generation_ms) AS generation_count, sum(p.generation_ms) AS generation_ms_sum,
               min(p.generation_ms) AS generation_ms_min, max(p.generation_ms) AS generation_ms_max,
               count(p.output_tps) AS output_tps_count, sum(p.output_tps) AS output_tps_sum,
               min(p.output_tps) AS output_tps_min, max(p.output_tps) AS output_tps_max
        FROM (%s) p
        GROUP BY 1, 2, 3, 4
    $daily$;
BEGIN
    EXECUTE 'CREATE VIEW ah.llm_call_perf AS ' || format(calls, $source$
        SELECT id AS session_id, namespace, ah.llm_call_session_role(is_subagent, agent_type) AS role
        FROM ah.session
    $source$);
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_extension WHERE extname = 'pg_ivm') THEN
        -- pg_ivm processes updates to every row it joins, even when the changed columns
        -- are irrelevant. Keep session activity updates off the rollup write path.
        CREATE TABLE ah.llm_call_perf_session_role (
            session_id bigint PRIMARY KEY REFERENCES ah.session(id) ON DELETE CASCADE,
            role text NOT NULL
        );
        CREATE TRIGGER llm_call_perf_session_role
        AFTER INSERT OR UPDATE OF is_subagent, agent_type ON ah.session
        FOR EACH ROW EXECUTE FUNCTION ah.sync_llm_call_perf_session_role();
        INSERT INTO ah.llm_call_perf_session_role (session_id, role)
        SELECT id, ah.llm_call_session_role(is_subagent, agent_type) FROM ah.session;
        PERFORM pgivm.create_immv('ah.llm_call_perf_daily_immv', format(daily, format(calls, $source$
            SELECT session_id, NULL::text AS namespace, role FROM ah.llm_call_perf_session_role
        $source$)));
        CREATE VIEW ah.llm_call_perf_daily AS
            SELECT day, model, service_tier, role, call_count,
                   ttft_count, ttft_ms_sum, ttft_ms_min, ttft_ms_max,
                   generation_count, generation_ms_sum, generation_ms_min, generation_ms_max,
                   output_tps_count, output_tps_sum, output_tps_min, output_tps_max
            FROM ah.llm_call_perf_daily_immv;
    ELSE
        EXECUTE 'CREATE VIEW ah.llm_call_perf_daily AS ' || format(daily, 'SELECT * FROM ah.llm_call_perf');
    END IF;
END
$$;

-- Use the timestamp range on the underlying llm_call.ts, before grouping by UTC day.
CREATE FUNCTION ah.llm_call_perf_percentiles(p_from timestamptz, p_to timestamptz)
RETURNS TABLE (day date, model text, service_tier text, role text,
               p50_ttft_ms double precision, p90_ttft_ms double precision,
               p50_output_tps double precision, p90_output_tps double precision)
LANGUAGE sql STABLE AS $$
    SELECT (p.ts AT TIME ZONE 'UTC')::date, p.model, p.service_tier, p.role,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY p.ttft_ms),
           percentile_cont(0.9) WITHIN GROUP (ORDER BY p.ttft_ms),
           percentile_cont(0.5) WITHIN GROUP (ORDER BY p.output_tps::double precision),
           percentile_cont(0.9) WITHIN GROUP (ORDER BY p.output_tps::double precision)
    FROM ah.llm_call_perf p
    WHERE p.ts >= p_from AND p.ts < p_to
      AND (p.ttft_ms IS NOT NULL OR p.output_tps IS NOT NULL)
    GROUP BY 1, 2, 3, 4
$$;

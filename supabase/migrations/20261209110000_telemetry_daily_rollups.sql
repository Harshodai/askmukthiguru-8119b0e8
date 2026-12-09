-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP TABLE IF EXISTS public.telemetry_daily_rollups;
--   (Contains only aggregated non-PII daily metrics; export before dropping if historic KPIs must be retained.)

-- Daily non-PII telemetry rollup table preserved across 90-day raw-row purges.
-- Stores counts, token/cost sums, faithfulness sums, and latency stats grouped by
-- (bucket_date, tenant_id) with zero user_id, anon_user_id, session_id, or text.

CREATE TABLE IF NOT EXISTS public.telemetry_daily_rollups (
    bucket_date date NOT NULL,
    tenant_id text NOT NULL DEFAULT 'oneness',
    query_count integer NOT NULL DEFAULT 0,
    error_count integer NOT NULL DEFAULT 0,
    distress_trigger_count integer NOT NULL DEFAULT 0,
    hallucination_count integer NOT NULL DEFAULT 0,
    retrieval_hit_count integer NOT NULL DEFAULT 0,
    refusal_count integer NOT NULL DEFAULT 0,
    thumbs_up_count integer NOT NULL DEFAULT 0,
    thumbs_down_count integer NOT NULL DEFAULT 0,
    faithfulness_sum double precision NOT NULL DEFAULT 0.0,
    faithfulness_count integer NOT NULL DEFAULT 0,
    total_tokens_in bigint NOT NULL DEFAULT 0,
    total_tokens_out bigint NOT NULL DEFAULT 0,
    estimated_cost_usd double precision NOT NULL DEFAULT 0.0,
    latency_sum_ms bigint NOT NULL DEFAULT 0,
    latency_count integer NOT NULL DEFAULT 0,
    p50_latency_ms integer NOT NULL DEFAULT 0,
    p95_latency_ms integer NOT NULL DEFAULT 0,
    p99_latency_ms integer NOT NULL DEFAULT 0,
    unique_seekers_estimate integer NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (bucket_date, tenant_id)
);

ALTER TABLE public.telemetry_daily_rollups ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.telemetry_daily_rollups FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON TABLE public.telemetry_daily_rollups TO service_role;

DROP POLICY IF EXISTS telemetry_daily_rollups_service_role ON public.telemetry_daily_rollups;
CREATE POLICY telemetry_daily_rollups_service_role
    ON public.telemetry_daily_rollups
    FOR ALL TO service_role USING (true) WITH CHECK (true);

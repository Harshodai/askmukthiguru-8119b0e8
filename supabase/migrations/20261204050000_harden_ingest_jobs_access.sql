-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   Forward-only hardening: reverting would re-open ingest_jobs (private source URLs, failure details)
--   to anon/authenticated. Do not restore the dropped policies "Anon read-only on ingest_jobs" and
--   "Public read on ingest_jobs"; irreversible by intent, forward-fix only.

-- Ingest job rows can contain private source URLs and operational failure details.
-- Access them only through the authenticated admin API, which uses service_role.
-- This forward-only hardening also repairs databases that retained older grants.
BEGIN;

ALTER TABLE public.ingest_jobs ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Anon read-only on ingest_jobs" ON public.ingest_jobs;
DROP POLICY IF EXISTS "Public read on ingest_jobs" ON public.ingest_jobs;

REVOKE ALL PRIVILEGES ON TABLE public.ingest_jobs FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.ingest_jobs TO service_role;

COMMIT;

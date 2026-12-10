-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   ALTER TABLE public.source_releases
--     DROP COLUMN IF EXISTS review_due_at,
--     DROP COLUMN IF EXISTS expires_at,
--     DROP COLUMN IF EXISTS allowed_uses;

-- Spec 13.3: Knowledge Archive and Rights Governance metadata on source_releases.
ALTER TABLE public.source_releases
    ADD COLUMN IF NOT EXISTS allowed_uses jsonb NOT NULL
        DEFAULT '{"serve":false,"quote":false,"render":false,"export":false,"publish":false}'::jsonb,
    ADD COLUMN IF NOT EXISTS expires_at timestamptz,
    ADD COLUMN IF NOT EXISTS review_due_at timestamptz;

GRANT SELECT, INSERT, UPDATE ON public.evidence_corrections TO service_role;
GRANT SELECT ON public.corpus_gate_rejections TO service_role;

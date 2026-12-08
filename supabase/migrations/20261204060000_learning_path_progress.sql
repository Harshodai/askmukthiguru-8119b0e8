-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP TRIGGER IF EXISTS learning_path_progress_requires_current_consent ON public.learning_path_progress;
--   DROP FUNCTION IF EXISTS public.enforce_learning_path_progress_consent();
--   DROP TABLE IF EXISTS public.learning_path_progress;   -- also drops its indexes and identity sequence
--   Keep memory_consent_receipts_identity_scope_uq: it is a harmless unique index other FKs may use.
--   Personal progress events are lost: export first.

-- Personal learning progress is append-only, tenant-scoped and bound to the
-- exact active memory-consent receipt used when each event was recorded.
CREATE UNIQUE INDEX IF NOT EXISTS memory_consent_receipts_identity_scope_uq
    ON public.memory_consent_receipts (id, user_id, tenant_id);

CREATE TABLE public.learning_path_progress (
    event_sequence bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id text NOT NULL,
    user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    revision_id uuid NOT NULL,
    evidence_id text NOT NULL,
    event_type text NOT NULL CHECK (event_type IN ('completed', 'reopened')),
    consent_receipt_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (revision_id, tenant_id)
        REFERENCES public.learning_path_revisions (revision_id, tenant_id) ON DELETE CASCADE,
    FOREIGN KEY (consent_receipt_id, user_id, tenant_id)
        REFERENCES public.memory_consent_receipts (id, user_id, tenant_id) ON DELETE CASCADE
);

CREATE INDEX learning_path_progress_owner_path_order
    ON public.learning_path_progress (tenant_id, user_id, revision_id, consent_receipt_id, event_sequence);
CREATE INDEX learning_path_progress_owner_export
    ON public.learning_path_progress (tenant_id, user_id, event_sequence);

ALTER TABLE public.learning_path_progress ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.learning_path_progress FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT, DELETE ON public.learning_path_progress TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.learning_path_progress_event_sequence_seq TO service_role;

CREATE OR REPLACE FUNCTION public.enforce_learning_path_progress_consent()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $learning_path_progress_consent$
DECLARE
    latest public.memory_consent_receipts;
BEGIN
    -- Serialize progress writes with the consent ledger's own before-write
    -- trigger, so a concurrent revoke is ordered before or after this event.
    PERFORM pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended(
            NEW.user_id::text || '|' || NEW.tenant_id || '|memory-v1',
            0
        )
    );

    SELECT receipt.* INTO latest
    FROM public.memory_consent_receipts AS receipt
    WHERE receipt.user_id = NEW.user_id
      AND receipt.tenant_id = NEW.tenant_id
      AND receipt.consent_version = 'memory-v1'
    ORDER BY receipt.event_sequence DESC
    LIMIT 1;

    IF latest.id IS NULL
       OR latest.granted IS NOT TRUE
       OR latest.revoked_at IS NOT NULL
       OR latest.id IS DISTINCT FROM NEW.consent_receipt_id THEN
        RAISE EXCEPTION 'current memory consent receipt required for learning progress'
            USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END;
$learning_path_progress_consent$;

REVOKE ALL ON FUNCTION public.enforce_learning_path_progress_consent()
    FROM PUBLIC, anon, authenticated;
CREATE TRIGGER learning_path_progress_requires_current_consent
    BEFORE INSERT ON public.learning_path_progress
    FOR EACH ROW EXECUTE FUNCTION public.enforce_learning_path_progress_consent();

COMMENT ON TABLE public.learning_path_progress IS
    'Private learning progress events are append-only during their consent receipt lifetime. Reads and writes require current consent; revocation or account erasure removes the receipt-bound rows.';

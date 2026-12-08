-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP TRIGGER IF EXISTS restore_fence_guard_clear ON public.restore_serving_fence;
--   DROP TRIGGER IF EXISTS restore_fence_bump_ledger_mark ON public.memory_deletion_receipts;
--   DROP FUNCTION IF EXISTS public.restore_fence_guard_clear();
--   DROP FUNCTION IF EXISTS public.restore_fence_bump_ledger_mark();
--   DROP TABLE IF EXISTS public.restore_replay_markers;
--   DROP TABLE IF EXISTS public.restore_serving_fence;
--   Unsafe: later 20261205* migrations and the API depend on the fence; dropping it removes the DPDP
--   Art. 17 restore guard. Forward-fix only on a live database; drop later fence objects first.

-- Restore serving fence (DPDP Art. 17, plan section 26.5.6).
--
-- WHY: after a backup restore, personal data may include rows of seekers who
-- were erased AFTER the snapshot was taken. Serving the restored data before
-- those erasures are replayed would resurrect erased personal data. This
-- migration adds (a) a single-row fence the API reads before serving personal
-- data and (b) per-receipt replay markers recorded only after a replay was
-- verified. The fence can only be cleared when every erasure receipt at or
-- after the snapshot watermark has a verified marker (enforced here in the
-- database, not only in Python, so no client can skip the check).
--
-- WHAT IS REAL vs ASSUMED: the receipt ledger is whatever has been imported
-- into memory_deletion_receipts; this migration cannot prove that import was
-- complete or authentic (hosted ledger authenticity stays an open item). The
-- operator therefore must attest ledger_high_water when clearing.
BEGIN;

CREATE TABLE IF NOT EXISTS public.restore_serving_fence (
    -- Single-row table: the boolean PK + CHECK makes a second row impossible.
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    state text NOT NULL CHECK (state IN ('fenced', 'clear')),
    snapshot_watermark timestamptz,
    ledger_high_water timestamptz,
    reason text,
    fenced_at timestamptz,
    cleared_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    -- A fenced fence without a watermark could never be cleared correctly.
    CONSTRAINT restore_fence_fenced_has_watermark
        CHECK (state <> 'fenced' OR snapshot_watermark IS NOT NULL)
);

-- Fresh databases start clear; a restore sets the fence explicitly (ops script).
INSERT INTO public.restore_serving_fence (singleton, state)
VALUES (true, 'clear')
ON CONFLICT (singleton) DO NOTHING;

CREATE TABLE IF NOT EXISTS public.restore_replay_markers (
    -- One marker per erasure receipt; existence means "replayed AND verified".
    receipt_id uuid PRIMARY KEY,
    verified_at timestamptz NOT NULL DEFAULT now(),
    verification jsonb NOT NULL
        CHECK (jsonb_typeof(verification) = 'object' AND verification <> '{}'::jsonb),
    -- Review 2026-12-04: a marker must carry the erasure core's own verdict.
    -- The database refuses anything but a completed replay with no failures,
    -- so a client cannot record a half-replay as verified.
    CONSTRAINT restore_marker_verified
        CHECK (verification->>'status' = 'completed'
               AND COALESCE(verification->'failures', '[]'::jsonb) = '[]'::jsonb)
);

-- Guard: refuse the fenced -> clear transition while any receipt at/after the
-- watermark lacks a verified marker. All receipt statuses count: a
-- partial_failure receipt is an erasure that did not finish, so it must keep
-- the fence closed until a human resolves it.
CREATE OR REPLACE FUNCTION public.restore_fence_guard_clear()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    unreplayed integer;
    newest_receipt timestamptz;
BEGIN
    -- Review 2026-12-04: while fenced, the watermark may only move EARLIER.
    -- Moving it later would shrink the must-replay window and drop receipts.
    IF OLD.state = 'fenced' AND NEW.state = 'fenced'
       AND NEW.snapshot_watermark > OLD.snapshot_watermark THEN
        RAISE EXCEPTION 'restore fence: watermark may not move later while fenced'
            USING ERRCODE = '55000';
    END IF;
    IF NEW.state = 'clear' AND OLD.state = 'fenced' THEN
        -- The attested ledger must cover every receipt the DB actually holds;
        -- an attestation older than the newest receipt is provably incomplete.
        SELECT max(r.deleted_at) INTO newest_receipt FROM public.memory_deletion_receipts r;
        IF newest_receipt IS NOT NULL AND NEW.ledger_high_water < newest_receipt THEN
            RAISE EXCEPTION 'restore fence: ledger_high_water is older than the newest receipt'
                USING ERRCODE = '55000';
        END IF;
        IF OLD.snapshot_watermark IS NULL OR NEW.ledger_high_water IS NULL
           OR NEW.ledger_high_water < OLD.snapshot_watermark THEN
            RAISE EXCEPTION 'restore fence: ledger_high_water must be attested and >= snapshot_watermark'
                USING ERRCODE = '55000';
        END IF;
        SELECT count(*) INTO unreplayed
        FROM public.memory_deletion_receipts r
        WHERE r.deleted_at >= OLD.snapshot_watermark
          AND NOT EXISTS (
              SELECT 1 FROM public.restore_replay_markers m WHERE m.receipt_id = r.id
          );
        IF unreplayed > 0 THEN
            RAISE EXCEPTION 'restore fence: % erasure receipt(s) not replayed and verified', unreplayed
                USING ERRCODE = '55000';
        END IF;
        NEW.cleared_at := now();
    END IF;
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

-- Monotonic DB-side ledger mark (re-review 2026-12-04, blocker). Receipts can
-- be deleted (account erasure cascades memory_deletion_receipts.user_id), so
-- max(deleted_at) can move BACKWARDS on a healthy database and falsely look
-- like a restore. This column only ever moves forward, is bumped by every
-- receipt insert, and is what the startup check compares with Redis. A
-- restored snapshot carries the value it had when backed up, which is exactly
-- the "how far did this DB's ledger get" fact the check needs.
ALTER TABLE public.restore_serving_fence
    ADD COLUMN IF NOT EXISTS ledger_last_receipt_at timestamptz;
CREATE OR REPLACE FUNCTION public.restore_fence_bump_ledger_mark()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
BEGIN
    UPDATE public.restore_serving_fence
    SET ledger_last_receipt_at = GREATEST(ledger_last_receipt_at, NEW.deleted_at)
    WHERE singleton;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.restore_fence_bump_ledger_mark() FROM PUBLIC, anon, authenticated;

DROP TRIGGER IF EXISTS restore_fence_bump_ledger_mark ON public.memory_deletion_receipts;
CREATE TRIGGER restore_fence_bump_ledger_mark
    AFTER INSERT ON public.memory_deletion_receipts
    FOR EACH ROW EXECUTE FUNCTION public.restore_fence_bump_ledger_mark();

-- Backfill AFTER the bump trigger exists (third review 2026-12-04): a receipt
-- inserted between a backfill and trigger creation would never be counted.
UPDATE public.restore_serving_fence f
SET ledger_last_receipt_at = GREATEST(
        f.ledger_last_receipt_at,
        (SELECT max(r.deleted_at) FROM public.memory_deletion_receipts r))
WHERE f.singleton;

DROP TRIGGER IF EXISTS restore_fence_guard_clear ON public.restore_serving_fence;
CREATE TRIGGER restore_fence_guard_clear
    BEFORE UPDATE ON public.restore_serving_fence
    FOR EACH ROW EXECUTE FUNCTION public.restore_fence_guard_clear();

-- Service-role only: the fence is operational state, never user-readable.
ALTER TABLE public.restore_serving_fence ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.restore_replay_markers ENABLE ROW LEVEL SECURITY;
REVOKE ALL PRIVILEGES ON TABLE public.restore_serving_fence, public.restore_replay_markers
    FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON TABLE public.restore_serving_fence TO service_role;
GRANT SELECT, INSERT ON TABLE public.restore_replay_markers TO service_role;

COMMIT;

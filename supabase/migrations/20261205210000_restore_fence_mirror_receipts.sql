-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP TRIGGER IF EXISTS restore_fence_guard_receipt_deletion ON public.memory_deletion_receipts;
--   DROP TRIGGER IF EXISTS restore_fence_enqueue_mirror ON public.memory_deletion_receipts;
--   DROP FUNCTION IF EXISTS public.restore_fence_guard_receipt_deletion();
--   DROP FUNCTION IF EXISTS public.restore_fence_enqueue_mirror();
--   DROP TABLE IF EXISTS public.restore_fence_mirror_receipts;   -- loses pending-mirror retry state
--   Only after confirming every receipt is mirrored; otherwise erasure receipts can be lost.

-- A receipt and its retry state are committed atomically. Existing receipts
-- predate this control and still require the preserved-ledger restore procedure.
BEGIN;

CREATE TABLE public.restore_fence_mirror_receipts (
    receipt_id uuid PRIMARY KEY REFERENCES public.memory_deletion_receipts(id) ON DELETE RESTRICT,
    user_id uuid NOT NULL,
    deleted_at timestamptz NOT NULL,
    mirrored_at timestamptz
);
ALTER TABLE public.restore_fence_mirror_receipts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.restore_fence_mirror_receipts FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON public.restore_fence_mirror_receipts TO service_role;
GRANT UPDATE (mirrored_at) ON public.restore_fence_mirror_receipts TO service_role;
CREATE INDEX restore_fence_mirror_pending_user ON public.restore_fence_mirror_receipts(user_id)
    WHERE mirrored_at IS NULL;

CREATE FUNCTION public.restore_fence_enqueue_mirror() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
BEGIN
    INSERT INTO public.restore_fence_mirror_receipts(receipt_id, user_id, deleted_at)
    VALUES (NEW.id, NEW.user_id, NEW.deleted_at);
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.restore_fence_enqueue_mirror() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER restore_fence_enqueue_mirror AFTER INSERT ON public.memory_deletion_receipts
    FOR EACH ROW EXECUTE FUNCTION public.restore_fence_enqueue_mirror();

CREATE FUNCTION public.restore_fence_guard_receipt_deletion() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
BEGIN
    -- Missing retry state is just as unsafe as pending state: never let a
    -- cascaded account deletion erase the only durable deletion receipt.
    IF NOT EXISTS (
        SELECT 1 FROM public.restore_fence_mirror_receipts
        WHERE receipt_id = OLD.id AND mirrored_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'restore fence: receipt mirror pending';
    END IF;
    DELETE FROM public.restore_fence_mirror_receipts WHERE receipt_id = OLD.id;
    RETURN OLD;
END $$;
REVOKE ALL ON FUNCTION public.restore_fence_guard_receipt_deletion() FROM PUBLIC, anon, authenticated;
CREATE TRIGGER restore_fence_guard_receipt_deletion BEFORE DELETE ON public.memory_deletion_receipts
    FOR EACH ROW EXECUTE FUNCTION public.restore_fence_guard_receipt_deletion();

-- Existing receipts cannot be assumed mirrored: Redis may have been unavailable
-- before this ledger existed. Backfill them as pending so account deletion has
-- to reconcile the original persisted timestamps before it removes their rows.
-- The INSERT trigger and fail-closed delete guard are installed first, so an
-- insert or account cascade cannot race past this backfill window.
INSERT INTO public.restore_fence_mirror_receipts(receipt_id, user_id, deleted_at)
SELECT id, user_id, deleted_at FROM public.memory_deletion_receipts
ON CONFLICT (receipt_id) DO NOTHING;


COMMIT;

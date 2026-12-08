-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP TRIGGER IF EXISTS restore_fence_guard_inventory ON public.restore_serving_fence;
--   DROP FUNCTION IF EXISTS public.restore_fence_guard_inventory();
--   ALTER TABLE public.restore_serving_fence DROP COLUMN IF EXISTS receipt_inventory_sha256;

-- Verify the independently supplied receipt IDs against the actual replay window.
BEGIN;

ALTER TABLE public.restore_serving_fence
    ADD COLUMN receipt_inventory_sha256 text;

CREATE FUNCTION public.restore_fence_guard_inventory()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
DECLARE
    actual_digest text;
BEGIN
    IF NEW.state = 'fenced' THEN
        NEW.receipt_inventory_sha256 := NULL;
    ELSIF OLD.state = 'fenced' AND NEW.state = 'clear' THEN
        SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
            COALESCE(pg_catalog.string_agg(r.id::text, E'\n' ORDER BY r.id), ''), 'UTF8'
        )), 'hex')
        INTO actual_digest
        FROM public.memory_deletion_receipts AS r
        WHERE r.deleted_at >= OLD.snapshot_watermark;

        IF NEW.receipt_inventory_sha256 IS DISTINCT FROM actual_digest THEN
            RAISE EXCEPTION 'restore fence: receipt inventory differs from the preserved ledger'
                USING ERRCODE = '55000';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER restore_fence_guard_inventory
    BEFORE UPDATE ON public.restore_serving_fence
    FOR EACH ROW EXECUTE FUNCTION public.restore_fence_guard_inventory();

COMMIT;

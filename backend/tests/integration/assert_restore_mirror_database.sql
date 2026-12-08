-- Validate service-role least privilege and the actual auth.users FK cascade.
DO $$
BEGIN
    IF NOT has_table_privilege('service_role', 'public.restore_fence_mirror_receipts', 'SELECT')
       OR NOT has_column_privilege('service_role', 'public.restore_fence_mirror_receipts', 'mirrored_at', 'UPDATE')
       OR has_table_privilege('service_role', 'public.restore_fence_mirror_receipts', 'DELETE')
       OR has_table_privilege('service_role', 'public.restore_fence_mirror_receipts', 'INSERT')
       OR has_table_privilege('service_role', 'public.restore_fence_mirror_receipts', 'TRUNCATE')
       OR has_column_privilege('service_role', 'public.restore_fence_mirror_receipts', 'user_id', 'UPDATE') THEN
        RAISE EXCEPTION 'restore mirror service_role privileges are broader or narrower than intended';
    END IF;
END;
$$;

INSERT INTO auth.users(id) VALUES ('81818181-9999-4999-8999-999999999999');
INSERT INTO public.memory_deletion_receipts(id,user_id,tenant_id,deleted_at,status)
VALUES ('81818181-9999-4999-8999-000000000001',
        '81818181-9999-4999-8999-999999999999', '*', '2026-12-05T12:30:00Z', 'completed');

DO $$
BEGIN
    BEGIN
        DELETE FROM auth.users WHERE id='81818181-9999-4999-8999-999999999999';
        RAISE EXCEPTION 'pending restore mirror unexpectedly allowed account cascade';
    EXCEPTION WHEN OTHERS THEN
        IF SQLERRM = 'pending restore mirror unexpectedly allowed account cascade' THEN
            RAISE;
        END IF;
        IF SQLERRM NOT LIKE 'restore fence: receipt mirror pending' THEN
            RAISE;
        END IF;
    END;
END;
$$;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM auth.users WHERE id='81818181-9999-4999-8999-999999999999')
       OR NOT EXISTS (
           SELECT 1 FROM public.restore_fence_mirror_receipts
           WHERE receipt_id='81818181-9999-4999-8999-000000000001' AND mirrored_at IS NULL
       ) THEN
        RAISE EXCEPTION 'blocked account cascade did not preserve pending receipt state';
    END IF;
END;
$$;

-- Missing retry state must be fail-closed too; a partially restored or
-- manually damaged mirror ledger cannot authorize identity deletion.
DELETE FROM public.restore_fence_mirror_receipts
WHERE receipt_id='81818181-9999-4999-8999-000000000001';
DO $$
BEGIN
    BEGIN
        DELETE FROM auth.users WHERE id='81818181-9999-4999-8999-999999999999';
        RAISE EXCEPTION 'missing restore mirror unexpectedly allowed account cascade';
    EXCEPTION WHEN OTHERS THEN
        IF SQLERRM = 'missing restore mirror unexpectedly allowed account cascade' THEN
            RAISE;
        END IF;
        IF SQLERRM NOT LIKE 'restore fence: receipt mirror pending' THEN
            RAISE;
        END IF;
    END;
END;
$$;
INSERT INTO public.restore_fence_mirror_receipts(receipt_id,user_id,deleted_at)
VALUES ('81818181-9999-4999-8999-000000000001',
        '81818181-9999-4999-8999-999999999999', '2026-12-05T12:30:00Z');

UPDATE public.restore_fence_mirror_receipts
SET mirrored_at=clock_timestamp()
WHERE receipt_id='81818181-9999-4999-8999-000000000001';
DELETE FROM auth.users WHERE id='81818181-9999-4999-8999-999999999999';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM auth.users WHERE id='81818181-9999-4999-8999-999999999999')
       OR EXISTS (
           SELECT 1 FROM public.memory_deletion_receipts
           WHERE id='81818181-9999-4999-8999-000000000001'
       )
       OR EXISTS (
           SELECT 1 FROM public.restore_fence_mirror_receipts
           WHERE receipt_id='81818181-9999-4999-8999-000000000001'
       ) THEN
        RAISE EXCEPTION 'confirmed account cascade did not remove receipt and mirror state';
    END IF;
END;
$$;

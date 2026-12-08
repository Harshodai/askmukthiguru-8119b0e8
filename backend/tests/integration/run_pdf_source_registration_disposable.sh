#!/usr/bin/env bash
# Run register_pdf_source against a throwaway PostgreSQL/PostgREST pair (tmpfs, uniquely named project).
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-pdf-source-reg-$$-$(date +%s)"
compose=(
  docker compose --env-file /dev/null --project-name "$project"
  -f "$script_dir/compose.evidence.yml"
)
cleanup() {
  "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

"${compose[@]}" up -d --wait db editorial-integration-rest
"${compose[@]}" run --no-deps --rm -e PDF_PAGE_LOCATOR_DISPOSABLE=1 tests \
  tests/integration/test_pdf_source_registration_disposable.py \
  tests/integration/test_governance_ledger_disposable.py -q -p no:cacheprovider
"${compose[@]}" exec -T db psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres <<'SQL'
DO $$
DECLARE
    v_sha text := repeat('a', 64);
    v_lease bigint;
    v_claim text;
    v_rel uuid;
    v_count integer;
BEGIN
    -- Verify service_role cannot execute direct DML or sequence calls, while SECURITY DEFINER RPCs work.
    SET LOCAL ROLE service_role;

    SELECT count(*) INTO v_count FROM public.pdf_orphan_deletions;
    SELECT count(*) INTO v_count FROM public.pdf_source_objects;

    BEGIN
        INSERT INTO public.pdf_orphan_deletions (tenant_id, source_sha256, state, deleted_seq)
        VALUES ('sql-role-probe', v_sha, 'available', 1);
        RAISE EXCEPTION 'service_role direct INSERT on pdf_orphan_deletions unexpectedly succeeded';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    BEGIN
        UPDATE public.pdf_orphan_deletions SET state = 'available' WHERE tenant_id = 'tenant-fence';
        RAISE EXCEPTION 'service_role direct UPDATE on pdf_orphan_deletions unexpectedly succeeded';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    BEGIN
        DELETE FROM public.pdf_orphan_deletions WHERE tenant_id = 'tenant-fence';
        RAISE EXCEPTION 'service_role direct DELETE on pdf_orphan_deletions unexpectedly succeeded';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    BEGIN
        INSERT INTO public.pdf_source_objects (
            tenant_id, source_sha256, byte_size, storage_key, corpus_id, release_id
        ) VALUES (
            'sql-role-probe', v_sha, 10, 'sql-role-probe/aa/' || v_sha || '.pdf',
            'c', '00000000-0000-4000-8000-000000000001'
        );
        RAISE EXCEPTION 'service_role direct INSERT on pdf_source_objects unexpectedly succeeded';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    BEGIN
        UPDATE public.pdf_source_objects SET corpus_id = 'tampered' WHERE tenant_id = 'tenant-a';
        RAISE EXCEPTION 'service_role direct UPDATE on pdf_source_objects unexpectedly succeeded';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    BEGIN
        DELETE FROM public.pdf_source_objects WHERE tenant_id = 'tenant-a';
        RAISE EXCEPTION 'service_role direct DELETE on pdf_source_objects unexpectedly succeeded';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    BEGIN
        PERFORM nextval('public.pdf_fence_seq');
        RAISE EXCEPTION 'service_role direct nextval on pdf_fence_seq unexpectedly succeeded';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;

    IF public.pdf_orphan_fence_version() <> 4 THEN
        RAISE EXCEPTION 'unexpected fence version';
    END IF;
    v_lease := public.begin_pdf_upload('sql-role-probe', v_sha);
    v_claim := public.claim_pdf_orphan_deletion('sql-role-probe', v_sha);
    IF v_claim <> 'claimed:1' THEN
        RAISE EXCEPTION 'unexpected claim result: %', v_claim;
    END IF;
    IF NOT public.release_pdf_orphan_claim('sql-role-probe', v_sha, 1) THEN
        RAISE EXCEPTION 'release_pdf_orphan_claim failed under service_role';
    END IF;
    v_lease := public.begin_pdf_upload('sql-role-probe', v_sha);
    v_rel := public.register_pdf_source(
        'sql-role-corpus',
        'sql-role-probe',
        v_sha,
        10,
        'sql-role-probe/aa/' || v_sha || '.pdf',
        jsonb_build_array(
            jsonb_build_object(
                'evidence_id', 'ev-sql-role-1',
                'source_id', 'src-sql-role-1',
                'source_type', 'document',
                'canonical_uri', 'pdf-source://sql-role-probe/' || v_sha,
                'original_text', 'role isolation probe',
                'page_number', 1,
                'source_version', '1',
                'content_hash', encode(sha256(convert_to('role isolation probe', 'UTF8')), 'hex')
            )
        ),
        v_lease
    );
    IF v_rel IS NULL THEN
        RAISE EXCEPTION 'register_pdf_source returned NULL under service_role';
    END IF;

    RESET ROLE;

    -- Verify anon and authenticated have neither table access nor RPC execute.
    FOREACH v_claim IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        EXECUTE format('SET LOCAL ROLE %I', v_claim);
        BEGIN
            PERFORM 1 FROM public.pdf_orphan_deletions LIMIT 1;
            RAISE EXCEPTION '% unexpectedly read pdf_orphan_deletions', v_claim;
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
        BEGIN
            PERFORM 1 FROM public.pdf_source_objects LIMIT 1;
            RAISE EXCEPTION '% unexpectedly read pdf_source_objects', v_claim;
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
        BEGIN
            PERFORM public.begin_pdf_upload('sql-role-probe', v_sha);
            RAISE EXCEPTION '% unexpectedly called begin_pdf_upload', v_claim;
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
        BEGIN
            PERFORM public.claim_pdf_orphan_deletion('sql-role-probe', v_sha);
            RAISE EXCEPTION '% unexpectedly called claim_pdf_orphan_deletion', v_claim;
        EXCEPTION WHEN insufficient_privilege THEN NULL;
        END;
        RESET ROLE;
    END LOOP;
END $$;
SQL

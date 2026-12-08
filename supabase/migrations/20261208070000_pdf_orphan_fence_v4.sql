-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   The inverse is the REVERT block just below (re-run version-3 bodies from
--   20261207120000_pdf_orphan_deletion_fence.sql). Irreversible parts: the deleted_seq backfill, and
--   permanent watermark rows that replace deleted rows; forward-fix only.

-- REVERT (manual, human-reviewed; see docs/runbooks/MIGRATION_ROLLBACK.md): re-run the function
--   bodies from 20261207120000_pdf_orphan_deletion_fence.sql (SECURITY INVOKER, version 3), restore
--   the original state CHECK ('claimed','deleted'), DROP NOT NULL on deleted_seq, and re-grant
--   service_role USAGE on pdf_fence_seq and DML on pdf_source_objects.
--
-- PDF orphan fence v4 (Astra finding). 20261207120000 is already applied in production, so this is
-- a forward migration, never an edit of that file. Changes:
--   * Watermarks are permanent. Releasing a claim or registering after a deletion leaves an
--     'available' row whose deleted_seq is the watermark, instead of deleting the row, so a stale
--     upload lease taken before the watermark can never register. Tombstone release is refused.
--   * Every write path is a SECURITY DEFINER RPC; service_role loses direct DML on
--     pdf_orphan_deletions and pdf_source_objects and USAGE on pdf_fence_seq, so the advisory-lock
--     ordering cannot be bypassed with a direct INSERT/DELETE. EXECUTE stays service_role only.
--   * pdf_orphan_fence_version() returns 4; the collector fails closed on anything older.

REVOKE ALL ON SEQUENCE public.pdf_fence_seq FROM PUBLIC, anon, authenticated, service_role;

-- Prod table was empty when this was written (2026-12-08); the backfill keeps it safe regardless.
UPDATE public.pdf_orphan_deletions SET deleted_seq = nextval('public.pdf_fence_seq')
    WHERE deleted_seq IS NULL;
ALTER TABLE public.pdf_orphan_deletions
    DROP CONSTRAINT pdf_orphan_deletions_state_check,
    ADD CONSTRAINT pdf_orphan_deletions_state_check
        CHECK (state IN ('claimed', 'deleted', 'available')),
    ALTER COLUMN deleted_seq SET NOT NULL;
REVOKE ALL ON TABLE public.pdf_orphan_deletions FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON TABLE public.pdf_orphan_deletions TO service_role;

-- 20261205220000_pdf_source_registration.sql revoked only PUBLIC, anon, authenticated after default
-- privileges granted ALL to service_role. Lock direct DML down so only register_pdf_source
-- (SECURITY DEFINER) can write to pdf_source_objects.
REVOKE ALL ON TABLE public.pdf_source_objects FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON TABLE public.pdf_source_objects TO service_role;

-- The collector probes this before it will delete anything: absent or older version = fail closed.
CREATE OR REPLACE FUNCTION public.pdf_orphan_fence_version() RETURNS integer
LANGUAGE sql IMMUTABLE SET search_path = '' AS $$ SELECT 4 $$;

-- Uploader side: called BEFORE the object is published; the returned lease is passed to
-- register_pdf_source. No state is kept: only the ordering against deletions matters.
CREATE OR REPLACE FUNCTION public.begin_pdf_upload(p_tenant_id text, p_source_sha256 text)
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    IF p_tenant_id IS NULL OR p_tenant_id !~ '^[A-Za-z0-9_.:-]{1,128}$'
        OR p_tenant_id IN ('.', '..')
        OR p_source_sha256 IS NULL OR p_source_sha256 !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'valid tenant and checksum are required';
    END IF;
    RETURN nextval('public.pdf_fence_seq');
END;
$$;

CREATE OR REPLACE FUNCTION public.claim_pdf_orphan_deletion(p_tenant_id text, p_source_sha256 text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
    gen bigint;
BEGIN
    IF p_tenant_id IS NULL OR p_tenant_id !~ '^[A-Za-z0-9_.:-]{1,128}$'
        OR p_tenant_id IN ('.', '..')
        OR p_source_sha256 IS NULL OR p_source_sha256 !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'valid tenant and checksum are required';
    END IF;
    -- Same lock key as register_pdf_source: claim and registration are strictly ordered.
    PERFORM pg_advisory_xact_lock(hashtextextended('pdf|' || p_tenant_id || '|' || p_source_sha256, 0));
    IF EXISTS (SELECT 1 FROM public.pdf_source_objects
               WHERE tenant_id = p_tenant_id AND source_sha256 = p_source_sha256) THEN
        RETURN 'registered';
    END IF;
    -- A tombstone is re-claimable: the fresh upload that replaced it is only deletable by this same
    -- path (unregistered, aged, identity re-verified), and the new claim fences registration again.
    INSERT INTO public.pdf_orphan_deletions (tenant_id, source_sha256, state, deleted_seq)
    VALUES (p_tenant_id, p_source_sha256, 'claimed', nextval('public.pdf_fence_seq'))
    ON CONFLICT (tenant_id, source_sha256) DO UPDATE
        SET state = 'claimed', generation = public.pdf_orphan_deletions.generation + 1,
            claimed_at = now(), deleted_at = NULL, deleted_seq = nextval('public.pdf_fence_seq'), byte_size = NULL, actor = NULL
    RETURNING generation INTO gen;
    RETURN 'claimed:' || gen;
END;
$$;

CREATE OR REPLACE FUNCTION public.mark_pdf_orphan_deleted(
    p_tenant_id text, p_source_sha256 text, p_generation bigint, p_byte_size bigint, p_actor text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('pdf|' || p_tenant_id || '|' || p_source_sha256, 0));
    UPDATE public.pdf_orphan_deletions
        SET state = 'deleted', deleted_at = now(), deleted_seq = nextval('public.pdf_fence_seq'),
            byte_size = p_byte_size, actor = p_actor
        WHERE tenant_id = p_tenant_id AND source_sha256 = p_source_sha256
          AND state = 'claimed' AND generation = p_generation;
    RETURN FOUND;
END;
$$;

CREATE OR REPLACE FUNCTION public.release_pdf_orphan_claim(
    p_tenant_id text, p_source_sha256 text, p_generation bigint)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('pdf|' || p_tenant_id || '|' || p_source_sha256, 0));
    UPDATE public.pdf_orphan_deletions
        SET state = 'available', deleted_seq = nextval('public.pdf_fence_seq')
        WHERE tenant_id = p_tenant_id AND source_sha256 = p_source_sha256
          AND state = 'claimed' AND generation = p_generation;
    RETURN FOUND;
END;
$$;

-- Watermarks are permanent; an age threshold cannot prove old writers have stopped.
CREATE OR REPLACE FUNCTION public.release_pdf_orphan_tombstone(
    p_tenant_id text, p_source_sha256 text, p_min_age_seconds integer)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    RAISE EXCEPTION 'PDF generation watermarks cannot be released';
END;
$$;

REVOKE ALL ON FUNCTION public.pdf_orphan_fence_version() FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.begin_pdf_upload(text,text) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.claim_pdf_orphan_deletion(text,text) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.mark_pdf_orphan_deleted(text,text,bigint,bigint,text)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.release_pdf_orphan_claim(text,text,bigint) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.release_pdf_orphan_tombstone(text,text,integer)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.pdf_orphan_fence_version() TO service_role;
GRANT EXECUTE ON FUNCTION public.begin_pdf_upload(text,text) TO service_role;
GRANT EXECUTE ON FUNCTION public.claim_pdf_orphan_deletion(text,text) TO service_role;
GRANT EXECUTE ON FUNCTION public.mark_pdf_orphan_deleted(text,text,bigint,bigint,text) TO service_role;
GRANT EXECUTE ON FUNCTION public.release_pdf_orphan_claim(text,text,bigint) TO service_role;
GRANT EXECUTE ON FUNCTION public.release_pdf_orphan_tombstone(text,text,integer) TO service_role;

-- register_pdf_source: SECURITY DEFINER, and 'available' rows are accepted by watermark.
CREATE OR REPLACE FUNCTION public.register_pdf_source(
    p_corpus_id text, p_tenant_id text, p_source_sha256 text, p_byte_size bigint,
    p_storage_key text, p_spans jsonb, p_upload_lease bigint DEFAULT NULL)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
    existing public.pdf_source_objects;
    fence public.pdf_orphan_deletions;
    source_url text;
    rel_id uuid;
BEGIN
    IF p_tenant_id IS NULL OR p_tenant_id !~ '^[A-Za-z0-9_.:-]{1,128}$'
        OR p_tenant_id IN ('.', '..')
        OR p_source_sha256 IS NULL OR p_source_sha256 !~ '^[0-9a-f]{64}$'
        OR nullif(trim(p_corpus_id), '') IS NULL
        OR p_spans IS NULL OR jsonb_typeof(p_spans) <> 'array'
        OR jsonb_array_length(p_spans) NOT BETWEEN 1 AND 500 THEN
        RAISE EXCEPTION 'valid tenant, corpus, source checksum and page spans are required';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('pdf|' || p_tenant_id || '|' || p_source_sha256, 0));
    SELECT * INTO existing FROM public.pdf_source_objects
        WHERE tenant_id = p_tenant_id AND source_sha256 = p_source_sha256;
    IF FOUND THEN
        IF existing.corpus_id IS DISTINCT FROM p_corpus_id THEN
            RAISE EXCEPTION 'PDF bytes are already registered under a different corpus';
        END IF;
        RETURN existing.release_id;  -- Idempotent retry: no new release, evidence or outbox rows.
    END IF;
    SELECT * INTO fence FROM public.pdf_orphan_deletions
        WHERE tenant_id = p_tenant_id AND source_sha256 = p_source_sha256;
    IF FOUND THEN
        -- Claimed: the object may be unlinked at any moment, so nothing may register it.
        -- Deleted: only an upload that began (and so published) after the deletion may register.
        IF fence.state NOT IN ('deleted', 'available') OR p_upload_lease IS NULL
            OR fence.deleted_seq IS NULL OR p_upload_lease <= fence.deleted_seq THEN
            RAISE EXCEPTION 'PDF object is fenced by orphan reclamation; re-upload and retry later';
        END IF;
        UPDATE public.pdf_orphan_deletions SET state = 'available'
            WHERE tenant_id = p_tenant_id AND source_sha256 = p_source_sha256;
    END IF;

    source_url := 'pdf-source://' || p_tenant_id || '/' || p_source_sha256;
    rel_id := public.register_evidence_source(
        p_corpus_id, source_url, 'pdf:' || p_tenant_id || ':' || p_source_sha256,
        p_source_sha256, p_spans, p_tenant_id);
    INSERT INTO public.pdf_source_objects
        (tenant_id, source_sha256, byte_size, storage_key, corpus_id, release_id)
    VALUES (p_tenant_id, p_source_sha256, p_byte_size, p_storage_key, p_corpus_id, rel_id);
    RETURN rel_id;
END;
$$;
REVOKE ALL ON FUNCTION public.register_pdf_source(text,text,text,bigint,text,jsonb,bigint)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.register_pdf_source(text,text,text,bigint,text,jsonb,bigint)
    TO service_role;

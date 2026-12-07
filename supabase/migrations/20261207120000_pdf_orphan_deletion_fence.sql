-- REVERT: DROP the 7-arg register_pdf_source, then restore the 6-arg one from 20261205220000_pdf_source_registration.sql, then
--         DROP FUNCTION public.begin_pdf_upload(text,text);
--         DROP SEQUENCE public.pdf_fence_seq;
--         DROP FUNCTION public.pdf_orphan_fence_version();
--         DROP FUNCTION public.claim_pdf_orphan_deletion(text,text);
--         DROP FUNCTION public.mark_pdf_orphan_deleted(text,text,bigint,bigint,text);
--         DROP FUNCTION public.release_pdf_orphan_claim(text,text,bigint);
--         DROP FUNCTION public.release_pdf_orphan_tombstone(text,text,integer);
--         DROP TABLE public.pdf_orphan_deletions;
-- Durable, generation-based registration fence for the orphan-PDF collector.
--
-- The uploader publishes the content-addressed object BEFORE calling register_pdf_source, and a
-- retry of the same bytes reuses an old object. Neither file age nor a time-limited claim can
-- prove an object unused (an uploader or the collector may pause past any expiry). So the claim
-- never expires: while a row exists for the key, register_pdf_source refuses it.
--   state 'claimed' : collector intends to unlink. Released only by the collector on failure, or
--                     by recovery after it re-verifies the object is unregistered and unchanged.
--   state 'deleted' : tombstone. A registration is accepted only with an upload lease taken
--                     AFTER the deletion (begin_pdf_upload runs before the uploader publishes the
--                     object), so a fresh re-upload works while a late registration of bytes the
--                     collector already claimed is refused. A fresh object that later becomes an
--                     aged orphan can be claimed again.
-- Leases and deletions share one monotonic sequence, so "after" is a plain integer comparison.
-- `generation` increments on every claim so a stale collector cannot mark or release a newer one.
CREATE SEQUENCE public.pdf_fence_seq;
REVOKE ALL ON SEQUENCE public.pdf_fence_seq FROM PUBLIC, anon, authenticated;
GRANT USAGE ON SEQUENCE public.pdf_fence_seq TO service_role;

CREATE TABLE public.pdf_orphan_deletions (
    tenant_id text NOT NULL CHECK (
        tenant_id ~ '^[A-Za-z0-9_.:-]{1,128}$' AND tenant_id NOT IN ('.', '..')
    ),
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    state text NOT NULL CHECK (state IN ('claimed', 'deleted')),
    generation bigint NOT NULL DEFAULT 1,
    claimed_at timestamptz NOT NULL DEFAULT now(),
    deleted_at timestamptz,
    deleted_seq bigint,
    byte_size bigint,
    actor text,
    PRIMARY KEY (tenant_id, source_sha256)
);
ALTER TABLE public.pdf_orphan_deletions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.pdf_orphan_deletions FROM PUBLIC, anon, authenticated;
-- Writes go through the RPCs below only, so the lock ordering cannot be bypassed.
GRANT SELECT ON TABLE public.pdf_orphan_deletions TO service_role;

-- The collector probes this before it will delete anything: absent function = fence not installed.
CREATE FUNCTION public.pdf_orphan_fence_version() RETURNS integer
LANGUAGE sql IMMUTABLE SET search_path = '' AS $$ SELECT 3 $$;

-- Uploader side: called BEFORE the object is published; the returned lease is passed to
-- register_pdf_source. No state is kept: only the ordering against deletions matters.
CREATE FUNCTION public.begin_pdf_upload(p_tenant_id text, p_source_sha256 text)
RETURNS bigint LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    IF p_tenant_id IS NULL OR p_tenant_id !~ '^[A-Za-z0-9_.:-]{1,128}$'
        OR p_tenant_id IN ('.', '..')
        OR p_source_sha256 IS NULL OR p_source_sha256 !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'valid tenant and checksum are required';
    END IF;
    RETURN nextval('public.pdf_fence_seq');
END;
$$;

CREATE FUNCTION public.claim_pdf_orphan_deletion(p_tenant_id text, p_source_sha256 text)
RETURNS text LANGUAGE plpgsql SET search_path = '' AS $$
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
    INSERT INTO public.pdf_orphan_deletions (tenant_id, source_sha256, state)
    VALUES (p_tenant_id, p_source_sha256, 'claimed')
    ON CONFLICT (tenant_id, source_sha256) DO UPDATE
        SET state = 'claimed', generation = public.pdf_orphan_deletions.generation + 1,
            claimed_at = now(), deleted_at = NULL, deleted_seq = NULL, byte_size = NULL, actor = NULL
    RETURNING generation INTO gen;
    RETURN 'claimed:' || gen;
END;
$$;

CREATE FUNCTION public.mark_pdf_orphan_deleted(
    p_tenant_id text, p_source_sha256 text, p_generation bigint, p_byte_size bigint, p_actor text)
RETURNS boolean LANGUAGE plpgsql SET search_path = '' AS $$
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

CREATE FUNCTION public.release_pdf_orphan_claim(
    p_tenant_id text, p_source_sha256 text, p_generation bigint)
RETURNS boolean LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('pdf|' || p_tenant_id || '|' || p_source_sha256, 0));
    DELETE FROM public.pdf_orphan_deletions
        WHERE tenant_id = p_tenant_id AND source_sha256 = p_source_sha256
          AND state = 'claimed' AND generation = p_generation;
    RETURN FOUND;
END;
$$;

-- Operator-only: lets the same bytes be registered again after a deletion. The age floor is the
-- same 24 h grace the collector uses, i.e. beyond any upload that could still resume.
CREATE FUNCTION public.release_pdf_orphan_tombstone(
    p_tenant_id text, p_source_sha256 text, p_min_age_seconds integer)
RETURNS boolean LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    IF p_min_age_seconds IS NULL OR p_min_age_seconds < 86400 THEN
        RAISE EXCEPTION 'tombstones can only be released after at least 24 hours';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('pdf|' || p_tenant_id || '|' || p_source_sha256, 0));
    DELETE FROM public.pdf_orphan_deletions
        WHERE tenant_id = p_tenant_id AND source_sha256 = p_source_sha256
          AND state = 'deleted' AND deleted_at < now() - make_interval(secs => p_min_age_seconds);
    RETURN FOUND;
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

-- register_pdf_source gains p_upload_lease and the fence check after the idempotent-retry branch.
-- The old 6-arg signature is dropped so PostgREST cannot resolve an ambiguous overload.
DROP FUNCTION public.register_pdf_source(text,text,text,bigint,text,jsonb);
CREATE FUNCTION public.register_pdf_source(
    p_corpus_id text, p_tenant_id text, p_source_sha256 text, p_byte_size bigint,
    p_storage_key text, p_spans jsonb, p_upload_lease bigint DEFAULT NULL)
RETURNS uuid LANGUAGE plpgsql SET search_path = '' AS $$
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
        IF fence.state <> 'deleted' OR p_upload_lease IS NULL
            OR p_upload_lease <= fence.deleted_seq THEN
            RAISE EXCEPTION 'PDF object is fenced by orphan reclamation; re-upload and retry later';
        END IF;
        DELETE FROM public.pdf_orphan_deletions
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

-- REVERT: DROP FUNCTION public.register_pdf_source(text,text,text,bigint,text,jsonb);
--         DROP TABLE public.pdf_source_objects;
-- Atomic, idempotent registration of an uploaded PDF: the content-addressed byte
-- location, the immutable page-locator release and the projection outbox events
-- commit together or not at all. This never sets rights to licensed: the release
-- keeps the source_releases default (pending/unverified) until a human decides.
CREATE TABLE public.pdf_source_objects (
    tenant_id text NOT NULL CHECK (
        tenant_id ~ '^[A-Za-z0-9_.:-]{1,128}$' AND tenant_id NOT IN ('.', '..')
    ),
    source_sha256 text NOT NULL CHECK (source_sha256 ~ '^[0-9a-f]{64}$'),
    byte_size bigint NOT NULL CHECK (byte_size BETWEEN 1 AND 26214400),
    storage_key text NOT NULL,
    corpus_id text NOT NULL,
    release_id uuid NOT NULL REFERENCES public.source_releases(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, source_sha256),
    -- The key is derived, never caller-chosen, so one tenant cannot point at another's bytes.
    CHECK (storage_key = tenant_id || '/' || left(source_sha256, 2) || '/' || source_sha256 || '.pdf')
);
ALTER TABLE public.pdf_source_objects ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.pdf_source_objects FROM PUBLIC, anon, authenticated;
GRANT SELECT ON TABLE public.pdf_source_objects TO service_role;

CREATE FUNCTION public.register_pdf_source(
    p_corpus_id text, p_tenant_id text, p_source_sha256 text, p_byte_size bigint,
    p_storage_key text, p_spans jsonb)
RETURNS uuid LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    existing public.pdf_source_objects;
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
REVOKE ALL ON FUNCTION public.register_pdf_source(text,text,text,bigint,text,jsonb)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.register_pdf_source(text,text,text,bigint,text,jsonb) TO service_role;

-- Allocate the release version and register its immutable timed spans atomically.
CREATE FUNCTION public.register_evidence_timed_source(
    p_corpus_id text, p_source_url text, p_source_identity text, p_checksum text,
    p_spans jsonb, p_tenant_id text)
RETURNS uuid LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE rel public.source_releases; versioned_spans jsonb;
BEGIN
    IF jsonb_typeof(p_spans) IS DISTINCT FROM 'array'
        OR jsonb_array_length(p_spans) NOT BETWEEN 1 AND 4000
        OR EXISTS (
            SELECT FROM jsonb_array_elements(p_spans) AS entries(span)
            WHERE span->>'source_type' IS DISTINCT FROM 'video'
                OR jsonb_typeof(span->'start_time_ms') IS DISTINCT FROM 'number'
                OR jsonb_typeof(span->'end_time_ms') IS DISTINCT FROM 'number'
                OR jsonb_typeof(span->'caption_cues') IS DISTINCT FROM 'array'
                OR jsonb_array_length(span->'caption_cues') < 1
                OR public.resolve_editorial_caption_cues(
                    span, (span->>'start_time_ms')::bigint, (span->>'end_time_ms')::bigint,
                    span->>'original_text'
                ) IS DISTINCT FROM span->'caption_cues'
        ) THEN
        RAISE EXCEPTION 'bounded, source-backed timed video spans are required';
    END IF;
    rel := public.register_source_release(p_corpus_id,p_source_url,p_source_identity,p_checksum,NULL);
    SELECT jsonb_agg(span || jsonb_build_object('source_version',rel.release_version::text)
        ORDER BY ordinality)
    INTO versioned_spans FROM jsonb_array_elements(p_spans) WITH ORDINALITY AS entries(span,ordinality);
    PERFORM public.register_evidence_spans(rel.id,p_checksum,versioned_spans,p_tenant_id);
    RETURN rel.id;
END;
$$;
REVOKE ALL ON FUNCTION public.register_evidence_timed_source(text,text,text,text,jsonb,text)
    FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.register_evidence_timed_source(text,text,text,text,jsonb,text)
    TO service_role;

CREATE FUNCTION public.register_evidence_document(
    p_corpus_id text,p_tenant_id text,p_source_url text,p_source_identity text,
    p_source_id text,p_title text,p_text text,p_ranges jsonb,p_tags text[])
RETURNS uuid LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE rel public.source_releases; checksum text; spans jsonb;
BEGIN
    IF p_text IS NULL OR char_length(p_text)>2000000 OR trim(p_text)='' OR
        p_ranges IS NULL OR jsonb_typeof(p_ranges)<>'array' OR
        jsonb_array_length(p_ranges) NOT BETWEEN 1 AND 4000 THEN
        RAISE EXCEPTION 'document text and bounded span coordinates are required';
    END IF;
    checksum := encode(sha256(convert_to(p_text,'UTF8')),'hex');
    rel := public.register_source_release(p_corpus_id,p_source_url,p_source_identity,checksum,NULL);

    -- The provided endpoints must partition the original text in code point coordinates.
    IF EXISTS (
        SELECT FROM (
            SELECT (value->>0)::integer AS first,(value->>1)::integer AS last,
                lag((value->>1)::integer,1,0) OVER (ORDER BY ordinality) AS previous,
                count(*) OVER () AS total,ordinality
            FROM jsonb_array_elements(p_ranges) WITH ORDINALITY
        ) ranges
        WHERE first IS DISTINCT FROM previous OR last IS NULL OR last<=first
            OR last>char_length(p_text) OR (ordinality=total AND last<>char_length(p_text))
    ) THEN RAISE EXCEPTION 'span coordinates must partition the original document'; END IF;

    SELECT jsonb_agg(jsonb_build_object(
        'evidence_id',encode(sha256(convert_to(jsonb_build_array(
            p_tenant_id,p_corpus_id,p_source_id,checksum,coordinates
        )::text,'UTF8')),'hex'),
        'source_id',p_source_id,'source_type','document','source_title',p_title,
        'canonical_uri',p_source_url,'source_version',rel.release_version::text,
        'original_text',original,'start_char',(coordinates->>0)::integer,
        'end_char',(coordinates->>1)::integer,'chunker_version','boundary_v1:document_text_chars',
        'content_hash',encode(sha256(convert_to(original,'UTF8')),'hex'),
        'tags',COALESCE(to_jsonb(p_tags),'[]'::jsonb)
    ) ORDER BY ordinality) INTO spans
    FROM jsonb_array_elements(p_ranges) WITH ORDINALITY AS parts(coordinates,ordinality)
    CROSS JOIN LATERAL (
        SELECT substring(p_text FROM (coordinates->>0)::integer + 1
            FOR ((coordinates->>1)::integer-(coordinates->>0)::integer)) AS original
    ) excerpt;
    PERFORM public.register_evidence_spans(rel.id,checksum,spans,p_tenant_id);
    RETURN rel.id;
END;
$$;
REVOKE ALL ON FUNCTION public.register_evidence_document(text,text,text,text,text,text,text,jsonb,text[])
    FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.register_evidence_document(text,text,text,text,text,text,text,jsonb,text[])
    TO service_role;

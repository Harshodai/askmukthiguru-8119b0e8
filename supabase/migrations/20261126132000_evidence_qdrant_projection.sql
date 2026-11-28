CREATE FUNCTION public.read_evidence_qdrant_projection(p_id bigint,p_token uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT jsonb_build_object(
        'tenant_id', e.tenant_id, 'corpus_id', r.corpus_id,
        'evidence_id', e.evidence_id, 'release_id', r.id,
        'candidate', (SELECT c FROM public.resolve_active_evidence(
            ARRAY[e.evidence_id], r.corpus_id, e.tenant_id) c)
    )
    FROM public.corpus_sync_outbox d
    JOIN public.canonical_evidence e ON d.evidence_id=e.evidence_id AND d.release_id=e.release_id
    JOIN public.source_releases r ON r.id=e.release_id
    WHERE d.id=p_id AND d.delivery_token=p_token AND d.status='processing'
        AND d.target_store='qdrant' AND d.lease_until >= now();
$$;
REVOKE ALL ON FUNCTION public.read_evidence_qdrant_projection(bigint,uuid) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.read_evidence_qdrant_projection(bigint,uuid) TO service_role;

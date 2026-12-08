-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   Re-run CREATE OR REPLACE FUNCTION public.read_evidence_graph_projection(bigint, uuid) from
--   20261126131000_evidence_graph_reviews.sql. No data or schema objects were added.

-- Expose only stored character coordinates to the leased, governed graph writer.
CREATE OR REPLACE FUNCTION public.read_evidence_graph_projection(p_id bigint,p_token uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT jsonb_build_object(
        'tenant_id', e.tenant_id,
        'evidence_id', e.evidence_id,
        'release_id', r.id,
        'candidate', (SELECT jsonb_set(c, '{provenance}',
            (c->'provenance')
            || CASE WHEN e.provenance ? 'start_char'
                THEN jsonb_build_object('start_char', e.provenance->'start_char')
                ELSE '{}'::jsonb END
            || CASE WHEN e.provenance ? 'end_char'
                THEN jsonb_build_object('end_char', e.provenance->'end_char')
                ELSE '{}'::jsonb END)
            FROM public.resolve_active_evidence(
                ARRAY[e.evidence_id], r.corpus_id, e.tenant_id) c),
        'concepts', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                'concept_id', g.concept_id,
                'name', g.concept_name,
                'reviewer_id', g.reviewer_id,
                'review_ref', g.review_ref,
                'reviewed_at', g.reviewed_at
            ) ORDER BY g.concept_id)
            FROM public.evidence_graph_reviews g
            WHERE g.evidence_id=e.evidence_id AND g.tenant_id=e.tenant_id
                AND g.review_status='approved'
        ),'[]'::jsonb))
    FROM public.corpus_sync_outbox d
    JOIN public.canonical_evidence e ON d.evidence_id=e.evidence_id AND d.release_id=e.release_id
    JOIN public.source_releases r ON r.id=e.release_id
    WHERE d.id=p_id AND d.delivery_token=p_token AND d.status='processing'
        AND d.target_store='memgraph' AND d.lease_until >= now();
$$;

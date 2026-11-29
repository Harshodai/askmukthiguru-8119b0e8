-- A concept association must be reviewed against the exact, immutable canonical passage.
CREATE TABLE public.evidence_graph_reviews (
    evidence_id text NOT NULL REFERENCES public.canonical_evidence(evidence_id),
    tenant_id text NOT NULL CHECK (tenant_id = trim(tenant_id) AND tenant_id <> ''),
    concept_id text NOT NULL CHECK (concept_id = trim(concept_id) AND concept_id <> ''),
    concept_name text NOT NULL CHECK (concept_name = trim(concept_name) AND concept_name <> ''),
    reviewer_id uuid NOT NULL,
    review_ref text NOT NULL CHECK (trim(review_ref) <> ''),
    review_status text NOT NULL CHECK (review_status IN ('approved', 'rejected')),
    reviewed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, evidence_id, concept_id)
);
ALTER TABLE public.evidence_graph_reviews ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.evidence_graph_reviews FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.evidence_graph_reviews TO service_role;

CREATE FUNCTION public.evidence_graph_review_changed() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE eid text; rid uuid; sid text; tid text;
BEGIN
    IF TG_OP = 'UPDATE'
       AND (OLD.tenant_id, OLD.evidence_id, OLD.concept_id)
           IS DISTINCT FROM (NEW.tenant_id, NEW.evidence_id, NEW.concept_id) THEN
        RAISE EXCEPTION 'graph review identity is immutable';
    END IF;
    eid := CASE WHEN TG_OP = 'DELETE' THEN OLD.evidence_id ELSE NEW.evidence_id END;
    SELECT release_id, source_id, tenant_id INTO STRICT rid, sid, tid
    FROM public.canonical_evidence WHERE evidence_id = eid;
    IF rid IS NULL OR tid IS DISTINCT FROM
        (CASE WHEN TG_OP='DELETE' THEN OLD.tenant_id ELSE NEW.tenant_id END) THEN
        RAISE EXCEPTION 'graph review requires a governed release in the same tenant';
    END IF;

    INSERT INTO public.corpus_sync_outbox (event_type, source_id, evidence_id, target_store, release_id)
    VALUES ('upsert_evidence', sid, eid, 'memgraph', rid);
    RETURN NULL;
END;
$$;
CREATE TRIGGER evidence_graph_review_changes
    AFTER INSERT OR UPDATE OR DELETE ON public.evidence_graph_reviews
    FOR EACH ROW EXECUTE FUNCTION public.evidence_graph_review_changed();
REVOKE ALL ON FUNCTION public.evidence_graph_review_changed() FROM PUBLIC,anon,authenticated;

CREATE FUNCTION public.read_evidence_graph_projection(p_id bigint,p_token uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT jsonb_build_object(
        'tenant_id', e.tenant_id,
        'evidence_id', e.evidence_id,
        'release_id', r.id,
        'candidate', (SELECT c FROM public.resolve_active_evidence(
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
REVOKE ALL ON FUNCTION public.read_evidence_graph_projection(bigint,uuid) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.read_evidence_graph_projection(bigint,uuid) TO service_role;

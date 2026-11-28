-- Reviewed OKF notes retain their own wording and identify an exact supporting passage.
CREATE TABLE public.evidence_okf_reviews (
    review_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    revision_id uuid NOT NULL DEFAULT gen_random_uuid(),
    evidence_id text NOT NULL REFERENCES public.canonical_evidence(evidence_id),
    tenant_id text NOT NULL CHECK (tenant_id = trim(tenant_id) AND tenant_id <> ''),
    title text NOT NULL CHECK (trim(title) <> ''),
    body text NOT NULL CHECK (trim(body) <> ''),
    concepts text[] NOT NULL DEFAULT '{}',
    reviewer_id uuid NOT NULL,
    review_ref text NOT NULL CHECK (trim(review_ref) <> ''),
    review_status text NOT NULL CHECK (review_status IN ('approved', 'rejected')),
    reviewed_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX evidence_okf_reviews_evidence_idx ON public.evidence_okf_reviews(evidence_id);
CREATE TABLE public.evidence_okf_projection (
    review_id uuid PRIMARY KEY REFERENCES public.evidence_okf_reviews(review_id) ON DELETE CASCADE,
    revision_id uuid NOT NULL,
    evidence_id text NOT NULL REFERENCES public.canonical_evidence(evidence_id),
    embedding real[] NOT NULL CHECK (cardinality(embedding) > 0)
);
CREATE INDEX evidence_okf_projection_evidence_idx ON public.evidence_okf_projection(evidence_id);
ALTER TABLE public.evidence_okf_reviews ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.evidence_okf_projection ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.evidence_okf_reviews,public.evidence_okf_projection
    FROM PUBLIC,anon,authenticated;
GRANT SELECT,INSERT,UPDATE,DELETE ON public.evidence_okf_reviews,public.evidence_okf_projection
    TO service_role;

CREATE FUNCTION public.evidence_okf_review_revision() RETURNS trigger
LANGUAGE plpgsql SET search_path='' AS $$
BEGIN
    IF (OLD.review_id, OLD.evidence_id, OLD.tenant_id)
        IS DISTINCT FROM (NEW.review_id, NEW.evidence_id, NEW.tenant_id) THEN
        RAISE EXCEPTION 'OKF review identity is immutable';
    END IF;
    NEW.revision_id := gen_random_uuid();
    RETURN NEW;
END;
$$;
CREATE TRIGGER evidence_okf_review_revisions BEFORE UPDATE ON public.evidence_okf_reviews
    FOR EACH ROW EXECUTE FUNCTION public.evidence_okf_review_revision();

CREATE FUNCTION public.evidence_okf_review_changed() RETURNS trigger
LANGUAGE plpgsql SET search_path='' AS $$
DECLARE eid text; rid uuid; sid text; tid text;
BEGIN
    eid := CASE WHEN TG_OP='DELETE' THEN OLD.evidence_id ELSE NEW.evidence_id END;
    SELECT release_id,source_id,tenant_id INTO STRICT rid,sid,tid
        FROM public.canonical_evidence WHERE evidence_id=eid;
    IF rid IS NULL OR tid IS DISTINCT FROM
        (CASE WHEN TG_OP='DELETE' THEN OLD.tenant_id ELSE NEW.tenant_id END) THEN
        RAISE EXCEPTION 'OKF review requires a governed release in the same tenant';
    END IF;
    INSERT INTO public.corpus_sync_outbox (event_type,source_id,evidence_id,target_store,release_id)
        VALUES ('upsert_evidence',sid,eid,'okf',rid);
    RETURN NULL;
END;
$$;
CREATE TRIGGER evidence_okf_review_changes AFTER INSERT OR UPDATE OR DELETE ON public.evidence_okf_reviews
    FOR EACH ROW EXECUTE FUNCTION public.evidence_okf_review_changed();

CREATE FUNCTION public.read_evidence_okf_projection(p_id bigint,p_token uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path='' AS $$
    SELECT jsonb_build_object(
        'evidence_id',e.evidence_id,'release_id',r.id,
        'notes',COALESCE((
            SELECT jsonb_agg(jsonb_build_object('review_id',g.review_id,
                'revision_id',g.revision_id,'title',g.title,'body',g.body))
            FROM public.evidence_okf_reviews g
            WHERE g.evidence_id=e.evidence_id AND g.tenant_id=e.tenant_id
                AND g.review_status='approved'
                AND EXISTS(SELECT FROM public.resolve_active_evidence(
                    ARRAY[e.evidence_id],r.corpus_id,e.tenant_id))
        ),'[]'::jsonb))
    FROM public.corpus_sync_outbox d
    JOIN public.canonical_evidence e ON e.evidence_id=d.evidence_id AND e.release_id=d.release_id
    JOIN public.source_releases r ON r.id=e.release_id
    WHERE d.id=p_id AND d.delivery_token=p_token AND d.status='processing'
        AND d.target_store='okf' AND d.lease_until>=now();
$$;

CREATE FUNCTION public.write_evidence_okf_projection(p_id bigint,p_token uuid,p_notes jsonb)
RETURNS boolean LANGUAGE plpgsql SET search_path='' AS $$
DECLARE delivery public.corpus_sync_outbox; current_notes jsonb;
BEGIN
    SELECT * INTO delivery FROM public.corpus_sync_outbox
    WHERE id=p_id AND delivery_token=p_token AND status='processing'
        AND target_store='okf' AND lease_until>=clock_timestamp() FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    current_notes := public.read_evidence_okf_projection(p_id,p_token)->'notes';
    IF current_notes IS NULL OR
       ARRAY(SELECT value->>'revision_id' FROM jsonb_array_elements(current_notes) ORDER BY 1)
       IS DISTINCT FROM
       ARRAY(SELECT value->>'revision_id' FROM jsonb_array_elements(p_notes) ORDER BY 1)
    THEN RETURN false; END IF;

    DELETE FROM public.evidence_okf_projection WHERE evidence_id=delivery.evidence_id;
    INSERT INTO public.evidence_okf_projection(review_id,revision_id,evidence_id,embedding)
    SELECT (value->>'review_id')::uuid,(value->>'revision_id')::uuid,delivery.evidence_id,
        ARRAY(SELECT component::real FROM jsonb_array_elements_text(value->'embedding') component)
    FROM jsonb_array_elements(p_notes)
    WHERE EXISTS (
        SELECT FROM jsonb_array_elements(current_notes) note
        WHERE note->>'review_id'=value->>'review_id' AND note->>'revision_id'=value->>'revision_id'
    );
    RETURN true;
END;
$$;

CREATE FUNCTION public.search_evidence_okf_projection(
    p_tenant_id text,p_corpus_id text,p_vector real[],p_limit integer,p_floor real,p_teacher_id text)
RETURNS SETOF jsonb LANGUAGE sql STABLE SET search_path='' AS $$
    SELECT jsonb_build_object('evidence_id',e.evidence_id,'source_id',e.source_id,
        'source_version',e.source_version,'source_type',e.source_type,
        'source_hash',r.content_checksum,'teacher_id',s.teacher_id,
        'title',g.title,'concepts',g.concepts,'review_ref',g.review_ref,
        'retrieval_score',metric.similarity)
    FROM public.evidence_okf_projection p
    JOIN public.evidence_okf_reviews g
        ON p.review_id=g.review_id AND p.revision_id=g.revision_id AND p.evidence_id=g.evidence_id
    JOIN public.canonical_evidence e ON e.evidence_id=g.evidence_id AND e.tenant_id=g.tenant_id
    JOIN public.source_releases r ON r.id=e.release_id
    LEFT JOIN public.evidence_speaker_reviews s ON s.evidence_id=e.evidence_id
    CROSS JOIN LATERAL (
        SELECT sum(x*y)/NULLIF(sqrt(sum(x*x)*sum(y*y)),0) AS similarity
        FROM ROWS FROM (unnest(p.embedding),unnest(p_vector)) AS coordinates(x,y)
    ) metric
    WHERE e.tenant_id=p_tenant_id AND r.corpus_id=p_corpus_id AND g.review_status='approved'
        AND (p_teacher_id IS NULL OR lower(s.teacher_id)=p_teacher_id)
        AND cardinality(p.embedding)=cardinality(p_vector) AND metric.similarity>=p_floor
        AND EXISTS(SELECT FROM public.resolve_active_evidence(
            ARRAY[e.evidence_id],r.corpus_id,e.tenant_id))
    ORDER BY metric.similarity DESC,g.review_id
    LIMIT greatest(0,least(50,p_limit));
$$;
REVOKE ALL ON FUNCTION public.evidence_okf_review_revision(), public.evidence_okf_review_changed(),
    public.read_evidence_okf_projection(bigint,uuid), public.write_evidence_okf_projection(bigint,uuid,jsonb),
    public.search_evidence_okf_projection(text,text,real[],integer,real,text)
    FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.read_evidence_okf_projection(bigint,uuid),
    public.write_evidence_okf_projection(bigint,uuid,jsonb),
    public.search_evidence_okf_projection(text,text,real[],integer,real,text) TO service_role;

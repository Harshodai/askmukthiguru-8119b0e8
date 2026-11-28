-- Only a curated decision on the source release can authorize a passage.
ALTER TABLE public.source_releases
    ADD COLUMN rights_status text NOT NULL DEFAULT 'unverified'
        CHECK (rights_status IN ('unverified','licensed','quarantined','revoked')),
    ADD COLUMN rights_basis_ref text,
    ADD COLUMN withdrawn_at timestamptz,
    ADD COLUMN withdrawal_reason text,
    ADD CONSTRAINT evidence_release_rights_basis CHECK
        (rights_status <> 'licensed' OR NULLIF(trim(rights_basis_ref),'') IS NOT NULL);

ALTER TABLE public.canonical_evidence
    ADD COLUMN release_id uuid REFERENCES public.source_releases(id),
    ADD COLUMN release_checksum text,
    ADD COLUMN tenant_id text CHECK (trim(tenant_id) <> '');
CREATE INDEX canonical_evidence_release_idx ON public.canonical_evidence(release_id);

-- A decision belongs to a particular immutable passage of a particular release.
CREATE TABLE public.evidence_speaker_reviews (
    evidence_id text PRIMARY KEY REFERENCES public.canonical_evidence(evidence_id),
    teacher_id text NOT NULL CHECK (trim(teacher_id) <> ''),
    reviewer_id uuid NOT NULL,
    evidence_ref text NOT NULL CHECK (trim(evidence_ref) <> ''),
    reviewed_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE public.evidence_speaker_reviews ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.evidence_speaker_reviews FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.evidence_speaker_reviews TO service_role;

ALTER TABLE public.corpus_sync_outbox
    ADD COLUMN release_id uuid REFERENCES public.source_releases(id),
    ADD COLUMN delivery_token uuid,
    ADD COLUMN lease_until timestamptz;

CREATE FUNCTION public.evidence_enqueue(p_release uuid, p_evidence text, p_event text)
RETURNS void LANGUAGE sql SET search_path = '' AS $$
    INSERT INTO public.corpus_sync_outbox
        (event_type, source_id, evidence_id, target_store, release_id, payload)
    SELECT p_event, e.source_id, e.evidence_id, target, e.release_id,
        jsonb_build_object('source_version', e.source_version, 'content_hash', e.content_hash)
    FROM public.canonical_evidence e CROSS JOIN unnest(ARRAY['qdrant','memgraph','okf']) target
    WHERE e.release_id = p_release AND (p_evidence IS NULL OR e.evidence_id = p_evidence);
$$;

CREATE FUNCTION public.evidence_release_changed() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    IF OLD.withdrawn_at IS NOT NULL AND NEW.withdrawn_at IS DISTINCT FROM OLD.withdrawn_at THEN
        RAISE EXCEPTION 'withdrawal is final for this release';
    END IF;
    IF (NEW.source_identity, NEW.source_url, NEW.corpus_id, NEW.content_checksum, NEW.release_version)
        IS DISTINCT FROM
       (OLD.source_identity, OLD.source_url, OLD.corpus_id, OLD.content_checksum, OLD.release_version)
       AND EXISTS (SELECT FROM public.canonical_evidence WHERE release_id=OLD.id) THEN
        RAISE EXCEPTION 'registered source identity and version are immutable';
    END IF;
    IF (NEW.status, NEW.withdrawn_at, NEW.rights_status, NEW.rights_basis_ref) IS DISTINCT FROM
       (OLD.status, OLD.withdrawn_at, OLD.rights_status, OLD.rights_basis_ref) THEN
        PERFORM public.evidence_enqueue(NEW.id, NULL, CASE
            WHEN NEW.status='active' AND NEW.withdrawn_at IS NULL AND NEW.rights_status='licensed'
            THEN 'upsert_evidence' ELSE 'revoke_source' END);
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER evidence_release_changes AFTER UPDATE ON public.source_releases
    FOR EACH ROW EXECUTE FUNCTION public.evidence_release_changed();

CREATE FUNCTION public.guard_registered_evidence() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    IF OLD.release_id IS NOT NULL THEN RAISE EXCEPTION 'registered evidence is immutable'; END IF;
    IF TG_OP='UPDATE' THEN RETURN NEW; END IF;
    RETURN OLD;
END;
$$;
CREATE TRIGGER guard_registered_evidence BEFORE UPDATE OR DELETE ON public.canonical_evidence
    FOR EACH ROW EXECUTE FUNCTION public.guard_registered_evidence();

-- Registration is a batch transaction. Corrections register new IDs against a new release,
-- whose activation atomically supersedes the prior version and queues both sets of deliveries.
CREATE FUNCTION public.register_evidence_spans(p_release_id uuid, p_checksum text, p_spans jsonb, p_tenant_id text)
RETURNS void LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    rel public.source_releases;
    span jsonb;
    stored public.canonical_evidence;
    inserted_id text;
    registered_count integer;
BEGIN
    SELECT * INTO STRICT rel FROM public.source_releases WHERE id=p_release_id FOR UPDATE;
    IF nullif(trim(p_tenant_id),'') IS NULL THEN RAISE EXCEPTION 'tenant required'; END IF;
    IF p_checksum IS DISTINCT FROM rel.content_checksum OR rel.withdrawn_at IS NOT NULL THEN
        RAISE EXCEPTION 'release checksum or withdrawal prevents registration';
    END IF;
    IF jsonb_typeof(p_spans) IS DISTINCT FROM 'array' OR jsonb_array_length(p_spans)=0 THEN
        RAISE EXCEPTION 'expected a nonempty batch';
    END IF;
    SELECT count(*) INTO registered_count FROM public.canonical_evidence WHERE release_id=rel.id;
    IF registered_count > 0 AND registered_count <> jsonb_array_length(p_spans) THEN
        RAISE EXCEPTION 'registered span set is immutable';
    END IF;
    IF (SELECT count(DISTINCT value->>'evidence_id') FROM jsonb_array_elements(p_spans))
        <> jsonb_array_length(p_spans) THEN RAISE EXCEPTION 'duplicate or missing evidence ID'; END IF;
    IF EXISTS (
        SELECT FROM public.canonical_evidence other
        JOIN public.source_releases prev ON prev.id=other.release_id
        WHERE prev.corpus_id=rel.corpus_id AND prev.source_identity=rel.source_identity
          AND (other.tenant_id IS DISTINCT FROM p_tenant_id OR
               other.source_id IS DISTINCT FROM (p_spans->0->>'source_id'))
    ) THEN RAISE EXCEPTION 'registered source or tenant identity differs'; END IF;
    FOR span IN SELECT value FROM jsonb_array_elements(p_spans) LOOP
        IF NULLIF(trim(span->>'original_text'),'') IS NULL OR NULLIF(trim(span->>'evidence_id'),'') IS NULL
            OR span->>'canonical_uri' IS DISTINCT FROM rel.source_url
            OR span->>'source_version' IS DISTINCT FROM rel.release_version::text
            OR nullif(trim(span->>'source_id'),'') IS NULL
            OR span->>'source_id' IS DISTINCT FROM (p_spans->0->>'source_id')
            OR span->>'content_hash' IS DISTINCT FROM
                encode(sha256(convert_to(span->>'original_text','UTF8')), 'hex') THEN
            RAISE EXCEPTION 'span coordinates, version or verbatim checksum do not match';
        END IF;
        IF span ? 'tags' THEN
            IF jsonb_typeof(span->'tags') <> 'array' THEN RAISE EXCEPTION 'tags must be an array'; END IF;
            IF EXISTS (SELECT FROM jsonb_array_elements(span->'tags') tag
                WHERE jsonb_typeof(tag)<>'string' OR trim(tag#>>'{}')='') THEN
                RAISE EXCEPTION 'tags must contain nonempty strings';
            END IF;
        END IF;
        IF registered_count > 0 AND NOT EXISTS (
            SELECT FROM public.canonical_evidence WHERE release_id=rel.id AND evidence_id=span->>'evidence_id'
        ) THEN RAISE EXCEPTION 'registered span set is immutable'; END IF;
        INSERT INTO public.canonical_evidence
            (evidence_id,source_id,source_type,source_title,canonical_uri,original_text,
             start_time_ms,end_time_ms,page_number,chapter,language,source_version,content_hash,
             transcript_version,segment_version,chunker_version,release_id,release_checksum,provenance,tenant_id)
        VALUES (span->>'evidence_id',span->>'source_id',span->>'source_type',coalesce(span->>'source_title',''),
            rel.source_url,span->>'original_text',(span->>'start_time_ms')::bigint,
            (span->>'end_time_ms')::bigint,(span->>'page_number')::integer,span->>'chapter',
            coalesce(span->>'language','en'),rel.release_version::text,span->>'content_hash',
            coalesce(span->>'transcript_version','1'),coalesce(span->>'segment_version','1'),
            coalesce(span->>'chunker_version','unknown_legacy'),rel.id,rel.content_checksum,span,p_tenant_id)
        ON CONFLICT (evidence_id) DO NOTHING RETURNING evidence_id INTO inserted_id;
        IF inserted_id IS NULL THEN
            SELECT * INTO STRICT stored FROM public.canonical_evidence WHERE evidence_id=span->>'evidence_id';
            IF stored.tenant_id IS DISTINCT FROM p_tenant_id OR stored.release_id IS DISTINCT FROM rel.id OR stored.provenance IS DISTINCT FROM span THEN
                RAISE EXCEPTION 'evidence ID already belongs to a different registration';
            END IF;
        ELSE
            PERFORM public.evidence_enqueue(rel.id,inserted_id,'upsert_evidence');
        END IF;
    END LOOP;
END;
$$;

CREATE FUNCTION public.resolve_active_evidence(p_ids text[],p_corpus_id text,p_tenant_id text) RETURNS SETOF jsonb
LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT jsonb_build_object(
        'evidence_id',e.evidence_id,'source_id',e.source_id,'source_version',e.source_version,
        'source_type',e.source_type,'source_title',e.source_title,'source_url',r.source_url,
        'teacher_id',s.teacher_id,'speaker_verified',s.evidence_id IS NOT NULL,
        'verification_status',CASE WHEN s.evidence_id IS NULL THEN 'unverified' ELSE 'human_verified' END,
        'rights_status',r.rights_status,'text',e.original_text,'content_hash',e.content_hash,
        'start_time',e.start_time_ms/1000.0,'end_time',e.end_time_ms/1000.0,
        'page_number',e.page_number,'chapter',e.chapter,'language',e.language,'retrieval_source','canonical',
        'provenance',jsonb_build_object('tenant_id',e.tenant_id,'corpus_id',r.corpus_id,'release_id',r.id,'release_checksum',r.content_checksum,'source_identity',r.source_identity,
            'speaker_evidence_ref',s.evidence_ref,'rights_basis_ref',r.rights_basis_ref) ||
            CASE WHEN e.provenance ? 'tags' THEN jsonb_build_object('tags',e.provenance->'tags') ELSE '{}'::jsonb END)
    FROM public.canonical_evidence e JOIN public.source_releases r ON e.release_id=r.id
    LEFT JOIN public.evidence_speaker_reviews s ON s.evidence_id=e.evidence_id
    WHERE cardinality(p_ids) BETWEEN 1 AND 256 AND e.tenant_id=p_tenant_id AND r.corpus_id=p_corpus_id AND e.evidence_id=ANY(p_ids) AND r.status='active' AND r.withdrawn_at IS NULL
        AND r.rights_status='licensed' AND e.release_checksum=r.content_checksum
        AND e.source_version=r.release_version::text
        AND e.canonical_uri=r.source_url AND e.content_hash=encode(sha256(convert_to(e.original_text,'UTF8')),'hex')
        AND e.verification_status NOT IN ('quarantined','revoked');
$$;

CREATE FUNCTION public.claim_evidence_delivery(p_store text, p_lease_seconds integer DEFAULT 60)
RETURNS SETOF public.corpus_sync_outbox LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    UPDATE public.corpus_sync_outbox SET status='dead_letter', last_error='delivery lease expired',
        delivery_token=NULL, lease_until=NULL
    WHERE target_store=p_store AND release_id IS NOT NULL AND status='processing'
      AND lease_until < now() AND retry_count>=3;
    RETURN QUERY WITH available AS (
        SELECT d.id FROM public.corpus_sync_outbox d
        WHERE d.target_store=p_store AND d.release_id IS NOT NULL AND
            (d.status='pending' OR (d.status='processing' AND d.lease_until < now()))
            AND NOT EXISTS (
                SELECT FROM public.corpus_sync_outbox prior WHERE prior.target_store=d.target_store
                    AND prior.source_id=d.source_id AND prior.id<d.id
                    AND prior.release_id IS NOT NULL AND prior.status<>'completed')
        ORDER BY d.id LIMIT 1 FOR UPDATE OF d SKIP LOCKED
    )
    UPDATE public.corpus_sync_outbox d SET status='processing', delivery_token=gen_random_uuid(),
        retry_count=retry_count+1, lease_until=now()+make_interval(secs=>greatest(1,least(p_lease_seconds,300)))
    FROM available WHERE d.id=available.id RETURNING d.*;
END;
$$;

CREATE FUNCTION public.complete_evidence_delivery(p_id bigint, p_token uuid)
RETURNS boolean LANGUAGE sql SET search_path = '' AS $$
    WITH finished AS (
        UPDATE public.corpus_sync_outbox SET status='completed', processed_at=now(), delivery_token=NULL, lease_until=NULL
        WHERE id=p_id AND delivery_token=p_token AND status='processing' AND lease_until>=now() RETURNING id
    ) SELECT EXISTS(SELECT FROM finished);
$$;
REVOKE ALL ON FUNCTION public.evidence_enqueue(uuid,text,text), public.evidence_release_changed(),
    public.guard_registered_evidence(), public.register_evidence_spans(uuid,text,jsonb,text),
    public.resolve_active_evidence(text[],text,text), public.claim_evidence_delivery(text,integer),
    public.complete_evidence_delivery(bigint,uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.evidence_enqueue(uuid,text,text), public.register_evidence_spans(uuid,text,jsonb,text),
    public.resolve_active_evidence(text[],text,text), public.claim_evidence_delivery(text,integer),
    public.complete_evidence_delivery(bigint,uuid) TO service_role;
GRANT SELECT,INSERT ON public.canonical_evidence TO service_role;
GRANT SELECT,INSERT,UPDATE ON public.corpus_sync_outbox TO service_role;
GRANT USAGE,SELECT ON SEQUENCE public.corpus_sync_outbox_id_seq TO service_role;

CREATE FUNCTION public.register_evidence_source(
    p_corpus_id text, p_source_url text, p_source_identity text, p_checksum text, p_spans jsonb, p_tenant_id text)
RETURNS uuid LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE rel public.source_releases;
BEGIN
    rel := public.register_source_release(p_corpus_id,p_source_url,p_source_identity,p_checksum,NULL);
    PERFORM public.register_evidence_spans(rel.id,p_checksum,p_spans,p_tenant_id);
    RETURN rel.id;
END;
$$;
REVOKE ALL ON FUNCTION public.register_evidence_source(text,text,text,text,jsonb,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.register_evidence_source(text,text,text,text,jsonb,text) TO service_role;

CREATE FUNCTION public.evidence_speaker_changed() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE eid text; rid uuid;
BEGIN
    IF TG_OP='UPDATE' AND NEW.evidence_id IS DISTINCT FROM OLD.evidence_id THEN
        RAISE EXCEPTION 'speaker review must remain attached to the reviewed span';
    END IF;
    eid := CASE WHEN TG_OP='DELETE' THEN OLD.evidence_id ELSE NEW.evidence_id END;
    SELECT release_id INTO STRICT rid FROM public.canonical_evidence WHERE evidence_id=eid;
    IF rid IS NULL THEN RAISE EXCEPTION 'speaker review requires a governed release'; END IF;
    PERFORM public.evidence_enqueue(rid,eid,'update_rights');
    RETURN NULL;
END;
$$;
CREATE TRIGGER evidence_speaker_changes AFTER INSERT OR UPDATE OR DELETE ON public.evidence_speaker_reviews
    FOR EACH ROW EXECUTE FUNCTION public.evidence_speaker_changed();
REVOKE ALL ON FUNCTION public.evidence_speaker_changed() FROM PUBLIC,anon,authenticated;

CREATE FUNCTION public.withdraw_evidence_release(p_release_id uuid, p_reason text)
RETURNS void LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    IF NULLIF(trim(p_reason),'') IS NULL THEN RAISE EXCEPTION 'withdrawal reason required'; END IF;
    UPDATE public.source_releases SET withdrawn_at=coalesce(withdrawn_at,now()),
        withdrawal_reason=coalesce(withdrawal_reason,p_reason), rights_status='revoked'
    WHERE id=p_release_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'unknown source release'; END IF;
END;
$$;
REVOKE ALL ON FUNCTION public.withdraw_evidence_release(uuid,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.withdraw_evidence_release(uuid,text) TO service_role;

CREATE FUNCTION public.fail_evidence_delivery(p_id bigint, p_token uuid, p_error text)
RETURNS boolean LANGUAGE sql SET search_path = '' AS $$
    WITH failed AS (
        UPDATE public.corpus_sync_outbox
        SET status=CASE WHEN retry_count>=3 THEN 'dead_letter' ELSE 'pending' END,
            last_error=left(p_error,1000), delivery_token=NULL, lease_until=NULL
        WHERE id=p_id AND delivery_token=p_token AND status='processing' AND lease_until>=now()
        RETURNING id
    ) SELECT EXISTS(SELECT FROM failed);
$$;

CREATE FUNCTION public.requeue_evidence_delivery(p_id bigint)
RETURNS boolean LANGUAGE sql SET search_path = '' AS $$
    WITH requeued AS (
        UPDATE public.corpus_sync_outbox
        SET status='pending',retry_count=0,delivery_token=NULL,lease_until=NULL
        WHERE id=p_id AND release_id IS NOT NULL AND status='dead_letter' RETURNING id
    ) SELECT EXISTS(SELECT FROM requeued);
$$;
REVOKE ALL ON FUNCTION public.fail_evidence_delivery(bigint,uuid,text), public.requeue_evidence_delivery(bigint)
    FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.fail_evidence_delivery(bigint,uuid,text), public.requeue_evidence_delivery(bigint)
    TO service_role;
REVOKE ALL ON TABLE public.canonical_evidence,public.corpus_sync_outbox FROM PUBLIC,anon,authenticated;
REVOKE ALL ON TABLE public.source_releases FROM PUBLIC,anon,authenticated;

REVOKE TRUNCATE,DELETE ON public.source_releases,public.canonical_evidence FROM service_role;

-- Use grants apply to bytes of an asset and are independent of corpus text rights.
CREATE TABLE public.editorial_media_assets (
    release_id uuid PRIMARY KEY REFERENCES public.source_releases(id),
    asset_sha256 text NOT NULL CHECK (asset_sha256 ~ '^[0-9a-f]{64}$'),
    byte_size bigint NOT NULL CHECK (byte_size BETWEEN 1 AND 524288000),
    render_grant_ref text CHECK (render_grant_ref IS NULL OR nullif(trim(render_grant_ref), '') IS NOT NULL),
    preview_grant_ref text CHECK (preview_grant_ref IS NULL OR nullif(trim(preview_grant_ref), '') IS NOT NULL)
);

CREATE TABLE public.editorial_media_jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id uuid NOT NULL REFERENCES public.editorial_projects(id),
    script_id text NOT NULL,
    tenant_id text NOT NULL,
    corpus_id text NOT NULL,
    evidence_id text NOT NULL REFERENCES public.canonical_evidence(evidence_id),
    asset_sha256 text NOT NULL,
    requested_by uuid NOT NULL,
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('queued', 'rendering', 'completed', 'failed', 'invalidated')),
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    delivery_token uuid,
    lease_until timestamptz,
    artifact_token uuid,
    artifact_sha256 text,
    failure_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project_id, script_id, evidence_id, asset_sha256)
);
CREATE INDEX editorial_media_claim_idx ON public.editorial_media_jobs (next_attempt_at, created_at)
WHERE state IN ('queued', 'rendering');

ALTER TABLE public.editorial_media_assets ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.editorial_media_jobs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.editorial_media_assets, public.editorial_media_jobs FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.editorial_media_assets TO service_role;
GRANT SELECT, INSERT, UPDATE ON public.editorial_media_jobs TO service_role;

CREATE FUNCTION public.resolve_editorial_render_input(
    p_project uuid, p_tenant text, p_corpus text, p_script text, p_evidence text, p_use text
) RETURNS jsonb LANGUAGE sql VOLATILE SET search_path = '' AS $$
    SELECT ev || jsonb_build_object('asset_sha256', a.asset_sha256, 'byte_size', a.byte_size)
    FROM public.editorial_projects p
    CROSS JOIN LATERAL public.resolve_active_evidence(ARRAY[p_evidence], p_corpus, p_tenant) AS ev
    JOIN public.editorial_media_assets a ON a.release_id = (ev->'provenance'->>'release_id')::uuid
    WHERE p.id=p_project AND p.tenant_id=p_tenant AND p.status IN ('approved','published')
        AND p.snapshot->>'approved_script_id'=p_script AND p.snapshot->'script'->>'script_id'=p_script
        AND ev->>'source_type'='video' AND (ev->>'speaker_verified')::boolean
        AND (ev->>'start_time')::numeric >= 0
        AND (ev->>'end_time')::numeric - (ev->>'start_time')::numeric BETWEEN 0.25 AND 120
        AND (
            (p_use='render' AND a.render_grant_ref IS NOT NULL)
            OR (p_use='preview' AND a.render_grant_ref IS NOT NULL AND a.preview_grant_ref IS NOT NULL)
        )
        AND p.snapshot->'script'->'evidence_revision'->p_evidence=jsonb_build_object(
            'teacher_id', ev->'teacher_id',
            'speaker_evidence_ref', ev->'provenance'->'speaker_evidence_ref',
            'rights_basis_ref', ev->'provenance'->'rights_basis_ref'
        )
        AND EXISTS (
            SELECT FROM jsonb_array_elements(p.snapshot->'script'->'blocks') AS b
            WHERE b->>'block_type'='exact_quote' AND b->'evidence_ids'=jsonb_build_array(p_evidence)
                AND trim(b->>'text')=trim(ev->>'text')
        );
$$;

CREATE FUNCTION public.enqueue_editorial_render(
    p_project uuid, p_tenant text, p_corpus text, p_script text, p_evidence text, p_actor uuid
) RETURNS public.editorial_media_jobs LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    v_input jsonb;
    v_job public.editorial_media_jobs;
BEGIN
    PERFORM id FROM public.editorial_projects WHERE id=p_project AND tenant_id=p_tenant FOR SHARE;
    v_input := public.resolve_editorial_render_input(p_project, p_tenant, p_corpus, p_script, p_evidence, 'render');
    IF v_input IS NULL THEN
        RAISE EXCEPTION 'Current script, exact quote, or media grant unavailable' USING ERRCODE='22023';
    END IF;
    INSERT INTO public.editorial_media_jobs(project_id, tenant_id, corpus_id, script_id, evidence_id, requested_by, asset_sha256)
    VALUES(p_project, p_tenant, p_corpus, p_script, p_evidence, p_actor, v_input->>'asset_sha256')
    ON CONFLICT(project_id, script_id, evidence_id, asset_sha256) DO NOTHING RETURNING * INTO v_job;
    IF v_job IS NULL THEN
        SELECT * INTO STRICT v_job FROM public.editorial_media_jobs
        WHERE project_id=p_project AND script_id=p_script AND evidence_id=p_evidence
            AND asset_sha256=v_input->>'asset_sha256';
    END IF;
    RETURN v_job;
END;
$$;

CREATE FUNCTION public.claim_editorial_render()
RETURNS SETOF public.editorial_media_jobs LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    UPDATE public.editorial_media_jobs SET state='failed', delivery_token=NULL,
        lease_until=NULL, failure_code='retry_limit'
    WHERE state='rendering' AND lease_until<=now() AND attempts>=3;
    RETURN QUERY
        WITH candidate AS (
            SELECT j.id FROM public.editorial_media_jobs j
            WHERE (j.state='queued' AND j.next_attempt_at<=now())
                OR (j.state='rendering' AND j.lease_until<=now() AND j.attempts<3)
            ORDER BY j.next_attempt_at, j.created_at LIMIT 1 FOR UPDATE SKIP LOCKED
        )
        UPDATE public.editorial_media_jobs j SET state='rendering', delivery_token=gen_random_uuid(),
            lease_until=now()+interval '5 minutes', attempts=j.attempts+1
        FROM candidate WHERE j.id=candidate.id RETURNING j.*;
END;
$$;

CREATE FUNCTION public.finish_editorial_render(
    p_job uuid, p_token uuid, p_artifact_sha text, p_failure text
) RETURNS boolean LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    v_job public.editorial_media_jobs;
    v_input jsonb;
BEGIN
    SELECT * INTO v_job FROM public.editorial_media_jobs
    WHERE id=p_job AND state='rendering' AND delivery_token=p_token AND lease_until>now() FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM id FROM public.editorial_projects WHERE id=v_job.project_id FOR SHARE;
    PERFORM r.id FROM public.canonical_evidence e JOIN public.source_releases r ON r.id=e.release_id
    WHERE e.evidence_id=v_job.evidence_id FOR SHARE OF r;
    PERFORM evidence_id FROM public.evidence_speaker_reviews WHERE evidence_id=v_job.evidence_id FOR SHARE;
    PERFORM a.release_id FROM public.editorial_media_assets a JOIN public.canonical_evidence e ON a.release_id=e.release_id
    WHERE e.evidence_id=v_job.evidence_id FOR SHARE OF a;
    v_input := public.resolve_editorial_render_input(
        v_job.project_id, v_job.tenant_id, v_job.corpus_id, v_job.script_id, v_job.evidence_id, 'render'
    );
    IF (v_input->>'asset_sha256') IS DISTINCT FROM v_job.asset_sha256 THEN
        UPDATE public.editorial_media_jobs SET state='invalidated', failure_code='source_changed',
            delivery_token=NULL, lease_until=NULL WHERE id=p_job;
        RETURN false;
    END IF;
    IF p_failure IS NOT NULL THEN
        UPDATE public.editorial_media_jobs SET state=CASE WHEN attempts>=3 THEN 'failed' ELSE 'queued' END,
            failure_code=p_failure, next_attempt_at=now()+make_interval(secs=>attempts*30),
            delivery_token=NULL, lease_until=NULL WHERE id=p_job;
        RETURN false;
    END IF;
    IF p_artifact_sha IS NULL OR p_artifact_sha !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'Missing artifact digest' USING ERRCODE='22023';
    END IF;
    UPDATE public.editorial_media_jobs SET state='completed', artifact_sha256=p_artifact_sha,
        artifact_token=p_token, delivery_token=NULL, lease_until=NULL, failure_code=NULL WHERE id=p_job;
    RETURN true;
END;
$$;

REVOKE ALL ON FUNCTION
    public.resolve_editorial_render_input(uuid,text,text,text,text,text),
    public.enqueue_editorial_render(uuid,text,text,text,text,uuid),
    public.claim_editorial_render(),
    public.finish_editorial_render(uuid,uuid,text,text)
FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION
    public.resolve_editorial_render_input(uuid,text,text,text,text,text),
    public.enqueue_editorial_render(uuid,text,text,text,text,uuid),
    public.claim_editorial_render(),
    public.finish_editorial_render(uuid,uuid,text,text)
TO service_role;

-- Additive multi-clip editorial rendering schema and sequence verification RPCs.
-- Preserves single-clip editorial_media_jobs / resolve_editorial_render_input / enqueue_editorial_render.

ALTER TABLE public.editorial_media_jobs
    ALTER COLUMN evidence_id DROP NOT NULL,
    ADD COLUMN job_kind text NOT NULL DEFAULT 'single'
        CHECK (job_kind IN ('single', 'sequence')),
    ADD COLUMN sequence_digest text,
    ADD COLUMN segment_count integer NOT NULL DEFAULT 1
        CHECK (segment_count BETWEEN 1 AND 16);

ALTER TABLE public.editorial_media_jobs
    ADD CONSTRAINT editorial_media_jobs_kind_evidence_chk CHECK (
        (job_kind = 'single' AND evidence_id IS NOT NULL)
        OR (job_kind = 'sequence' AND evidence_id IS NULL AND sequence_digest IS NOT NULL)
    );

CREATE UNIQUE INDEX editorial_media_jobs_sequence_uniq
    ON public.editorial_media_jobs (project_id, script_id, sequence_digest)
    WHERE job_kind = 'sequence';

CREATE TABLE public.editorial_media_job_segments (
    job_id uuid NOT NULL REFERENCES public.editorial_media_jobs(id) ON DELETE CASCADE,
    position integer NOT NULL CHECK (position >= 0),
    evidence_id text NOT NULL REFERENCES public.canonical_evidence(evidence_id),
    start_time_ms bigint NOT NULL CHECK (start_time_ms >= 0),
    end_time_ms bigint NOT NULL CHECK (end_time_ms > start_time_ms),
    asset_sha256 text NOT NULL CHECK (asset_sha256 ~ '^[0-9a-f]{64}$'),
    byte_size bigint NOT NULL CHECK (byte_size BETWEEN 1 AND 524288000),
    PRIMARY KEY (job_id, position)
);

ALTER TABLE public.editorial_media_job_segments ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.editorial_media_job_segments FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT ON public.editorial_media_job_segments TO service_role;

CREATE FUNCTION public.resolve_editorial_render_sequence(
    p_project uuid,
    p_tenant text,
    p_corpus text,
    p_script text,
    p_segments jsonb,
    p_use text
) RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path = '' AS $$
DECLARE
    v_proj public.editorial_projects;
    v_elem jsonb;
    v_pos integer := 0;
    v_ev_id text;
    v_ev jsonb;
    v_asset public.editorial_media_assets;
    v_ev_start_ms bigint;
    v_ev_end_ms bigint;
    v_req_start_ms bigint;
    v_req_end_ms bigint;
    v_seg_dur_ms bigint;
    v_out_cursor bigint := 0;
    v_resolved jsonb := '[]'::jsonb;
    v_digest_parts jsonb := '[]'::jsonb;
    v_sequence_digest text;
    v_asset_digests text[] := ARRAY[]::text[];
    v_asset_bytes bigint := 0;
BEGIN
    IF p_use IS NULL OR p_use NOT IN ('render', 'preview') THEN
        RETURN NULL;
    END IF;
    IF p_segments IS NULL OR jsonb_typeof(p_segments) <> 'array'
        OR jsonb_array_length(p_segments) NOT BETWEEN 2 AND 16 THEN
        RETURN NULL;
    END IF;

    SELECT * INTO v_proj
    FROM public.editorial_projects p
    WHERE p.id = p_project
        AND p.tenant_id = p_tenant
        AND p.status IN ('approved', 'published')
        AND p.snapshot->>'approved_script_id' = p_script
        AND p.snapshot->'script'->>'script_id' = p_script;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    FOR v_elem IN
        SELECT value FROM jsonb_array_elements(p_segments) WITH ORDINALITY AS t(value, ord)
        ORDER BY ord
    LOOP
        IF jsonb_typeof(v_elem) <> 'object' THEN
            RETURN NULL;
        END IF;
        v_ev_id := nullif(trim(v_elem->>'evidence_id'), '');
        IF v_ev_id IS NULL THEN
            RETURN NULL;
        END IF;

        SELECT ev INTO v_ev
        FROM public.resolve_active_evidence(ARRAY[v_ev_id], p_corpus, p_tenant) AS ev
        LIMIT 1;
        IF v_ev IS NULL THEN
            RETURN NULL;
        END IF;
        IF v_ev->>'source_type' <> 'video' OR NOT (v_ev->>'speaker_verified')::boolean THEN
            RETURN NULL;
        END IF;

        SELECT a.* INTO v_asset
        FROM public.editorial_media_assets a
        WHERE a.release_id = (v_ev->'provenance'->>'release_id')::uuid
            AND (
                (p_use = 'render' AND a.render_grant_ref IS NOT NULL)
                OR (p_use = 'preview' AND a.render_grant_ref IS NOT NULL AND a.preview_grant_ref IS NOT NULL)
            );
        IF NOT FOUND THEN
            RETURN NULL;
        END IF;
        IF NOT (v_asset.asset_sha256 = ANY(v_asset_digests)) THEN
            v_asset_bytes := v_asset_bytes + v_asset.byte_size;
            IF v_asset_bytes > 1073741824 THEN
                RETURN NULL;
            END IF;
            v_asset_digests := array_append(v_asset_digests, v_asset.asset_sha256);
        END IF;

        IF (v_proj.snapshot->'script'->'evidence_revision'->v_ev_id) IS DISTINCT FROM jsonb_build_object(
            'teacher_id', v_ev->'teacher_id',
            'speaker_evidence_ref', v_ev->'provenance'->'speaker_evidence_ref',
            'rights_basis_ref', v_ev->'provenance'->'rights_basis_ref'
        ) THEN
            RETURN NULL;
        END IF;

        IF NOT EXISTS (
            SELECT 1
            FROM jsonb_array_elements(v_proj.snapshot->'script'->'blocks') AS b
            WHERE b->>'block_type' = 'exact_quote'
                AND b->'evidence_ids' = jsonb_build_array(v_ev_id)
                AND trim(b->>'text') = trim(v_ev->>'text')
        ) THEN
            RETURN NULL;
        END IF;

        v_ev_start_ms := round((v_ev->>'start_time')::numeric * 1000)::bigint;
        v_ev_end_ms := round((v_ev->>'end_time')::numeric * 1000)::bigint;
        IF v_ev_start_ms IS NULL OR v_ev_end_ms IS NULL
            OR v_ev_start_ms < 0 OR v_ev_end_ms <= v_ev_start_ms THEN
            RETURN NULL;
        END IF;

        IF v_elem->>'start_time_ms' IS NULL AND v_elem->>'end_time_ms' IS NULL THEN
            v_req_start_ms := v_ev_start_ms;
            v_req_end_ms := v_ev_end_ms;
        ELSIF jsonb_typeof(v_elem->'start_time_ms') IS DISTINCT FROM 'number'
            OR jsonb_typeof(v_elem->'end_time_ms') IS DISTINCT FROM 'number'
            OR (v_elem->>'start_time_ms') !~ '^[0-9]{1,19}$'
            OR (v_elem->>'end_time_ms') !~ '^[0-9]{1,19}$' THEN
            RETURN NULL;
        ELSE
            BEGIN
                v_req_start_ms := (v_elem->>'start_time_ms')::bigint;
                v_req_end_ms := (v_elem->>'end_time_ms')::bigint;
            EXCEPTION WHEN numeric_value_out_of_range THEN
                RETURN NULL;
            END;
        END IF;

        IF v_req_start_ms < v_ev_start_ms OR v_req_end_ms > v_ev_end_ms
            OR v_req_end_ms <= v_req_start_ms THEN
            RETURN NULL;
        END IF;
        v_seg_dur_ms := v_req_end_ms - v_req_start_ms;
        IF v_seg_dur_ms NOT BETWEEN 250 AND 120000 THEN
            RETURN NULL;
        END IF;

        IF v_out_cursor + v_seg_dur_ms > 600000 THEN
            RETURN NULL;
        END IF;

        v_resolved := v_resolved || jsonb_build_array(
            v_ev || jsonb_build_object(
                'position', v_pos,
                'asset_sha256', v_asset.asset_sha256,
                'byte_size', v_asset.byte_size,
                'start_time_ms', v_req_start_ms,
                'end_time_ms', v_req_end_ms,
                'source_start_time_ms', v_ev_start_ms,
                'source_end_time_ms', v_ev_end_ms,
                'output_start_ms', v_out_cursor,
                'output_end_ms', v_out_cursor + v_seg_dur_ms
            )
        );
        v_digest_parts := v_digest_parts || jsonb_build_array(
            jsonb_build_array(v_pos, v_ev_id, v_req_start_ms, v_req_end_ms, v_asset.asset_sha256)
        );
        v_out_cursor := v_out_cursor + v_seg_dur_ms;
        v_pos := v_pos + 1;
    END LOOP;

    v_sequence_digest := encode(
        sha256(convert_to(jsonb_build_array(p_script, v_digest_parts)::text, 'UTF8')),
        'hex'
    );

    RETURN jsonb_build_object(
        'sequence_digest', v_sequence_digest,
        'total_duration_ms', v_out_cursor,
        'segments', v_resolved
    );
END;
$$;

CREATE FUNCTION public.enqueue_editorial_render_sequence(
    p_project uuid,
    p_tenant text,
    p_corpus text,
    p_script text,
    p_segments jsonb,
    p_actor uuid
) RETURNS jsonb LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    v_seq jsonb;
    v_job public.editorial_media_jobs;
    v_seg jsonb;
    v_digest text;
    v_seg_count integer;
BEGIN
    PERFORM id FROM public.editorial_projects WHERE id = p_project AND tenant_id = p_tenant FOR SHARE;
    v_seq := public.resolve_editorial_render_sequence(p_project, p_tenant, p_corpus, p_script, p_segments, 'render');
    IF v_seq IS NULL THEN
        RAISE EXCEPTION 'Current script, exact quote, range, or media grant unavailable' USING ERRCODE = '22023';
    END IF;

    v_digest := v_seq->>'sequence_digest';
    v_seg_count := jsonb_array_length(v_seq->'segments');

    INSERT INTO public.editorial_media_jobs (
        project_id, tenant_id, corpus_id, script_id, evidence_id,
        requested_by, asset_sha256, job_kind, sequence_digest, segment_count
    )
    VALUES (
        p_project, p_tenant, p_corpus, p_script, NULL,
        p_actor, v_digest, 'sequence', v_digest, v_seg_count
    )
    ON CONFLICT (project_id, script_id, sequence_digest) WHERE job_kind = 'sequence'
    DO NOTHING
    RETURNING * INTO v_job;

    IF v_job IS NULL THEN
        SELECT * INTO STRICT v_job
        FROM public.editorial_media_jobs
        WHERE project_id = p_project
            AND script_id = p_script
            AND job_kind = 'sequence'
            AND sequence_digest = v_digest;
    END IF;

    FOR v_seg IN SELECT value FROM jsonb_array_elements(v_seq->'segments') LOOP
        INSERT INTO public.editorial_media_job_segments (
            job_id, position, evidence_id, start_time_ms, end_time_ms, asset_sha256, byte_size
        )
        VALUES (
            v_job.id,
            (v_seg->>'position')::integer,
            v_seg->>'evidence_id',
            (v_seg->>'start_time_ms')::bigint,
            (v_seg->>'end_time_ms')::bigint,
            v_seg->>'asset_sha256',
            (v_seg->>'byte_size')::bigint
        )
        ON CONFLICT (job_id, position) DO NOTHING;
    END LOOP;

    RETURN to_jsonb(v_job) || jsonb_build_object('segments', v_seq->'segments');
END;
$$;

CREATE OR REPLACE FUNCTION public.finish_editorial_render(
    p_job uuid, p_token uuid, p_artifact_sha text, p_failure text
) RETURNS boolean LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    v_job public.editorial_media_jobs;
    v_input jsonb;
    v_seg_payload jsonb;
    v_seq jsonb;
    v_ev_ids text[];
BEGIN
    SELECT * INTO v_job FROM public.editorial_media_jobs
    WHERE id = p_job AND state = 'rendering' AND delivery_token = p_token AND lease_until > now()
    FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;

    PERFORM id FROM public.editorial_projects WHERE id = v_job.project_id FOR SHARE;

    IF v_job.job_kind = 'sequence' THEN
        SELECT ARRAY(
            SELECT DISTINCT s.evidence_id
            FROM public.editorial_media_job_segments s
            WHERE s.job_id = v_job.id
            ORDER BY s.evidence_id
        ) INTO v_ev_ids;

        PERFORM r.id FROM public.canonical_evidence e
        JOIN public.source_releases r ON r.id = e.release_id
        WHERE e.evidence_id = ANY(v_ev_ids)
        ORDER BY r.id FOR SHARE OF r;

        PERFORM sr.evidence_id FROM public.evidence_speaker_reviews sr
        WHERE sr.evidence_id = ANY(v_ev_ids)
        ORDER BY sr.evidence_id FOR SHARE OF sr;

        PERFORM a.release_id FROM public.editorial_media_assets a
        JOIN public.canonical_evidence e ON a.release_id = e.release_id
        WHERE e.evidence_id = ANY(v_ev_ids)
        ORDER BY a.release_id FOR SHARE OF a;

        SELECT coalesce(
            jsonb_agg(
                jsonb_build_object(
                    'evidence_id', s.evidence_id,
                    'start_time_ms', s.start_time_ms,
                    'end_time_ms', s.end_time_ms
                )
                ORDER BY s.position
            ),
            '[]'::jsonb
        ) INTO v_seg_payload
        FROM public.editorial_media_job_segments s
        WHERE s.job_id = v_job.id;

        v_seq := public.resolve_editorial_render_sequence(
            v_job.project_id, v_job.tenant_id, v_job.corpus_id, v_job.script_id, v_seg_payload, 'render'
        );
        IF (v_seq->>'sequence_digest') IS DISTINCT FROM v_job.sequence_digest THEN
            UPDATE public.editorial_media_jobs
            SET state = 'invalidated', failure_code = 'source_changed',
                delivery_token = NULL, lease_until = NULL
            WHERE id = p_job;
            RETURN false;
        END IF;
    ELSE
        PERFORM r.id FROM public.canonical_evidence e JOIN public.source_releases r ON r.id = e.release_id
        WHERE e.evidence_id = v_job.evidence_id FOR SHARE OF r;
        PERFORM evidence_id FROM public.evidence_speaker_reviews WHERE evidence_id = v_job.evidence_id FOR SHARE;
        PERFORM a.release_id FROM public.editorial_media_assets a JOIN public.canonical_evidence e ON a.release_id = e.release_id
        WHERE e.evidence_id = v_job.evidence_id FOR SHARE OF a;
        v_input := public.resolve_editorial_render_input(
            v_job.project_id, v_job.tenant_id, v_job.corpus_id, v_job.script_id, v_job.evidence_id, 'render'
        );
        IF (v_input->>'asset_sha256') IS DISTINCT FROM v_job.asset_sha256 THEN
            UPDATE public.editorial_media_jobs
            SET state = 'invalidated', failure_code = 'source_changed',
                delivery_token = NULL, lease_until = NULL
            WHERE id = p_job;
            RETURN false;
        END IF;
    END IF;

    IF p_failure IS NOT NULL THEN
        UPDATE public.editorial_media_jobs
        SET state = CASE WHEN attempts >= 3 THEN 'failed' ELSE 'queued' END,
            failure_code = p_failure, next_attempt_at = now() + make_interval(secs => attempts * 30),
            delivery_token = NULL, lease_until = NULL
        WHERE id = p_job;
        RETURN false;
    END IF;

    IF p_artifact_sha IS NULL OR p_artifact_sha !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'Missing artifact digest' USING ERRCODE = '22023';
    END IF;

    UPDATE public.editorial_media_jobs
    SET state = 'completed', artifact_sha256 = p_artifact_sha,
        artifact_token = p_token, delivery_token = NULL, lease_until = NULL, failure_code = NULL
    WHERE id = p_job;
    RETURN true;
END;
$$;

REVOKE ALL ON FUNCTION
    public.resolve_editorial_render_sequence(uuid,text,text,text,jsonb,text),
    public.enqueue_editorial_render_sequence(uuid,text,text,text,jsonb,uuid)
FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION
    public.resolve_editorial_render_sequence(uuid,text,text,text,jsonb,text),
    public.enqueue_editorial_render_sequence(uuid,text,text,text,jsonb,uuid)
TO service_role;

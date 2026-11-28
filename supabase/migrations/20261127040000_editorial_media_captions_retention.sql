-- Additive source-backed caption cues and retention inspection RPCs for editorial media.

ALTER TABLE public.editorial_media_jobs
    ADD COLUMN IF NOT EXISTS caption_sha256 text CHECK (caption_sha256 IS NULL OR caption_sha256 ~ '^[0-9a-f]{64}$'),
    ADD COLUMN IF NOT EXISTS caption_status text CHECK (caption_status IS NULL OR caption_status IN ('complete', 'partial', 'missing')),
    ADD COLUMN IF NOT EXISTS caption_cue_count integer CHECK (caption_cue_count IS NULL OR caption_cue_count >= 0);

CREATE FUNCTION public.resolve_editorial_caption_cues(
    p_provenance jsonb,
    p_ev_start_ms bigint,
    p_ev_end_ms bigint,
    p_original_text text
) RETURNS jsonb LANGUAGE plpgsql IMMUTABLE SET search_path = '' AS $$
DECLARE
    v_norm_text text;
    v_elem jsonb;
    v_start bigint;
    v_end bigint;
    v_cue_text text;
    v_norm_cue text;
    v_cues jsonb := '[]'::jsonb;
BEGIN
    IF jsonb_typeof(p_provenance->'caption_cues') IS DISTINCT FROM 'array' THEN
        RETURN '[]'::jsonb;
    END IF;
    v_norm_text := trim(regexp_replace(coalesce(p_original_text, ''), '\s+', ' ', 'g'));
    IF v_norm_text = '' THEN
        RETURN '[]'::jsonb;
    END IF;

    FOR v_elem IN
        SELECT value FROM jsonb_array_elements(p_provenance->'caption_cues') WITH ORDINALITY AS t(value, ord)
        ORDER BY ord
    LOOP
        IF jsonb_typeof(v_elem) <> 'object' THEN
            CONTINUE;
        END IF;
        IF jsonb_typeof(v_elem->'start_time_ms') IS DISTINCT FROM 'number'
            OR jsonb_typeof(v_elem->'end_time_ms') IS DISTINCT FROM 'number'
            OR jsonb_typeof(v_elem->'text') IS DISTINCT FROM 'string'
            OR (v_elem->>'start_time_ms') !~ '^[0-9]{1,19}$'
            OR (v_elem->>'end_time_ms') !~ '^[0-9]{1,19}$' THEN
            CONTINUE;
        END IF;
        BEGIN
            v_start := (v_elem->>'start_time_ms')::bigint;
            v_end := (v_elem->>'end_time_ms')::bigint;
        EXCEPTION WHEN numeric_value_out_of_range THEN
            CONTINUE;
        END;
        IF v_start < p_ev_start_ms OR v_end > p_ev_end_ms OR v_end <= v_start THEN
            CONTINUE;
        END IF;
        v_cue_text := trim(coalesce(v_elem->>'text', ''));
        v_norm_cue := trim(regexp_replace(v_cue_text, '\s+', ' ', 'g'));
        IF v_norm_cue = '' OR strpos(v_norm_text, v_norm_cue) = 0 THEN
            CONTINUE;
        END IF;
        v_cues := v_cues || jsonb_build_array(
            jsonb_build_object(
                'start_time_ms', v_start,
                'end_time_ms', v_end,
                'text', v_cue_text
            )
        );
    END LOOP;
    RETURN v_cues;
END;
$$;

CREATE OR REPLACE FUNCTION public.resolve_editorial_render_input(
    p_project uuid, p_tenant text, p_corpus text, p_script text, p_evidence text, p_use text
) RETURNS jsonb LANGUAGE sql VOLATILE SET search_path = '' AS $$
    SELECT ev || jsonb_build_object(
        'asset_sha256', a.asset_sha256,
        'byte_size', a.byte_size,
        'source_start_time_ms', round((ev->>'start_time')::numeric * 1000)::bigint,
        'source_end_time_ms', round((ev->>'end_time')::numeric * 1000)::bigint,
        'caption_cues', public.resolve_editorial_caption_cues(
            e.provenance,
            round((ev->>'start_time')::numeric * 1000)::bigint,
            round((ev->>'end_time')::numeric * 1000)::bigint,
            ev->>'text'
        )
    )
    FROM public.editorial_projects p
    CROSS JOIN LATERAL public.resolve_active_evidence(ARRAY[p_evidence], p_corpus, p_tenant) AS ev
    JOIN public.canonical_evidence e ON e.evidence_id = p_evidence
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

CREATE OR REPLACE FUNCTION public.resolve_editorial_render_sequence(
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
    v_ev_provenance jsonb;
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

        SELECT e.provenance INTO v_ev_provenance
        FROM public.canonical_evidence e
        WHERE e.evidence_id = v_ev_id;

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
                'output_end_ms', v_out_cursor + v_seg_dur_ms,
                'caption_cues', public.resolve_editorial_caption_cues(
                    v_ev_provenance, v_ev_start_ms, v_ev_end_ms, v_ev->>'text'
                )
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

DROP FUNCTION IF EXISTS public.finish_editorial_render(uuid, uuid, text, text);

CREATE FUNCTION public.finish_editorial_render(
    p_job uuid,
    p_token uuid,
    p_artifact_sha text,
    p_failure text,
    p_caption_sha text DEFAULT NULL,
    p_caption_status text DEFAULT NULL,
    p_caption_cue_count integer DEFAULT NULL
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
    IF p_caption_sha IS NOT NULL AND p_caption_sha !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'Invalid caption digest' USING ERRCODE = '22023';
    END IF;
    IF p_caption_status IS NOT NULL AND p_caption_status NOT IN ('complete', 'partial', 'missing') THEN
        RAISE EXCEPTION 'Invalid caption status' USING ERRCODE = '22023';
    END IF;
    IF p_caption_cue_count IS NOT NULL AND p_caption_cue_count < 0 THEN
        RAISE EXCEPTION 'Invalid caption cue count' USING ERRCODE = '22023';
    END IF;

    UPDATE public.editorial_media_jobs
    SET state = 'completed',
        artifact_sha256 = p_artifact_sha,
        artifact_token = p_token,
        caption_sha256 = p_caption_sha,
        caption_status = p_caption_status,
        caption_cue_count = p_caption_cue_count,
        delivery_token = NULL,
        lease_until = NULL,
        failure_code = NULL
    WHERE id = p_job;
    RETURN true;
END;
$$;

CREATE FUNCTION public.editorial_media_job_retention_state(p_job_ids uuid[])
RETURNS jsonb LANGUAGE plpgsql STABLE SET search_path = '' AS $$
DECLARE
    v_job public.editorial_media_jobs;
    v_withdrawn boolean;
    v_superseded boolean;
    v_preview_ok boolean;
    v_seg_payload jsonb;
    v_seq jsonb;
    v_input jsonb;
    v_out jsonb := '[]'::jsonb;
BEGIN
    IF p_job_ids IS NULL OR cardinality(p_job_ids) = 0 THEN
        RETURN '[]'::jsonb;
    END IF;
    IF cardinality(p_job_ids) > 500 THEN
        RAISE EXCEPTION 'Retention inspection exceeds batch limit' USING ERRCODE = '22023';
    END IF;

    FOR v_job IN
        SELECT * FROM public.editorial_media_jobs WHERE id = ANY(p_job_ids)
    LOOP
        IF v_job.job_kind = 'sequence' THEN
            SELECT EXISTS (
                SELECT 1
                FROM public.editorial_media_job_segments s
                JOIN public.canonical_evidence e ON e.evidence_id = s.evidence_id
                JOIN public.source_releases r ON r.id = e.release_id
                WHERE s.job_id = v_job.id
                    AND (r.withdrawn_at IS NOT NULL OR r.rights_status = 'revoked')
            ) INTO v_withdrawn;
        ELSE
            SELECT EXISTS (
                SELECT 1
                FROM public.canonical_evidence e
                JOIN public.source_releases r ON r.id = e.release_id
                WHERE e.evidence_id = v_job.evidence_id
                    AND (r.withdrawn_at IS NOT NULL OR r.rights_status = 'revoked')
            ) INTO v_withdrawn;
        END IF;

        SELECT EXISTS (
            SELECT 1
            FROM public.editorial_projects p
            WHERE p.id = v_job.project_id
                AND (
                    p.snapshot->>'approved_script_id' IS DISTINCT FROM v_job.script_id
                    OR p.status NOT IN ('approved', 'published')
                )
        ) INTO v_superseded;

        v_preview_ok := false;
        IF v_job.state = 'completed' AND NOT v_withdrawn THEN
            IF v_job.job_kind = 'sequence' THEN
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
                    v_job.project_id, v_job.tenant_id, v_job.corpus_id, v_job.script_id, v_seg_payload, 'preview'
                );
                v_preview_ok := ((v_seq->>'sequence_digest') = v_job.sequence_digest);
            ELSE
                v_input := public.resolve_editorial_render_input(
                    v_job.project_id, v_job.tenant_id, v_job.corpus_id, v_job.script_id, v_job.evidence_id, 'preview'
                );
                v_preview_ok := ((v_input->>'asset_sha256') = v_job.asset_sha256);
            END IF;
        END IF;

        v_out := v_out || jsonb_build_array(
            jsonb_build_object(
                'id', v_job.id,
                'project_id', v_job.project_id,
                'script_id', v_job.script_id,
                'job_kind', v_job.job_kind,
                'state', v_job.state,
                'attempts', v_job.attempts,
                'delivery_token', v_job.delivery_token,
                'artifact_token', v_job.artifact_token,
                'lease_until', v_job.lease_until,
                'created_at', v_job.created_at,
                'lease_active', (v_job.state = 'rendering' AND v_job.lease_until IS NOT NULL AND v_job.lease_until > now()),
                'withdrawn', coalesce(v_withdrawn, false),
                'superseded', coalesce(v_superseded, false),
                'preview_authorized', coalesce(v_preview_ok, false)
            )
        );
    END LOOP;

    RETURN v_out;
END;
$$;

REVOKE ALL ON FUNCTION
    public.resolve_editorial_caption_cues(jsonb, bigint, bigint, text),
    public.resolve_editorial_render_input(uuid, text, text, text, text, text),
    public.resolve_editorial_render_sequence(uuid, text, text, text, jsonb, text),
    public.finish_editorial_render(uuid, uuid, text, text, text, text, integer),
    public.editorial_media_job_retention_state(uuid[])
FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION
    public.resolve_editorial_caption_cues(jsonb, bigint, bigint, text),
    public.resolve_editorial_render_input(uuid, text, text, text, text, text),
    public.resolve_editorial_render_sequence(uuid, text, text, text, jsonb, text),
    public.finish_editorial_render(uuid, uuid, text, text, text, text, integer),
    public.editorial_media_job_retention_state(uuid[])
TO service_role;

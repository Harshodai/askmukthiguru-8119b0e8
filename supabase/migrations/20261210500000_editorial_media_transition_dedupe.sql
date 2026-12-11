-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   Inverse, in order (requires no two sequence jobs that differ only by transition):
--   drop function enqueue_editorial_render_sequence(uuid, text, text, text, jsonb, uuid, text);
--   restore the 6-arg enqueue_editorial_render_sequence and the unique index
--   editorial_media_jobs_sequence_uniq ON (project_id, script_id, sequence_digest)
--   WHERE job_kind = 'sequence' exactly as in 20261127030000_editorial_multi_clip_media.sql;
--   then drop column editorial_media_jobs.transition. Keep EDITORIAL_MEDIA_CROSSFADE_ENABLED=false.

-- V7 (spec 12.3): a crossfaded render of a sequence is a different artifact from a hard-cut render
-- of the same sequence, so job dedupe must be transition-aware. NOT APPLIED: owner must apply.
-- sequence_digest is deliberately unchanged (resolve/finish compare it to the resolver's digest).
ALTER TABLE public.editorial_media_jobs
    ADD COLUMN IF NOT EXISTS transition text NOT NULL DEFAULT 'cut';

DROP INDEX IF EXISTS public.editorial_media_jobs_sequence_uniq;
CREATE UNIQUE INDEX editorial_media_jobs_sequence_uniq
    ON public.editorial_media_jobs (project_id, script_id, sequence_digest, transition)
    WHERE job_kind = 'sequence';

-- The old 6-arg function's ON CONFLICT target no longer matches the index; replace it.
DROP FUNCTION IF EXISTS public.enqueue_editorial_render_sequence(uuid, text, text, text, jsonb, uuid);

CREATE FUNCTION public.enqueue_editorial_render_sequence(
    p_project uuid,
    p_tenant text,
    p_corpus text,
    p_script text,
    p_segments jsonb,
    p_actor uuid,
    p_transition text DEFAULT 'cut'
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
        requested_by, asset_sha256, job_kind, sequence_digest, segment_count, transition
    )
    VALUES (
        p_project, p_tenant, p_corpus, p_script, NULL,
        p_actor, v_digest, 'sequence', v_digest, v_seg_count, p_transition
    )
    ON CONFLICT (project_id, script_id, sequence_digest, transition) WHERE job_kind = 'sequence'
    DO NOTHING
    RETURNING * INTO v_job;

    IF v_job IS NULL THEN
        SELECT * INTO STRICT v_job
        FROM public.editorial_media_jobs
        WHERE project_id = p_project
            AND script_id = p_script
            AND job_kind = 'sequence'
            AND sequence_digest = v_digest
            AND transition = p_transition;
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

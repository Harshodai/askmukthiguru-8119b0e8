-- REVERT: MANUAL ONLY. Restoring the previous function would leave nested first-person
-- provenance at the caller's provisional version after a timed-source correction.
-- Keep release assignment and nested source-span versioning in the same transaction.
CREATE OR REPLACE FUNCTION public.validate_first_person_speaker_provenance(p_provenance jsonb)
RETURNS void LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    fp jsonb;
    canonical_teacher text;
    nested_teacher text;
    nested_speaker text;
    method text;
    expected_choice text;
BEGIN
    IF jsonb_typeof(p_provenance) IS DISTINCT FROM 'object'
        OR NOT (p_provenance ? 'first_person_span') THEN
        RETURN;
    END IF;

    fp := p_provenance->'first_person_span';
    IF jsonb_typeof(fp) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'first-person speaker provenance must be an object';
    END IF;

    canonical_teacher := regexp_replace(regexp_replace(lower(trim(coalesce(
        p_provenance->>'teacher_id', ''))), '[_[:space:]]+', ' ', 'g'), '^sri[[:space:]]+', '');
    nested_teacher := regexp_replace(regexp_replace(lower(trim(coalesce(
        fp->>'guru_id', ''))), '[_[:space:]]+', ' ', 'g'), '^sri[[:space:]]+', '');
    nested_speaker := regexp_replace(regexp_replace(lower(trim(coalesce(
        fp->>'speaker_id', ''))), '[_[:space:]]+', ' ', 'g'), '^sri[[:space:]]+', '');

    IF canonical_teacher NOT IN ('krishnaji', 'preethaji')
        OR nested_teacher IS DISTINCT FROM canonical_teacher THEN
        RAISE EXCEPTION 'first-person canonical teacher identity mismatch or unknown';
    END IF;
    IF nested_speaker IN ('krishnaji', 'preethaji')
        AND nested_speaker IS DISTINCT FROM canonical_teacher THEN
        RAISE EXCEPTION 'first-person nested speaker identity contradicts canonical teacher';
    END IF;

    expected_choice := CASE canonical_teacher
        WHEN 'krishnaji' THEN 'sri_krishnaji'
        WHEN 'preethaji' THEN 'sri_preethaji'
        ELSE NULL
    END;
    IF fp->>'speaker_verified' = 'true' THEN
        method := NULLIF(trim(fp->>'voice_verification_method'), '');
        IF method IS NULL THEN
            RAISE EXCEPTION 'first-person verified speaker requires a method';
        END IF;
        IF method NOT IN (
            'ecapa_voxceleb_span_slice_v2', 'ecapa_voxceleb_windowed_v1', 'human_listen_v1'
        ) THEN
            RAISE EXCEPTION 'first-person verified speaker method is unknown or refused: %', method;
        END IF;
        IF NULLIF(trim(fp->>'speaker_verification_status'), '') IS NOT NULL
            AND fp->>'speaker_verification_status' <> 'verified' THEN
            RAISE EXCEPTION 'first-person speaker status contradicts verified flag';
        END IF;

        IF method = 'human_listen_v1' THEN
            IF NULLIF(trim(fp->>'reviewer_id'), '') IS NULL
                OR NULLIF(trim(fp->>'reviewed_at'), '') IS NULL
                OR coalesce(fp->>'reviewed_audio_sha256', '') !~ '^[0-9a-f]{64}$' THEN
                RAISE EXCEPTION 'first-person human speaker review provenance is incomplete';
            END IF;
            IF fp->>'review_choice' IS DISTINCT FROM expected_choice THEN
                RAISE EXCEPTION 'first-person speaker review choice does not confirm canonical teacher';
            END IF;
            IF jsonb_typeof(fp->'start_ms') IS DISTINCT FROM 'number'
                OR jsonb_typeof(fp->'end_ms') IS DISTINCT FROM 'number' THEN
                RAISE EXCEPTION 'first-person human speaker review clip bounds are invalid';
            END IF;
            IF (fp->>'end_ms')::numeric - (fp->>'start_ms')::numeric < 2000 THEN
                RAISE EXCEPTION 'first-person human speaker review clip bounds are invalid';
            END IF;
        ELSE
            IF NULLIF(trim(fp->>'voice_calibration_id'), '') IS NULL
                OR NULLIF(trim(fp->>'voice_model_revision'), '') IS NULL
                OR jsonb_typeof(fp->'voice_score') IS DISTINCT FROM 'number'
                OR jsonb_typeof(fp->'voice_margin') IS DISTINCT FROM 'number'
                OR jsonb_typeof(fp->'voice_threshold_applied') IS DISTINCT FROM 'object'
                OR jsonb_typeof(fp->'voice_threshold_applied'->'cosine_floor') IS DISTINCT FROM 'number'
                OR jsonb_typeof(fp->'voice_threshold_applied'->'margin_threshold') IS DISTINCT FROM 'number' THEN
                RAISE EXCEPTION 'first-person ECAPA speaker provenance is incomplete';
            END IF;
            IF (fp->>'voice_score')::numeric
                    < (fp->'voice_threshold_applied'->>'cosine_floor')::numeric
                OR (fp->>'voice_margin')::numeric
                    < (fp->'voice_threshold_applied'->>'margin_threshold')::numeric THEN
                RAISE EXCEPTION 'first-person ECAPA speaker score or margin is below threshold';
            END IF;
            IF fp->>'voice_window_check' = 'fail' THEN
                RAISE EXCEPTION 'first-person ECAPA speaker window check failed';
            END IF;
            IF nested_speaker IS NOT NULL
                AND nested_speaker NOT IN ('krishnaji', 'preethaji') THEN
                RAISE EXCEPTION 'opaque first-person speaker requires human-listen verification';
            END IF;
        END IF;
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION public.guard_first_person_speaker_provenance()
RETURNS trigger LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    fp jsonb;
    canonical_teacher text;
    column_teacher text;
    provenance_teacher text;
    span_video_id text;
    release_row public.source_releases;
BEGIN
    IF jsonb_typeof(NEW.provenance) IS DISTINCT FROM 'object'
        OR NOT (NEW.provenance ? 'first_person_span') THEN
        RETURN NEW;
    END IF;

    fp := NEW.provenance->'first_person_span';
    canonical_teacher := coalesce(NEW.teacher_id, NEW.provenance->>'teacher_id');
    column_teacher := regexp_replace(regexp_replace(lower(trim(coalesce(NEW.teacher_id, ''))), '[_[:space:]]+', ' ', 'g'), '^sri[[:space:]]+', '');
    provenance_teacher := regexp_replace(regexp_replace(lower(trim(coalesce(NEW.provenance->>'teacher_id', ''))), '[_[:space:]]+', ' ', 'g'), '^sri[[:space:]]+', '');
    span_video_id := substring(NEW.canonical_uri FROM '[?]v=([A-Za-z0-9_-]{11})');

    IF NEW.source_type IS DISTINCT FROM 'video'
        OR jsonb_typeof(fp->'speaker_verified') IS DISTINCT FROM 'boolean'
        OR jsonb_typeof(fp->'rights_cleared') IS DISTINCT FROM 'boolean'
        OR jsonb_typeof(fp->'speaker_id') IS DISTINCT FROM 'string'
        OR nullif(trim(fp->>'speaker_id'), '') IS NULL
        OR NEW.start_time_ms IS NULL OR NEW.end_time_ms IS NULL
        OR NEW.start_time_ms < 0 OR NEW.end_time_ms <= NEW.start_time_ms
        OR NEW.source_version IS DISTINCT FROM fp->>'source_version'
        OR NEW.canonical_uri IS DISTINCT FROM fp->>'source_url'
        OR NEW.original_text IS DISTINCT FROM fp->>'verbatim_text'
        OR NEW.content_hash IS DISTINCT FROM encode(sha256(convert_to(NEW.original_text, 'UTF8')), 'hex')
        OR NEW.content_hash IS DISTINCT FROM fp->>'source_text_hash'
        OR NEW.evidence_id IS DISTINCT FROM fp->>'evidence_id'
        OR jsonb_typeof(fp->'start_ms') IS DISTINCT FROM 'number'
        OR jsonb_typeof(fp->'end_ms') IS DISTINCT FROM 'number'
        OR fp->>'start_ms' !~ '^[0-9]{1,19}$'
        OR fp->>'end_ms' !~ '^[0-9]{1,19}$'
        OR NEW.start_time_ms IS DISTINCT FROM (fp->>'start_ms')::bigint
        OR NEW.end_time_ms IS DISTINCT FROM (fp->>'end_ms')::bigint
        OR NEW.language IS DISTINCT FROM fp->>'language'
        OR NEW.chunker_version IS DISTINCT FROM fp->>'chunker_version'
        OR NEW.chunker_version = 'unknown_legacy'
        OR NEW.chunker_version !~ '^(boundary_v1:.+|recursive_v1:.+|adaptive_v1|semantic_v1)$'
        OR NEW.source_id IS NULL
        OR nullif(trim(canonical_teacher), '') IS NULL
        OR coalesce(NEW.provenance->>'source_artifact_sha256', '') IS DISTINCT FROM fp->>'source_artifact_sha256'
        OR coalesce(NEW.provenance->>'source_artifact_sha256', '') !~ '^[0-9a-f]{64}$'
        OR (column_teacher <> '' AND provenance_teacher <> '' AND column_teacher IS DISTINCT FROM provenance_teacher)
        OR NEW.canonical_uri !~ '^https://(www[.])?youtube[.]com/watch[?]v=[A-Za-z0-9_-]{11}$'
        OR span_video_id IS NULL
        OR span_video_id IS DISTINCT FROM fp->>'video_id' THEN
        RAISE EXCEPTION 'first-person provenance does not match canonical evidence fields';
    END IF;

    IF NEW.release_id IS NOT NULL THEN
        SELECT * INTO STRICT release_row FROM public.source_releases WHERE id = NEW.release_id;
        IF release_row.source_url IS DISTINCT FROM NEW.canonical_uri
            OR release_row.release_version::text IS DISTINCT FROM NEW.source_version
            OR release_row.content_checksum IS DISTINCT FROM NEW.release_checksum
            OR (NEW.provenance ? 'release_checksum'
                AND NEW.provenance->>'release_checksum' IS DISTINCT FROM release_row.content_checksum) THEN
            RAISE EXCEPTION 'first-person canonical evidence does not match its source release';
        END IF;
    END IF;

    PERFORM public.validate_first_person_speaker_provenance(
        NEW.provenance || jsonb_build_object('teacher_id', canonical_teacher)
    );
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS guard_first_person_speaker_provenance ON public.canonical_evidence;
CREATE TRIGGER guard_first_person_speaker_provenance
    BEFORE INSERT OR UPDATE ON public.canonical_evidence
    FOR EACH ROW EXECUTE FUNCTION public.guard_first_person_speaker_provenance();

CREATE OR REPLACE FUNCTION public.register_evidence_timed_source(
    p_corpus_id text, p_source_url text, p_source_identity text, p_checksum text,
    p_spans jsonb, p_tenant_id text)
RETURNS uuid LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    rel public.source_releases;
    versioned_spans jsonb;
BEGIN
    IF jsonb_typeof(p_spans) IS DISTINCT FROM 'array'
        OR jsonb_array_length(p_spans) NOT BETWEEN 1 AND 4000
        OR EXISTS (
            SELECT FROM jsonb_array_elements(p_spans) AS entries(span)
            WHERE span->>'source_type' IS DISTINCT FROM 'video'
                OR jsonb_typeof(span->'start_time_ms') IS DISTINCT FROM 'number'
                OR jsonb_typeof(span->'end_time_ms') IS DISTINCT FROM 'number'
                OR jsonb_typeof(span->'caption_cues') IS DISTINCT FROM 'array'
                OR jsonb_array_length(span->'caption_cues') < 1
                OR public.resolve_editorial_caption_cues(
                    span, (span->>'start_time_ms')::bigint, (span->>'end_time_ms')::bigint,
                    span->>'original_text'
                ) IS DISTINCT FROM span->'caption_cues'
                OR (
                    span ? 'first_person_span'
                    AND (
                        jsonb_typeof(span->'first_person_span') IS DISTINCT FROM 'object'
                        OR NULLIF(trim(span->>'evidence_id'), '')
                            IS DISTINCT FROM NULLIF(trim(span->'first_person_span'->>'evidence_id'), '')
                        OR span->>'source_version'
                            IS DISTINCT FROM span->'first_person_span'->>'source_version'
                        OR span->>'canonical_uri'
                            IS DISTINCT FROM span->'first_person_span'->>'source_url'
                        OR span->>'canonical_uri' !~ '^https://(www\.)?youtube\.com/watch\?v=[A-Za-z0-9_-]{11}$'
                        OR split_part(span->>'canonical_uri', '?v=', 2)
                            IS DISTINCT FROM span->'first_person_span'->>'video_id'
                        OR span->>'original_text'
                            IS DISTINCT FROM span->'first_person_span'->>'verbatim_text'
                        OR span->>'content_hash'
                            IS DISTINCT FROM encode(
                                sha256(convert_to(span->>'original_text', 'UTF8')), 'hex'
                            )
                        OR span->'first_person_span'->>'source_text_hash'
                            IS DISTINCT FROM encode(
                                sha256(convert_to(span->>'original_text', 'UTF8')), 'hex'
                            )
                        OR span->'start_time_ms' IS DISTINCT FROM span->'first_person_span'->'start_ms'
                        OR span->'end_time_ms' IS DISTINCT FROM span->'first_person_span'->'end_ms'
                        OR span->>'language'
                            IS DISTINCT FROM span->'first_person_span'->>'language'
                        OR span->>'chunker_version'
                            IS DISTINCT FROM span->'first_person_span'->>'chunker_version'
                        OR span->>'chunker_version' = 'unknown_legacy'
                        OR span->>'chunker_version' !~ '^(boundary_v1:.+|recursive_v1:.+|adaptive_v1|semantic_v1)$'
                        OR span->>'source_artifact_sha256'
                            IS DISTINCT FROM span->'first_person_span'->>'source_artifact_sha256'
                        OR span->>'source_artifact_sha256' !~ '^[0-9a-f]{64}$'
                        OR NULLIF(trim(span->'first_person_span'->>'source_asset_id'), '') IS NULL
                        OR NULLIF(trim(span->'first_person_span'->>'source_span_id'), '') IS NULL
                        OR NULLIF(trim(span->'first_person_span'->>'parent_unit_id'), '') IS NULL
                        OR NULLIF(trim(span->'first_person_span'->>'turn_id'), '') IS NULL
                        OR jsonb_typeof(span->'first_person_span'->'word_start') IS DISTINCT FROM 'number'
                        OR jsonb_typeof(span->'first_person_span'->'word_end') IS DISTINCT FROM 'number'
                        OR span->'first_person_span'->>'word_start' !~ '^[0-9]{1,19}$'
                        OR span->'first_person_span'->>'word_end' !~ '^[0-9]{1,19}$'
                        OR jsonb_typeof(span->'first_person_span'->'speaker_verified') IS DISTINCT FROM 'boolean'
                        OR jsonb_typeof(span->'first_person_span'->'rights_cleared') IS DISTINCT FROM 'boolean'
                    )
                )
        ) THEN
        RAISE EXCEPTION 'bounded source-backed timed video spans with consistent first-person provenance are required';
    END IF;

    rel := public.register_source_release(p_corpus_id, p_source_url, p_source_identity, p_checksum, NULL);
    SELECT jsonb_agg(
        (span || jsonb_build_object('source_version', rel.release_version::text))
        || CASE WHEN span ? 'first_person_span' THEN
            jsonb_build_object(
                'first_person_span',
                span->'first_person_span'
                    || jsonb_build_object('source_version', rel.release_version::text)
            )
        ELSE '{}'::jsonb END
        ORDER BY ordinality
    )
    INTO versioned_spans
    FROM jsonb_array_elements(p_spans) WITH ORDINALITY AS entries(span, ordinality);

    PERFORM public.register_evidence_spans(rel.id, p_checksum, versioned_spans, p_tenant_id);
    RETURN rel.id;
END;
$$;
REVOKE ALL ON FUNCTION public.register_evidence_timed_source(text,text,text,text,jsonb,text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.register_evidence_timed_source(text,text,text,text,jsonb,text)
    TO service_role;
REVOKE ALL ON FUNCTION public.validate_first_person_speaker_provenance(jsonb),
    public.guard_first_person_speaker_provenance() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.validate_first_person_speaker_provenance(jsonb)
    TO service_role;

-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   The full, ordered inverse is the manual REVERT block just below (replaced functions must be
--   restored from their earlier migrations, added columns lose tenant/rights metadata).

-- REVERT (manual, human-reviewed, never run automatically; see docs/runbooks/MIGRATION_ROLLBACK.md).
-- Why a comment block: the repo's migration-revert-check requires one per changed migration,
-- and rollback must be a reviewed decision, not an automatic down-migration.
-- Order: triggers, indexes, columns, then tables. Functions this file REPLACED must be restored
-- (re-run their CREATE from the migration that last defined them), not removed:
--   remove trigger guard_source_release_isolation_before_write on public.source_releases
--   remove trigger validate_evidence_speaker_review_before_write on public.evidence_speaker_reviews
--   remove functions public.guard_source_release_isolation() and public.validate_evidence_speaker_review()
--   remove indexes source_releases_tenant_corpus_idx and evidence_speaker_reviews_tenant_idx
--   remove columns source_releases(tenant_id, rights_holder, licensed_teacher_ids, rights_basis),
--     evidence_speaker_reviews(tenant_id), evidence_okf_projection(embedding_model)
--   restore register_evidence_spans, write_evidence_okf_projection, search_evidence_okf_projection
--     from 20261126130000_evidence_governance.sql / 20261126134000_evidence_okf_reviews.sql
--   restore resolve_active_evidence from 20261205200000_canonical_pdf_page_locators.sql
--   restore guard_first_person_speaker_provenance from 20261205190000_sync_first_person_span_release_version.sql
--   remove functions validate_first_person_speaker_provenance(jsonb), normalize_teacher_code(text)
--   remove table public.teacher_registry only after confirming no tenant depends on its rows
-- Data note: the added columns are backfilled; removing them loses tenant/rights-scope metadata.

-- Multi-Guru Evidence Isolation & Governance Migration (ADR G3, G4, G5, G11)
-- Additive migration preserving backward compatibility for legacy P&K tenant
-- while enforcing tenant/teacher binding, rights scope, and embedding profiles.

-- 1. G3: Canonical Teacher Registry in Postgres, seeded from P&K config defaults.
CREATE TABLE IF NOT EXISTS public.teacher_registry (
    teacher_id text NOT NULL
        CHECK (
            teacher_id = lower(trim(teacher_id))
            AND teacher_id <> ''
            AND teacher_id NOT IN ('both', 'all', 'shared', 'unattributed')
        ),
    tenant_id text NOT NULL
        CHECK (tenant_id = lower(trim(tenant_id)) AND tenant_id <> ''),
    display_name text NOT NULL CHECK (trim(display_name) <> ''),
    confirming_review_choice text NOT NULL CHECK (trim(confirming_review_choice) <> ''),
    aliases text[] NOT NULL DEFAULT '{}',
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retired')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, teacher_id)
);

ALTER TABLE public.teacher_registry ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.teacher_registry FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.teacher_registry TO service_role;

INSERT INTO public.teacher_registry (tenant_id, teacher_id, display_name, confirming_review_choice, aliases)
VALUES
    ('oneness', 'preethaji', 'Sri Preethaji', 'sri_preethaji', ARRAY['preethaji', 'sri preethaji', 'amma bhagavan', 'preetha']),
    ('oneness', 'krishnaji', 'Sri Krishnaji', 'sri_krishnaji', ARRAY['krishnaji', 'sri krishnaji', 'sri bhagavan', 'krishna'])
ON CONFLICT (tenant_id, teacher_id) DO NOTHING;

CREATE OR REPLACE FUNCTION public.normalize_teacher_code(p_value text)
RETURNS text LANGUAGE sql IMMUTABLE SET search_path = '' AS $$
    SELECT regexp_replace(
        regexp_replace(lower(trim(coalesce(p_value, ''))), '[_[:space:]]+', ' ', 'g'),
        '^sri[[:space:]]+',
        ''
    );
$$;
REVOKE ALL ON FUNCTION public.normalize_teacher_code(text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.normalize_teacher_code(text) TO service_role;

-- Replace hardcoded P&K checks in validate_first_person_speaker_provenance with
-- tenant-aware teacher_registry lookups.
CREATE OR REPLACE FUNCTION public.validate_first_person_speaker_provenance(p_provenance jsonb)
RETURNS void LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    fp jsonb;
    prov_tenant text;
    canonical_teacher text;
    nested_teacher text;
    nested_speaker text;
    method text;
    reg_teacher public.teacher_registry;
    expected_choice text;
    known_speaker boolean;
BEGIN
    IF jsonb_typeof(p_provenance) IS DISTINCT FROM 'object'
        OR NOT (p_provenance ? 'first_person_span') THEN
        RETURN;
    END IF;

    fp := p_provenance->'first_person_span';
    IF jsonb_typeof(fp) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'first-person speaker provenance must be an object';
    END IF;

    prov_tenant := nullif(lower(trim(coalesce(p_provenance->>'tenant_id', ''))), '');
    canonical_teacher := public.normalize_teacher_code(p_provenance->>'teacher_id');
    nested_teacher := public.normalize_teacher_code(fp->>'guru_id');
    nested_speaker := public.normalize_teacher_code(fp->>'speaker_id');

    SELECT tr.* INTO reg_teacher
    FROM public.teacher_registry tr
    WHERE tr.status = 'active'
      -- Why: canonical_teacher is normalize_teacher_code() output (underscores become
      -- spaces), but registry ids are stored in raw lowercase form (e.g. guru_fp_x), so
      -- compare normalized-to-normalized. The speaker-review trigger already accepts both
      -- forms; without this an underscore guru id could never pass first-person provenance.
      AND public.normalize_teacher_code(tr.teacher_id) = canonical_teacher
      AND (prov_tenant IS NULL OR tr.tenant_id = prov_tenant)
    ORDER BY (tr.tenant_id = 'oneness') DESC, tr.tenant_id ASC
    LIMIT 1;

    IF NOT FOUND OR nested_teacher IS DISTINCT FROM canonical_teacher THEN
        RAISE EXCEPTION 'first-person canonical teacher identity mismatch or unknown';
    END IF;

    SELECT EXISTS (
        SELECT 1
        FROM public.teacher_registry tr
        WHERE tr.status = 'active'
          AND public.normalize_teacher_code(tr.teacher_id) = nested_speaker
          AND (prov_tenant IS NULL OR tr.tenant_id = prov_tenant)
    ) INTO known_speaker;

    IF known_speaker AND nested_speaker IS DISTINCT FROM canonical_teacher THEN
        RAISE EXCEPTION 'first-person nested speaker identity contradicts canonical teacher';
    END IF;

    expected_choice := reg_teacher.confirming_review_choice;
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
            IF nested_speaker IS NOT NULL AND NOT known_speaker THEN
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
    column_teacher := public.normalize_teacher_code(NEW.teacher_id);
    provenance_teacher := public.normalize_teacher_code(NEW.provenance->>'teacher_id');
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
        OR (NEW.provenance ? 'tenant_id'
            AND nullif(trim(NEW.provenance->>'tenant_id'), '') IS NOT NULL
            AND NEW.provenance->>'tenant_id' IS DISTINCT FROM NEW.tenant_id)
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
        NEW.provenance || jsonb_build_object('teacher_id', canonical_teacher, 'tenant_id', NEW.tenant_id)
    );
    RETURN NEW;
END;
$$;

-- 2. G4: Bind evidence_speaker_reviews to tenant_id and canonical_evidence.teacher_id.
ALTER TABLE public.evidence_speaker_reviews
    ADD COLUMN IF NOT EXISTS tenant_id text CHECK (trim(tenant_id) <> '');

UPDATE public.evidence_speaker_reviews s
SET tenant_id = e.tenant_id
FROM public.canonical_evidence e
WHERE e.evidence_id = s.evidence_id
  AND s.tenant_id IS NULL
  AND e.tenant_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS evidence_speaker_reviews_tenant_idx
    ON public.evidence_speaker_reviews(tenant_id, teacher_id);

CREATE OR REPLACE FUNCTION public.validate_evidence_speaker_review()
RETURNS trigger LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    ce public.canonical_evidence;
    norm_review_teacher text;
    norm_ce_teacher text;
BEGIN
    SELECT * INTO ce FROM public.canonical_evidence WHERE evidence_id = NEW.evidence_id;
    IF NOT FOUND OR ce.release_id IS NULL THEN
        RAISE EXCEPTION 'speaker review requires a governed release';
    END IF;

    IF TG_OP = 'UPDATE' AND (
        NEW.evidence_id IS DISTINCT FROM OLD.evidence_id
        OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
    ) THEN
        RAISE EXCEPTION 'speaker review must remain attached to the reviewed span and tenant';
    END IF;

    IF NEW.tenant_id IS NULL THEN
        NEW.tenant_id := ce.tenant_id;
    END IF;
    IF NULLIF(trim(NEW.tenant_id), '') IS NULL OR NEW.tenant_id IS DISTINCT FROM ce.tenant_id THEN
        RAISE EXCEPTION 'speaker review tenant_id does not match canonical evidence tenant_id';
    END IF;

    norm_review_teacher := public.normalize_teacher_code(NEW.teacher_id);
    IF lower(trim(NEW.teacher_id)) IN ('both', 'all', 'shared', 'unattributed') OR norm_review_teacher = '' THEN
        RAISE EXCEPTION 'speaker review teacher_id cannot be wildcard or unattributed';
    END IF;

    IF NULLIF(trim(ce.teacher_id), '') IS NOT NULL THEN
        norm_ce_teacher := public.normalize_teacher_code(ce.teacher_id);
        IF norm_review_teacher IS DISTINCT FROM norm_ce_teacher THEN
            RAISE EXCEPTION 'speaker review teacher_id (%) does not match canonical_evidence teacher_id (%)',
                NEW.teacher_id, ce.teacher_id;
        END IF;
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.teacher_registry tr
        WHERE tr.status = 'active' AND tr.tenant_id = lower(trim(NEW.tenant_id))
    ) THEN
        IF NOT EXISTS (
            SELECT 1 FROM public.teacher_registry tr
            WHERE tr.status = 'active'
              AND tr.tenant_id = lower(trim(NEW.tenant_id))
              AND (tr.teacher_id = norm_review_teacher OR tr.teacher_id = lower(trim(NEW.teacher_id)))
        ) THEN
            RAISE EXCEPTION 'speaker review teacher_id (%) is not registered for tenant (%)',
                NEW.teacher_id, NEW.tenant_id;
        END IF;
    ELSIF EXISTS (
        SELECT 1 FROM public.teacher_registry tr
        WHERE tr.status = 'active'
          AND tr.tenant_id <> lower(trim(NEW.tenant_id))
          AND (tr.teacher_id = norm_review_teacher OR tr.teacher_id = lower(trim(NEW.teacher_id)))
    ) THEN
        RAISE EXCEPTION 'speaker review teacher_id (%) belongs to a different tenant', NEW.teacher_id;
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS validate_evidence_speaker_review_before_write ON public.evidence_speaker_reviews;
CREATE TRIGGER validate_evidence_speaker_review_before_write
    BEFORE INSERT OR UPDATE ON public.evidence_speaker_reviews
    FOR EACH ROW EXECUTE FUNCTION public.validate_evidence_speaker_review();
REVOKE ALL ON FUNCTION public.validate_evidence_speaker_review() FROM PUBLIC, anon, authenticated;

-- 3. G5: Tenant & teacher/rights-holder scoping on source_releases.
ALTER TABLE public.source_releases
    ADD COLUMN IF NOT EXISTS tenant_id text CHECK (trim(tenant_id) <> ''),
    ADD COLUMN IF NOT EXISTS rights_holder text,
    ADD COLUMN IF NOT EXISTS licensed_teacher_ids text[],
    ADD COLUMN IF NOT EXISTS rights_basis jsonb;

UPDATE public.source_releases r
SET tenant_id = sub.tenant_id
FROM (
    SELECT DISTINCT ON (release_id) release_id, tenant_id
    FROM public.canonical_evidence
    WHERE release_id IS NOT NULL AND tenant_id IS NOT NULL
    ORDER BY release_id, evidence_id
) sub
WHERE r.id = sub.release_id
  AND r.tenant_id IS NULL;

CREATE INDEX IF NOT EXISTS source_releases_tenant_corpus_idx
    ON public.source_releases(tenant_id, corpus_id);

CREATE OR REPLACE FUNCTION public.guard_source_release_isolation()
RETURNS trigger LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    basis_teachers text[];
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.tenant_id IS NOT NULL AND NEW.tenant_id IS DISTINCT FROM OLD.tenant_id THEN
        RAISE EXCEPTION 'source release tenant_id is immutable';
    END IF;

    IF NEW.rights_basis IS NOT NULL THEN
        IF jsonb_typeof(NEW.rights_basis) IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION 'source release rights_basis must be a JSON object';
        END IF;
        IF NEW.rights_basis ? 'tenant_id'
            AND NULLIF(trim(NEW.rights_basis->>'tenant_id'), '') IS NOT NULL
            AND NEW.tenant_id IS NOT NULL
            AND NEW.rights_basis->>'tenant_id' IS DISTINCT FROM NEW.tenant_id THEN
            RAISE EXCEPTION 'source release rights_basis tenant_id does not match release tenant_id';
        END IF;
        IF NEW.rights_status = 'licensed'
            AND NEW.rights_basis ? 'expires_at'
            AND (NEW.rights_basis->>'expires_at')::timestamptz <= now() THEN
            RAISE EXCEPTION 'source release rights_basis has expired';
        END IF;
        IF NEW.rights_basis ? 'teacher_ids' THEN
            IF jsonb_typeof(NEW.rights_basis->'teacher_ids') IS DISTINCT FROM 'array'
                OR jsonb_array_length(NEW.rights_basis->'teacher_ids') = 0 THEN
                RAISE EXCEPTION 'source release rights_basis teacher_ids must be a nonempty array';
            END IF;
            SELECT ARRAY(
                SELECT lower(trim(val))
                FROM jsonb_array_elements_text(NEW.rights_basis->'teacher_ids') val
                WHERE trim(val) <> ''
            ) INTO basis_teachers;
            IF coalesce(cardinality(basis_teachers), 0) = 0 THEN
                RAISE EXCEPTION 'source release rights_basis teacher_ids must be nonempty';
            END IF;
            IF NEW.licensed_teacher_ids IS NULL THEN
                NEW.licensed_teacher_ids := basis_teachers;
            END IF;
        END IF;
    END IF;

    IF NEW.licensed_teacher_ids IS NOT NULL AND EXISTS (
        SELECT 1 FROM unnest(NEW.licensed_teacher_ids) t
        WHERE lower(trim(t)) IN ('', 'both', 'all', 'shared', 'unattributed')
    ) THEN
        RAISE EXCEPTION 'licensed_teacher_ids cannot contain blank, wildcard, or unattributed values';
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS guard_source_release_isolation_before_write ON public.source_releases;
CREATE TRIGGER guard_source_release_isolation_before_write
    BEFORE INSERT OR UPDATE ON public.source_releases
    FOR EACH ROW EXECUTE FUNCTION public.guard_source_release_isolation();
REVOKE ALL ON FUNCTION public.guard_source_release_isolation() FROM PUBLIC, anon, authenticated;

-- Update register_evidence_spans to bind source_releases.tenant_id and persist
-- canonical_evidence.teacher_id cleanly.
CREATE OR REPLACE FUNCTION public.register_evidence_spans(
    p_release_id uuid, p_checksum text, p_spans jsonb, p_tenant_id text
) RETURNS void LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    rel public.source_releases;
    span jsonb;
    stored public.canonical_evidence;
    inserted_id text;
    registered_count integer;
    span_teacher text;
BEGIN
    SELECT * INTO STRICT rel FROM public.source_releases WHERE id = p_release_id FOR UPDATE;
    IF nullif(trim(p_tenant_id), '') IS NULL THEN
        RAISE EXCEPTION 'tenant required';
    END IF;
    IF rel.tenant_id IS NOT NULL AND rel.tenant_id IS DISTINCT FROM p_tenant_id THEN
        RAISE EXCEPTION 'source release belongs to a different tenant';
    END IF;
    UPDATE public.source_releases
    SET tenant_id = p_tenant_id
    WHERE id = rel.id AND tenant_id IS NULL;

    IF p_checksum IS DISTINCT FROM rel.content_checksum OR rel.withdrawn_at IS NOT NULL THEN
        RAISE EXCEPTION 'release checksum or withdrawal prevents registration';
    END IF;
    IF jsonb_typeof(p_spans) IS DISTINCT FROM 'array' OR jsonb_array_length(p_spans) = 0 THEN
        RAISE EXCEPTION 'expected a nonempty batch';
    END IF;
    SELECT count(*) INTO registered_count FROM public.canonical_evidence WHERE release_id = rel.id;
    IF registered_count > 0 AND registered_count <> jsonb_array_length(p_spans) THEN
        RAISE EXCEPTION 'registered span set is immutable';
    END IF;
    IF (SELECT count(DISTINCT value->>'evidence_id') FROM jsonb_array_elements(p_spans))
        <> jsonb_array_length(p_spans) THEN
        RAISE EXCEPTION 'duplicate or missing evidence ID';
    END IF;
    IF EXISTS (
        SELECT FROM public.canonical_evidence other
        JOIN public.source_releases prev ON prev.id = other.release_id
        WHERE prev.corpus_id = rel.corpus_id AND prev.source_identity = rel.source_identity
          AND (other.tenant_id IS DISTINCT FROM p_tenant_id OR
               other.source_id IS DISTINCT FROM (p_spans->0->>'source_id'))
    ) THEN
        RAISE EXCEPTION 'registered source or tenant identity differs';
    END IF;
    FOR span IN SELECT value FROM jsonb_array_elements(p_spans) LOOP
        IF NULLIF(trim(span->>'original_text'), '') IS NULL OR NULLIF(trim(span->>'evidence_id'), '') IS NULL
            OR span->>'canonical_uri' IS DISTINCT FROM rel.source_url
            OR span->>'source_version' IS DISTINCT FROM rel.release_version::text
            OR nullif(trim(span->>'source_id'), '') IS NULL
            OR span->>'source_id' IS DISTINCT FROM (p_spans->0->>'source_id')
            OR span->>'content_hash' IS DISTINCT FROM
                encode(sha256(convert_to(span->>'original_text', 'UTF8')), 'hex') THEN
            RAISE EXCEPTION 'span coordinates, version or verbatim checksum do not match';
        END IF;
        IF span ? 'tags' THEN
            IF jsonb_typeof(span->'tags') <> 'array' THEN
                RAISE EXCEPTION 'tags must be an array';
            END IF;
            IF EXISTS (
                SELECT FROM jsonb_array_elements(span->'tags') tag
                WHERE jsonb_typeof(tag) <> 'string' OR trim(tag#>>'{}') = ''
            ) THEN
                RAISE EXCEPTION 'tags must contain nonempty strings';
            END IF;
        END IF;
        IF registered_count > 0 AND NOT EXISTS (
            SELECT FROM public.canonical_evidence WHERE release_id = rel.id AND evidence_id = span->>'evidence_id'
        ) THEN
            RAISE EXCEPTION 'registered span set is immutable';
        END IF;
        span_teacher := coalesce(
            nullif(trim(span->>'teacher_id'), ''),
            nullif(trim(span->'first_person_span'->>'guru_id'), '')
        );
        INSERT INTO public.canonical_evidence
            (evidence_id, source_id, source_type, source_title, canonical_uri, teacher_id, original_text,
             start_time_ms, end_time_ms, page_number, chapter, language, source_version, content_hash,
             transcript_version, segment_version, chunker_version, release_id, release_checksum, provenance, tenant_id)
        VALUES (
            span->>'evidence_id', span->>'source_id', span->>'source_type', coalesce(span->>'source_title', ''),
            rel.source_url, span_teacher, span->>'original_text',
            (span->>'start_time_ms')::bigint, (span->>'end_time_ms')::bigint,
            (span->>'page_number')::integer, span->>'chapter', coalesce(span->>'language', 'en'),
            rel.release_version::text, span->>'content_hash',
            coalesce(span->>'transcript_version', '1'), coalesce(span->>'segment_version', '1'),
            coalesce(span->>'chunker_version', 'unknown_legacy'), rel.id, rel.content_checksum, span, p_tenant_id
        )
        ON CONFLICT (evidence_id) DO NOTHING RETURNING evidence_id INTO inserted_id;
        IF inserted_id IS NULL THEN
            SELECT * INTO STRICT stored FROM public.canonical_evidence WHERE evidence_id = span->>'evidence_id';
            IF stored.tenant_id IS DISTINCT FROM p_tenant_id
                OR stored.release_id IS DISTINCT FROM rel.id
                OR stored.provenance IS DISTINCT FROM span THEN
                RAISE EXCEPTION 'evidence ID already belongs to a different registration';
            END IF;
        ELSE
            PERFORM public.evidence_enqueue(rel.id, inserted_id, 'upsert_evidence');
        END IF;
    END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION public.register_evidence_spans(uuid, text, jsonb, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.register_evidence_spans(uuid, text, jsonb, text) TO service_role;

-- Update resolve_active_evidence to enforce release tenant binding, teacher
-- consistency between review & canonical evidence, and licensed_teacher_ids /
-- rights_basis validity while preserving pdf_page_locator provenance.
CREATE OR REPLACE FUNCTION public.resolve_active_evidence(
    p_ids text[], p_corpus_id text, p_tenant_id text
) RETURNS SETOF jsonb
LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT jsonb_build_object(
        'evidence_id', e.evidence_id,
        'source_id', e.source_id,
        'source_version', e.source_version,
        'source_type', e.source_type,
        'source_title', e.source_title,
        'source_url', r.source_url,
        'teacher_id', s.teacher_id,
        'speaker_verified', s.evidence_id IS NOT NULL,
        'verification_status', CASE WHEN s.evidence_id IS NULL THEN 'unverified' ELSE 'human_verified' END,
        'rights_status', r.rights_status,
        'text', e.original_text,
        'content_hash', e.content_hash,
        'start_time', e.start_time_ms / 1000.0,
        'end_time', e.end_time_ms / 1000.0,
        'page_number', e.page_number,
        'chapter', e.chapter,
        'language', e.language,
        'retrieval_source', 'canonical',
        'provenance', jsonb_build_object(
            'tenant_id', e.tenant_id,
            'corpus_id', r.corpus_id,
            'release_id', r.id,
            'release_checksum', r.content_checksum,
            'source_identity', r.source_identity,
            'speaker_evidence_ref', s.evidence_ref,
            'rights_basis_ref', r.rights_basis_ref
        )
        || CASE WHEN r.rights_holder IS NOT NULL
            THEN jsonb_build_object('rights_holder', r.rights_holder)
            ELSE '{}'::jsonb END
        || CASE WHEN e.provenance ? 'tags'
            THEN jsonb_build_object('tags', e.provenance->'tags')
            ELSE '{}'::jsonb END
        || CASE WHEN e.pdf_page_text_sha256 IS NOT NULL THEN jsonb_build_object(
            'pdf_page_locator', jsonb_build_object(
                'source_identity', r.source_identity,
                'release_id', r.id,
                'page_number', e.page_number,
                'text_sha256', e.pdf_page_text_sha256,
                'extraction', jsonb_build_object(
                    'extractor', e.pdf_extraction_provenance->>'extractor',
                    'extractor_version', e.pdf_extraction_provenance->>'extractor_version',
                    'source_sha256', e.pdf_extraction_provenance->>'source_sha256'
                )
            )
        ) ELSE '{}'::jsonb END
    )
    FROM public.canonical_evidence e
    JOIN public.source_releases r ON e.release_id = r.id
    LEFT JOIN public.evidence_speaker_reviews s ON s.evidence_id = e.evidence_id
    WHERE cardinality(p_ids) BETWEEN 1 AND 256
      AND NULLIF(trim(p_tenant_id), '') IS NOT NULL
      AND NULLIF(trim(p_corpus_id), '') IS NOT NULL
      AND e.tenant_id = p_tenant_id
      AND r.tenant_id = p_tenant_id
      AND r.corpus_id = p_corpus_id
      AND e.evidence_id = ANY(p_ids)
      AND r.status = 'active'
      AND r.withdrawn_at IS NULL
      AND r.rights_status = 'licensed'
      AND (r.rights_basis IS NULL OR NOT (r.rights_basis ? 'expires_at')
           OR (r.rights_basis->>'expires_at')::timestamptz > now())
      AND (r.licensed_teacher_ids IS NULL
           OR coalesce(nullif(lower(trim(s.teacher_id)), ''), nullif(lower(trim(e.teacher_id)), ''))
              = ANY(r.licensed_teacher_ids))
      AND (s.evidence_id IS NULL
           OR (s.tenant_id = p_tenant_id
               AND (nullif(trim(e.teacher_id), '') IS NULL
                    OR public.normalize_teacher_code(s.teacher_id) = public.normalize_teacher_code(e.teacher_id))))
      AND e.release_checksum = r.content_checksum
      AND e.source_version = r.release_version::text
      AND e.canonical_uri = r.source_url
      AND e.content_hash = encode(sha256(convert_to(e.original_text, 'UTF8')), 'hex')
      AND e.verification_status NOT IN ('quarantined', 'revoked');
$$;
REVOKE ALL ON FUNCTION public.resolve_active_evidence(text[], text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.resolve_active_evidence(text[], text, text) TO service_role;

-- 4. G11: Governed OKF embedding_model profile binding and two-sided lowercase teacher filter.
ALTER TABLE public.evidence_okf_projection
    ADD COLUMN IF NOT EXISTS embedding_model text;

CREATE OR REPLACE FUNCTION public.write_evidence_okf_projection(
    p_id bigint, p_token uuid, p_notes jsonb
) RETURNS boolean LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    delivery public.corpus_sync_outbox;
    current_notes jsonb;
BEGIN
    SELECT * INTO delivery FROM public.corpus_sync_outbox
    WHERE id = p_id AND delivery_token = p_token AND status = 'processing'
      AND target_store = 'okf' AND lease_until >= clock_timestamp()
    FOR UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    current_notes := public.read_evidence_okf_projection(p_id, p_token)->'notes';
    IF current_notes IS NULL OR
       ARRAY(SELECT value->>'revision_id' FROM jsonb_array_elements(current_notes) ORDER BY 1)
       IS DISTINCT FROM
       ARRAY(SELECT value->>'revision_id' FROM jsonb_array_elements(p_notes) ORDER BY 1)
    THEN RETURN false; END IF;

    DELETE FROM public.evidence_okf_projection WHERE evidence_id = delivery.evidence_id;
    INSERT INTO public.evidence_okf_projection(review_id, revision_id, evidence_id, embedding, embedding_model)
    SELECT
        (value->>'review_id')::uuid,
        (value->>'revision_id')::uuid,
        delivery.evidence_id,
        ARRAY(SELECT component::real FROM jsonb_array_elements_text(value->'embedding') component),
        nullif(trim(value->>'embedding_model'), '')
    FROM jsonb_array_elements(p_notes)
    WHERE EXISTS (
        SELECT FROM jsonb_array_elements(current_notes) note
        WHERE note->>'review_id' = value->>'review_id'
          AND note->>'revision_id' = value->>'revision_id'
    );
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION public.write_evidence_okf_projection(bigint, uuid, jsonb) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.write_evidence_okf_projection(bigint, uuid, jsonb) TO service_role;

DROP FUNCTION IF EXISTS public.search_evidence_okf_projection(text, text, real[], integer, real, text);
DROP FUNCTION IF EXISTS public.search_evidence_okf_projection(text, text, real[], integer, real, text, text);

CREATE FUNCTION public.search_evidence_okf_projection(
    p_tenant_id text,
    p_corpus_id text,
    p_vector real[],
    p_limit integer,
    p_floor real,
    p_teacher_id text,
    p_embedding_model text DEFAULT NULL
) RETURNS SETOF jsonb
LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT jsonb_build_object(
        'evidence_id', e.evidence_id,
        'source_id', e.source_id,
        'source_version', e.source_version,
        'source_type', e.source_type,
        'source_hash', r.content_checksum,
        'teacher_id', s.teacher_id,
        'title', g.title,
        'concepts', g.concepts,
        'review_ref', g.review_ref,
        'embedding_model', p.embedding_model,
        'retrieval_score', metric.similarity
    )
    FROM public.evidence_okf_projection p
    JOIN public.evidence_okf_reviews g
        ON p.review_id = g.review_id
       AND p.revision_id = g.revision_id
       AND p.evidence_id = g.evidence_id
    JOIN public.canonical_evidence e
        ON e.evidence_id = g.evidence_id
       AND e.tenant_id = g.tenant_id
    JOIN public.source_releases r
        ON r.id = e.release_id
       AND r.tenant_id = e.tenant_id
    LEFT JOIN public.evidence_speaker_reviews s
        ON s.evidence_id = e.evidence_id
       AND s.tenant_id = e.tenant_id
    CROSS JOIN LATERAL (
        SELECT sum(x * y) / NULLIF(sqrt(sum(x * x) * sum(y * y)), 0) AS similarity
        FROM ROWS FROM (unnest(p.embedding), unnest(p_vector)) AS coordinates(x, y)
    ) metric
    WHERE NULLIF(trim(p_tenant_id), '') IS NOT NULL
      AND NULLIF(trim(p_corpus_id), '') IS NOT NULL
      AND e.tenant_id = p_tenant_id
      AND r.corpus_id = p_corpus_id
      AND g.review_status = 'approved'
      AND (p_teacher_id IS NULL
           OR lower(trim(coalesce(s.teacher_id, e.teacher_id, ''))) = lower(trim(p_teacher_id)))
      AND (nullif(trim(p_embedding_model), '') IS NULL
           OR p.embedding_model IS NOT DISTINCT FROM trim(p_embedding_model))
      AND cardinality(p.embedding) = cardinality(p_vector)
      AND metric.similarity >= p_floor
      AND EXISTS (
          SELECT FROM public.resolve_active_evidence(
              ARRAY[e.evidence_id], r.corpus_id, e.tenant_id
          )
      )
    ORDER BY metric.similarity DESC, g.review_id
    LIMIT greatest(0, least(50, p_limit));
$$;
REVOKE ALL ON FUNCTION public.search_evidence_okf_projection(text, text, real[], integer, real, text, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.search_evidence_okf_projection(text, text, real[], integer, real, text, text)
    TO service_role;

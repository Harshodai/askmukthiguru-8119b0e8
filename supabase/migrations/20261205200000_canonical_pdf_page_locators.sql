-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP TRIGGER IF EXISTS canonical_evidence_capture_pdf_locator ON public.canonical_evidence;
--   DROP FUNCTION IF EXISTS public.capture_pdf_page_locator();
--   ALTER TABLE public.canonical_evidence DROP COLUMN IF EXISTS pdf_page_text_sha256,
--     DROP COLUMN IF EXISTS pdf_extraction_provenance;   (also drops the three CHECKs; loses locators)
--   Restore resolve_active_evidence(text[],text,text) from 20261126130000_evidence_governance.sql.

-- Keep PDF page extraction coordinates attached to canonical evidence without
-- treating extraction metadata as a rights or speaker approval.
ALTER TABLE public.canonical_evidence
    ADD COLUMN pdf_page_text_sha256 text,
    ADD COLUMN pdf_extraction_provenance jsonb,
    ADD CONSTRAINT canonical_evidence_pdf_page_hash CHECK (
        pdf_page_text_sha256 IS NULL OR pdf_page_text_sha256 ~ '^[0-9a-f]{64}$'
    ),
    ADD CONSTRAINT canonical_evidence_pdf_locator_pair CHECK (
        (pdf_page_text_sha256 IS NULL) = (pdf_extraction_provenance IS NULL)
    ),
    ADD CONSTRAINT canonical_evidence_pdf_extraction_object CHECK (
        pdf_extraction_provenance IS NULL OR jsonb_typeof(pdf_extraction_provenance) = 'object'
    );

CREATE FUNCTION public.capture_pdf_page_locator() RETURNS trigger
LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    locator jsonb;
    extraction jsonb;
    rel public.source_releases;
BEGIN
    IF NOT (NEW.provenance ? 'pdf_page_locator') THEN
        IF NEW.pdf_page_text_sha256 IS NOT NULL OR NEW.pdf_extraction_provenance IS NOT NULL THEN
            RAISE EXCEPTION 'PDF locator columns must come from registered locator provenance';
        END IF;
        RETURN NEW;
    END IF;

    locator := NEW.provenance->'pdf_page_locator';
    extraction := locator->'extraction';
    IF jsonb_typeof(locator) IS DISTINCT FROM 'object'
        OR jsonb_typeof(extraction) IS DISTINCT FROM 'object'
        OR NEW.source_type <> 'document'
        OR NEW.page_number IS NULL OR NEW.page_number < 1
        OR (locator->>'page_number') IS DISTINCT FROM NEW.page_number::text
        OR (locator->>'text_sha256') IS DISTINCT FROM
            encode(sha256(convert_to(NEW.original_text,'UTF8')),'hex')
        OR (SELECT count(*) FROM jsonb_object_keys(extraction)) <> 3
        OR jsonb_typeof(extraction->'extractor') IS DISTINCT FROM 'string'
        OR jsonb_typeof(extraction->'extractor_version') IS DISTINCT FROM 'string'
        OR jsonb_typeof(extraction->'source_sha256') IS DISTINCT FROM 'string'
        OR length(extraction->>'extractor') NOT BETWEEN 1 AND 128
        OR length(extraction->>'extractor_version') NOT BETWEEN 1 AND 128
        OR (extraction->>'source_sha256') !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'PDF page locator does not match canonical page text or provenance';
    END IF;

    SELECT * INTO STRICT rel FROM public.source_releases WHERE id=NEW.release_id;
    IF extraction->>'source_sha256' IS DISTINCT FROM rel.content_checksum THEN
        RAISE EXCEPTION 'PDF extraction provenance does not match registered source checksum';
    END IF;
    NEW.pdf_page_text_sha256 := locator->>'text_sha256';
    NEW.pdf_extraction_provenance := extraction;
    RETURN NEW;
END;
$$;
CREATE TRIGGER canonical_evidence_capture_pdf_locator
    BEFORE INSERT ON public.canonical_evidence
    FOR EACH ROW EXECUTE FUNCTION public.capture_pdf_page_locator();
REVOKE ALL ON FUNCTION public.capture_pdf_page_locator() FROM PUBLIC, anon, authenticated;

-- Preserve the established resolver contract and add a resolved page locator only
-- when the registered record carries validated PDF extraction provenance.
CREATE OR REPLACE FUNCTION public.resolve_active_evidence(
    p_ids text[], p_corpus_id text, p_tenant_id text
) RETURNS SETOF jsonb
LANGUAGE sql STABLE SET search_path = '' AS $$
    SELECT jsonb_build_object(
        'evidence_id',e.evidence_id,'source_id',e.source_id,'source_version',e.source_version,
        'source_type',e.source_type,'source_title',e.source_title,'source_url',r.source_url,
        'teacher_id',s.teacher_id,'speaker_verified',s.evidence_id IS NOT NULL,
        'verification_status',CASE WHEN s.evidence_id IS NULL THEN 'unverified' ELSE 'human_verified' END,
        'rights_status',r.rights_status,'text',e.original_text,'content_hash',e.content_hash,
        'start_time',e.start_time_ms/1000.0,'end_time',e.end_time_ms/1000.0,
        'page_number',e.page_number,'chapter',e.chapter,'language',e.language,'retrieval_source','canonical',
        'provenance',jsonb_build_object('tenant_id',e.tenant_id,'corpus_id',r.corpus_id,
            'release_id',r.id,'release_checksum',r.content_checksum,'source_identity',r.source_identity,
            'speaker_evidence_ref',s.evidence_ref,'rights_basis_ref',r.rights_basis_ref) ||
            CASE WHEN e.provenance ? 'tags' THEN jsonb_build_object('tags',e.provenance->'tags') ELSE '{}'::jsonb END ||
            CASE WHEN e.pdf_page_text_sha256 IS NOT NULL THEN jsonb_build_object(
                'pdf_page_locator',jsonb_build_object(
                    'source_identity',r.source_identity,'release_id',r.id,
                    'page_number',e.page_number,'text_sha256',e.pdf_page_text_sha256,
                'extraction',jsonb_build_object(
                    'extractor',e.pdf_extraction_provenance->>'extractor',
                    'extractor_version',e.pdf_extraction_provenance->>'extractor_version',
                    'source_sha256',e.pdf_extraction_provenance->>'source_sha256'
                )
                )) ELSE '{}'::jsonb END)
    FROM public.canonical_evidence e JOIN public.source_releases r ON e.release_id=r.id
    LEFT JOIN public.evidence_speaker_reviews s ON s.evidence_id=e.evidence_id
    WHERE cardinality(p_ids) BETWEEN 1 AND 256 AND e.tenant_id=p_tenant_id
        AND r.corpus_id=p_corpus_id AND e.evidence_id=ANY(p_ids)
        AND r.status='active' AND r.withdrawn_at IS NULL AND r.rights_status='licensed'
        AND e.release_checksum=r.content_checksum AND e.source_version=r.release_version::text
        AND e.canonical_uri=r.source_url
        AND e.content_hash=encode(sha256(convert_to(e.original_text,'UTF8')),'hex')
        AND e.verification_status NOT IN ('quarantined','revoked');
$$;
REVOKE ALL ON FUNCTION public.resolve_active_evidence(text[],text,text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.resolve_active_evidence(text[],text,text) TO service_role;

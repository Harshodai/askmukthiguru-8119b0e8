-- Pre-scope projects have no trusted tenant provenance. Keep their audit history
-- intact and leave them outside tenant-scoped reads until explicitly reconciled.
ALTER TABLE public.editorial_projects ADD COLUMN tenant_id text;
ALTER TABLE public.editorial_projects ADD CONSTRAINT editorial_projects_tenant_required
    CHECK (tenant_id IS NOT NULL AND btrim(tenant_id) <> '') NOT VALID;
CREATE INDEX editorial_projects_tenant_idx ON public.editorial_projects (tenant_id);

CREATE FUNCTION public.commit_editorial_project(
    p_snapshot jsonb,
    p_entry jsonb,
    p_expected_updated_at timestamptz,
    p_corpus_id text
) RETURNS void
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = ''
AS $$
DECLARE
    v_id uuid := (p_snapshot->>'project_id')::uuid;
    v_tenant text := p_snapshot->>'tenant_id';
    v_updated_at timestamptz := (p_snapshot->>'updated_at')::timestamptz;
    v_ids text[];
    v_revision jsonb;
BEGIN
    IF p_entry->>'event' IN ('human_approved', 'published') THEN
        SELECT ARRAY(
            SELECT DISTINCT ids.value
            FROM jsonb_array_elements(p_snapshot->'script'->'blocks') AS block
            CROSS JOIN LATERAL jsonb_array_elements_text(block.value->'evidence_ids') AS ids
        ) INTO v_ids;
        -- Hold rights and existing speaker decisions stable through the project commit.
        PERFORM r.id FROM public.source_releases r
        WHERE r.id IN (SELECT e.release_id FROM public.canonical_evidence e WHERE e.evidence_id=ANY(v_ids))
        ORDER BY r.id FOR SHARE;
        PERFORM s.evidence_id FROM public.evidence_speaker_reviews s
        WHERE s.evidence_id=ANY(v_ids) ORDER BY s.evidence_id FOR SHARE;
        SELECT coalesce(jsonb_object_agg(ev->>'evidence_id', jsonb_build_object(
            'teacher_id', ev->'teacher_id',
            'speaker_evidence_ref', ev->'provenance'->'speaker_evidence_ref',
            'rights_basis_ref', ev->'provenance'->'rights_basis_ref'
        )), '{}'::jsonb) INTO v_revision
        FROM public.resolve_active_evidence(v_ids, p_corpus_id, v_tenant) AS ev;
        IF (SELECT count(*) FROM jsonb_object_keys(v_revision)) <> cardinality(v_ids)
            OR v_revision IS DISTINCT FROM p_snapshot->'script'->'evidence_revision' THEN
            RAISE EXCEPTION 'Active evidence changed' USING ERRCODE = '40001';
        END IF;
    END IF;

    IF p_expected_updated_at IS NULL THEN
        INSERT INTO public.editorial_projects
            (id, tenant_id, title, topic, objective, target_format, status, assigned_editor_id, updated_at, snapshot)
        VALUES
            (v_id, v_tenant, p_snapshot->>'title', p_snapshot->>'topic', p_snapshot->>'objective',
             p_snapshot->>'target_format', p_snapshot->>'status', (p_snapshot->>'author_id')::uuid,
             v_updated_at, p_snapshot)
        ON CONFLICT (id) DO NOTHING;
    ELSE
        UPDATE public.editorial_projects
        SET status = p_snapshot->>'status',
            approved_by = (p_snapshot->>'approved_by')::uuid,
            approved_at = (p_snapshot->>'approved_at')::timestamptz,
            updated_at = v_updated_at,
            snapshot = p_snapshot
        WHERE id = v_id AND tenant_id = v_tenant AND updated_at = p_expected_updated_at;
    END IF;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Editorial project changed' USING ERRCODE = '40001';
    END IF;

    INSERT INTO public.editorial_audit_log
        (project_id, actor_id, event, from_state, to_state, detail, created_at)
    VALUES
        (v_id, p_entry->>'actor_id', p_entry->>'event', p_entry->>'from_state',
         p_entry->>'to_state', p_entry, (p_entry->>'at')::timestamptz);
END;
$$;

REVOKE ALL ON FUNCTION public.commit_editorial_project(jsonb, jsonb, timestamptz, text)
FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.commit_editorial_project(jsonb, jsonb, timestamptz, text)
TO service_role;
GRANT SELECT, INSERT, UPDATE ON public.editorial_projects TO service_role;
GRANT SELECT, INSERT ON public.editorial_audit_log TO service_role;
GRANT USAGE ON SEQUENCE public.editorial_audit_log_id_seq TO service_role;

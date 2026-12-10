-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   Restore the prior 10-value editorial_projects_status_check constraint (requires no rows in
--   the added stages), restore commit_editorial_project from 20261126140000_editorial_atomic_commit.sql,
--   and revoke INSERT on editorial_scripts / editorial_approvals from service_role.

-- Spec 9.1 / 9.4: widen editorial_projects.status to all 16 lifecycle stages and persist
-- script revisions and human approvals into the normalized editorial_scripts / editorial_approvals ledgers.

ALTER TABLE public.editorial_projects
    DROP CONSTRAINT IF EXISTS editorial_projects_status_check;

ALTER TABLE public.editorial_projects
    ADD CONSTRAINT editorial_projects_status_check
        CHECK (status IN (
            'idea',
            'research',
            'evidence_collection',
            'coverage_analysis',
            'editorial_frame',
            'brief',
            'teaching_sequence',
            'outline',
            'script',
            'fact_check',
            'review',
            'approved',
            'production',
            'published',
            'feedback',
            'archived'
        ));

GRANT SELECT, INSERT ON public.editorial_scripts TO service_role;
GRANT SELECT, INSERT ON public.editorial_approvals TO service_role;

CREATE OR REPLACE FUNCTION public.commit_editorial_project(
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
    v_script_id uuid;
BEGIN
    IF p_entry->>'event' IN ('human_approved', 'published')
        OR p_entry->>'to_state' = 'production' THEN
        SELECT ARRAY(
            SELECT DISTINCT ids.value
            FROM jsonb_array_elements(p_snapshot->'script'->'blocks') AS block
            CROSS JOIN LATERAL jsonb_array_elements_text(block.value->'evidence_ids') AS ids
        ) INTO v_ids;
        PERFORM r.id FROM public.source_releases r
        WHERE r.id IN (SELECT e.release_id FROM public.canonical_evidence e WHERE e.evidence_id = ANY(v_ids))
        ORDER BY r.id FOR SHARE;
        PERFORM s.evidence_id FROM public.evidence_speaker_reviews s
        WHERE s.evidence_id = ANY(v_ids) ORDER BY s.evidence_id FOR SHARE;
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

    IF p_entry->>'event' = 'script_attached' AND p_snapshot->'script' IS NOT NULL THEN
        v_script_id := (p_snapshot->'script'->>'script_id')::uuid;
        INSERT INTO public.editorial_scripts
            (id, project_id, version, sections, validator_passed, validation_report)
        VALUES (
            v_script_id,
            v_id,
            GREATEST(1, coalesce(jsonb_array_length(p_snapshot->'script_revisions'), 1)),
            coalesce(p_snapshot->'script'->'blocks', '[]'::jsonb),
            coalesce((p_snapshot->'script'->'verification'->>'passed')::boolean, false),
            coalesce(p_snapshot->'script'->'verification', '{}'::jsonb)
        )
        ON CONFLICT (id) DO NOTHING;
    END IF;

    IF p_entry->>'event' = 'human_approved' AND p_snapshot->>'approved_by' IS NOT NULL THEN
        v_script_id := (p_snapshot->'script'->>'script_id')::uuid;
        INSERT INTO public.editorial_approvals
            (project_id, script_id, reviewer_id, decision, notes)
        VALUES (
            v_id,
            v_script_id,
            (p_snapshot->>'approved_by')::uuid,
            'approve',
            coalesce(p_snapshot->>'approval_notes', '')
        );
    END IF;
END;
$$;

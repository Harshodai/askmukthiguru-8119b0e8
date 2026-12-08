-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP TABLE IF EXISTS public.facilitator_followups;   -- drops its index; facilitator-authored
--   follow-up text is lost: export first.

-- Facilitator follow-ups for a retreat/program plan (closure row X2).
-- Facilitator-side only: an action, an optional due date and open/done, attached to one session of
-- a program. No learner identity, message or delivery channel is stored (those need consent and an
-- owner decision). Same isolation posture as research_collections: org tenant tied to
-- organization_id, composite tenant-bound FK to the project, backend-only access.
CREATE TABLE public.facilitator_followups (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id text NOT NULL CHECK (btrim(tenant_id) <> ''),
    organization_id uuid REFERENCES public.organizations(id),
    project_id uuid NOT NULL,
    -- The program session this follow-up belongs to. Validated by the API against the project's
    -- current program; plain text because sessions live inside the project's program JSON.
    session_id text NOT NULL CHECK (btrim(session_id) <> '' AND char_length(session_id) <= 80),
    -- Free text can still contain a name if a facilitator types one; the cap limits that exposure.
    action text NOT NULL CHECK (btrim(action) <> '' AND char_length(action) <= 500),
    due_date date,
    status text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
    -- Text (not an auth.users FK) so account erasure never blocks on, or rewrites, history.
    -- It is a pseudonymous actor id and survives erasure, same as research_collections.created_by.
    created_by text NOT NULL CHECK (btrim(created_by) <> ''),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    CHECK (organization_id IS NULL OR tenant_id = 'org_' || organization_id::text),
    CHECK (organization_id IS NOT NULL OR tenant_id NOT LIKE 'org\_%'),
    CHECK ((status = 'done') = (completed_at IS NOT NULL)),
    -- A follow-up can never point at another tenant's project; deleting the project removes it.
    FOREIGN KEY (project_id, tenant_id)
        REFERENCES public.editorial_projects (id, tenant_id) ON DELETE CASCADE
);
CREATE INDEX facilitator_followups_project_idx
    ON public.facilitator_followups (tenant_id, project_id, created_at);

ALTER TABLE public.facilitator_followups ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.facilitator_followups FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.facilitator_followups TO service_role;

-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP TABLE IF EXISTS public.research_collection_items;   -- before collections (FK)
--   DROP TABLE IF EXISTS public.research_collections;
--   Keep editorial_projects_id_tenant_uq (other composite FKs, e.g. facilitator_followups, need it).
--   Saved collections are lost: export first.

-- Saved research collections (Lane 5). Collections group dossiers (by editorial project) or
-- evidence IDs under ONE tenant. Only IDs are stored, never teaching text, so a withdrawn source
-- drops out of every view on the next read instead of lingering in a copy.
CREATE TABLE public.research_collections (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id text NOT NULL CHECK (btrim(tenant_id) <> ''),
    -- Set only for organization tenants; the CHECKs tie it to the 'org_<uuid>' tenant so an
    -- organization collection can never be read through a personal/legacy tenant or vice versa.
    organization_id uuid REFERENCES public.organizations(id),
    name text NOT NULL CHECK (btrim(name) <> '' AND char_length(name) <= 200),
    description text NOT NULL DEFAULT '' CHECK (char_length(description) <= 1000),
    -- Text (not an auth.users FK) so account erasure never blocks on, or silently rewrites, history.
    created_by text NOT NULL CHECK (btrim(created_by) <> ''),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (organization_id IS NULL OR tenant_id = 'org_' || organization_id::text),
    CHECK (organization_id IS NOT NULL OR tenant_id NOT LIKE 'org\_%'),
    UNIQUE (id, tenant_id)
);
CREATE INDEX research_collections_tenant_idx ON public.research_collections (tenant_id, created_at);

-- The composite project FK below needs (id, tenant_id) to be unique on the
-- parent; id is already the primary key, so this index only adds the pair.
CREATE UNIQUE INDEX IF NOT EXISTS editorial_projects_id_tenant_uq
    ON public.editorial_projects (id, tenant_id);

CREATE TABLE public.research_collection_items (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    collection_id uuid NOT NULL,
    tenant_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('dossier', 'evidence')),
    project_id uuid,
    evidence_id text CHECK (evidence_id IS NULL OR (btrim(evidence_id) <> '' AND char_length(evidence_id) <= 256)),
    added_by text NOT NULL CHECK (btrim(added_by) <> ''),
    added_at timestamptz NOT NULL DEFAULT now(),
    -- Composite FK: an item cannot point at a collection of another tenant.
    FOREIGN KEY (collection_id, tenant_id)
        REFERENCES public.research_collections (id, tenant_id) ON DELETE CASCADE,
    -- Review 2026-12-04: tenant-bound project reference, so a dossier item can
    -- never point at another tenant's editorial project. MATCH SIMPLE skips
    -- the check for evidence items, whose project_id is NULL.
    FOREIGN KEY (project_id, tenant_id)
        REFERENCES public.editorial_projects (id, tenant_id) ON DELETE CASCADE,
    CHECK ((kind = 'dossier' AND project_id IS NOT NULL AND evidence_id IS NULL)
        OR (kind = 'evidence' AND evidence_id IS NOT NULL AND project_id IS NULL))
);
CREATE UNIQUE INDEX research_collection_items_unique_ref
    ON public.research_collection_items (collection_id, kind, coalesce(project_id::text, evidence_id));

ALTER TABLE public.research_collections ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.research_collection_items ENABLE ROW LEVEL SECURITY;
-- Same posture as the editorial tables: only the backend (service_role) touches them.
REVOKE ALL ON public.research_collections, public.research_collection_items
    FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.research_collections,
    public.research_collection_items TO service_role;

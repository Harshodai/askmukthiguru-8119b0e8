-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP FUNCTION IF EXISTS public.resolve_organization_access(uuid, uuid);
--   DROP TABLE IF EXISTS public.organization_memberships;
--   DROP TABLE IF EXISTS public.organizations;   -- fails while later tables (research_collections,
--   facilitator_followups, ...) reference it: drop those first (their own REVERT blocks).
--   Organization and membership rows are lost.

-- Additive foundation only: no existing tenant or personal data is reassigned.
CREATE TABLE public.organizations (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id text GENERATED ALWAYS AS ('org_' || id::text) STORED UNIQUE,
    name text NOT NULL CHECK (btrim(name) <> ''),
    active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE public.organization_memberships (
    organization_id uuid NOT NULL REFERENCES public.organizations(id),
    user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    active boolean NOT NULL DEFAULT true,
    permissions text[] NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (organization_id, user_id),
    CHECK (permissions <@ ARRAY['editorial.read', 'editorial.write', 'editorial.approve']::text[]),
    CHECK (array_position(permissions, NULL) IS NULL)
);

ALTER TABLE public.organizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.organization_memberships ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.organizations, public.organization_memberships FROM PUBLIC, anon, authenticated;
GRANT SELECT, INSERT, UPDATE ON public.organizations, public.organization_memberships TO service_role;

-- The API supplies the verified auth identity, never an identity from request input.
CREATE FUNCTION public.resolve_organization_access(p_organization_id uuid, p_user_id uuid)
RETURNS TABLE (tenant_id text, permissions text[])
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = '' AS $$
    SELECT o.tenant_id, m.permissions
    FROM public.organizations AS o
    JOIN public.organization_memberships AS m ON m.organization_id = o.id
    WHERE o.id = p_organization_id AND m.user_id = p_user_id
      AND o.active AND m.active;
$$;
REVOKE ALL ON FUNCTION public.resolve_organization_access(uuid, uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.resolve_organization_access(uuid, uuid) TO service_role;

-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP FUNCTION IF EXISTS public.list_user_organizations(uuid);

-- Identity is supplied only by the authenticated API through its service role.
CREATE FUNCTION public.list_user_organizations(p_user_id uuid)
RETURNS TABLE (organizations jsonb)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = '' AS $$
    SELECT coalesce(jsonb_agg(jsonb_build_object(
        'id', memberships.id, 'name', memberships.name, 'permissions', memberships.permissions
    ) ORDER BY memberships.name, memberships.id), '[]'::jsonb)
    FROM (
        SELECT o.id, o.name, m.permissions
        FROM public.organizations o
        JOIN public.organization_memberships m ON m.organization_id = o.id
        WHERE m.user_id = p_user_id AND m.active AND o.active
        ORDER BY o.name, o.id
        LIMIT 501
    ) memberships;
$$;
REVOKE ALL ON FUNCTION public.list_user_organizations(uuid) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.list_user_organizations(uuid) TO service_role;

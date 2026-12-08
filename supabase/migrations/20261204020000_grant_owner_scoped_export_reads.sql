-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP FUNCTION IF EXISTS public.export_own_account_roles();
--   REVOKE SELECT ON public.profiles, public.canonical_memories FROM authenticated;
--   Check first that no earlier migration or RLS-backed client path granted that SELECT; revoking it
--   would break owner reads.

-- The account export uses the caller's authenticated role. These tables
-- already have SELECT policies tied to auth.uid(). Supply missing read grants
-- without granting anonymous access or changing any write privileges.
GRANT SELECT ON public.profiles, public.canonical_memories TO authenticated;

-- Legacy user_roles policies also permit administrator reads. Keep their
-- existing table privileges and expose only the caller's roles for export.
CREATE FUNCTION public.export_own_account_roles()
RETURNS TABLE (role public.app_role)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
  SELECT account_role.role
  FROM public.user_roles AS account_role
  WHERE account_role.user_id = (SELECT auth.uid())
  ORDER BY account_role.role;
$$;

REVOKE ALL ON FUNCTION public.export_own_account_roles() FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.export_own_account_roles() TO authenticated;

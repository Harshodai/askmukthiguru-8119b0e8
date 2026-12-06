-- Why: the backend's erasure receipt / consent rows have an FK to auth.users, but the real
-- user lives in the throwaway Supabase Auth, not this disposable DB. PostgREST does not
-- expose the auth schema, so a SECURITY DEFINER helper (service_role only) mirrors the id.
-- Triggers, FKs and RLS stay real. Same shape as learning_path_bootstrap.sql.
CREATE FUNCTION public.fixture_mirror_auth_user(p_id uuid) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = auth, pg_temp AS $$
    INSERT INTO auth.users(id) VALUES (p_id) ON CONFLICT (id) DO NOTHING;
$$;
REVOKE ALL ON FUNCTION public.fixture_mirror_auth_user(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fixture_mirror_auth_user(uuid) TO service_role;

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

-- Why: the journey must prove the REAL backend purge empties the backend's own Postgres
-- memory tables, so it needs rows there for the test user. service_role on these legacy
-- tables only holds SELECT/DELETE (evidence_fixture_bootstrap.sql), so a SECURITY DEFINER
-- seeder (service_role execute only) inserts them; the purge deletes through PostgREST.
CREATE FUNCTION public.fixture_seed_backend_memory(p_id uuid) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
    -- The consent trigger refuses memory rows without an active grant, exactly as in production.
    INSERT INTO public.memory_consent_receipts(user_id, tenant_id, consent_version, granted, source)
    VALUES (p_id, 'oneness', 'memory-v1', true, 'user_explicit');
    INSERT INTO public.guru_memories(user_id, tenant_id, content, source)
    VALUES (p_id, 'oneness', 'fixture private episodic memory', 'fixture');
    INSERT INTO public.guru_core_memory(user_id, tenant_id) VALUES (p_id, 'oneness');
$$;
REVOKE ALL ON FUNCTION public.fixture_seed_backend_memory(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fixture_seed_backend_memory(uuid) TO service_role;

\i /workspace/backend/tests/integration/evidence_fixture_bootstrap.sql
\i /migrations/20261204010000_learning_path_reviews.sql
\i /migrations/20261204060000_learning_path_progress.sql
\i /migrations/20261204100000_restore_serving_fence.sql
\i /migrations/20261205210000_restore_fence_mirror_receipts.sql

INSERT INTO auth.users(id) VALUES
    ('aa000000-0000-4000-8000-000000000001'),
    ('aa000000-0000-4000-8000-000000000002'),
    ('aa000000-0000-4000-8000-000000000003'),
    ('aa000000-0000-4000-8000-000000000004')
ON CONFLICT (id) DO NOTHING;

-- Why: memory_consent_receipts.user_id has a FK to auth.users, but the real
-- user is created in local Supabase Auth, not this disposable DB. PostgREST does
-- not expose the auth schema, so a SECURITY DEFINER helper (service_role only)
-- mirrors the id. The consent trigger, FKs and RLS stay fully real.
CREATE FUNCTION public.fixture_mirror_auth_user(p_id uuid) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = auth, pg_temp AS $$
    INSERT INTO auth.users(id) VALUES (p_id) ON CONFLICT (id) DO NOTHING;
$$;
REVOKE ALL ON FUNCTION public.fixture_mirror_auth_user(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.fixture_mirror_auth_user(uuid) TO service_role;

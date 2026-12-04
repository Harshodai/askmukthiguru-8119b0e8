-- The account export uses the caller's authenticated role. These tables
-- already have SELECT policies tied to auth.uid(). Supply missing read grants
-- without granting anonymous access or changing any write privileges.
GRANT SELECT ON public.profiles, public.user_roles, public.canonical_memories TO authenticated;

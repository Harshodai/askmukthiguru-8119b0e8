CREATE ROLE anon;
CREATE ROLE authenticated;
CREATE ROLE service_role BYPASSRLS;
CREATE SCHEMA auth;
CREATE TABLE auth.users (id uuid PRIMARY KEY);
GRANT USAGE ON SCHEMA auth TO service_role;
GRANT SELECT, INSERT ON auth.users TO service_role;
\i /migrations/20261204030000_organization_membership_foundation.sql
\i /migrations/20261204040000_organization_discovery.sql
CREATE TABLE public.fixture_admins (user_id uuid PRIMARY KEY);
GRANT SELECT, INSERT ON public.fixture_admins TO service_role;
CREATE TABLE public.editorial_projects (
 id uuid PRIMARY KEY, title text, topic text, objective text, target_format text,
 status text, assigned_editor_id uuid, approved_by uuid, approved_at timestamptz,
 updated_at timestamptz, snapshot jsonb NOT NULL
);
CREATE TABLE public.editorial_audit_log (
 id bigserial PRIMARY KEY, project_id uuid NOT NULL REFERENCES public.editorial_projects(id),
 actor_id text, event text NOT NULL, from_state text, to_state text,
 detail jsonb NOT NULL DEFAULT '{}'::jsonb, created_at timestamptz NOT NULL DEFAULT now()
);
\i /migrations/20261126140000_editorial_atomic_commit.sql
CREATE FUNCTION public.fixture_seed_organization(p_user uuid, p_can_write boolean) RETURNS void LANGUAGE plpgsql AS $$
DECLARE a uuid := 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'; b uuid := 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
BEGIN
 INSERT INTO auth.users VALUES(p_user) ON CONFLICT DO NOTHING;
 INSERT INTO public.fixture_admins VALUES(p_user) ON CONFLICT DO NOTHING;
 INSERT INTO public.organizations(id,name) VALUES (a,'Synthetic Team A'), (b,'Synthetic Team B') ON CONFLICT DO NOTHING;
 INSERT INTO public.organization_memberships(organization_id,user_id,permissions) VALUES(a,p_user,CASE WHEN p_can_write THEN ARRAY['editorial.read','editorial.write'] ELSE ARRAY['editorial.read'] END) ON CONFLICT (organization_id,user_id) DO UPDATE SET permissions=EXCLUDED.permissions, active=true;
 INSERT INTO public.editorial_projects(id,tenant_id,snapshot) VALUES
 ('11111111-1111-4111-8111-111111111111','org_'||a::text,jsonb_build_object('project_id','11111111-1111-4111-8111-111111111111','tenant_id','org_'||a::text,'title','Synthetic Team A Project','topic','Fixture','status','idea')),
 ('22222222-2222-4222-8222-222222222222','org_'||b::text,jsonb_build_object('project_id','22222222-2222-4222-8222-222222222222','tenant_id','org_'||b::text,'title','Synthetic Team B Project','topic','Fixture','status','idea')) ON CONFLICT DO NOTHING;
END $$;
CREATE FUNCTION public.fixture_revoke_organization(p_user uuid) RETURNS void LANGUAGE sql AS $$
 UPDATE public.organization_memberships SET active=false WHERE user_id=p_user;
$$;
REVOKE ALL ON FUNCTION public.fixture_seed_organization(uuid,boolean), public.fixture_revoke_organization(uuid) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.fixture_seed_organization(uuid,boolean), public.fixture_revoke_organization(uuid) TO service_role;

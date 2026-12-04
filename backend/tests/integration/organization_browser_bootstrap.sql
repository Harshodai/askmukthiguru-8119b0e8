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
CREATE TABLE public.editorial_projects (id uuid PRIMARY KEY, tenant_id text NOT NULL, snapshot jsonb NOT NULL);
GRANT SELECT, INSERT ON public.editorial_projects TO service_role;
CREATE FUNCTION public.fixture_seed_organization(p_user uuid) RETURNS void LANGUAGE plpgsql AS $$
DECLARE a uuid := 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'; b uuid := 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
BEGIN
 INSERT INTO auth.users VALUES(p_user) ON CONFLICT DO NOTHING;
 INSERT INTO public.fixture_admins VALUES(p_user) ON CONFLICT DO NOTHING;
 INSERT INTO public.organizations(id,name) VALUES (a,'Synthetic Team A'), (b,'Synthetic Team B') ON CONFLICT DO NOTHING;
 INSERT INTO public.organization_memberships(organization_id,user_id,permissions) VALUES(a,p_user,ARRAY['editorial.read']) ON CONFLICT DO NOTHING;
 INSERT INTO public.editorial_projects(id,tenant_id,snapshot) VALUES
 ('11111111-1111-4111-8111-111111111111','org_'||a::text,jsonb_build_object('project_id','11111111-1111-4111-8111-111111111111','tenant_id','org_'||a::text,'title','Synthetic Team A Project','topic','Fixture','status','idea')),
 ('22222222-2222-4222-8222-222222222222','org_'||b::text,jsonb_build_object('project_id','22222222-2222-4222-8222-222222222222','tenant_id','org_'||b::text,'title','Synthetic Team B Project','topic','Fixture','status','idea')) ON CONFLICT DO NOTHING;
END $$;
CREATE FUNCTION public.fixture_revoke_organization(p_user uuid) RETURNS void LANGUAGE sql AS $$
 UPDATE public.organization_memberships SET active=false WHERE user_id=p_user;
$$;
REVOKE ALL ON FUNCTION public.fixture_seed_organization(uuid), public.fixture_revoke_organization(uuid) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.fixture_seed_organization(uuid), public.fixture_revoke_organization(uuid) TO service_role;

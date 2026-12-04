\set ON_ERROR_STOP on
-- This fixture is only for a freshly initialized, disposable PostgreSQL cluster.
CREATE ROLE anon NOLOGIN;
CREATE ROLE authenticated NOLOGIN;
-- Supabase's server-side service role bypasses RLS.
CREATE ROLE service_role NOLOGIN BYPASSRLS;
CREATE SCHEMA auth;
CREATE TABLE auth.users (id uuid PRIMARY KEY);
\ir ../../../supabase/migrations/20261204030000_organization_membership_foundation.sql

INSERT INTO auth.users VALUES ('11111111-1111-4111-8111-111111111111'), ('22222222-2222-4222-8222-222222222222');
INSERT INTO public.organizations(id, name) VALUES
 ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'A'), ('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', 'B');
INSERT INTO public.organization_memberships(organization_id,user_id,permissions) VALUES
 ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa','11111111-1111-4111-8111-111111111111',ARRAY['editorial.read']),
 ('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb','22222222-2222-4222-8222-222222222222',ARRAY['editorial.write']);

DO $$
BEGIN
 IF has_table_privilege('authenticated','public.organizations','SELECT')
 OR has_table_privilege('authenticated','public.organization_memberships','SELECT')
 OR has_table_privilege('authenticated','public.organization_memberships','INSERT')
 OR has_table_privilege('anon','public.organization_memberships','SELECT')
 OR has_function_privilege('authenticated','public.resolve_organization_access(uuid,uuid)','EXECUTE')
 OR has_function_privilege('anon','public.resolve_organization_access(uuid,uuid)','EXECUTE') THEN
   RAISE EXCEPTION 'Untrusted role has access';
 END IF;
 IF NOT has_function_privilege('service_role','public.resolve_organization_access(uuid,uuid)','EXECUTE') THEN
   RAISE EXCEPTION 'Service role missing RPC';
 END IF;
 IF NOT (SELECT relrowsecurity FROM pg_class WHERE oid='public.organization_memberships'::regclass) THEN
   RAISE EXCEPTION 'Membership RLS missing';
 END IF;
END $$;
SET ROLE service_role;
DO $$
DECLARE v_tenant text; v_permissions text[];
BEGIN
 SELECT tenant_id, permissions INTO STRICT v_tenant, v_permissions FROM public.resolve_organization_access(
 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa','11111111-1111-4111-8111-111111111111');
 IF v_tenant <> 'org_aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa' OR v_permissions <> ARRAY['editorial.read'] THEN
   RAISE EXCEPTION 'Incorrect access result';
 END IF;
 IF EXISTS (SELECT 1 FROM public.resolve_organization_access('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb','11111111-1111-4111-8111-111111111111')) THEN
   RAISE EXCEPTION 'Cross-organization membership granted';
 END IF;
END $$;
RESET ROLE;
UPDATE public.organization_memberships SET active=false WHERE user_id='11111111-1111-4111-8111-111111111111';
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM public.resolve_organization_access('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa','11111111-1111-4111-8111-111111111111')) THEN
   RAISE EXCEPTION 'Revoked membership remained active';
 END IF;
END $$;
DELETE FROM auth.users WHERE id='11111111-1111-4111-8111-111111111111';
DO $$ BEGIN
 IF EXISTS (SELECT 1 FROM public.organization_memberships WHERE user_id='11111111-1111-4111-8111-111111111111') THEN
   RAISE EXCEPTION 'Account deletion did not cascade';
 END IF;
 IF NOT EXISTS (SELECT 1 FROM public.organization_memberships WHERE user_id='22222222-2222-4222-8222-222222222222') THEN
   RAISE EXCEPTION 'Account deletion removed another user membership';
 END IF;
END $$;
\ir ../../../supabase/migrations/20261204040000_organization_discovery.sql
INSERT INTO auth.users VALUES ('33333333-3333-4333-8333-333333333333');
INSERT INTO public.organization_memberships(organization_id,user_id,permissions,active) VALUES
 ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa','22222222-2222-4222-8222-222222222222',ARRAY['editorial.read'],false),
 ('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa','33333333-3333-4333-8333-333333333333',ARRAY['editorial.read'],true);
DO $$ BEGIN
 IF has_function_privilege('authenticated','public.list_user_organizations(uuid)','EXECUTE')
 OR has_function_privilege('anon','public.list_user_organizations(uuid)','EXECUTE')
 OR NOT has_function_privilege('service_role','public.list_user_organizations(uuid)','EXECUTE') THEN
   RAISE EXCEPTION 'Discovery function grants incorrect';
 END IF;
END $$;
SET ROLE service_role;
DO $$ DECLARE orgs jsonb; BEGIN
 SELECT organizations INTO STRICT orgs FROM public.list_user_organizations('22222222-2222-4222-8222-222222222222');
 IF jsonb_array_length(orgs) <> 1 OR orgs->0->>'id' <> 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
 OR orgs->0->'permissions' <> '["editorial.write"]'::jsonb OR orgs->0 ? 'tenant_id' THEN
   RAISE EXCEPTION 'Discovery exposed wrong memberships or fields: %', orgs;
 END IF;
END $$;
RESET ROLE;
UPDATE public.organizations SET active=false WHERE id='bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
DO $$ DECLARE orgs jsonb; BEGIN
 SELECT organizations INTO STRICT orgs FROM public.list_user_organizations('22222222-2222-4222-8222-222222222222');
 IF orgs <> '[]'::jsonb THEN RAISE EXCEPTION 'Inactive organization visible'; END IF;
END $$;

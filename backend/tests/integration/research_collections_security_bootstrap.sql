-- FIXTURE: minimal stand-ins for what migration 20261204090000 depends on.
-- Supabase roles, plus only the `id` column of the two parent tables the
-- migration references. The real tables have more columns; none matter here.
CREATE ROLE anon NOLOGIN;
CREATE ROLE authenticated NOLOGIN;
CREATE ROLE service_role NOLOGIN BYPASSRLS;
-- Holds no grants of its own: it can only act through PUBLIC, which is how we
-- test that PUBLIC has no access.
CREATE ROLE plain_user NOLOGIN;

GRANT USAGE ON SCHEMA public TO anon, authenticated, service_role, plain_user;
-- Supabase gives these roles table privileges by default; reproduce that so the
-- migration's REVOKE is what is actually being tested.
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO anon, authenticated, service_role, PUBLIC;

CREATE TABLE public.organizations (id uuid PRIMARY KEY DEFAULT gen_random_uuid());
-- tenant_id mirrors the real column (20261126140000) so the migration's
-- composite (project_id, tenant_id) FK can be exercised.
CREATE TABLE public.editorial_projects (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text);

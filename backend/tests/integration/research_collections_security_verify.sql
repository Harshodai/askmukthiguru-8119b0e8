-- Verifies privileges, RLS posture and constraints of research_collections /
-- research_collection_items after migration 20261204090000. Any failure raises,
-- which makes psql (ON_ERROR_STOP) exit non-zero.

-- Runs one statement as a role and requires a specific SQLSTATE. Dynamic SQL
-- executes as the switched role, so this tests real privileges, not catalog reads.
CREATE FUNCTION public.expect_sqlstate(r text, stmt text, expected text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  EXECUTE format('SET LOCAL ROLE %I', r);
  BEGIN
    EXECUTE stmt;
  EXCEPTION WHEN OTHERS THEN
    RESET ROLE;
    IF SQLSTATE = expected THEN RETURN; END IF;
    RAISE EXCEPTION 'as %: expected % got % (%): %', r, expected, SQLSTATE, SQLERRM, stmt;
  END;
  RESET ROLE;
  RAISE EXCEPTION 'as %: statement unexpectedly succeeded: %', r, stmt;
END $$;

-- Seed as superuser: two organizations and one editorial project.
INSERT INTO public.organizations (id) VALUES
  ('aaaaaaaa-0000-4000-8000-00000000000a'), ('bbbbbbbb-0000-4000-8000-00000000000b');
INSERT INTO public.editorial_projects (id, tenant_id) VALUES
  ('cccccccc-0000-4000-8000-00000000000c', 'personal_1'),
  -- Owned by a different tenant: used to prove the composite project FK.
  ('dddddddd-0000-4000-8000-00000000000d', 'personal_2');

-- 1. anon, authenticated and PUBLIC (via plain_user) are denied every operation on both tables.
DO $$
DECLARE
  r text; stmt text;
  stmts text[] := ARRAY[
    'SELECT 1 FROM public.research_collections',
    $q$INSERT INTO public.research_collections (tenant_id, name, created_by) VALUES ('t', 'n', 'u')$q$,
    $q$UPDATE public.research_collections SET name = 'x'$q$,
    'DELETE FROM public.research_collections',
    'SELECT 1 FROM public.research_collection_items',
    $q$INSERT INTO public.research_collection_items (collection_id, tenant_id, kind, evidence_id, added_by)
       VALUES (gen_random_uuid(), 't', 'evidence', 'e', 'u')$q$,
    $q$UPDATE public.research_collection_items SET added_by = 'x'$q$,
    'DELETE FROM public.research_collection_items'];
BEGIN
  FOREACH r IN ARRAY ARRAY['anon', 'authenticated', 'plain_user'] LOOP
    FOREACH stmt IN ARRAY stmts LOOP
      PERFORM public.expect_sqlstate(r, stmt, '42501');
    END LOOP;
  END LOOP;
  -- Belt and braces on the catalog: no grant row for PUBLIC (grantee 0) or the API roles.
  IF EXISTS (
    SELECT 1 FROM pg_class c, aclexplode(c.relacl) a
    WHERE c.oid IN ('public.research_collections'::regclass, 'public.research_collection_items'::regclass)
      AND (a.grantee = 0 OR a.grantee IN ('anon'::regrole, 'authenticated'::regrole))
  ) THEN
    RAISE EXCEPTION 'PUBLIC/anon/authenticated still hold a grant on a research table';
  END IF;
  IF NOT (SELECT bool_and(relrowsecurity) FROM pg_class
          WHERE oid IN ('public.research_collections'::regclass, 'public.research_collection_items'::regclass)) THEN
    RAISE EXCEPTION 'RLS is not enabled on both research tables';
  END IF;
END $$;

-- 2. service_role full CRUD on both tables (personal tenant, organization tenant, both item kinds).
SET ROLE service_role;
INSERT INTO public.research_collections (id, tenant_id, name, created_by)
  VALUES ('11111111-0000-4000-8000-000000000001', 'personal_1', 'mine', 'u1');
INSERT INTO public.research_collections (id, tenant_id, organization_id, name, created_by)
  VALUES ('22222222-0000-4000-8000-000000000002', 'org_aaaaaaaa-0000-4000-8000-00000000000a',
          'aaaaaaaa-0000-4000-8000-00000000000a', 'org coll', 'u1');
INSERT INTO public.research_collection_items (collection_id, tenant_id, kind, project_id, added_by)
  VALUES ('11111111-0000-4000-8000-000000000001', 'personal_1', 'dossier',
          'cccccccc-0000-4000-8000-00000000000c', 'u1');
INSERT INTO public.research_collection_items (collection_id, tenant_id, kind, evidence_id, added_by)
  VALUES ('22222222-0000-4000-8000-000000000002', 'org_aaaaaaaa-0000-4000-8000-00000000000a',
          'evidence', 'ev-1', 'u1');
UPDATE public.research_collections SET name = 'renamed' WHERE id = '11111111-0000-4000-8000-000000000001';
UPDATE public.research_collection_items SET added_by = 'u2' WHERE evidence_id = 'ev-1';
DO $$
BEGIN
  IF (SELECT count(*) FROM public.research_collections WHERE name IN ('renamed', 'org coll')) <> 2
     OR (SELECT count(*) FROM public.research_collection_items WHERE added_by IN ('u1', 'u2')) <> 2 THEN
    RAISE EXCEPTION 'service_role could not read back its writes';
  END IF;
END $$;
DELETE FROM public.research_collection_items;
DELETE FROM public.research_collections;
RESET ROLE;

-- 3. Constraints hold even for service_role (which bypasses RLS), so a backend bug cannot cross tenants.
INSERT INTO public.research_collections (id, tenant_id, organization_id, name, created_by)
  VALUES ('33333333-0000-4000-8000-000000000003', 'org_aaaaaaaa-0000-4000-8000-00000000000a',
          'aaaaaaaa-0000-4000-8000-00000000000a', 'tenant A coll', 'u1'),
         ('44444444-0000-4000-8000-000000000004', 'org_bbbbbbbb-0000-4000-8000-00000000000b',
          'bbbbbbbb-0000-4000-8000-00000000000b', 'tenant B coll', 'u1');
SELECT public.expect_sqlstate('service_role',
  $q$INSERT INTO public.research_collections (tenant_id, organization_id, name, created_by)
     VALUES ('org_bbbbbbbb-0000-4000-8000-00000000000b', 'aaaaaaaa-0000-4000-8000-00000000000a', 'x', 'u')$q$,
  '23514');  -- organization_id does not match the org_<uuid> tenant
SELECT public.expect_sqlstate('service_role',
  $q$INSERT INTO public.research_collections (tenant_id, name, created_by) VALUES ('org_forged', 'x', 'u')$q$,
  '23514');  -- org-looking tenant without an organization
SELECT public.expect_sqlstate('service_role',
  $q$INSERT INTO public.research_collections (tenant_id, organization_id, name, created_by)
     VALUES ('personal_1', 'aaaaaaaa-0000-4000-8000-00000000000a', 'x', 'u')$q$,
  '23514');  -- organization set on a non-org tenant
-- Composite FK: an item for tenant B cannot reference tenant A's collection.
SELECT public.expect_sqlstate('service_role',
  $q$INSERT INTO public.research_collection_items (collection_id, tenant_id, kind, evidence_id, added_by)
     VALUES ('33333333-0000-4000-8000-000000000003', 'org_bbbbbbbb-0000-4000-8000-00000000000b', 'evidence', 'e', 'u')$q$,
  '23503');
-- Kind/reference CHECK: a dossier item needs a project.
SELECT public.expect_sqlstate('service_role',
  $q$INSERT INTO public.research_collection_items (collection_id, tenant_id, kind, evidence_id, added_by)
     VALUES ('33333333-0000-4000-8000-000000000003', 'org_aaaaaaaa-0000-4000-8000-00000000000a', 'dossier', 'e', 'u')$q$,
  '23514');

-- Review 2026-12-04: a dossier item must not reference another tenant's project.
SET ROLE service_role;
-- Own collection: the CRUD section above deletes every collection, and a
-- missing parent collection would also raise 23503 (a false pass).
INSERT INTO public.research_collections (id, tenant_id, name, created_by)
  VALUES ('55555555-0000-4000-8000-000000000005', 'personal_1', 'fk probe', 'u1');
-- Positive control: the same tenant's project is accepted.
INSERT INTO public.research_collection_items (collection_id, tenant_id, kind, project_id, added_by)
  VALUES ('55555555-0000-4000-8000-000000000005', 'personal_1', 'dossier',
          'cccccccc-0000-4000-8000-00000000000c', 'u1');
DO $$
BEGIN
  BEGIN
    INSERT INTO public.research_collection_items (collection_id, tenant_id, kind, project_id, added_by)
      VALUES ('55555555-0000-4000-8000-000000000005', 'personal_1', 'dossier',
              'dddddddd-0000-4000-8000-00000000000d', 'u1');
    RAISE EXCEPTION 'FAIL: cross-tenant project reference was accepted';
  EXCEPTION WHEN foreign_key_violation THEN
    RAISE NOTICE 'ok: cross-tenant project reference rejected (23503)';
  END;
END $$;
RESET ROLE;

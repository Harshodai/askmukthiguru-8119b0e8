-- Drill: X1 (learning_path_progress erasure) and X2 (facilitator follow-up erasure).
-- Any failed assertion raises, so psql (ON_ERROR_STOP) exits non-zero. All rows are synthetic.
CREATE FUNCTION pg_temp.assert_eq(label text, got bigint, want bigint) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  IF got IS DISTINCT FROM want THEN
    RAISE EXCEPTION '% : got %, want %', label, got, want;
  END IF;
END $$;

INSERT INTO auth.users(id) VALUES
  ('bb000000-0000-4000-8000-000000000001'), ('bb000000-0000-4000-8000-000000000002');
INSERT INTO public.memory_consent_receipts(id, user_id, tenant_id, consent_version, granted)
VALUES ('cc000000-0000-4000-8000-000000000001','bb000000-0000-4000-8000-000000000001','default','memory-v1',true),
       ('cc000000-0000-4000-8000-000000000002','bb000000-0000-4000-8000-000000000002','default','memory-v1',true);
INSERT INTO public.learning_path_revisions(revision_id, tenant_id, corpus_id, title, evidence_ids, prerequisites, author_id)
VALUES ('dd000000-0000-4000-8000-000000000001','default','c','t','["e1"]','[]','bb000000-0000-4000-8000-000000000002');
INSERT INTO public.learning_path_progress(tenant_id, user_id, revision_id, evidence_id, event_type, consent_receipt_id)
VALUES ('default','bb000000-0000-4000-8000-000000000001','dd000000-0000-4000-8000-000000000001','e1','completed','cc000000-0000-4000-8000-000000000001'),
       ('default','bb000000-0000-4000-8000-000000000002','dd000000-0000-4000-8000-000000000001','e1','completed','cc000000-0000-4000-8000-000000000002');
SELECT pg_temp.assert_eq('progress seeded', (SELECT count(*) FROM public.learning_path_progress), 2);

-- X1a: the erasure handler's own statement (service_role DELETE by user_id) is permitted and is
-- not blocked by the insert-only consent trigger.
SET ROLE service_role;
DELETE FROM public.learning_path_progress WHERE user_id = 'bb000000-0000-4000-8000-000000000001';
RESET ROLE;
SELECT pg_temp.assert_eq('user1 progress erased by handler delete',
  (SELECT count(*) FROM public.learning_path_progress WHERE user_id='bb000000-0000-4000-8000-000000000001'), 0);
SELECT pg_temp.assert_eq('user2 progress untouched',
  (SELECT count(*) FROM public.learning_path_progress WHERE user_id='bb000000-0000-4000-8000-000000000002'), 1);

-- X1b: deleting the auth user (GoTrue's step) cascades progress + receipt and is not blocked.
DELETE FROM auth.users WHERE id = 'bb000000-0000-4000-8000-000000000002';
SELECT pg_temp.assert_eq('user2 progress cascaded on auth delete',
  (SELECT count(*) FROM public.learning_path_progress), 0);
SELECT pg_temp.assert_eq('user2 consent receipt cascaded',
  (SELECT count(*) FROM public.memory_consent_receipts WHERE user_id='bb000000-0000-4000-8000-000000000002'), 0);

-- X2 seed: follow-ups across two orgs.
INSERT INTO public.organizations(id, name) VALUES
  ('ee000000-0000-4000-8000-00000000000a','Org A'), ('ee000000-0000-4000-8000-00000000000b','Org B');
INSERT INTO public.editorial_projects(id, tenant_id, title, topic, snapshot) VALUES
  ('ff000000-0000-4000-8000-000000000001','org_ee000000-0000-4000-8000-00000000000a','p01','t','{}'),
  ('ff000000-0000-4000-8000-000000000002','org_ee000000-0000-4000-8000-00000000000a','p02','t','{}'),
  ('ff000000-0000-4000-8000-000000000003','org_ee000000-0000-4000-8000-00000000000b','p03','t','{}');
INSERT INTO public.facilitator_followups(tenant_id, organization_id, project_id, session_id, action, created_by) VALUES
  ('org_ee000000-0000-4000-8000-00000000000a','ee000000-0000-4000-8000-00000000000a','ff000000-0000-4000-8000-000000000001','s1','a1','actor-1'),
  ('org_ee000000-0000-4000-8000-00000000000a','ee000000-0000-4000-8000-00000000000a','ff000000-0000-4000-8000-000000000002','s1','a2','actor-2'),
  ('org_ee000000-0000-4000-8000-00000000000b','ee000000-0000-4000-8000-00000000000b','ff000000-0000-4000-8000-000000000003','s1','b1','actor-1');
SELECT pg_temp.assert_eq('followups seeded', (SELECT count(*) FROM public.facilitator_followups), 3);

DO $$ BEGIN
  INSERT INTO public.facilitator_followups(tenant_id, organization_id, project_id, session_id, action, created_by)
  VALUES ('org_ee000000-0000-4000-8000-00000000000b','ee000000-0000-4000-8000-00000000000b','ff000000-0000-4000-8000-000000000001','s1','x','actor-1');
  RAISE EXCEPTION 'cross-tenant follow-up was accepted';
EXCEPTION WHEN foreign_key_violation THEN NULL; END $$;

-- X2a: erase-by-actor (service_role, all tenants) removes only that actor's rows.
SET ROLE service_role;
DELETE FROM public.facilitator_followups WHERE created_by = 'actor-1';
RESET ROLE;
SELECT pg_temp.assert_eq('actor-1 follow-ups erased', (SELECT count(*) FROM public.facilitator_followups WHERE created_by='actor-1'), 0);
SELECT pg_temp.assert_eq('actor-2 follow-up kept', (SELECT count(*) FROM public.facilitator_followups), 1);

-- X2b: project deletion cascades.
DELETE FROM public.editorial_projects WHERE id = 'ff000000-0000-4000-8000-000000000002';
SELECT pg_temp.assert_eq('project delete cascades follow-ups', (SELECT count(*) FROM public.facilitator_followups), 0);

-- X2c: organization deletion cascades (new migration) and is not blocked.
INSERT INTO public.facilitator_followups(tenant_id, organization_id, project_id, session_id, action, created_by)
VALUES ('org_ee000000-0000-4000-8000-00000000000b','ee000000-0000-4000-8000-00000000000b','ff000000-0000-4000-8000-000000000003','s1','b2','actor-3');
DELETE FROM public.organizations WHERE id = 'ee000000-0000-4000-8000-00000000000b';
SELECT pg_temp.assert_eq('org delete cascades follow-ups', (SELECT count(*) FROM public.facilitator_followups), 0);

-- X2d: privilege posture unchanged: authenticated cannot read follow-ups.
DO $$ BEGIN
  SET LOCAL ROLE authenticated;
  PERFORM 1 FROM public.facilitator_followups;
  RESET ROLE;
  RAISE EXCEPTION 'authenticated could read facilitator_followups';
EXCEPTION WHEN insufficient_privilege THEN RESET ROLE; END $$;

-- Disposable PostgreSQL regression for the account-erasure/assistant INSERT
-- window. Run against a disposable Supabase database after all migrations:
--   psql "$DISPOSABLE_SUPABASE_DB_URL" -v ON_ERROR_STOP=1 \
--     -f supabase/tests/account_erasure_assistant_race.sql
-- The enclosing transaction rolls back all Auth and assistant fixtures.

BEGIN;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_constraint AS c
        WHERE c.conrelid = 'public.assistants'::regclass
          AND c.conname = 'assistants_created_by_fkey'
          AND c.confdeltype = 'c'
    ) THEN
        RAISE EXCEPTION 'assistant ownership FK must cascade on Auth deletion';
    END IF;
END;
$$;

INSERT INTO auth.users (
    id, aud, role, email, encrypted_password, email_confirmed_at,
    raw_app_meta_data, raw_user_meta_data, created_at, updated_at
) VALUES
    ('a1000000-0000-4000-8000-000000000001', 'authenticated', 'authenticated',
     'assistant-erasure-owner@example.invalid', '', now(), '{}'::jsonb, '{}'::jsonb, now(), now()),
    ('a1000000-0000-4000-8000-000000000002', 'authenticated', 'authenticated',
     'assistant-erasure-other@example.invalid', '', now(), '{}'::jsonb, '{}'::jsonb, now(), now());

-- Authenticated INSERTs exercise the existing assistants_insert_own RLS policy.
SET LOCAL ROLE authenticated;
SELECT set_config('request.jwt.claim.sub', 'a1000000-0000-4000-8000-000000000001', true);
INSERT INTO public.assistants (slug, name, visibility, created_by)
VALUES ('erasure-before-cleanup-a10000000001', 'Owned before cleanup', 'private', auth.uid());

SELECT set_config('request.jwt.claim.sub', 'a1000000-0000-4000-8000-000000000002', true);
INSERT INTO public.assistants (slug, name, visibility, created_by)
VALUES ('erasure-other-owner-a10000000002', 'Other account assistant', 'private', auth.uid());
RESET ROLE;

-- A NULL-created_by row represents curated/shared content and must survive.
INSERT INTO public.assistants (slug, name, visibility, created_by)
VALUES ('erasure-curated-null-owner-a10000000003', 'Curated assistant', 'public', NULL);

-- Mirror the Edge Function's successful pre-delete cleanup, then write another
-- user-owned assistant in the exact gap before auth.admin.deleteUser().
DELETE FROM public.assistant_access
WHERE user_id = 'a1000000-0000-4000-8000-000000000001';
DELETE FROM public.assistants
WHERE created_by = 'a1000000-0000-4000-8000-000000000001';

SET LOCAL ROLE authenticated;
SELECT set_config('request.jwt.claim.sub', 'a1000000-0000-4000-8000-000000000001', true);
INSERT INTO public.assistants (slug, name, visibility, created_by)
VALUES ('erasure-in-race-window-a10000000001', 'Late owned assistant', 'private', auth.uid());
RESET ROLE;

-- The user's grant to another owner's assistant remains FK-cascade owned by
-- Auth deletion, even if created after the Edge Function's grant cleanup.
INSERT INTO public.assistant_access (user_id, assistant_id, granted_via)
SELECT
    'a1000000-0000-4000-8000-000000000001',
    a.id,
    'disposable-erasure-regression'
FROM public.assistants AS a
WHERE a.slug = 'erasure-other-owner-a10000000002';

-- An aborted Auth transaction must leave the late rows available for a retry.
SAVEPOINT auth_delete_attempt;
DELETE FROM auth.users
WHERE id = 'a1000000-0000-4000-8000-000000000001';
ROLLBACK TO SAVEPOINT auth_delete_attempt;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.assistants
        WHERE slug = 'erasure-in-race-window-a10000000001'
          AND created_by = 'a1000000-0000-4000-8000-000000000001'
    ) OR NOT EXISTS (
        SELECT 1 FROM public.assistant_access
        WHERE user_id = 'a1000000-0000-4000-8000-000000000001'
    ) THEN
        RAISE EXCEPTION 'a rolled back Auth deletion removed late assistant data';
    END IF;
END;
$$;

DELETE FROM auth.users
WHERE id = 'a1000000-0000-4000-8000-000000000001';

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.assistants
        WHERE slug IN (
            'erasure-before-cleanup-a10000000001',
            'erasure-in-race-window-a10000000001'
        )
    ) THEN
        RAISE EXCEPTION 'owned assistant content survived Auth deletion';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.assistants
        WHERE slug = 'erasure-other-owner-a10000000002'
          AND created_by = 'a1000000-0000-4000-8000-000000000002'
    ) THEN
        RAISE EXCEPTION 'another account assistant was removed or changed';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM public.assistants
        WHERE slug = 'erasure-curated-null-owner-a10000000003'
          AND created_by IS NULL
    ) THEN
        RAISE EXCEPTION 'curated NULL-owner assistant was removed or changed';
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.assistant_access
        WHERE user_id = 'a1000000-0000-4000-8000-000000000001'
    ) THEN
        RAISE EXCEPTION 'deleted user''s assistant grants survived';
    END IF;

    IF EXISTS (
        SELECT 1 FROM auth.users
        WHERE id = 'a1000000-0000-4000-8000-000000000001'
    ) OR NOT EXISTS (
        SELECT 1 FROM auth.users
        WHERE id = 'a1000000-0000-4000-8000-000000000002'
    ) THEN
        RAISE EXCEPTION 'Auth deletion affected the wrong identity';
    END IF;
END;
$$;

ROLLBACK;

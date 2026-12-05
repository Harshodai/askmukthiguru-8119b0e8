-- Minimal disposable Supabase-shaped schema for the assistant erasure migration.
-- This is only loaded by run_account_erasure_assistant_race.sh into a fresh
-- Postgres container with tmpfs storage and no host port.
CREATE ROLE authenticated NOLOGIN;
CREATE ROLE anon NOLOGIN;

CREATE SCHEMA auth;
CREATE TABLE auth.users (
    id uuid PRIMARY KEY,
    aud text NOT NULL,
    role text NOT NULL,
    email text UNIQUE,
    encrypted_password text NOT NULL DEFAULT '',
    email_confirmed_at timestamptz,
    raw_app_meta_data jsonb NOT NULL DEFAULT '{}'::jsonb,
    raw_user_meta_data jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE FUNCTION auth.uid() RETURNS uuid
    LANGUAGE sql STABLE
    AS $$ SELECT nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;
GRANT USAGE ON SCHEMA auth TO authenticated;
GRANT EXECUTE ON FUNCTION auth.uid() TO authenticated;

CREATE TYPE public.assistant_visibility AS ENUM ('public', 'link', 'private');
CREATE TABLE public.assistants (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug text NOT NULL UNIQUE,
    name text NOT NULL,
    visibility public.assistant_visibility NOT NULL DEFAULT 'public',
    created_by uuid CONSTRAINT assistants_created_by_fkey
        REFERENCES auth.users(id) ON DELETE SET NULL
);
CREATE TABLE public.assistant_access (
    user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    assistant_id uuid NOT NULL REFERENCES public.assistants(id) ON DELETE CASCADE,
    granted_via text NOT NULL DEFAULT 'invite',
    PRIMARY KEY (user_id, assistant_id)
);
ALTER TABLE public.assistants ENABLE ROW LEVEL SECURITY;
GRANT INSERT, SELECT ON public.assistants TO authenticated;
CREATE POLICY assistants_insert_own ON public.assistants
    FOR INSERT TO authenticated WITH CHECK (created_by = auth.uid());

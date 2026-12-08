-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP POLICY IF EXISTS restore_fence_profiles_read ON public.profiles;  (same for user_profiles,
--   conversations, chat_messages, message_citations: policy restore_fence_<table>_read)
--   DROP FUNCTION IF EXISTS public.personal_data_serving_allowed();  -- only after every later
--   policy and match_user_memories no longer call it.
--   RLS ENABLE statements are idempotent safety and are not undone.

-- Prevent a restored database from exposing personal rows before erasure replay.
-- §26.5.6: API dependencies protect backend routes, but authenticated clients
-- can query these tables directly through PostgREST. A RESTRICTIVE SELECT policy
-- composes with (and cannot be bypassed by) the existing owner/admin policies.
-- Writes and erasure DELETE paths are deliberately unchanged.
BEGIN;

CREATE OR REPLACE FUNCTION public.personal_data_serving_allowed()
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT COALESCE(
        (SELECT f.state = 'clear'
         FROM public.restore_serving_fence AS f
         WHERE f.singleton = true),
        false
    );
$$;

REVOKE ALL ON FUNCTION public.personal_data_serving_allowed() FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.personal_data_serving_allowed() TO authenticated, service_role;

-- Keep RLS enabled even if a prior/manual schema change disabled it. Do not
-- FORCE RLS: service_role is the backend erasure/recovery principal and has
-- BYPASSRLS in Supabase.
ALTER TABLE public.profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.user_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.conversations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.chat_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.message_citations ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS restore_fence_profiles_read ON public.profiles;
CREATE POLICY restore_fence_profiles_read ON public.profiles
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

DROP POLICY IF EXISTS restore_fence_user_profiles_read ON public.user_profiles;
CREATE POLICY restore_fence_user_profiles_read ON public.user_profiles
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

DROP POLICY IF EXISTS restore_fence_conversations_read ON public.conversations;
CREATE POLICY restore_fence_conversations_read ON public.conversations
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

DROP POLICY IF EXISTS restore_fence_chat_messages_read ON public.chat_messages;
CREATE POLICY restore_fence_chat_messages_read ON public.chat_messages
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

DROP POLICY IF EXISTS restore_fence_message_citations_read ON public.message_citations;
CREATE POLICY restore_fence_message_citations_read ON public.message_citations
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

COMMIT;

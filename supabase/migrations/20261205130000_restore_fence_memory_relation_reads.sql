-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP POLICY IF EXISTS restore_fence_<t>_read ON public.<t>; for t in guru_memories,
--   canonical_memories, user_streaks, guru_core_memory, guru_session_summaries, chat_sessions,
--   memory_consent_receipts.

-- Apply the restore fence to other authenticated, owner-scoped memory relations.
-- These tables already have RLS and authenticated SELECT policies. The
-- RESTRICTIVE policy composes with their owner/tenant rules, preserving their
-- row scopes, existing grants, and DELETE permissions.
BEGIN;

DROP POLICY IF EXISTS restore_fence_guru_memories_read ON public.guru_memories;
CREATE POLICY restore_fence_guru_memories_read ON public.guru_memories
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

DROP POLICY IF EXISTS restore_fence_canonical_memories_read ON public.canonical_memories;
CREATE POLICY restore_fence_canonical_memories_read ON public.canonical_memories
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

DROP POLICY IF EXISTS restore_fence_user_streaks_read ON public.user_streaks;
CREATE POLICY restore_fence_user_streaks_read ON public.user_streaks
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

DROP POLICY IF EXISTS restore_fence_guru_core_memory_read ON public.guru_core_memory;
CREATE POLICY restore_fence_guru_core_memory_read ON public.guru_core_memory
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

DROP POLICY IF EXISTS restore_fence_guru_session_summaries_read ON public.guru_session_summaries;
CREATE POLICY restore_fence_guru_session_summaries_read ON public.guru_session_summaries
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

DROP POLICY IF EXISTS restore_fence_chat_sessions_read ON public.chat_sessions;
CREATE POLICY restore_fence_chat_sessions_read ON public.chat_sessions
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

DROP POLICY IF EXISTS restore_fence_memory_consent_receipts_read ON public.memory_consent_receipts;
CREATE POLICY restore_fence_memory_consent_receipts_read ON public.memory_consent_receipts
    AS RESTRICTIVE FOR SELECT TO authenticated
    USING ((SELECT public.personal_data_serving_allowed()));

COMMIT;

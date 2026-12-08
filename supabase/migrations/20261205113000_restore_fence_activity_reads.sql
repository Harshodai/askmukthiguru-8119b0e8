-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP POLICY IF EXISTS restore_fence_activity_read ON public.notes;
--   DROP POLICY IF EXISTS restore_fence_activity_read ON public.meditation_sessions;
--   DROP POLICY IF EXISTS restore_fence_activity_read ON public.user_course_progress;

-- The browser reads these owner-scoped activity tables directly through PostgREST.
BEGIN;

DO $$
DECLARE
    activity_table text;
BEGIN
    FOREACH activity_table IN ARRAY ARRAY['notes', 'meditation_sessions', 'user_course_progress']
    LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', activity_table);
        EXECUTE format('DROP POLICY IF EXISTS restore_fence_activity_read ON public.%I', activity_table);
        EXECUTE format(
            'CREATE POLICY restore_fence_activity_read ON public.%I '
            'AS RESTRICTIVE FOR SELECT TO authenticated '
            'USING ((SELECT public.personal_data_serving_allowed()))',
            activity_table
        );
    END LOOP;
END;
$$;

COMMIT;

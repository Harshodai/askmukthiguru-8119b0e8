-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP TRIGGER IF EXISTS restore_fence_reset_replay_markers ON public.restore_serving_fence;
--   DROP FUNCTION IF EXISTS public.restore_fence_reset_replay_markers();
--   Re-add the weaker restore_marker_verified CHECK from 20261204100000 (drop the IS TRUE one first).
--   Irreversible part: the leading DELETE removed non-verified replay markers; forward-fix only.

-- A verified replay belongs to one restore. Restoring an older snapshot can
-- restore markers too, so a new clear-to-fenced transition discards them.
BEGIN;

DELETE FROM public.restore_replay_markers
WHERE (verification->>'status' = 'completed'
       AND verification->'failures' = '[]'::jsonb) IS NOT TRUE;

ALTER TABLE public.restore_replay_markers
    DROP CONSTRAINT restore_marker_verified,
    ADD CONSTRAINT restore_marker_verified
        CHECK ((verification->>'status' = 'completed'
                AND verification->'failures' = '[]'::jsonb) IS TRUE);

CREATE FUNCTION public.restore_fence_reset_replay_markers()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
BEGIN
    DELETE FROM public.restore_replay_markers;
    RETURN NEW;
END;
$$;

REVOKE ALL ON FUNCTION public.restore_fence_reset_replay_markers()
    FROM PUBLIC, anon, authenticated;

CREATE TRIGGER restore_fence_reset_replay_markers
    AFTER UPDATE ON public.restore_serving_fence
    FOR EACH ROW
    WHEN (OLD.state = 'clear' AND NEW.state = 'fenced')
    EXECUTE FUNCTION public.restore_fence_reset_replay_markers();

COMMIT;

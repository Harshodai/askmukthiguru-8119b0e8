-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP TRIGGER IF EXISTS restore_replay_check_marker_fence ON public.restore_replay_markers;
--   DROP FUNCTION IF EXISTS public.restore_replay_check_marker_fence();
--   Recreate restore_fence_reset_replay_markers trigger with the WHEN (OLD.state = 'clear' AND
--   NEW.state = 'fenced') clause from 20261205140000.
--   Irreversible part: the trailing DELETE emptied restore_replay_markers; forward-fix only.

-- Reject a replay result whose erasure started under an earlier fence.
BEGIN;

CREATE FUNCTION public.restore_replay_check_marker_fence()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    active_fence timestamptz;
BEGIN
    SELECT fenced_at INTO active_fence
    FROM public.restore_serving_fence
    WHERE singleton AND state = 'fenced'
    FOR UPDATE;

    IF active_fence IS NULL OR
       (NEW.verification->>'fenced_at')::timestamptz IS DISTINCT FROM active_fence THEN
        RAISE EXCEPTION 'restore replay: marker does not match the active fence'
            USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$;

REVOKE ALL ON FUNCTION public.restore_replay_check_marker_fence()
    FROM PUBLIC, anon, authenticated;

CREATE TRIGGER restore_replay_check_marker_fence
    BEFORE INSERT ON public.restore_replay_markers
    FOR EACH ROW EXECUTE FUNCTION public.restore_replay_check_marker_fence();

DROP TRIGGER restore_fence_reset_replay_markers ON public.restore_serving_fence;
CREATE TRIGGER restore_fence_reset_replay_markers
    AFTER UPDATE ON public.restore_serving_fence
    FOR EACH ROW
    WHEN (NEW.state = 'fenced' AND
          (OLD.state <> 'fenced' OR OLD.fenced_at IS DISTINCT FROM NEW.fenced_at))
    EXECUTE FUNCTION public.restore_fence_reset_replay_markers();

-- Existing markers did not carry the fence generation.
DELETE FROM public.restore_replay_markers;

COMMIT;

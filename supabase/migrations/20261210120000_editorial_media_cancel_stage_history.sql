-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   Inverse, in order: drop triggers editorial_media_job_events_capture and
--   editorial_media_job_events_append_only; drop functions capture_editorial_media_job_event,
--   reject_editorial_media_job_event_change, cancel_editorial_render, set_editorial_render_stage;
--   export then drop table editorial_media_job_events (it is the only state history);
--   drop column editorial_media_jobs.stage; restore the old state CHECK (requires no job in 'cancelled').

-- Spec 12.3: explicit lifecycle stages, cancellation, and an append-only state history.
-- Why additive: 'state' stays the coarse durable status the claim/finish/retention functions
-- already understand; 'stage' carries the finer Validating..Quality Check lifecycle so none of
-- those functions need redefining.

ALTER TABLE public.editorial_media_jobs
    ADD COLUMN stage text NOT NULL DEFAULT 'approved'
        CHECK (stage IN ('validating', 'approved', 'materializing', 'rendering', 'quality_check'));

ALTER TABLE public.editorial_media_jobs DROP CONSTRAINT editorial_media_jobs_state_check;
ALTER TABLE public.editorial_media_jobs ADD CONSTRAINT editorial_media_jobs_state_check
    CHECK (state IN ('queued', 'rendering', 'completed', 'failed', 'invalidated', 'cancelled'));

-- Worker heartbeat + cancel probe: false means the lease/token is gone (cancelled, expired or
-- re-claimed), so the worker must stop and delete its staging files.
CREATE FUNCTION public.set_editorial_render_stage(p_job uuid, p_token uuid, p_stage text)
RETURNS boolean LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    IF p_stage NOT IN ('validating', 'approved', 'materializing', 'rendering', 'quality_check') THEN
        RAISE EXCEPTION 'Unknown render stage' USING ERRCODE = '22023';
    END IF;
    UPDATE public.editorial_media_jobs SET stage = p_stage
    WHERE id = p_job AND state = 'rendering' AND delivery_token = p_token AND lease_until > now();
    RETURN FOUND;
END;
$$;

CREATE FUNCTION public.cancel_editorial_render(p_project uuid, p_tenant text, p_job uuid, p_actor uuid)
RETURNS boolean LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    -- Clearing delivery_token/lease makes the running worker's finish() and stage probe fail.
    UPDATE public.editorial_media_jobs
    SET state = 'cancelled', failure_code = 'cancelled', delivery_token = NULL, lease_until = NULL
    WHERE id = p_job AND project_id = p_project AND tenant_id = p_tenant
        AND state IN ('queued', 'rendering');
    RETURN FOUND;
END;
$$;

CREATE TABLE public.editorial_media_job_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id uuid NOT NULL REFERENCES public.editorial_media_jobs(id),
    project_id uuid NOT NULL,
    tenant_id text NOT NULL,
    from_state text,
    to_state text NOT NULL,
    stage text,
    attempts integer NOT NULL,
    failure_code text,
    occurred_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX editorial_media_job_events_job_idx ON public.editorial_media_job_events (job_id, id);
ALTER TABLE public.editorial_media_job_events ENABLE ROW LEVEL SECURITY;
-- Append-only: no UPDATE/DELETE grant; the trigger below also rejects them.
REVOKE ALL ON public.editorial_media_job_events FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON public.editorial_media_job_events TO service_role;

CREATE FUNCTION public.capture_editorial_media_job_event()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
BEGIN
    IF TG_OP = 'INSERT' OR NEW.state IS DISTINCT FROM OLD.state
        OR NEW.stage IS DISTINCT FROM OLD.stage OR NEW.failure_code IS DISTINCT FROM OLD.failure_code THEN
        INSERT INTO public.editorial_media_job_events
            (job_id, project_id, tenant_id, from_state, to_state, stage, attempts, failure_code)
        VALUES (NEW.id, NEW.project_id, NEW.tenant_id,
            CASE WHEN TG_OP = 'UPDATE' THEN OLD.state END,
            NEW.state, NEW.stage, NEW.attempts, NEW.failure_code);
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER editorial_media_job_events_capture
    AFTER INSERT OR UPDATE ON public.editorial_media_jobs
    FOR EACH ROW EXECUTE FUNCTION public.capture_editorial_media_job_event();

CREATE FUNCTION public.reject_editorial_media_job_event_change()
RETURNS trigger LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    RAISE EXCEPTION 'editorial_media_job_events is append-only' USING ERRCODE = '42501';
END;
$$;
CREATE TRIGGER editorial_media_job_events_append_only
    BEFORE UPDATE OR DELETE ON public.editorial_media_job_events
    FOR EACH ROW EXECUTE FUNCTION public.reject_editorial_media_job_event_change();

REVOKE ALL ON FUNCTION
    public.set_editorial_render_stage(uuid,uuid,text),
    public.cancel_editorial_render(uuid,text,uuid,uuid),
    public.capture_editorial_media_job_event(),
    public.reject_editorial_media_job_event_change()
FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION
    public.set_editorial_render_stage(uuid,uuid,text),
    public.cancel_editorial_render(uuid,text,uuid,uuid)
TO service_role;

-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP FUNCTION IF EXISTS public.supersede_evidence_delivery(bigint, bigint, text, text);
--   Restore claim_evidence_delivery(text, integer) from 20261126130000_evidence_governance.sql.
--   DROP TABLE IF EXISTS public.evidence_delivery_supersessions;   -- audit rows lost: export first
--   Then UPDATE any status='superseded' outbox rows to 'dead_letter' BEFORE restoring the narrower
--   corpus_sync_outbox_status_check (without 'superseded'), or the ADD CONSTRAINT fails.

-- Operator-driven recovery for a dead-lettered canonical evidence delivery.
--
-- Why: claim_evidence_delivery blocks every later event for the same (target, source) behind
-- any prior row whose status is not 'completed', so one dead letter froze that source forever.
-- Re-queuing the same ID cannot help the graph target: its strict delivery-ID fence refuses an
-- equal ID after a withheld (malformed-coordinate) projection, because an equal ID cannot tell an
-- expired lease from its replacement. The safe path is a NEW, strictly higher delivery that
-- carries the corrected snapshot; this function retires the dead letter in its favour, with an
-- audit row, and leaves the fence untouched.

ALTER TABLE public.corpus_sync_outbox DROP CONSTRAINT corpus_sync_outbox_status_check;
ALTER TABLE public.corpus_sync_outbox ADD CONSTRAINT corpus_sync_outbox_status_check
    CHECK (status IN ('pending','processing','completed','dead_letter','superseded'));

CREATE TABLE public.evidence_delivery_supersessions (
    id bigserial PRIMARY KEY,
    superseded_id bigint NOT NULL UNIQUE REFERENCES public.corpus_sync_outbox(id),
    successor_id bigint NOT NULL REFERENCES public.corpus_sync_outbox(id),
    target_store text NOT NULL,
    source_id text NOT NULL,
    evidence_id text,
    actor text NOT NULL CHECK (trim(actor) <> ''),
    reason text NOT NULL CHECK (trim(reason) <> ''),
    superseded_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (successor_id > superseded_id)
);
ALTER TABLE public.evidence_delivery_supersessions ENABLE ROW LEVEL SECURITY;
-- Append-only audit: do not rely on Supabase default privileges, which would leave service_role
-- able to rewrite or erase the record of who retired a dead letter.
REVOKE ALL ON public.evidence_delivery_supersessions FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON public.evidence_delivery_supersessions TO service_role;
REVOKE ALL ON SEQUENCE public.evidence_delivery_supersessions_id_seq
    FROM PUBLIC, anon, authenticated, service_role;
GRANT USAGE, SELECT ON SEQUENCE public.evidence_delivery_supersessions_id_seq TO service_role;

-- Same body as 20261126130000 except a superseded row no longer blocks source ordering.
CREATE OR REPLACE FUNCTION public.claim_evidence_delivery(p_store text, p_lease_seconds integer DEFAULT 60)
RETURNS SETOF public.corpus_sync_outbox LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    UPDATE public.corpus_sync_outbox SET status='dead_letter', last_error='delivery lease expired',
        delivery_token=NULL, lease_until=NULL
    WHERE target_store=p_store AND release_id IS NOT NULL AND status='processing'
      AND lease_until < now() AND retry_count>=3;
    RETURN QUERY WITH available AS (
        SELECT d.id FROM public.corpus_sync_outbox d
        WHERE d.target_store=p_store AND d.release_id IS NOT NULL AND
            (d.status='pending' OR (d.status='processing' AND d.lease_until < now()))
            AND NOT EXISTS (
                SELECT FROM public.corpus_sync_outbox prior WHERE prior.target_store=d.target_store
                    AND prior.source_id=d.source_id AND prior.id<d.id
                    AND prior.release_id IS NOT NULL AND prior.status NOT IN ('completed','superseded'))
        ORDER BY d.id LIMIT 1 FOR UPDATE OF d SKIP LOCKED
    )
    UPDATE public.corpus_sync_outbox d SET status='processing', delivery_token=gen_random_uuid(),
        retry_count=retry_count+1, lease_until=now()+make_interval(secs=>greatest(1,least(p_lease_seconds,300)))
    FROM available WHERE d.id=available.id RETURNING d.*;
END;
$$;

CREATE FUNCTION public.supersede_evidence_delivery(
    p_dead_id bigint, p_successor_id bigint, p_actor text, p_reason text)
RETURNS boolean LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE dead public.corpus_sync_outbox; succ public.corpus_sync_outbox;
BEGIN
    IF NULLIF(trim(p_actor),'') IS NULL OR NULLIF(trim(p_reason),'') IS NULL THEN
        RAISE EXCEPTION 'supersession requires an actor and a reason';
    END IF;
    -- The strict fence: an equal or lower ID could let a stale delivery overwrite a newer one.
    IF p_successor_id IS NULL OR p_dead_id IS NULL OR p_successor_id <= p_dead_id THEN
        RAISE EXCEPTION 'successor delivery must have a strictly higher ID than the dead letter';
    END IF;
    -- Lock in ascending ID order so concurrent supersessions cannot deadlock.
    SELECT * INTO dead FROM public.corpus_sync_outbox WHERE id=p_dead_id FOR UPDATE;
    SELECT * INTO succ FROM public.corpus_sync_outbox WHERE id=p_successor_id FOR UPDATE;
    IF dead.id IS NULL OR succ.id IS NULL THEN
        RAISE EXCEPTION 'unknown delivery';
    END IF;
    IF dead.status <> 'dead_letter' OR dead.release_id IS NULL THEN
        RAISE EXCEPTION 'only a dead-lettered governed delivery can be superseded';
    END IF;
    -- Pending only: a claimed or finished successor may already have run against a stale snapshot.
    IF succ.status <> 'pending' OR succ.release_id IS NULL THEN
        RAISE EXCEPTION 'successor must be an unclaimed pending governed delivery';
    END IF;
    IF (succ.target_store, succ.source_id, succ.evidence_id)
        IS DISTINCT FROM (dead.target_store, dead.source_id, dead.evidence_id) THEN
        RAISE EXCEPTION 'successor must target the same store, source and evidence';
    END IF;
    UPDATE public.corpus_sync_outbox
    SET status='superseded', delivery_token=NULL, lease_until=NULL, processed_at=now()
    WHERE id=p_dead_id;
    INSERT INTO public.evidence_delivery_supersessions
        (superseded_id, successor_id, target_store, source_id, evidence_id, actor, reason, superseded_error)
    VALUES (p_dead_id, p_successor_id, dead.target_store, dead.source_id, dead.evidence_id,
            p_actor, p_reason, dead.last_error);
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION public.supersede_evidence_delivery(bigint,bigint,text,text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.supersede_evidence_delivery(bigint,bigint,text,text) TO service_role;

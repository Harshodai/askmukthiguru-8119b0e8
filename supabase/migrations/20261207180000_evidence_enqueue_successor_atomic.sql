-- REVERT: manual, human-reviewed; never auto-executed (docs/runbooks/MIGRATION_ROLLBACK.md).
--   The inverse is the REVERT block just below (drop the function, then the links table). The links
--   table is the idempotency record: export it before dropping.

-- REVERT (manual, human-reviewed, never run automatically; see docs/runbooks/MIGRATION_ROLLBACK.md).
--   DROP FUNCTION IF EXISTS public.enqueue_evidence_delivery_successor(bigint, text);
--   DROP TABLE IF EXISTS public.evidence_delivery_successor_links;

-- Atomic, locked, idempotent successor enqueue for a dead-lettered governed delivery.
--
-- Why: the Python store used to call evidence_enqueue (which inserts a row for EVERY target
-- store) and then read "pending rows" in a second query. A retry or a concurrent call could
-- double-enqueue, and a caller could be handed rows another call inserted. This one function
-- locks the dead-letter row, records a durable dead->successor link, and returns only the rows
-- this call inserted on the first call; a repeat inserts nothing and returns the already-linked
-- successor rows, so the operator can read the id needed for supersede.

CREATE TABLE public.evidence_delivery_successor_links (
    successor_id bigint PRIMARY KEY REFERENCES public.corpus_sync_outbox(id),
    dead_id bigint NOT NULL REFERENCES public.corpus_sync_outbox(id),
    actor text CHECK (actor IS NULL OR trim(actor) <> ''),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (successor_id > dead_id)
);
CREATE INDEX evidence_delivery_successor_links_dead_idx
    ON public.evidence_delivery_successor_links(dead_id);
ALTER TABLE public.evidence_delivery_successor_links ENABLE ROW LEVEL SECURITY;
-- Append-only like evidence_delivery_supersessions: the link is the idempotency record, so
-- service_role must not be able to delete it and thereby re-open a second enqueue.
REVOKE ALL ON public.evidence_delivery_successor_links FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON public.evidence_delivery_successor_links TO service_role;

-- SECURITY INVOKER on purpose: it runs with service_role's own table privileges, so it grants no
-- extra reach. Only the dead letter's own target store is re-enqueued (not all three stores).
CREATE FUNCTION public.enqueue_evidence_delivery_successor(p_dead_id bigint, p_actor text DEFAULT NULL)
RETURNS SETOF public.corpus_sync_outbox
LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
DECLARE dead public.corpus_sync_outbox;
BEGIN
    IF p_dead_id IS NULL THEN
        RAISE EXCEPTION 'dead delivery ID is required' USING ERRCODE = 'P0001';
    END IF;
    IF p_actor IS NOT NULL AND NULLIF(trim(p_actor), '') IS NULL THEN
        RAISE EXCEPTION 'actor must be non-empty when provided' USING ERRCODE = 'P0001';
    END IF;

    -- Concurrent callers for the same dead letter queue here; the loser then sees the link.
    SELECT * INTO dead FROM public.corpus_sync_outbox WHERE id = p_dead_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown delivery' USING ERRCODE = 'P0001';
    END IF;
    IF dead.status <> 'dead_letter' OR dead.release_id IS NULL THEN
        RAISE EXCEPTION 'only a dead-lettered governed delivery can have a successor enqueued'
            USING ERRCODE = 'P0001';
    END IF;
    -- A dead revoke must be requeued, never answered with an upsert that could re-publish.
    IF dead.event_type <> 'upsert_evidence' THEN
        RAISE EXCEPTION 'successor enqueue only applies to a dead upsert_evidence delivery'
            USING ERRCODE = 'P0001';
    END IF;

    -- Never queue an upsert for a release that is withdrawn, inactive or no longer licensed:
    -- a successor would try to republish evidence the governance state says must stay hidden.
    IF NOT EXISTS (
        SELECT 1 FROM public.source_releases r WHERE r.id = dead.release_id
          AND r.status = 'active' AND r.withdrawn_at IS NULL AND r.rights_status = 'licensed'
    ) THEN
        RAISE EXCEPTION 'source release is withdrawn, inactive or not licensed; no successor enqueued'
            USING ERRCODE = 'P0001';
    END IF;

    -- Idempotent: a durable link means this dead letter already has its successor; insert nothing
    -- and hand back the existing rows (same ids the first call returned).
    IF EXISTS (SELECT 1 FROM public.evidence_delivery_successor_links WHERE dead_id = p_dead_id) THEN
        RETURN QUERY
        SELECT o.* FROM public.corpus_sync_outbox o
        JOIN public.evidence_delivery_successor_links l ON l.successor_id = o.id
        WHERE l.dead_id = p_dead_id ORDER BY o.id;
        RETURN;
    END IF;

    RETURN QUERY
    WITH ins AS (
        INSERT INTO public.corpus_sync_outbox
            (event_type, source_id, evidence_id, target_store, release_id, payload)
        SELECT 'upsert_evidence', e.source_id, e.evidence_id, dead.target_store, e.release_id,
            jsonb_build_object('source_version', e.source_version, 'content_hash', e.content_hash)
        FROM public.canonical_evidence e
        WHERE e.release_id = dead.release_id
          AND (dead.evidence_id IS NULL OR e.evidence_id = dead.evidence_id)
        RETURNING *
    ), linked AS (
        INSERT INTO public.evidence_delivery_successor_links (successor_id, dead_id, actor)
        SELECT ins.id, p_dead_id, p_actor FROM ins
    )
    SELECT * FROM ins;

    IF NOT FOUND THEN
        -- Raising rolls the (empty) statement back; nothing is linked.
        RAISE EXCEPTION 'no canonical evidence found for dead-lettered delivery'
            USING ERRCODE = 'P0001';
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION public.enqueue_evidence_delivery_successor(bigint, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.enqueue_evidence_delivery_successor(bigint, text) TO service_role;

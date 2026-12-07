# Recover a dead-lettered evidence delivery (supersede)

A dead-lettered `corpus_sync_outbox` row blocks every later event for the same target store and
source. Re-queuing the same ID does not help the Memgraph target: its projection fence only
accepts a strictly higher delivery ID, because an equal ID cannot tell an expired lease from its
replacement. Recovery is therefore a NEW, higher delivery that supersedes the dead letter.

When it happens: a projection failed three times (look for `status='dead_letter'`), including the
case where the worker crashed after Memgraph committed a withheld projection (malformed character
coordinates) and the same-ID retry, now valid, was refused and dead-lettered.

Steps (admin, AAL2; the actor is recorded from your session):

1. Fix the cause first (correct the canonical coordinates/review so the snapshot is valid).
2. `POST /api/admin/evidence/projection/enqueue-successor` `{"dead_delivery_id": D}` — enqueues fresh
   `upsert_evidence` deliveries (existing `evidence_enqueue`) and returns the new pending rows.
   Pick the row whose `target_store` matches the dead letter; call its id S (S > D).
3. `POST /api/admin/evidence/projection/supersede`
   `{"dead_delivery_id": D, "successor_delivery_id": S, "reason": "<why>"}`.
   409 means the database refused (not dead-lettered, S not strictly higher, S not pending, or a
   different store/source/evidence). Other errors are server faults, not refusals.
4. The worker drains S in order; confirm the projection is active. The audit row is in
   `evidence_delivery_supersessions` (append-only for `service_role`).

Not covered: racing concurrent workers against a supersede has not been load tested.

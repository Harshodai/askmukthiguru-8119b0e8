# Lane 7: evidence delivery enqueue/supersede race proof (Astra finding 7)

Changed:
- NEW supabase/migrations/20261207180000_evidence_enqueue_successor_atomic.sql: SECURITY INVOKER,
  search_path='' function `enqueue_evidence_delivery_successor(bigint,text)`; locks the dead-letter row
  FOR UPDATE; refuses non-dead-letter / non-upsert_evidence (P0001); idempotent via durable append-only
  `evidence_delivery_successor_links` (successor_id PK, dead_id indexed); re-enqueues only the dead letter's
  own store; returns only rows this call inserted. EXECUTE service_role only.
- backend/services/evidence_governance.py: enqueue_successor is one RPC (no pre/post reads).
- backend/app/api/admin.py (enqueue-successor route only): passes admin actor; only SQLSTATE P0001 -> 409
  (removed the ValueError catch).
- Tests: test_evidence_governance_store.py, test_evidence_supersede_admin_route.py (unchanged, still green),
  integration test_versioned_governed_projection_replay.py (2 tests), evidence_fixture_bootstrap.sql,
  run_versioned_governed_projection_replay.sh; runbook docs/runbooks/evidence-delivery-supersede.md.

Verification:
- `bash backend/tests/integration/run_versioned_governed_projection_replay.sh` (unique compose project,
  no host ports, real Postgres 16 + PostgREST 14.3 + Memgraph + Qdrant + Redis): 6/6 invocations passed,
  0 failed, 0 skipped. Covers: 4-way concurrent enqueue -> exactly one successor and one link; sequential retry
  inserts nothing; two concurrent claimers never share a lease and never jump a dead letter; per-source
  ordering; supersede strictly-higher; successor delivered end to end into real Memgraph; anon/authenticated
  denied; real service_role JWT succeeds; UPDATE/DELETE on the link table denied to service_role.
- `.venv/bin/pytest tests/test_evidence_governance_store.py tests/test_evidence_supersede_admin_route.py`: 48 passed.
- ruff 0.15.13 check + format clean on touched files; scripts/guards/migration_lint.py passes;
  test_exception_and_import_ratchets.py run (ceiling not raised).

Synthetic: dead letters are produced by driving claim/fail three times; link-test delivery handler is a no-op.
Not proven: hosted Supabase; load above 4 concurrent callers. Repeat call returns [] (rows inserted by that
call), not the existing successor; the link table holds it.

## Follow-ups (Opus review)
- P3: `enqueue_evidence_delivery_successor` now returns the already-linked successor rows on a repeat
  or losing-concurrent call (inserts nothing), so the operator gets the id for supersede. Unapplied
  migration 20261207180000 edited in place; tests and runbook updated. Replay: 6/6 passed, 0 skipped.
- P2: `_require_contextual_reingest_worker` (blocking celery inspect, ~1.5 s) is now called through
  `await asyncio.to_thread(...)` in the three async admin routes (dry-run, reingest mode=contextual,
  contextual-reingest).
- Railway behaviour: contextual re-ingest needs an `ingest_untrusted` Celery worker. Railway has none by
  design, so these routes return HTTP 503 "Contextual re-ingestion is temporarily unavailable." there;
  that is the intended fail-closed outcome, not a fault.

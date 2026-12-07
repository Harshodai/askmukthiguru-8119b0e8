# Lane 6: corpus takedown partial-failure (Astra finding 6)

Changed: backend/services/corpus_takedown.py; backend/tests/test_corpus_takedown.py (fakes with real semantics replace loose MagicMocks);
backend/tests/test_withdrawal_saved_notebook_takedown_26_1_7.py (+readback/partial-failure cases);
new backend/tests/integration/test_corpus_takedown_disposable.py + run_corpus_takedown_disposable.sh. No migration.

Behavior: collections resolved from live Qdrant aliases + governed registry + settings (existing only), not hardcoded defaults;
Qdrant scroll paged to exhaustion, Redis SCAN to cursor 0, Postgres paged by 500; scope (tenant_id+corpus_id) enforced, ambiguous scope raises;
every write read back (Qdrant retrieve payload, Redis exists/sismember, Postgres re-select); unavailable store or readback mismatch -> success=False with per-store `error`;
durable fsync'd JSONL receipt re-read; success only if all stores verified and receipt persisted.

Tests: pytest tests/test_corpus_takedown.py tests/test_withdrawal_saved_notebook_takedown_26_1_7.py -> 14 passed.
Disposable (real Qdrant+Redis+Postgres, tests/integration/run_corpus_takedown_disposable.sh): 1 passed (530 PG rows, 1061 Qdrant points over multiple pages,
alias-resolved collection, tenant isolation, Qdrant-down and unwritable-audit partial failures -> success False).
ruff check/format clean on touched files.
Blockers: none. Note: audit receipt is a JSONL file, not a DB table (no existing takedown table reused).

## Review round 2 (Opus BLOCK P1/P2)
P1: frozen legacy collections (same rule as FirstPersonContextStore._is_frozen_legacy_pnk_collection) are matched without the tenant/corpus payload filter after asserting the requested scope equals the default tenant/corpus; any other scope on one fails the run (success=False, nothing written). Receipt now carries qdrant.matched_by_collection.
P2: citation rows with unknown scope are withdrawn; only rows with a KNOWN other scope are skipped.
Tests: unit 17 passed (3 new: scope-less FP points quarantined, other scope refused, unknown-scope rows withdrawn); disposable 2 passed (new: 300 scope-less points in a frozen collection > one scroll page, wrong scope refused untouched). Existing disposable test's FP collection renamed to a non-frozen name since it carries tenant-A payloads. ruff check/format clean; lesson_guards fp-writes exit 0.

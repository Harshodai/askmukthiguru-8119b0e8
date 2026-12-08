# Lane 8b checkpoint (2026-12-07/08)

- 26.3.6: `/api/teachings` tips, library items and curated entries carry `directness: "related_not_direct"` and `is_direct_answer: false` (invariant 3: no calibration profile). Tests: `backend/tests/test_teachings_epistemic_and_retrieval_span_20261207.py`. Frontend consumers (`useWisdomTips`, Teacher Words library) do not render a directness label; left unchanged (minimal).
- X1: erasure of `learning_path_progress` was already wired (edge handler, `cascade_erasure`, `memory.erase_all_memory`; FK ON DELETE CASCADE from auth.users and consent receipts). Real-Postgres drill proves handler-style DELETE and auth-user cascade are not blocked by the insert-only consent trigger.
- X2: follow-up delete route, `delete`/`delete_for_project`/`erase_by_actor` store methods, erasure in edge handler, `cascade_erasure` and `memory.erase_all_memory`; new migration `20261207182000_facilitator_followups_org_cascade.sql` makes org deletion cascade. Learner-safe view: not specified anywhere in the docs and the table stores no learner identity, so not built.
- Drill: `backend/tests/integration/run_followups_learning_erasure_disposable.sh` (Postgres 16, real migrations; auth.users/roles from evidence_fixture_bootstrap.sql are the fixture; rows synthetic). Not proven: PostgREST/GoTrue HTTP paths.

## Review P2 follow-up
- Follow-up deletion removed from `memory.erase_all_memory` (memory-only erasure; `memory.py` is back to HEAD). It stays only in full account erasure: `delete-my-account` handler and `cascade_erasure` (served by `compliance.py` and `unified_engine`, both account paths). A test asserts the memory path does not mention `facilitator_followups`.
- Stale comment: `20261207143000_facilitator_followups.sql` says `created_by` "survives erasure". Since account erasure now deletes follow-ups by `created_by`, that holds only for memory erasure. The applied migration is not edited.
- Re-run: lane pytest 16 passed; deno `delete-my-account/handler.test.ts` 13 passed; ruff clean.

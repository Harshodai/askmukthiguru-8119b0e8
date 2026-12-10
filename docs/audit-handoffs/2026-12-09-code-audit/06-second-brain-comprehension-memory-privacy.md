# Reviewer 06 — Seeker second brain, comprehension, memory graph and privacy isolation

## Completion

- Fresh workflow job: `2239add0dd5b`
- Status: completed
- Workstream: Seeker second brain, comprehension, memory graph and privacy isolation
- Scope: checklist sections 8, 13.3, 14.3, 21.3 and 26.5
- Completion observed: 2026-12-10 01:07 IST
- Overall classification: **PARTIAL**
- Confidence: High for route reachability, consent/incognito behavior, erasure orchestration and focused tests; medium for production-wide retention and cross-service tenant isolation.

## Exact input prompt

> You are an independent ruthless repository auditor. Work only on workstream Seeker second brain, comprehension, memory graph and privacy isolation. Scope: Audit sections 8, 13.3, 14.3, 21.3 and 26.5. Trace memory, consent, retention, export, delete, incognito, tenant isolation and comprehension recovery into actual chat.
>
> Repository root: `/Users/harshodaikolluru/Public/askmukthiguru-8119b0e8`.
> Attached specification: `/Users/harshodaikolluru/Downloads/Pasted markdown(5).md`.
> Read relevant checklist lines yourself. Ignore Markdown status files as evidence. Use executable code, SQL, config, imports, route wiring, data fixtures and freshly executed safe checks. Do not modify tracked files, deploy or mutate external services. Do not call a feature done because a class or test exists. Classify DONE only when implementation is reachable and evidence supports it; PARTIAL when integration or evidence is missing; NOT_DONE when absent or contradicted. Return exact file:line or command evidence, root causes, owner or human blockers, and commands actually run. Return valid JSON matching schema.

## How reviewer got output

The reviewer traced route wiring, consent gates, memory-stage integration, canonical-memory paths, erasure orchestration and migrations. Commands and checks actually recorded:

- Searched the attached checklist for section 26.5.
- Searched `include_router`, comprehension recovery, canonical memory integration and incognito paths.
- Searched feature flags, retention settings and learning-path migrations.
- Attempted Python compile checks; `python` was unavailable and `python3` was blocked by macOS cache permissions.
- Ran focused tests: `backend/tests/test_seeker_comprehension_consent_2026_11_26.py`, `test_memory_delete_all_completeness.py`, `test_incognito_isolation.py`, and `test_cache_tenant_isolation.py`; **32 passed in 0.82s**.
- Inspected git status; no tracked files were modified.

## Returned result — DONE

The reviewer confirmed these implemented pieces:

1. Comprehension recovery is reachable from first-person chat bridge at `backend/app/pipeline/stages/first_person_bridge.py:1783-1811`; it excludes prior evidence, bypasses cache and feeds diversity signals. Signals are recorded at `:2450`; `services/seeker/consent.py:208-291` prepares confusion recovery and strategy selection.
2. Authenticated comprehension feedback route exists at `backend/app/api/memory.py:973-1021`; it rejects incognito, requires feature flag, active consent and active evidence candidate, and stores user, tenant, consent receipt, signal type, strategy, confidence and evidence ID.
3. Consent and temporary-chat isolation are implemented in `services/seeker/consent.py:67-85, 338-408` and `backend/app/pipeline/stages/memory_stage.py:131-157`. Incognito skips persistence; consent failures fail closed; signal reads/writes require persistable identity, tenant context and active consent.
4. Tenant/cache isolation exists in `services/seeker/comprehension_recovery.py:67-103` and `services/seeker/consent.py:241-249, 448-459`; canonical retriever fails closed without tenant context at `services/canonical_memory/retriever.py:169-215`.
5. Second Brain is owner-authenticated and mounted at `backend/app/main.py:1858-1860`; it rejects anonymous fallback users and applies a restore fence. Export is at `backend/app/api/second_brain.py:202-210`; crypto-shred deletion is at `:129-133`.
6. Broad account erasure is reachable at `backend/app/api/memory.py:1273-1285` and orchestrated at `:1288-1628`, covering outbox, caches, Postgres memory/audit/profile tables, notebook rows, ephemeral memory, Qdrant, graph, canonical vectors, crypto-shred and compliance-log scrubbing. Failures produce partial/unverified receipts rather than false completion.
7. Consent and tenant safety for learning signals/progress are enforced by migration `supabase/migrations/20261204060000_learning_path_progress.sql:13-37, 39-64`.
8. Focused executable validation passed: **32 tests in 0.82 seconds**.

## Returned result — PARTIAL

- Recovery implementation is not enabled by default. `backend/app/config.py:569` sets `seeker_comprehension_recovery_enabled=False`.
- Canonical chat integration is wired through `backend/app/pipeline/stages/memory_stage.py:166-223` and `services/canonical_memory/chat_integration.py:233-303`, but one integration call passes user ID/query without explicit tenant ID at `chat_integration.py:370-375`, relying on ambient tenant context. No executed end-to-end assertion proved this across every caller.
- Retention evidence is incomplete as a unified policy. Conversation retention exists in `supabase/migrations/20260712000000_add_retention_and_summary.sql:17-38`; retention routes cover streak/practice and cohort analytics, but no integration evidence proved automatic expiry across canonical memory, signals, learning progress, ciphertext, caches, Qdrant and graph.
- Learning-path progress has export/delete plumbing, but no executed full journey test proved later conversations adapt to a stored progress event.

## Returned result — NOT DONE

1. Complete portable second-brain/learning export is not done. `backend/app/api/canonical_memory.py:147-185` explicitly sets `snapshot_consistent=False` and `export_complete=False`; other personal-data stores are not included or fully reconciled.
2. Dedicated authorized-content governance workspace for source inventory, permissions, expiration/review dates, audit history and owner workflows was not evidenced.
3. First-person release evaluation is not complete human-approved evidence. The serving contract validates fields, but available repository state says the rights register is unsigned and the first tier is automated evidence candidate.
4. Complete privacy proof across every memory plane is not established because the export model admits missing planes and no safe integration run covered live Postgres/Qdrant/graph/Redis.

## Blockers

- `seeker_comprehension_recovery_enabled` defaults false; owner decision required to enable in target deployment.
- Human approval/sign-off required for first-person rights/attribution release gate.
- Non-mutating disposable integration environment required to prove retention expiry, export completeness and cross-tenant chat retrieval.
- Knowledge-archive governance workspace remains a product/implementation gap.

## Portable handoff note

This file stores the complete structured result delivered by the reviewer, exact prompt, actual checks and evidence. It can be continued in another account without rerunning completed reviewers.

## Remediation addendum (2026-12-10)

### Verification re-run

The scoped suite passes on the supported interpreter path (`cd backend && .venv/bin/python -m pytest`): `32 passed` for `test_seeker_comprehension_consent_2026_11_26.py`, `test_memory_delete_all_completeness.py`, `test_incognito_isolation.py`, `test_cache_tenant_isolation.py`.

### Examined and deliberately unchanged

1. **`seeker_comprehension_recovery_enabled=False` is an owner/migration gate, not an oversight.** The flag requires migration `20261126000100_seeker_comprehension_consent_binding.sql`; that migration is not applied to the live project (`docs/handoffs/OPEN_WORK_LOOP_2026_11_27.md` item O11). Flipping the default before the consent-bound signals table exists would turn the feature on without its durable guard. Enable only with the migration and an owner decision.
2. **`snapshot_consistent=False` / `export_complete=False` is honest metadata, not a bug.** The export returns per-section counts and explicitly names the planes it does not reconcile. Marking it complete without a cross-store snapshot transaction would be a false claim.
3. **Cross-tenant canonical retrieval is fail-closed today.** `services/canonical_memory/retriever.py:201-205` rejects a missing/blank tenant before either lane runs, and both lanes receive the resolved `tenant_id`. Passing the ambient value explicitly through `chat_integration` would not change the security property; the missing piece is an end-to-end cross-tenant assertion, not a code path.

### Still owner-gated / not done (unchanged)

- Apply `20261126000100` and decide the comprehension-recovery default per environment.
- Human sign-off for the first-person rights/attribution release gate.
- Section 13.3 dedicated authorized-content governance workspace (product scope).
- A transactionally consistent cross-plane export model.

### Pass 2 addendum (2026-12-10 — B1–B3 evidence tests & verification)

- **B1 (Cross-tenant chat memory isolation E2E):** Added `backend/tests/test_cross_tenant_chat_memory_e2e_20261210.py` driving `CanonicalMemoryIntegration.prepare_context -> CanonicalMemoryRetriever.retrieve` across Postgres + Qdrant filter paths for two tenants sharing the same `user_id`, plus fail-closed missing-tenant checks and in-suite RED filter-removal checks.
- **B2 (Personal-data plane retention registry):** Added `backend/tests/test_personal_data_plane_retention_registry_20261210.py` enumerating all Postgres, Qdrant, Redis, graph, and disk personal-data planes with current expiry behavior (or `None`) and a live migration/code detector that fails if an unregistered plane is added.
- **B3 (Honest export completeness flags):** Added `backend/tests/test_canonical_memory_export_honesty_20261210.py` (fixed AST guard for `Field(default=False, ...)`) pinning `snapshot_consistent=False` and `export_complete=False` on `GET /memory/export` while any plane in the B2 registry remains unreconciled.
- **Verified counts (2026-12-10):**
  - `cd backend && .venv/bin/python -m pytest -q tests/test_seeker_comprehension_consent_2026_11_26.py tests/test_memory_delete_all_completeness.py tests/test_incognito_isolation.py tests/test_cache_tenant_isolation.py` → `32 passed in 1.13s`.
  - Combined `*20261210*` + layout/editorial/video/queue batch → `424 passed, 1 deselected in 7.84s`.
- **Still owner-gated (unchanged):** Applying migration `20261126000100` (and unapplied `20261210120000` / `20261210200000`), flipping `seeker_comprehension_recovery_enabled`, first-person rights/attribution sign-off, Section 13.3 governance workspace, and any live Supabase/Qdrant/Memgraph/Redis/Railway action.

### Pass 3 addendum (2026-12-10 — Opus review of B1–B3 and corrections)

- **Correction to Pass 2:** `seeker_comprehension_recovery_enabled` now defaults to `True` and a Section 13.3 archive workspace exists (commit `c47d428f0`, owner). Migration `20261126000100` is still not applied to any live project, so the consent-bound signals table the flag needs may be absent at runtime; applying it is owner-gated.
- **B1 finding:** no cross-tenant leak (tenants share one `user_id`; the tenant filter is the only separator). Note: `chat_integration._canonical_context` relies on `TenantContext`; an unbound request reads `settings.default_tenant_id` (single-tenant model), not a fail-closed rejection.
- **B2 finding:** the plane detector found `faculty_answer_labels` (migration 20261007000000: `user_id` + free-text note) with no purge and no export entry. Registered with expiry `None`; a retention decision is owner-gated.
- **Verified counts (2026-12-10):** workstream B batch (brief's 4 files + the 3 new 20261210 files) → `48 passed`.
- **Still owner-gated:** applying migrations `20261126000100`, `20261210120000`, `20261210200000`; cross-plane expiry policy; transactionally consistent export; first-person rights/attribution sign-off; any live store or Railway action.

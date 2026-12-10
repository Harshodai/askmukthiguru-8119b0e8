# Reviewer 05 — Ingestion connectors, transcript intelligence and pipeline reliability

## Completion

- Fresh workflow job: `42fc00c92253`
- Status: completed
- Workstream: Ingestion connectors, transcript intelligence and pipeline reliability
- Scope: checklist sections 7 and 26.4
- Completion observed: 2026-12-10 01:04 IST
- Overall classification: **PARTIAL**
- Confidence: HIGH for source-level classification and exact line evidence; MEDIUM for runtime reachability because dependency-limited pytest collection prevented full tests and no deployed-worker mutation or verification was authorized.

## Exact input prompt

> You are an independent ruthless repository auditor. Work only on workstream Ingestion connectors, transcript intelligence and pipeline reliability. Scope: Audit sections 7 and 26.4. Inventory connectors and common contracts, authorization, hashing and versions, ASR, alignment, diarization, speaker verification, chunking, idempotency, retry, dead-letter queues, replay, reconciliation and downstream writes.
>
> Repository root: `/Users/harshodaikolluru/Public/askmukthiguru-8119b0e8`.
> Attached specification: `/Users/harshodaikolluru/Downloads/Pasted markdown(5).md`.
> Read relevant checklist lines yourself. Ignore Markdown status files as evidence. Use executable code, SQL, config, imports, route wiring, data fixtures and freshly executed safe checks. Do not modify tracked files, deploy or mutate external services. Do not call a feature done because a class or test exists. Classify DONE only when implementation is reachable and evidence supports it; PARTIAL when integration or evidence is missing; NOT_DONE when absent or contradicted. Return exact file:line or command evidence, root causes, owner or human blockers, and commands actually run. Return valid JSON matching schema.

## How reviewer got output

The reviewer searched ingestion, transcript, task, script and migration trees; inspected contracts and runtime paths; and executed read-only checks. Commands and methods actually recorded:

- Recursive grep inventory across `backend/ingest`, `backend/ingestion`, `backend/services`, `backend/tasks`, `scripts/ingestion` and `scripts/ops` for contracts, connectors and reliability primitives.
- Focused ingestion/transcript pytest attempt with `backend/.venv/bin/python`; collection failed because the repository-root `langchain_text_splitters` test-stub guard rejected the test stub.
- Focused pytest attempt from `backend/`; collection failed with `ModuleNotFoundError: dotenv`.
- `compileall` over scoped ingestion, ASR, diarization, speaker, task and reconciliation modules; passed with `compileall_rc=0`.
- AST audit of `backend/ingest/federated_engine.py`; passed and enumerated adapter method coverage.
- Temporary-file checkpoint smoke test; passed restart processing check and lock-without-Redis check.
- Standalone `services/asr_gate.py` self-check; failed because `services` was not on `PYTHONPATH`.
- `git diff --check`; passed. `git status --short`; observed pre-existing modifications, no writes.
- SQL migration grep for ingest jobs, outbox, dead-letter, idempotency, source identity, content hash and canonical evidence.

## Returned result — DONE

The reviewer confirmed these implemented pieces:

1. Durable canonical evidence registration exists. Source releases carry immutable identity/version/checksum and rights state; canonical spans verify verbatim SHA-256, coordinates, source version and tenant before insert. Evidence: `supabase/migrations/20261126130000_evidence_governance.sql:50-60, 81-150`.
2. Canonical retrieval fails closed on revoked/unlicensed/stale/hash-mismatched evidence and requires rights basis and governed speaker evidence when asserted. Evidence: `backend/services/canonical_evidence_registry.py:582-652`; migration lines `154-174`.
3. Canonical records include transcript, segment, chunker, ingestion-model and content-hash fields. Corrections increment `transcript_version` without mutating `original_text` and enqueue downstream projections. Evidence: `backend/services/canonical_evidence_registry.py:325-369, 489-542`.
4. Canonical projection has durable per-target outbox, leasing, retry count, dead-letter status, requeue and idempotency semantics. Evidence: migration `:176-205, 261-283`; worker schedule `backend/celery_config.py:120-123, 195-197`.
5. Canonical validator rejects short text, inverted timestamps, low transcription confidence, invalid `speaker_verified` types, speaker-role conflicts, duplicate content hashes and invalid speaker provenance. Evidence: `backend/services/canonical_evidence_registry.py:153-319`.
6. Versioned chunker adapters exist for boundary, adaptive, semantic and recursive strategies. Evidence: `backend/ingest/chunker_protocol.py:1-201`; canonical SQL honestly defaults legacy rows to `unknown_legacy` at migration `:131-140`.
7. Checkpoint storage has atomic local writes, file locking, Redis/Supabase fallback and tenant qualification. Deterministic restart smoke check passed: `file_exists=True`, `processed_after_restart=True`, `lock_without_redis=True`.
8. Celery has late acknowledgements, worker-lost rejection, bounded visibility timeout, prefetch 1, isolated `ingest_untrusted` routing and stale-job sweeping. Evidence: `backend/celery_config.py:89-105, 140-143, 153-199`.
9. ASR gate configuration includes VAD, repetition and no-speech controls. WhisperX alignment/diarization is explicit opt-in with MLX segment-timestamp fallback. Evidence: `backend/app/config.py:1213-1245`.
10. Read-only syntax compilation of scoped ingestion, ASR, diarization, speaker-gate, task and reconciliation modules passed.

## Returned result — PARTIAL

The reviewer found multiple partially implemented areas:

- Multiple ingestion lanes exist instead of one reachable common connector contract. `backend/ingest/federated_engine.py:20-33` exposes only `fetch` and `parse_and_chunk`; adapter responsibilities are split across unrelated modules.
- Federated adapters directly stamp `domain_rights_status='licensed'` in `backend/ingest/federated_engine.py:50-64, 81-95, 113-129, 145-163, 177-195`. YouTube fetching is disabled at `:39-44`, and the federated engine refuses to run when canonical intake flags are enabled at `:223-233`.
- Legacy raw-text and YouTube pipelines compute SHA-256 and resolve source releases, but source-release lookup is fail-soft and can fall back to caller versions on registry failure. Evidence: `backend/ingest/pipeline.py:801-824, 844-883, 1693-1704, 2030-2040`.
- WhisperX and diarization are optional: `WHISPERX_ENABLED` defaults false, and missing HF token skips diarization while alignment may continue. The LLM speaker-role fallback is role classification, not acoustic verification. Evidence: `backend/app/config.py:1213-1225, 1241-1245`.
- Checkpoint reliability improved but retains a documented TOCTOU duplicate-work window at `backend/ingest/pipeline.py:1722-1730, 2050-2053`. Local no-Redis lock mode is not cross-process reservation at `backend/ingest/handlers/checkpoint.py:336-361`.
- Canonical outbox has DLQ/requeue/replay, but legacy Qdrant/graph writes remain non-atomic. Optional ontology failure can leave Qdrant indexed while checkpoint marks source processed; evidence: `backend/ingest/pipeline.py:2289-2298`. Federated dual-write is explicitly not atomic at `backend/ingest/federated_engine.py:254-294`.
- Web ingestion has retry/time-limit configuration, but no unified connector authorization/version/hash contract was proven across every web fetcher.
- Focused pytest evidence is incomplete because the dependency-limited environment could not collect the suite.

## Returned result — NOT DONE

The reviewer classified these acceptance claims as NOT_DONE:

1. A single connector interface covering discovery, authorization, identity, acquisition, metadata/versioning, hashing, normalization, segmentation, quality, canonical registration, downstream projection and failure handling is not implemented.
2. Uniform source authorization and rights-register enforcement before every connector write is not implemented. Federated adapters hard-code licensed status and legacy pipelines can proceed when release-registry lookup fails.
3. Atomic end-to-end downstream writes with reconciliation for legacy Qdrant plus graph/OKF projections are not implemented.
4. Durable replay/DLQ for legacy ingestion and transcript pipelines is not implemented. Durable DLQ/requeue exists for canonical `corpus_sync_outbox`, not equivalent legacy checkpoint failure events.
5. Production-wide speaker verification across all ASR/transcript ingestion paths is not proven. Canonical validation is stronger, but default WhisperX is off and legacy role fallback cannot establish verified identity.
6. Focused ingestion/transcript tests did not execute successfully in this environment: one collection failed on the repository-root test-stub guard and another failed on missing `dotenv`.

## Blockers

- Owner/human decision is required to consolidate or explicitly govern parallel legacy, federated, web and canonical intake lanes.
- Dependency-complete CI or backend test image is required; no packages were installed during audit.
- Canonical document intake is disabled by default, WhisperX is disabled by default, and no deployed evidence proves the isolated untrusted worker and governed outbox are active.
- Repair requires owner approval because tracked files had unrelated pre-existing modifications at audit start.

## Portable handoff note

This file stores the complete structured result delivered by the reviewer, plus its prompt and evidence-gathering method. It is safe to carry to another account; do not rerun this reviewer unless full payload verification is required.

## Remediation addendum (2026-12-10)

### Closed in code

1. **X40 rights hard-coding removed (`backend/ingest/federated_engine.py`).** All five adapters previously stamped `domain_rights_status="licensed"` as a constant. They now resolve the status through `resolve_source_rights_status()` (curated register; a caller-supplied `source_url`/`video_id` is honoured, an unmapped source resolves to `unverified`). The pre-write gate accepts `licensed` and `unverified` (retrieval excludes the latter) and refuses `revoked`/missing stamps. Tests updated and extended: `test_invariant_x40_rights_stamping` now proves unmapped → `unverified` and register-cleared → `licensed`; the route gate test proves `revoked` still raises.
2. **Legacy re-ingest default fixed (`backend/ingest/contextual_reingest.py`).** `_ingest_unit` used `first.get("domain_rights_status") or "licensed"`; it now falls back to the register lookup for the unit's `source_url`, so a missing upstream stamp yields `unverified`, never a manufactured `licensed`.
3. **CI root-layout failure fixed.** The audit handoff tree moved from root `audit-handoffs/` to `docs/audit-handoffs/`; the pre-commit `guard-root-layout` hook now passes.

Verification run from `backend/` with `.venv`: `67 passed` across `test_contextual_reingest.py`, `test_federated_ingestion.py`, `test_federated_ingest_route.py`, `test_legacy_governed_ingest_boundaries.py`, `test_ingest_adapter_completeness_20261204.py`; `218 passed` across the ingestion/ASR/repo-layout batch.

### Evidence limitation corrected

The reviewer's focused pytest run failed because it invoked `../.venv` from `backend/` (missing `dotenv`) and ran from the repository root (intentional `langchain_text_splitters` test stub). The supported path is `cd backend && .venv/bin/python -m pytest …`, which collects and passes the scoped suites above.

### Still owner-gated / not done (unchanged)

- Unified Section 7 connector contract across legacy, federated, web and canonical lanes — owner decision on consolidation.
- Durable replay/DLQ and atomic downstream reconciliation for the legacy Qdrant + graph/OKF path.
- WhisperX diarization/alignment default-off and production-wide verified-speaker proof.

### Pass 2 addendum (2026-12-10 — A1–A4 implementation & verification)

- **A1 (Legacy failed-source DLQ & replay):** Added `backend/ingest/failed_sources.py` (`FailedSourceLedger`), `get()`/`list_prefix()` on `IngestionCheckpoint` (`backend/ingest/handlers/checkpoint.py`), playlist member failure recording in `backend/ingest/pipeline.py`, and idempotent dry-run-by-default CLI `backend/scripts/ops/replay_failed_ingest.py`. Verified by `tests/test_legacy_ingest_dlq_20261210.py` (restart persistence + idempotent replay).
- **A2 (Legacy Qdrant vs Memgraph/OKF reconciler):** Added read-only reconciler `backend/scripts/ops/reconcile_legacy_dual_write.py` (dry-run default; `--apply` emits repair plan JSON without mutating stores). Verified by `tests/test_reconcile_legacy_dual_write_20261210.py`.
- **A3 (Visible fail-soft release lookup + X40):** `IngestionPipeline._resolve_active_source_version` logs structured fallback fields and `_rights_degradation_meta` stamps `domain_rights_status="unverified"` + `source_release_lookup="degraded_fallback"`; `services/qdrant/indexer.py::resolve_payload_rights_status` refuses `"licensed"` on degraded fallback. Verified by `tests/test_legacy_rights_fail_soft_20261210.py` and `tests/test_indexer_degraded_rights_20261210.py`.
- **A4 (Reachable connector contract):** Added 12-step `ConnectorContract` protocol and `UNSUPPORTED(reason)` sentinel in `backend/ingest/connector_contract.py`; enforced at registration in `FederatedDataSourceIngestionEngine` (`backend/ingest/federated_engine.py`). Verified by `tests/test_connector_contract_20261210.py`.
- **Verified counts (2026-12-10):**
  - `cd backend && .venv/bin/python -m pytest -q tests/test_federated_ingestion.py tests/test_federated_ingest_route.py tests/test_legacy_governed_ingest_boundaries.py tests/test_ingest_adapter_completeness_20261204.py tests/test_contextual_reingest.py` → `67 passed in 1.88s`.
  - Combined `*20261210*` + layout/editorial/video/queue batch → `424 passed, 1 deselected in 7.84s`.
- **Still owner-gated (unchanged):** WhisperX diarization default (`WHISPERX_ENABLED`), human rights/attribution sign-off, consolidating legacy/web/canonical lanes into `ConnectorContract`, and any live Qdrant/Memgraph/Redis mutation or Railway action.

### Pass 3 addendum (2026-12-10 — Opus review of A1–A4)

- **A1 crash durability fixed.** Pass 2 wrote the failed-source ledger only after the whole playlist loop, so a process crash later in the batch lost earlier members' failures. `IngestionPipeline._ingest_playlist` now flushes new ledger rows at the start of each member and once after the loop (`backend/ingest/pipeline.py`). RED → GREEN: `tests/test_legacy_ingest_restart_idempotency_20261210.py` (crash mid-batch keeps the earlier failure; re-run skips checkpointed members; replay ingests the failed member exactly once across two invocations).
- **Restart idempotency evidence (spec 26 gap):** `tests/test_editorial_restart_idempotency_20261210.py` (expired-lease re-claim exactly once, stale finisher invalidated) and the legacy test above. Fakes mirror the SQL lease contract; the SQL itself was not executed.
- **A4 honest limits:** every federated adapter answers all 12 steps; `discover`, `authorize`, `hash`, `register`, `project`, `failure` are explicit `UNSUPPORTED(reason)` because those steps are engine- or ops-owned. Binding the engine write path and the legacy/web/canonical lanes remains owner-gated.
- **A2 honest limits:** `--apply` prints a repair plan only; no safe re-projection write path exists, and graph/OKF-only orphans (reverse direction) are not reported.
- **Verified counts (2026-12-10, `cd backend && .venv/bin/python -m pytest -q`):** workstream A batch (brief's 5 files + the 6 new 20261210 ingest files) → `102 passed`; `ruff check .` and `ruff format --check .` clean (2280 files); `git diff --check` clean.

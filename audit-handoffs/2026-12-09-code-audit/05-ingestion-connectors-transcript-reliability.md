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

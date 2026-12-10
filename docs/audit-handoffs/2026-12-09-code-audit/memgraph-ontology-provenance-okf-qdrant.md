# Audit Handoff — Memgraph Ontology, Graph Provenance, OKF Lifecycle & Index Releases (2026-12-09)

- **Workstream:** Memgraph ontology, graph provenance, OKF lifecycle, Qdrant promotion, fingerprints, and rollback (Sections `4.5`, `5.1–5.4`, `12C`, `12F`, `12H`, `18.1–18.3`, `21.2`)
- **Audit Stage:** Post-remediation code & test verification (Branch: `feat/remediation-bundle-2026-12-09`)
- **Overall Status:** `PARTIAL` (Code/config defects remediated and verified across 281 passed tests, then re-verified 2026-12-10 after the six-item gap closure below; live operational data-plane activation/backfill, staging migrations, and Qdrant candidate build/promotion remain owner-gated)
- **Confidence:** `HIGH` (source-level, unit/cross-store tests, and read-only local Docker Memgraph/Qdrant/Supabase baselines); `MEDIUM` (remote Railway staging/production state, not mutated)

## Code Remediations Landed

1. **Composite node identity & symmetric provenance (`backend/ingest/ontology_writer.py`):** `:base` nodes now merge on `{entity_id, tenant_id, corpus_id}` with `rights_status`, `review_status='pending'`, `release_status='pending'`, `ontology_version`, and `provenance_kind`; edge `MATCH` requires matching `(tenant_id, corpus_id)` endpoints and LLM triples consistently carry `evidence`.
2. **Fail-closed default graph reads (`backend/app/config.py`, `backend/services/ontology_exporter.py`, `backend/app/api/kg.py`, `backend/app/api/chat.py`):** Added `graph_allow_legacy_null: bool = False`. Legacy `NULL` `tenant_id`/`corpus_id`/`rights_status`/`review_status`/`release_status` properties are rejected by default across `OntologyExporter`, `/api/kg/subgraph`, `/api/ontology/version`, and `/api/admin/concept-graph`, and `/api/admin/concept-graph` projects optional provenance metadata (`source_id`, `source_version`, `source_hash`, `evidence_id`, `provenance_kind`).
3. **Governed synthetic community lifecycle (`backend/services/memgraph_community_service.py`, `backend/app/api/admin.py`):** `_run_community_pipeline_tx` now marks synthetic Louvain `:Community` nodes `rights_status='unverified'`, `review_status='pending'`, `release_status='draft'`, `provenance_kind='louvain_synthetic_summary'`, `ontology_version`, and `source_entity_ids`. `retrieve_community_summaries` requires `c.release_status = 'active'` alongside `licensed`/`approved`; added `/admin/ontology/communities/{community_id}/approve` and `/reject`.
4. **TU graph builder missing-rights & scope hardening (`backend/scripts/ops/build_teaching_unit_graph.py`, `scripts/ops/build_teaching_unit_graph.py`, `backend/config/teaching_unit_graph_queries.json`):** Removed `"licensed"` default for missing rights (`_check_rights` rejects missing/non-licensed), rejected unscoped payloads by default unless `--allow-legacy-unscoped` is passed, propagated canonical provenance via `stamp_teaching_unit_provenance`, and maintained X1 cross-tree byte parity.
5. **Decoupled OKF lifecycle & adapter provenance (`backend/app/api/admin.py`, `backend/services/memory/compiler.py`, `backend/services/evidence_adapters/okf_adapter.py`):** `/admin/okf/review/{id}/approve` now transitions to `approved` without auto-compiling/publishing; added explicit `/admin/okf/review/{id}/publish` requiring compiled + approved state; `compiler.py` retains `tenant_id`, `corpus_id`, `source_id`, `rights_status`, `domain_rights_status`, and `lifecycle_state` in `compiled.json`; `OKFEvidenceAdapter` never synthesizes `"licensed"` and rejects unscoped/unlicensed entries under governed/enforced posture.
6. **Gated Qdrant reindex validation (`backend/scripts/ops/reindex_corpus.py`, `scripts/ops/reindex_corpus.py`):** `validate_collection` now validates point payload integrity (rejecting revoked/quarantined/retired-chunker/empty-text points), supports `--plan-checkpoint` from `plan_governed_qdrant_release.py` to gate on `eligible_points` + `expected_point_ids_sha256`, computes `fingerprint_from_points`, and keeps X1 byte parity.
7. **Cross-store takedown propagation & env parity (`backend/services/corpus_takedown.py`, `.env.example`, `backend/.env.example`, `backend/tests/test_cross_store_canonical_lifecycle.py`):** `CorpusTakedownEngine` now propagates revocations to Memgraph (nodes & edges with readback verification) and OKF (`staging/_revoked` + compiled cache invalidation); removed obsolete Ollama configuration from `.env.example` and documented `GRAPH_ALLOW_LEGACY_NULL=false`.

## Remaining Operational / Owner-Gated Items (`NOT DONE` Live Data State)

- Live Docker baseline remains unchanged (no unauthorized data mutation performed): `0` `:Community` nodes (`6,423` `:base` nodes with orphaned `community_id`), `2,999` legacy `:TUTeachingUnit` nodes with `NULL` governed fields, `0` `:GovernedEvidenceProjection` nodes, `0` `governed_evidence_*` Qdrant collections, `0` rows across the 7 Supabase governance tables, and `493` unverified legacy `compiled.json` entries.
- Owner approval is required to run live migrations/drills, backfill or quarantine legacy Memgraph/OKF data, enable `multitenancy_guard_mode=enforce` / `canonical_evidence_*`, and execute a live Qdrant candidate build & promotion.

## Verification Executed

- `PYTHONPATH=backend pytest -q --disable-warnings ...` (26 workstream test suites): **`281 passed, 2 skipped`** (2 skipped in `test_graph_scope_all_paths.py` / `test_governed_memgraph_projection.py`? Verified 281 passed, 2 skipped in 16.98s).
- Self-checks on Python 3.12 (`ontology_writer.py`, `kg_expansion.py`, `qdrant_version_check.py`, `collection_fingerprint.py`, `plan_governed_qdrant_release.py --help`): all exited `0`.
- Static migration check (`212` SQL files in `supabase/migrations/`): `0` duplicate timestamps; `6` legacy 2026-07..2026-10 `CREATE TABLE` migrations lack `ENABLE ROW LEVEL SECURITY` in their creation file.

## Post-Remediation Addendum (2026-12-10)

Six residual gaps identified by the first verification pass were closed in the working tree and re-verified:

1. **`GET /admin/ontology/communities` list endpoint** (`backend/app/api/admin.py:1685`): lists synthetic communities through `MemgraphCommunityService.list_communities`; returns a degraded envelope (`communities: []`, `degraded: true`) when the graph is unavailable rather than inventing data.
2. **OKF publish hardening** (`backend/app/api/admin.py`): `/admin/okf/review/{id}/publish` now requires approved + compiled state **and** an audit-ledger / `okf_review_queue` transition, so a publish cannot happen without a recorded reviewer decision.
3. **Reindex schema-plan gate** (`backend/scripts/ops/reindex_corpus.py` + root twin): compares `qdrant_schema_plan_sha256` before accepting a `--plan-checkpoint`, uses `get_parent_id_scheme()` instead of discarding it, and rejects any chunker version that is not the declared grammar (not only `proposition_v1`). Files remain byte-identical across the two trees (X1).
4. **`compiled.json` is revoked, not unlinked** (`backend/services/corpus_takedown.py`): takedown writes a `.revoked` marker and regenerates the index instead of deleting the tracked 12.5 MB artifact (X3), and the engine accepts an explicit `okf_quarantine: bool` control.
5. **Failing lifecycle fixture** (`backend/tests/test_cross_store_canonical_lifecycle.py`): the mocked `candidate` now carries `chapter` and `language`, matching the real `register_evidence_spans` RPC (`20261126130000_evidence_governance.sql`), removing the CI-red path.
6. **`B009`/format parity** (`backend/scripts/ops/reindex_corpus.py:266` and three files): `getattr(r, "id")` → `r.id`; `ruff check .` and `ruff format --check .` are clean.

### Verification re-run (2026-12-10)

- Plan 1 batch: `159 passed`; Plan 2 batch: `240 passed`; Plan 3 24-file list: `305 passed`; first-person/evidence follow-up batch: `251 passed`.
- Ingestion: `test_ingest_gap_videos_gpu.py` + `test_first_person_batch_pipeline.py` + `test_repo_layout.py` + `test_asr_cleaner.py` + `test_indexer_rights_register.py` + `test_release_corpus_manifest.py` + `test_first_person_bridge.py` → `218 passed`.
- Read-only governance checks: `check_schema_drift.py` → `No schema drift.` (212 repo migrations = 212 applied; 128 live tables). `reconcile_stores.py --check-all` (Qdrant + OKF + Memgraph) → `"drift": []`.
- Disposable multi-store runs, all in isolated `amg-*` Compose projects torn down to `0` containers / `0` volumes: `run_corpus_takedown_disposable.sh` (2 passed), `run_canonical_projection_broker_recovery.sh` (passed), `run_versioned_governed_projection_replay.sh` (2 passed), `run_evidence_cache_and_lease_race_disposable.sh` (passed), plus `test_cross_store_reconcile_disposable.py` and `test_chat_registered_evidence.py` in the evidence Compose project (3 passed).
- Rights register: owner signoff `docs/reviews/2026-12-09-new-youtube-rights-signoff.csv` carries 30 explicit `approve` rows and 24 unsigned rows. `resolve_source_rights_status` returns `licensed` for the signed 30 and `unverified` for the unsigned 24 — X40 (never default missing rights to licensed) holds.

### Still owner-gated (NOT DONE, unchanged)

The live Docker baseline remains untouched: legacy Memgraph nodes/edges keep `NULL` governed fields, no `:GovernedEvidenceProjection` nodes or `governed_evidence_*` collections exist, `compiled.json` keeps its 493 unverified legacy entries, and staging/production migrations, backfills and Qdrant candidate promotion still require explicit owner approval.

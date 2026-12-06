# ADR: Multi-guru evidence isolation and collection strategy

- **Date:** 2026-12-05
- **Decision: Proposed — Claude Opus independent review; replaces the previously planned Astra review at owner direction**
- **Base commit read:** `6aea8ee01688aaf413ff2fd63869554af1d1b49d` (branch `codex/first-person-delivery-withdrawal`)
- **Supersedes as review input:** "Shared ingestion and collection strategy — draft for Astra review" in `docs/engineering/IMPLEMENTATION_MASTER_REGISTER.md` (line 123). That draft remains the author's proposal; this ADR is the independent review of it against the code.
- **Authorization:** none. This ADR authorizes no migration, alias switch, collection creation, backfill, promotion, Railway change or serving-flag change. Every such step needs its own owner approval and the dry-run, snapshot, ask, apply sequence.

## 1. Context

### 1.1 What "guru", "tenant" and "corpus" mean in the code today

The draft and earlier notes tend to use "tenant" and "guru" interchangeably. The code does not:

| Concept | Where it lives | Role today |
|---|---|---|
| `tenant_id` | `canonical_evidence.tenant_id` (`supabase/migrations/20261126130000_evidence_governance.sql:14`), Qdrant governed payload (`backend/services/evidence_adapters/qdrant_projection.py`), Memgraph `n.tenant_id` (`memgraph_adapter.py:16`) | The organization and the scope a request is resolved under. Default and only real value: `oneness` (`backend/app/config.py:1856`). |
| `corpus_id` | `source_releases.corpus_id`, governed Qdrant payload, `resolve_active_evidence(p_ids, p_corpus_id, p_tenant_id)` | The body of sources a scope may read. Default `askmukthiguru` (`app/config.py:1848`). |
| `teacher_id` / `guru_id` | `evidence_speaker_reviews.teacher_id` (free text), `canonical_evidence.teacher_id` (nullable, `20261126000000_teaching_editorial_intelligence.sql:11`), Qdrant/Memgraph `guru_id` | Attribution of a span to a speaker inside one tenant and corpus. Values: `preethaji`, `krishnaji`, and the shared bucket `preethaji_krishnaji` (`backend/config/gurus.yaml`). |
| Rights | `source_releases.rights_status` + `rights_basis_ref` (`20261126130000…sql:3-9`) | Per release. `rights_basis_ref` is an opaque non-empty string; it does not say whose rights, for which teacher, or for which use. |

**This ADR's first conclusion:** an unrelated guru (different organization, different rights holder) must be onboarded as a **new `tenant_id` and new `corpus_id`**, not as a new `teacher_id` inside `oneness`/`askmukthiguru`. `tenant_id` + `corpus_id` is the rights and isolation boundary that every resolver already checks. `teacher_id` is an attribution attribute and is never sufficient as the isolation key.

### 1.2 Current physical state (from code and the register's local baseline)

- **Serving today** (`PRODUCTION_POSTURE`, `backend/services/first_person_serving_contract.py:767-775`): legacy fp-context harness on `first_person_v13_shadow` (4,730 points locally). Its store (`backend/services/first_person_context_store.py`) contains **no tenant or corpus condition at all** (`retrieve()` filters at `:611-622` are record type, rights flags, speaker flag and `guru_id`). The contract file (`backend/config/first_person_serving_contract.json`) requires `guru_id` but not `tenant_id` for v10–v13, and v13 has no `collection_digest`.
- **Legacy chat corpus** `spiritual_wisdom_contextual` (13,458 points): P&K-only, with mixed `teacher_id` values (root CLAUDE.md: only 4,337 of 12,904 points `ekam`).
- **Governed path** (`CANONICAL_EVIDENCE_COLLECTION`, `governed_evidence_*` prefix): canonical registry in Postgres is the authority; Qdrant, Memgraph and governed OKF are outbox projections (`evidence_enqueue` fans out to `qdrant`, `memgraph`, `okf` at `20261126130000…sql:40`). The governed collection is created only in test fixtures; no checked-in provisioning creates it or its payload indexes. Legacy spans without `evidence_id` bypass canonical enforcement when the collection is unset (`backend/services/chat_evidence.py:69-86`).
- **A second isolation mechanism** exists: `services/tenant_context.py:108-126` (`get_tenant_collection`) maps a named tenant to `{base_collection}__tenant_{id}` (collection per tenant; the legacy tenant and an empty tenant map to the base collection). It is live for the legacy chat corpus (`services/qdrant/client.py:130`, `services/qdrant/indexer.py:222`) and is the fallback in `app/api/editorial.py:267` when `CANONICAL_EVIDENCE_COLLECTION` is unset, while the governed path uses payload partitioning. Two different isolation models for one product are a risk in their own right.

### 1.3 Qdrant guidance used

Retrieved with ctx7 (`library Qdrant "multitenancy payload partitioning"` → `/websites/qdrant_tech`, then two `docs` queries; 3 commands total) on 2026-12-05:

- One collection with payload partitioning is the default for many similar tenants; create a `keyword` payload index on the tenant field with `is_tenant=true` (Qdrant ≥ 1.11) so tenant points are co-located. <https://qdrant.tech/documentation/manage-data/multitenancy/>
- Separate collections suit "a limited number of tenants that need strict isolation", different vector schemas, collection settings or collection-level permissions, at the cost of per-collection resource overhead. <https://qdrant.tech/documentation/deploy-and-scale/multitenant-search/>, <https://qdrant.tech/documentation/manage-data/collections/>
- Tiered multitenancy (user-defined sharding, a `default` fallback shard, promotion of large tenants to dedicated shards) is the growth path; it still requires the `is_tenant` index. <https://qdrant.tech/documentation/manage-data/multitenancy/>
- Use separate collections, not named vectors, for different embedding models when payload schemas differ, when testing new embeddings, or when vectors are queried in isolation. <https://qdrant.tech/documentation/faq/qdrant-fundamentals/>
- Per-tenant HNSW (`m=0`, `payload_m=16`) is an optimization only when no global search is ever run on the collection. <https://qdrant.tech/documentation/examples/multitenancy/>
- Alias switches are atomic (`POST /collections/aliases`), which is what makes collection-level rollback cheap. <https://qdrant.tech/documentation/manage-data/collections/>

This deployment authenticates the backend to Qdrant with a single service API key (`backend/docker-compose.yml:158-167`, `QDRANT__SERVICE__API_KEY` / read-only key). Qdrant's JWT-based RBAC, which can scope tokens to collections, was **not evaluated** in this review and is not configured. Collection-level permissions are the strongest argument for Option A, so if contractual isolation for a guru requires them, that is a reason to give that guru a dedicated collection plus a collection-scoped token (owner decision 6). Without RBAC, isolation from Qdrant is an **application-enforced filter in every option**, and the authoritative fence is the Postgres resolver.

## 2. Options

### Option A — One Qdrant collection (and graph namespace, OKF bundle) per guru

**Isolation.** Strongest blast-radius boundary in Qdrant: a forgotten filter returns only the wrong guru's own data. Failure mode: the collection name becomes the security boundary, chosen from config or a request. `tenant_context.py:121-126` already shows the danger: an empty or legacy-default tenant maps to the base (P&K) collection, and `TenantContext.get()` itself defaults to `oneness`, so a request that loses its tenant silently reads P&K data. (A named but unknown tenant gets its own `__tenant_x` name.) A misrouted name leaks a whole corpus, and nothing in the payload would catch it unless the payload also carries tenant/corpus.
**Rights and attribution.** Clear by construction, provided the canonical rows also carry tenant. Does not by itself fix the free-text `evidence_speaker_reviews.teacher_id`.
**Conflicting claims.** No cross-guru retrieval unless code deliberately queries several collections; conflicts surface only if the product fuses results.
**Correction/withdrawal.** The outbox has one `target_store='qdrant'` and the worker reads one `settings.canonical_evidence_collection`. Per-guru collections need outbox routing per collection, per-collection leases and per-collection reconciliation. That is new code, not configuration, and each new collection is one more place a tombstone can be missed.
**Retrieval and calibration.** Each guru can use its own embedding profile; scores are never mixed inside one HNSW index. Cross-guru search needs query fan-out and rank fusion, never score fusion.
**Migration.** Easiest for P&K: leave `first_person_v13_shadow` and `spiritual_wisdom_contextual` untouched as the P&K collections.
**Cost.** Per-collection overhead (HNSW, segments, quantization RAM, snapshots, backups). Qdrant explicitly calls this out. Acceptable for 2–5 gurus, poor for dozens. Memory is already the dominant Railway cost.
**Recovery/rollback.** Very good per guru: snapshot and alias per collection, independent restore.

### Option B — One shared multi-tenant collection with payload partitioning

**Isolation.** Depends entirely on every query carrying `tenant_id` + `corpus_id` and on the post-retrieval canonical re-check. The governed adapter already enforces both: it refuses a governed collection without explicit tenant and corpus (`qdrant_adapter.py:52-54`), filters on them, re-checks payload scope after the search (`:210`), and `EvidenceGovernanceStore.resolve` re-validates tenant, corpus, licence and hash (`evidence_governance.py:218-243`). Failure mode: one unscoped or default-scoped caller reads across gurus. Today the defaults fail **open to `oneness`** rather than closed (see gaps G6, G8).
**Rights and attribution.** Rights stay on the release and are re-resolved from Postgres, never from payload (the adapter already ignores payload licence for governed reads beyond pre-filtering). Payload `guru_id` is a discovery hint only.
**Conflicting claims.** One query can surface two unrelated teachers side by side. The disposable test treats this as the intended `teacher_scope="both"` behaviour. For unrelated gurus that must be an explicit product decision (section 9).
**Correction/withdrawal.** Matches the existing outbox exactly: one target, per-passage `projection_delivery_id` update fence (`qdrant_projection.py`), tombstone payload `domain_rights_status='unverified'` on withdrawal. Already drilled in disposable runs.
**Retrieval and calibration.** Requires one embedding profile per collection. Different gurus share an ANN graph, so a large tenant can crowd HNSW neighbourhoods; `is_tenant` indexing and tiered sharding mitigate this. Relevance thresholds (`FIRST_PERSON_RELEVANCE_MIN_SCORE`) and any future calibration profile are per-corpus quantities and must not be shared.
**Migration.** The legacy P&K collections cannot become tenants of B without a rebuild through the canonical registry, because they lack tenant/corpus payload and `evidence_id`.
**Cost.** Lowest: one index, one quantization, one snapshot.
**Recovery/rollback.** Coarser: restoring the collection restores every tenant. Per-tenant recovery is a replay from the canonical registry (already the design), not a snapshot restore.

### Option C — Shared common layer plus tenant-isolated evidence

A small shared layer (ontology concept IDs, glossary of terms, safety/crisis content, embedding/encoder configuration) is shared across gurus. Everything attributable (spans, quotes, OKF teachings, concept *assignments*, graph edges between teachings) stays tenant-isolated.

**Isolation.** Same as whichever physical layout the evidence uses (A or B). The shared layer must contain **no attributable text and no attributions**: no quotes, no "teacher says", no per-guru doctrine summaries.
**Rights and attribution.** A shared concept such as "awareness" is not shared attribution. But *declaring* that guru X's term and guru Y's term are the same concept is itself a doctrinal claim. Cross-guru concept equivalence therefore needs owner review and must be recorded per tenant (tenant-scoped assignment rows that point at a shared concept ID), never as a global merge.
**Conflicting claims.** The shared ontology lets the product show "two traditions speak about X" without merging statements. Conflicts stay as separate, separately attributed evidence. Nothing synthesizes a reconciled view (invariant 1: no LLM-authored teacher prose).
**Correction/withdrawal.** Evidence withdrawals propagate per tenant through the existing outbox. Shared-layer edits are versioned separately and must not cascade deletes into tenant data.
**Retrieval/calibration.** As A or B. Shared glossary embeddings must use the same embedding profile as the evidence they route to, or be queried separately.
**Migration.** Today's `memory/okf/` bundle is not a candidate for the shared layer: it is P&K doctrine, 97% LLM-extracted summary (invariant 12), and defaults entries to `teacher: both`. It stays P&K-tenant data.
**Cost.** Small extra (one ontology store).
**Recovery.** Shared layer is small and versioned; restore independently.

## 3. Comparison summary

| Criterion | A per-guru collections | B shared collection, payload partitioned | C shared common layer + isolated evidence |
|---|---|---|---|
| Blast radius of a missing filter | One guru's data only | All tenants in the collection | As chosen evidence layout |
| Fit with existing outbox/projection | Poor: needs per-collection routing | Exact fit | Exact fit if evidence uses B |
| Distinct embedding profiles | Native | Needs another collection per profile | As chosen |
| Withdrawal propagation | N targets to drain and reconcile | One target, already drilled | One target + versioned shared layer |
| Cost at 2–5 gurus | Acceptable | Lowest | Low |
| Cost at 20+ gurus | Poor | Good (tiered sharding) | Good |
| Per-guru snapshot rollback | Native | Replay from canonical registry | Replay + shared-layer version pin |
| Risk of implied shared attribution | Low | Medium (`"both"`, neutral ID, OKF `both`) | Medium; controlled by owner-reviewed equivalence |

## 4. Decision (proposed)

**Adopt Option C, with the attributable-evidence layer physically implemented as Option B, partitioned by `(tenant_id, corpus_id)`, and one governed collection per embedding profile.**

1. **Evidence.** Canonical Postgres registry is the only authority. Qdrant/Memgraph/OKF are projections. Unrelated gurus get their own `tenant_id` and `corpus_id`. Share a `governed_evidence_*` collection only when the embedding profile (model ID + revision, dimension, distance, sparse model) is identical. Create a separate collection when the profile, residency, security boundary or lifecycle differs. This is Option A's isolation used only where it is required.
2. **Shared layer.** Concept IDs and vocabulary only, owner-reviewed, carrying no quotes and no attribution. Cross-guru concept equivalence is a tenant-scoped, reviewed assignment. It is never a global merge.
3. **Cross-guru answers.** Not fused. The default is a single guru per answer. Any cross-guru view (research mode) is per-teacher sections with no merged ranking presented as one teaching, and is an owner decision (section 6).
4. **Cross-profile retrieval** (when ever needed): query each profile separately, fuse by rank (RRF) only, deduplicate by `(evidence_id, release_version)`, re-resolve every candidate through `resolve_active_evidence` under the request's tenant and corpus, and never compare raw scores or reuse a relevance threshold across profiles.
5. **Legacy collections stay P&K-only and frozen as tenant `oneness`**: `first_person_v13_shadow`, `spiritual_wisdom_contextual` and `memory/okf/`. No second guru is ever written into them. They are retired only once the governed path serves first-person answers under an owner-approved graded comparison.

Why not A as the default: the outbox, projection fence, withdrawal drills and adapters are all built for one target collection. A per-guru collection fleet multiplies drain/reconcile surfaces and memory cost, and it still needs the same payload and resolver checks to fail closed when a collection name is mis-routed. Why not plain B: without an explicit shared/isolated split, today's "both"/neutral-ID/OKF-`both` conventions would turn into implied shared attribution across unrelated gurus.

## 5. Invariants code must enforce

| # | Invariant | Existing enforcement point | Gap |
|---|---|---|---|
| I1 | Every evidence read is scoped by explicit `tenant_id` and `corpus_id`; a missing scope raises, it never defaults. | `QdrantEvidenceAdapter.__init__` (`qdrant_adapter.py:52-54`); `resolve_active_evidence` WHERE clause; `EvidenceGovernanceStore.resolve` (`evidence_governance.py:218-243`); `MemgraphEvidenceAdapter` requires tenant (`memgraph_adapter.py:113-117`). | G6, G8, G10 |
| I2 | Teacher identity comes from one versioned registry shared by ingestion, DB constraints and serving; unknown or unmatched teachers stay pending, never default to another guru. | `guru_registry.py` reads `config/gurus.yaml`; DB trigger fails closed for unknown first-person teachers. | G3, G4, G15 |
| I3 | Attribution authority and rights authority agree: a span's served `teacher_id` must equal the canonical row's teacher, and the release's rights basis must name that teacher and tenant. | `resolve_active_evidence` requires active + licensed + checksum + hash. | G4, G5 |
| I4 | A teacher filter never widens beyond the requested teacher(s); no global neutral bucket crosses tenants. | Harness post-check `item.teacher_id != teacher` (`unified_evidence_harness.py:397-404`). | G1, G2, G9 |
| I5 | One embedding profile per collection, declared and verified at write and read. | Serving contract `embedding_model`/`embedding_dimension` for v10–v13; `_verify_collection_dimension()` on the legacy encoder. | G7, G11 |
| I6 | Tenant field indexed with `is_tenant=true`; every mandatory filter field indexed. | `SPAN_INDEXES` for the legacy store (no tenant field). | G7 |
| I7 | Withdrawal/correction propagates by release tombstone to every projection of that tenant only, and never touches other tenants. | Outbox lease/fence, `evidence_release_changed` trigger, projection update fence on `(tenant, corpus, evidence, release)`. | Tested within one tenant only (section 7). |
| I8 | Rights are never inferred from vector payload. | Governed adapter re-resolves through Postgres. | Legacy fp-context path trusts payload `rights_cleared`/`domain_rights_status` (`first_person_context_store.py:611-614`); acceptable only while it stays P&K-only. |
| I9 | No cross-guru synthesis; conflicting claims are shown as separately attributed verbatim evidence or abstained. | Invariants 1, 15 and 21 (no LLM teacher prose, fallback off). | Product decision on `"both"` (G2). |

## 6. Enforcement gaps found in code (base `6aea8ee01`)

- **G1 — teacher filter is widened by a global shared ID.** `backend/services/evidence_adapters/qdrant_adapter.py:86-90` adds `neutral_voice_id()` (= `preethaji_krishnaji`, `guru_registry.py:141-146`) to every teacher filter. The Memgraph adapter does the same at `backend/services/evidence_adapters/memgraph_adapter.py:61` (param at `:183`). A query scoped to guru C therefore pre-selects P&K shared spans *in the same tenant*. The harness rejects them afterwards (`unified_evidence_harness.py:399`), so this is a recall/top-k crowding defect, not a confirmed leak. It also shows that "neutral" is modelled as one global bucket, not a per-tenant concept.
- **G2 — `"both"` means "every teacher in the scope".** `backend/services/unified_evidence_harness.py:266` turns `both` into no teacher filter. `canonical_guru_id`/`is_shared_guru_scope` (`backend/services/guru_registry.py:246-253`, `:477-484`) map `both/all/shared` to the P&K shared ID. `first_person_context_store.py:620-622` drops the teacher filter entirely for `both/all/""`, and `canonical_guru_id(x) or x.lower()` passes an unregistered teacher through as a raw filter value instead of refusing it. With unrelated gurus in one scope this fuses their evidence into one answer. `tests/integration/test_multiguru_evidence_disposable.py` asserts exactly this fusion.
- **G3 — teacher identity is hard-coded to P&K in three places.** `backend/domain/speaker_provenance.py:103` (`CONFIRMING_CHOICE`, used via `evidence_governance.py:198-208`); `supabase/migrations/20261205190000_sync_first_person_span_release_version.sql:31-42` and `:96`; `backend/services/guru_registry.py:197`, `:247` (P&K literals) and `services/memory/okf_store.py:367` (P&K regex). These fail closed for a new guru's first-person spans, which is safe, but they are duplicate identity lists that must collapse into the registry before onboarding.
- **G4 — speaker review is free text and decoupled from the canonical teacher.** `evidence_speaker_reviews.teacher_id` (`supabase/migrations/20261126130000_evidence_governance.sql:18-24`) has no FK to a teacher registry, no tenant column and no check that it equals `canonical_evidence.teacher_id` (`20261126000000_teaching_editorial_intelligence.sql:11`, nullable). `resolve_active_evidence` returns the review's `teacher_id` as the served attribution (`20261205200000_canonical_pdf_page_locators.sql:72`, join at `:92`). Attribution can therefore diverge from the registered teacher and from the rights basis.
- **G5 — rights basis does not name the rights holder or teacher.** `source_releases.rights_status`/`rights_basis_ref` (`20261126130000…sql:3-9`) is per release with an opaque reference; `service_role` can set `licensed` with any non-empty string (already recorded in the register). Nothing prevents one guru's release from carrying a basis that only covers another guru. `source_releases` also has no `tenant_id`; tenant lives only on `canonical_evidence` (`:14`), so the release-level rights decision is not tenant-bound.
- **G6 — scope defaults fail open to the P&K tenant.** `backend/services/tenant_context.py:41`, `:78`, `:146`, `:150` default to `settings.default_tenant_id` (`app/config.py:1856`); `resolve_active_candidates` uses `TenantContext.get()` and `default_corpus_id` when unset (`backend/services/evidence_governance.py:328`); several retrieval call sites do the same (`backend/rag/nodes/retrieval.py:527-528`, `:1300-1301`). `multitenancy_guard_mode` defaults to `"log"` (`app/config.py:1858`), so an unscoped call only warns.
- **G7 — no tenant index and no profile check on the governed collection.** No `is_tenant` index exists anywhere in `backend/` or `scripts/`. Governed collections are created only in test fixtures, without payload indexes. `GovernedQdrantProjection.__init__` (`qdrant_projection.py:32-35`) checks the name prefix and alias but neither the vector size/model nor indexes; the projected payload carries no embedding-profile field.
- **G8 — the live first-person store has no tenant or corpus scope.** `backend/services/first_person_context_store.py:611-622` (zero occurrences of `tenant` in the file). `config/first_person_serving_contract.json` does not require `tenant_id` for any collection, and v13 declares no `collection_digest`.
- **G9 — OKF `both` matches any teacher.** `backend/services/memory/okf_store.py:128-129` defaults an entry's teacher to `both`, and `_matches_teacher` (`:528-542`) returns True for `both` entries against any requested teacher and matches by substring (`preetha`, `krishna`). The OKF bundle has no tenant field. Every P&K `both` entry would route for any new guru.
- **G10 — Memgraph evidence reads scope by tenant but not corpus.** `memgraph_adapter.py` filters `tenant_id` (`:16`, `:24`) with no `corpus_id` condition, unlike Qdrant and Postgres. The canonical re-resolve catches it, but discovery is wider than the scope.
- **G11 — governed OKF similarity checks only vector length.** `supabase/migrations/20261126134000_evidence_okf_reviews.sql:131` compares `cardinality(p.embedding)=cardinality(p_vector)`. A different model with the same dimension would be scored as if compatible. `:130` also lower-cases the review's teacher only on one side.
- **G12 — two isolation mechanisms.** `backend/services/tenant_context.py:108-126` (`get_tenant_collection`: collection per named tenant, legacy/empty tenant maps to the base P&K collection) is used by the legacy chat client and indexer (`services/qdrant/client.py:130`, `services/qdrant/indexer.py:222`) and as the editorial fallback (`app/api/editorial.py:267`), while governed evidence uses payload partitioning. The ADR must name one model per store before a second tenant exists.
- **G13 — unattributed evidence can pass the harness in `both` scope.** With no speaker review, `resolve_active_evidence` returns `teacher_id = null`. With `teacher = None` (`both`) and `HarnessConfig.require_speaker_verified=False` (`unified_evidence_harness.py:164`), the `:397-404` check does not reject it. Downstream callers may add checks; this was not traced end to end.
- **G14 — the legacy path bypasses the canonical fence.** `backend/services/chat_evidence.py:69-86`: when `CANONICAL_EVIDENCE_COLLECTION` is unset and spans carry no `evidence_id`, delivery falls through to `FPContextHarness`. That path is acceptable only while it is P&K-only (decision 4.5).
- **G15 — ingestion defaults unmatched sources to P&K.** `backend/services/teacher_attribution.py:152-154`: when no registered teacher, organization or external-source entry matches the source metadata, `resolve_teacher_attribution` returns the shared P&K ID (`preethaji_krishnaji`, attributed to both founders) instead of "pending". The module self-check asserts this (`:162`, an unrelated title resolves to `preethaji_krishnaji`). Callers include `backend/ingest/video_pipeline.py:483` and `backend/ingest/pipeline.py:3634`. A second guru's source without matching metadata would be registered as a P&K teaching. This is the most serious attribution gap for multi-guru ingestion: it is a misattribution at write time that no serve-time check can detect, because the stored teacher looks valid.

## 7. Required tests before onboarding a second, unrelated guru

The existing `backend/tests/integration/test_multiguru_evidence_disposable.py` (run via `run_multiguru_evidence_disposable.sh`) proves useful mechanics: canonical re-resolve, unlicensed payload decoy rejection, multi-store dedup by `evidence_id`, and a separate tenant not leaking. It is **not sufficient**, because:
- both fixture gurus share one tenant and one corpus, so tenant isolation between the gurus themselves is never tested;
- it asserts `teacher_scope="both"` fusion of unrelated gurus as the passing outcome (G2);
- it uses no `first_person_span`, so the hard-coded teacher-code path (G3) is never exercised;
- it seeds no in-tenant decoy with `guru_id = neutral_voice_id()` (G1), no OKF entry (G9), no withdrawal and no second embedding profile.

Required additions (all synthetic, disposable stores, no hosted writes):
1. **Tenant-per-guru isolation:** guru A and guru C in different tenants/corpora with identical vectors; every adapter (Qdrant, Memgraph, governed OKF) and the resolver returns only the scoped tenant's IDs, including under `teacher_scope="both"`.
2. **Neutral-bucket widening:** an in-tenant P&K-shared decoy must not appear in guru C's candidate list *before* canonical re-resolve (fails today, G1).
3. **Unscoped caller fails closed:** a call with no tenant/corpus raises, rather than resolving as `oneness` (fails today, G6), with `multitenancy_guard_mode=enforce`.
4. **Attribution/rights consistency:** a speaker review naming a different teacher than `canonical_evidence.teacher_id`, or a release whose rights basis does not cover the teacher, is refused (fails today, G4/G5).
5. **Withdrawal isolation:** withdraw and correct guru C's release; outbox drains tombstone only tenant C points in Qdrant, Memgraph and OKF; tenant A results are byte-identical before and after; replay after a mid-drain restart.
6. **Embedding-profile guard:** projection into a collection whose vector config differs from the declared profile refuses to write; a cross-profile query uses rank fusion only (G7/G11).
7. **OKF teacher scope:** a `both` entry from tenant `oneness` never matches guru C (fails today, G9).
8. **Legacy store freeze:** a guard test that `first_person_v13_shadow`/`spiritual_wisdom_contextual` writers reject any `guru_id` outside the P&K registry entries.
9. **First-person span path for a non-P&K teacher:** registration through `register_evidence_timed_source` succeeds only after the registry-driven identity replaces the P&K literals, and still rejects unknown teachers.
10. **Per-tenant retrieval quality and calibration:** a held-out, human-labelled set per guru (not AI-authored labels, invariant 3) measured in single-guru mode and with the second tenant present. Guru A's metrics must not regress beyond an owner-set tolerance. Relevance thresholds are tuned per corpus.
11. **Outage drills per tenant:** Qdrant, PostgREST and Memgraph outage returns abstention for both tenants without cross-tenant fallback.
12. **Ingestion attribution fails closed:** ingesting a non-P&K source with no matching speaker/title/channel metadata leaves attribution pending and the release unservable; it never defaults to the P&K shared ID (fails today, G15). The `teacher_attribution.py` self-check that asserts the P&K default changes with it, scoped to the `oneness` tenant only if the owner keeps that default for P&K.

## 8. Migration path (not authorized; for planning only)

1. Fix G1–G15 behind tests (section 7). No data change.
2. Provision a versioned shadow `governed_evidence_<profile>_v1` with `tenant_id`/`corpus_id` keyword indexes (`is_tenant=true` on `tenant_id`), all mandatory filter indexes, and a declared profile in the serving contract.
3. Register P&K sources through the canonical registry under `oneness`/`askmukthiguru`; compare source counts and checksums against `first_person_v13_shadow`; run interruption, resume, correction, withdrawal and outage drills; graded comparison against the frozen v13 posture.
4. Keep `first_person_v13_shadow` and its rollback posture untouched as the rollback pointer until the owner approves promotion.
5. Only then register a second guru under its own tenant/corpus, after the owner decisions below.

## 9. Owner decisions required

1. **Cross-guru answers:** may one response ever contain two unrelated gurus? Proposed default: no. Research mode, if allowed, shows separately attributed per-teacher sections, never one fused ranking or synthesis. Conflicting claims are shown side by side or abstained.
2. **Teacher-identity registry and review policy:** who may register a teacher, which voice/human verification methods count for that teacher, and who signs speaker reviews.
3. **Rights-basis schema:** a machine-readable record naming rights holder, teacher(s), tenant, permitted uses (excerpt text, audio playback) and expiry, which the resolver checks. This is the 26.1.3 dependency already noted in the register.
4. **Shared-layer scope:** which concepts and glossary terms are shared, and who approves cross-guru concept equivalence.
5. **Legacy freeze:** confirm that `first_person_v13_shadow`, `spiritual_wisdom_contextual` and `memory/okf/` stay P&K-only until the governed path is promoted.
6. **Collection policy:** whether a second guru with the same embedding profile shares the governed collection (proposed) or gets a dedicated one for contractual isolation, and the tolerance for per-tenant retrieval regression.
7. **Fate of `tenant_context.get_tenant_collection`:** keep it for the frozen legacy chat corpus only, or retire it, and remove the editorial fallback to it (G12).

## 10. Consequences

- Positive: reuses the outbox, fence, resolver and adapters that already have disposable evidence; one place (Postgres) decides rights and attribution; per-tenant recovery is replay from the registry.
- Negative: payload partitioning puts the blast radius of a missed filter on all tenants of a collection, so I1 must fail closed and be guarded by tests and `enforce` mode before any second tenant is written. Per-tenant snapshot restore is not available; recovery is replay.
- Neutral: the legacy P&K serving path is unaffected until promotion.

# Governed ingestion across teacher domains

## Collection design

Use one canonical passage contract across chat, first-person and Editorial. PostgreSQL authorizes source release, rights, speaker, passage and withdrawal. Qdrant supplies discovery pointers. An active vector, speaker label or title cannot establish authorization.

Keep the existing legacy and governed collections physically separate. Combine their capabilities through schema-specific discovery adapters and a new versioned governed projection. For shadow comparison, link a legacy result through an explicit versioned crosswalk to a current canonical passage using the same authorized scope, release, source checksum, exact UTF-8 text and coordinates. An unmapped legacy point cannot corroborate a governed claim. A denied canonical ID must never fall back to an ID-less legacy path. Retain verbatim spans and parent windows, semantic retrieval and canonical source identity. Import legacy references as candidates requiring reconciliation to original media, signed rights and passage coordinates. Re-embed eligible canonical text under the pinned build contract. Never treat an existing legacy point as a rights or speaker decision. Deduplicate by canonical passage identity inside scope.

Astra's architecture review separates source ownership and licensing, exact passage identity, and the speaker reviewed for that span. A shared source can contain different speakers at different coordinates. Unattributed, mixed, and conflicting spans cannot support a named quotation. Reuse across tenants requires an independently authorized release. Preserve the current cross-tenant registration refusal and historical collision quarantines while designing any future scoped identity migration.

Use separate dimensions for authenticated tenant, corpus, teacher domain and reviewed speaker. A tenant may be authorized for multiple teacher domains. A teacher label cannot grant that access. Require explicit authorized scope for search, update and replay, and recheck returned identifiers against SQL. Cross-domain comparisons only use domains the caller may access and retain attribution for each excerpt.

For compatible rights and operational policies, initially use one physical collection per schema and model generation with tenant and corpus payload indexes. Use separate collections or deployments for incompatible schemas or stronger isolation requirements. Shared indexing can blend sparse IDF statistics, so measure small and large domains independently before introducing a sparse lane. The existing projection writes dense vectors. Trial sparse retrieval only after it has its own defined writer, fingerprint and ablation. [Qdrant multitenancy](https://qdrant.tech/documentation/manage-data/multitenancy/) · [Qdrant model migration](https://qdrant.tech/documentation/tutorials-operations/embedding-model-migration/)

## Intake and release quality

1. Register the original artifact, checksum, tenant, domain, acquisition provenance and immutable source version. Preserve originals and store corrections as new versions.
2. Normalize transcript or document structure with pinned tools. Record language, chunker, stable offsets, timing and confidence. Run deterministic checks for corruption, duplicate identifiers, source mismatch, bad timings, decoder repetition and generated artifacts. Persist rejected coordinates and reasons. A mixed batch reports partial completion.
3. Join rights from the curated register. Resolve speaker at the span level. Route unidentified or disputed material to review or quarantine according to the lane. Never promote a missing decision to approval. Keep release decisions auditable and allow revocation to supersede prior approvals.
4. Authorize canonical spans and generate versioned downstream projections. Track per-generation coverage, retries, fences, missing IDs and drift. A release manifest binds the source and review fingerprints, corpus, chunker, embedding revisions and physical target. Keep the current read target available until candidate validation and authorized promotion.
5. Compare legacy and governed retrieval against the same authorized, labeled cases. Measure exact quotation reconstruction, attribution, consent and tenant isolation, retrieval recall, abstention, language, latency and graph or sparse contribution by domain. Cross-domain leakage and stale rights are hard failures.

## Engineering acceptance

- The release planner and disposable Qdrant builder require the additional PostgreSQL driver pinned in [the operator requirements](../../scripts/ops/requirements-governed-qdrant.txt). Use a disposable test environment with the backend dependencies and an empty PostgreSQL and Qdrant stack for lifecycle acceptance.
- Luna owns the disposable versioned builder and registry comparison. Exercise two unrelated teacher domains and a foreign tenant, interrupt the build, resume, and process real leased correction and withdrawal. Compare IDs, payloads and digests with current canonical data. Keep the existing read target unchanged.
- Terra owns entry-point integration and ingestion quality after the build contract stabilizes. Reuse the same authorized test release through normal chat, source-only first-person and Editorial. Exercise original and corrected passages, unknown speakers, duplicate identities, a mixed batch and one unavailable store.
- Sol reviews routine implementation and verification. Astra reviews scope, authority and write-fence boundaries and independently reviews the combined exact candidate at the end. Production data admission and hosted cutover require the separate owner gates.

See the [implementation register](IMPLEMENTATION_MASTER_REGISTER.md) and [acceptance audit](GOAL_ACCEPTANCE_AUDIT_2026-11-28.md), especially §§26.1–26.4, 26.8 and 26.9. This design is an implementation input. The disposable rebuild and multi-domain journey remain open.



## 26.3 — Serving, chat, and evidence gates (partial result)

**Scope reviewed:** Open engineering rows 26.3.1 and 26.3.5–26.3.8, with source/tests/runbooks for serving, citation freshness, output rails, cache boundaries, abstention, epistemic metadata, and outage validation. Retrieval planning (26.3.3) and observability (26.3.9) were outside this lane's assigned serving/evidence subset. No tests or services were run.

**Visible summary:** The audit found one concrete fail-open defect in the first-person bridge output rail. Current source/tests otherwise show implementation for canonical freshness, withdrawal checks, cache bypass/revalidation, abstention, and epistemic wire metadata. Acceptance for reviewed rows still depends on candidate-specific, real-disposable, approved-data, hosted, or human evidence. No row was closed or promoted.

**Visible finding detail:** `backend/app/pipeline/stages/first_person_bridge.py:2119-2125` reportedly declines only when the rail returns a dict with truthy `blocked`; `None`, `{}`, a dict missing `blocked`, or `blocked: null` falls through and may serve the clip. The audit contrasts this with `backend/app/api/first_person.py:693-710`, which accepts only a dict whose `blocked` is exactly `False`. Existing bridge tests reportedly cover only an explicit blocked verdict (`backend/tests/test_first_person_bridge.py:694-700, 1438-1453`). Suggested minimum is to fail closed unless the verdict is a dict and `verdict.get('blocked') is False`, decline on rail exceptions, and add parameterized malformed-verdict tests.

**Not yet captured:** The remaining findings, exact validation commands, dependency/blocker arrays, and full structured JSON are not present in the truncated child-job card. This section is advisory and partial; it is not implementation approval.

## 26.4 — Ingestion and canonical source pipeline (partial result)

**Scope reviewed:** Open engineering rows in §26.4; relevant ingestion adapters, quality/rejection persistence, PDF intake, playlist/scheduler, worker routing/retry, ASR, and associated tests/runbooks. No tests or drills were run; no files, services, databases, migrations, CI, or statuses were changed.

**Visible summary:** The audit reports gaps involving PDF correction identity, contextual re-ingest retry boundaries, rejection provenance defaults, and ASR measurement, plus unresolved first-person lineage reconciliation defects. Playlist/scheduler and rejection-ledger evidence includes FIXTURE and REAL disposable synthetic-data results, not approved data or exact-head verification. It flagged stale documentation: closure-table basis says `58a5a4f04` and the master-register candidate says `9e7e133f`, while actual HEAD is `acc742241b4ed7d0726a46412aea69570f286ec2`. No §26.4 row was closed or promoted.

**Visible finding detail:** For 26.4.1 / 26.4.4, the audit reports that PDF upload cannot represent correction of an existing logical document: `backend/ingest/canonical_pdf_intake.py:123-130` makes canonical URI/object key content-hash based; `:289-310` and `:394-400` use the hash as source identity; the upload route passes tenant/corpus/hash at `backend/app/api/ingest.py:606-619`; current SQL repeats that identity at `supabase/migrations/20261208070000_pdf_orphan_fence_v4.sql:173-176`. The visible excerpt says changed bytes therefore create an unrelated source identity/release rather than a correction/supersession.

**Not yet captured:** Remaining findings, exact validation commands, dependency/blocker arrays, and full structured JSON are not present in the truncated child-job card. This section is advisory and partial; do not treat the proposed work as authorized implementation.


## 26.5 — Remaining-lane audit append (2026-12-08, current HEAD `acc742241b4ed7d0726a46412aea69570f286ec2`)

The following are fresh, bounded, non-hosted audits for the three remaining non-duplicated lanes. The prior sections above remain historical/advisory evidence and were not overwritten. No product code, CI workflow, hosted system, production state, human-review packet, release manifest, commit, push, merge, or deployment was changed.

### Canonical evidence audit

```json
{
  "id": "pr133-canonical-evidence-2026-12-08",
  "name": "Canonical evidence identity, freshness, withdrawal, and delivery fencing",
  "status": "PARTIAL",
  "summary": "Current source and focused tests show substantial fail-closed canonical identity, rights, freshness, cache revalidation, and dead-letter supersession controls. The lane is not release-closed because real concurrent outbox lease/race behavior, exact-candidate delivery replay, hosted withdrawal, and approved release validation remain unproven.",
  "findings": [
    {
      "severity": "P1",
      "finding": "The canonical adapter refuses incomplete or mismatched release identity, evidence identity, source version, content hash, quote text, speaker identity, rights, and verified chunker metadata rather than reconstructing them. See backend/services/first_person_canonical_adapter.py:141-160, 214-292.",
      "failure_scenario": "A stale, cross-release, speaker-conflicting, or unverified span reaches the adapter and is refused; this is positive control evidence, not proof that every production caller uses the adapter.",
      "next_step": "Run the real-store disposable replay and prove every production delivery path, including legacy clips and cache hits, is covered by the same canonical fence."
    },
    {
      "severity": "P1",
      "finding": "Citation freshness and legacy withdrawal fencing are implemented, including cache bypass/retry when a cached first-person result is no longer current. See backend/services/chat_evidence.py:262-345 and :630-686.",
      "failure_scenario": "A withdrawal or rights change between retrieval and delivery is correctly intended to produce refusal or a cache bypass, but the bounded local suite does not prove the race against a live registry and cache/outbox combination.",
      "next_step": "Add and run a real disposable withdrawal-during-delivery drill with registry mutation, exact-cache hit, concurrent outbox delivery, and observed no-serve result."
    },
    {
      "severity": "P1",
      "finding": "Dead-letter recovery now requires a strictly higher pending successor, same target/source/evidence, an actor and reason, and an append-only supersession audit row. See supabase/migrations/20261207160000_evidence_delivery_supersede.sql:37-102.",
      "failure_scenario": "The SQL contract is guarded against replaying an equal or lower delivery ID, but no fresh hosted migration execution or concurrent claim/supersede race was performed in this audit.",
      "next_step": "Execute the migration and a disposable PostgreSQL concurrency drill, then collect hosted migration/version and delivery-fence evidence before closure."
    },
    {
      "severity": "P2",
      "finding": "The prior handoff contains an older advisory first-person output-rail concern; the current bounded canonical suite did not retest the complete bridge output-rail matrix. Current bridge source does apply an output rail to related clips at backend/app/pipeline/stages/first_person_bridge.py:1257-1284.",
      "failure_scenario": "Malformed or unavailable rail verdict behavior could still differ between the main answer and related-clip path if not covered by the full parameterized matrix.",
      "next_step": "Retain the prior concern as unresolved until malformed, exception, and unavailable verdict cases are covered on the current candidate."
    }
  ],
  "fresh_checks": [
    "168 passed, 4 skipped in 3.44s: tests/test_fp_canonical_adapter_e2e_20261207.py, tests/test_first_person_canonical_parity.py, tests/test_breath_teaching_grounding.py, tests/test_evidence_contract_parity_20261204.py, tests/test_evidence_governance_store.py, tests/test_evidence_supersede_admin_route.py, and tests/test_governed_memgraph_projection.py.",
    "Corrected Ruff check passed on all inspected canonical, evidence, evaluation, and privacy paths.",
    "git diff --check passed.",
    "The test process emitted background graph-warmup logging-after-capture errors after assertions completed; they did not change the 168-pass/4-skip result and are recorded as a reliability limitation rather than a test failure."
  ],
  "evidence_limits": [
    "Unit/fixture tests only; no hosted database, Qdrant, Redis, or production registry was used.",
    "No real concurrent lease-expiry, claim, supersede, cache-withdrawal, or stale-delivery race was executed.",
    "Prior checkpoint evidence targets older HEAD e5057fe6636c0c5d4dcf692bf3791540c6874988 and is historical, not exact-candidate evidence.",
    "No approved human attribution/release decision or hosted withdrawal proof was created."
  ],
  "recommended_next_steps": [
    "Run the isolated disposable PostgreSQL/Qdrant/Redis delivery replay and withdrawal race.",
    "Run current-head bridge malformed-output-rail tests and exact-cache withdrawal tests.",
    "Obtain hosted migration, registry, and release-candidate evidence before changing any release status."
  ]
}
```

### Privacy and erasure audit

```json
{
  "id": "pr133-privacy-erasure-2026-12-08",
  "name": "Privacy export, pagination, account deletion, consent, and erasure coverage",
  "status": "PARTIAL",
  "summary": "Focused current-head privacy, export, Second Brain, canonical-memory, learning-path, and compliance tests pass, and the implementation has explicit tenant/user scoping and erasure controls. Export and erasure are not complete evidence because the Edge export explicitly marks snapshots inconsistent, excludes vault and full queue payload state, and hosted Edge/queue/worker/account-deletion coverage was not proven.",
  "findings": [
    {
      "severity": "P1",
      "finding": "The export contract explicitly documents omitted queue payload fields and excludes encrypted Second Brain vault nodes/relationships at supabase/functions/export-my-data/handler.ts:12-14. It also returns snapshot_consistent: false and export_complete: false at :493-497.",
      "failure_scenario": "A user receives a syntactically successful export that cannot certify a consistent point-in-time view and does not contain all queue/vault data needed for complete portability or audit reconciliation.",
      "next_step": "Define and implement a bounded snapshot/token protocol across Edge tables, queues, and vault export, or keep the export explicitly non-complete and block any compliance-complete claim."
    },
    {
      "severity": "P1",
      "finding": "Second Brain export counts corrupt rows and reports export_complete only when counts reconcile and corruption is zero, while still returning snapshot_consistent: false. See backend/services/second_brain/second_brain_service.py:750-764.",
      "failure_scenario": "Concurrent insert/delete or a partially failing read can produce a non-snapshot export; a successful vault/vector deletion can also leave a DB row without its embedding if the subsequent DB deletion fails, as documented at :609-614 and :633-652.",
      "next_step": "Add an idempotent erasure receipt/state machine spanning vector, database, outbox, pending extraction, cache, and worker paths, with a retry/reconciliation proof."
    },
    {
      "severity": "P1",
      "finding": "Current canonical-memory deletion is user/tenant scoped and performs index deletion, but the audit did not establish hosted account-deletion completion across memory_outbox, pending_extractions, follow-up stores, worker retries, compliance logs, and all external projections. Relevant routes are backend/app/api/canonical_memory.py:835-915 and export queue reads at :408-410.",
      "failure_scenario": "A deleted user can remain represented in a pending queue, retry payload, worker-owned projection, or hosted service even when the primary canonical-memory rows are gone.",
      "next_step": "Run an isolated end-to-end account deletion drill with seeded rows in every queue/store, forced worker retry, repeated deletion, and post-deletion searches on every projection."
    },
    {
      "severity": "P2",
      "finding": "Compliance-log erasure uses pseudonymous tombstones and retention cleanup rather than claiming legal certification; the implementation itself states that controls do not certify legal compliance at backend/services/compliance_logger.py:5 and retains linkable erased-user pseudonyms per :332.",
      "failure_scenario": "Operational audit evidence may be mistaken for complete legal erasure or unlinkability when residual pseudonymous records are intentionally retained.",
      "next_step": "Have the owner/privacy reviewer approve the retention, tombstone, and legal-basis policy and bind it to the release packet."
    }
  ],
  "fresh_checks": [
    "117 passed in 3.16s: tests/test_compliance_logger_privacy_erasure.py, tests/test_memory_erasure_compliance_log_hook.py, tests/test_privacy_gdpr_erasure_parity_20261205.py, tests/test_second_brain_export_pagination.py, tests/test_canonical_memory_api.py, tests/test_learning_path_store.py, and tests/test_learning_paths_api.py.",
    "Corrected Ruff check passed on all inspected privacy and supporting paths.",
    "git diff --check passed.",
    "Source inspection confirmed stable ID/cursor pagination in the canonical-memory export helper at backend/app/api/canonical_memory.py:1051-1090, but this does not establish a global cross-store snapshot."
  ],
  "evidence_limits": [
    "No hosted Supabase Edge invocation, production account deletion, or external worker/vector-store erasure was performed.",
    "No full cross-store seeded disposable erasure drill was run in this bounded audit.",
    "Passing tests validate local behavior and contracts, not legal sufficiency, tenant-wide historical deletion, or hosted deployment parity.",
    "Prior privacy checkpoint findings remain historical/non-exact-candidate where they reference older HEAD."
  ],
  "recommended_next_steps": [
    "Specify the export completeness/snapshot contract and make omitted sections machine-visible in the release gate.",
    "Run the full disposable account-deletion and retry-reconciliation drill across queues, vault, vectors, caches, logs, and projections.",
    "Obtain hosted Edge/function/version evidence and privacy-owner sign-off before any compliance-complete or release-ready claim."
  ]
}
```

### Evaluation and reliability audit

```json
{
  "id": "pr133-evaluation-reliability-2026-12-08",
  "name": "Governed retrieval evaluation, packet integrity, replay, CI, and reliability controls",
  "status": "PARTIAL",
  "summary": "Current code enforces collection fingerprints, mechanical failures, paired graph-ablation arms, evidence fingerprints, stable replays, and refusal of unverified packet creation. Focused tests and workflow inspection pass, but no exact-candidate collection run, approved human labels, full CI run, hosted SLO/load evidence, or release-promotion decision was produced.",
  "findings": [
    {
      "severity": "P1",
      "finding": "Review-packet creation requires a nonempty collection fingerprint and stable four-arm ablation replays, with mechanical failures rejected at scripts/ops/build_retrieval_review_packet.py:49-98. The evaluation output still labels human quality UNVERIFIED at backend/evaluation/governed_retrieval.py:138-142.",
      "failure_scenario": "A mechanically reproducible retrieval run can be mistaken for answer-quality or attribution certification without completed human labels and reviewer thresholds.",
      "next_step": "Run the exact candidate against an approved corpus, complete the human review packet through the authorized gate, and require explicit reviewer thresholds before promotion."
    },
    {
      "severity": "P1",
      "finding": "The read-only fingerprint tool refuses unreachable collections and refuses retrofitting after a report exists, at scripts/ops/collection_fingerprint.py:41-41 and :164-200. The current audit did not produce a new collection fingerprint or graded report.",
      "failure_scenario": "Historical or fixture evidence can remain technically valid for its old collection while being incorrectly read as evidence for current HEAD or a changed collection.",
      "next_step": "Generate a fresh fingerprint before the candidate run, bind it to the manifest, and reject any report whose collection, point count, or ID digest differs."
    },
    {
      "severity": "P1",
      "finding": "CI has explicit job timeouts and cancellation concurrency, including evaluation at .github/workflows/eval-gate.yml:10-24 and test faulthandler timeouts at .github/workflows/lint-test.yml:159-171, but cancellation can discard in-flight evaluation artifacts.",
      "failure_scenario": "A superseded or cancelled workflow may leave no complete artifact, while local background graph-warmup logging-after-capture shows the suite has asynchronous cleanup noise that can obscure the terminal result.",
      "next_step": "Make cancellation state and partial-artifact status explicit in the release gate; preserve failure artifacts on cancellation where possible and add a bounded async-cleanup regression."
    },
    {
      "severity": "P1",
      "finding": "Reliability workflow configuration contains bounded nightly evaluation/load jobs and concurrency gates, but this audit did not execute the disposable load, outage, hosted alerting, or SLO evidence path.",
      "failure_scenario": "Passing unit tests can coexist with provider outage, queue saturation, latency-tail, alert-delivery, or hosted configuration failures.",
      "next_step": "Run the isolated disposable observability/load/outage runners and attach current-head artifacts; then obtain hosted alert routing and SLO evidence."
    }
  ],
  "fresh_checks": [
    "115 passed in 6.42s: tests/test_governed_retrieval_evaluation.py, tests/test_retrieval_review_packet.py, tests/test_collection_fingerprint_2026_11_14.py, tests/test_release_corpus_manifest.py, tests/test_alerting_pipeline.py, tests/test_observability_coverage_20261204.py, tests/test_outage_matrix_20261204.py, and tests/test_ci_release_invariants_job.py.",
    "Corrected Ruff check passed across inspected evaluation/reliability source and tests.",
    "git diff --check passed.",
    "Static workflow scan found explicit timeout-minutes, pytest faulthandler timeouts, load concurrency gates, and cancel-in-progress controls in the inspected workflows."
  ],
  "evidence_limits": [
    "No current exact-candidate Qdrant collection fingerprint, graded manifest, or approved human answer/citation/attribution labels were generated.",
    "No complete CI workflow run was executed from this desktop audit.",
    "No hosted SLO, alert-routing, provider-outage, or production load evidence was collected.",
    "The focused tests are local unit/fixture evidence and cannot authorize release promotion."
  ],
  "recommended_next_steps": [
    "Run the exact-candidate governed retrieval evaluation with collection and implementation fingerprints, paired replay, and approved corpus inputs.",
    "Complete human review packets and apply the owner-approved answer-quality, citation, and attribution thresholds.",
    "Run current-head disposable load/observability/outage checks and a complete CI evaluation gate, preserving artifacts for cancellations and failures."
  ]
}
```

**Combined disposition:** all three remaining lanes were audited without duplicating the five completed groups. The fresh local evidence is strong for the inspected contracts and focused tests, but the three lanes remain `PARTIAL`; this append does not close PR rows, authorize release, certify privacy/legal compliance, or establish hosted/production readiness.

## 26.6 — Privacy export implementation follow-up (2026-12-08)

The missing-vault portion of the privacy blocker has been addressed locally without weakening the encryption boundary. `supabase/functions/export-my-data/handler.ts` now optionally calls the existing owner-authenticated `/api/brain/export` endpoint through `SECOND_BRAIN_EXPORT_URL` (or an injected test dependency), forwards only the caller authorization and optional request-scoped unlock header, rejects redirects and unsafe endpoint schemes, times out, and fails closed if the returned JSON contains `wrapped_dek`, `dek_wrapped`, or `kek`. The response exposes `vault_export_status`, `vault_export_complete`, and `second_brain_vault`; locked, unavailable, and unconfigured vaults return no readable vault content. The previous unconditional omission entry for the vault was removed because the section is now conditionally integrated.

Fixture-backed coverage was added for complete vault inclusion, locked-vault handling, and key-material non-leakage. The focused Edge privacy suite passed 14/14 tests, and `git diff --check` passed. This is local contract evidence only; no hosted Edge invocation or backend deployment was performed.

The snapshot blocker remains open and honestly represented. The export still performs independent PostgREST reads and therefore retains `snapshot_consistent: false`, `export_complete: false`, and the non-snapshot limitation text. No transaction claim was invented. Closing that blocker requires a real security-definer snapshot RPC or immutable owner-scoped export job, followed by disposable and hosted transaction/race evidence. The privacy lane remains `PARTIAL`, and the pre-existing graph-scope test modification remains unstaged.

## 26.7 — Current-head disposable verification update (2026-12-08)

Fresh current-head local evidence supersedes the older counts for the tested areas: privacy/erasure/evaluation/reliability/withdrawal tests passed 256 with 1 skip; the canonical/evidence matrix passed 168 with 4 skips. Disposable PostgreSQL account-erasure race passed, disposable multi-store erasure/restore replay passed, and the disposable Redis/Qdrant/PostgREST/Memgraph outage matrix passed 5/5. Ruff and virtualenv compileall passed on inspected paths.

These results close only the corresponding local/disposable evidence gaps. They do not close the database snapshot blocker, because the Edge handler still performs independent reads; they do not create hosted Supabase proof, exact-candidate Qdrant fingerprint evidence, human-review decisions, production SLO evidence, or privacy/legal sign-off. The lanes remain `PARTIAL`.

## 26.8 — Five-lane audit pass (2026-12-08, HEAD `d1c6997f8`, Claude)

Read-only Sonnet auditors, one per lane, each told to skip ingestion-lifecycle, graph-ontology and runtime-serving. Editorial-media and egress-workers are new lanes; canonical, privacy and evaluation add findings not in 26.5. All five are `PARTIAL`. Every prior checkpoint number (SHAs `e5057fe66`, `663559dc7`, `ca44bc8b4`, `b7fe631ab`) is historical; nothing here closes a row.

### P1 findings

| Lane | Finding | Where | State |
| --- | --- | --- | --- |
| canonical-evidence | Assistant corpus overrode the user/TenantContext corpus with no conflict check | `first_person_bridge.py:1111`, `cache_stage.py:151-156` | **Fixed** in the next commit: coordinator refuses a conflicting assistant like an unresolved one; scope applies only when `assistant_authorized is True`. `tests/test_assistant_corpus_conflict_20261208.py` (8), related suites 157 + 145 passed |
| canonical-evidence | Missing `assistant_authorized` read as authorized | `context.py:77`, `first_person_bridge.py:1067`, `cache_stage.py:151` | Only the coordinator builds `PipelineContext` and it sets the flag, so not live. Hardened with the same commit (scope readers default to False). Dataclass default left `True` because the bridge refuses on `is False`; changing it needs a broader pass |
| privacy-erasure | Account deletion misses the three `*_tenant_backfill_archive_20261119` tables (memory text, summaries, 1024-d embeddings, keyed by `user_id`, no FK) | `20261119120000_backfill_legacy_memory_tenant_to_oneness.sql:14-58`; `delete-my-account/handler.ts:5-42, 281-326` | **Finding was wrong:** those three were dropped by `20261119135236` (prod has none). The guard it asked for, `backend/tests/test_account_erasure_table_coverage_20261208.py`, found the real gaps: `token_usage` (1,394 rows, 13 with a user uuid) is now deleted by the handler; `guru_core_memory_dedup_archive_20261119` (2 rows) and the hand-made `user_brain_keys_archive_20261119` (2 rows) await an owner drop decision |
| evaluation-reliability | Backend suite is the only full backend gate and has not passed on any head since `24738532b` | `lint-test.yml:97-185` | In progress: `d1c6997f8` adds `timeout-minutes: 60` and `--timeout=300`. Branch-protection required checks not verified |
| evaluation-reliability | No PR-triggered security, dependency, eval, SLO or load gate: CodeQL, security-audit, dependency-check, eval-gate, golden25 and others are `workflow_dispatch`/schedule only | `.github/workflows/*` | Owner decision: restore `pull_request` for the cheap guards or record them as manual release gates with a dated run per candidate SHA |
| egress-workers | No hosted egress enforcement; Railway cannot deny direct egress | `.railway/railway.ts:239`; `docker-compose.yml:557-623` | Open. Hosted untrusted ingestion must stay refused until a Railway boundary is built and drilled |
| egress-workers | Attestation probes only four canaries; a partial route passes | `services/egress_attestation.py:123-131` | Open. Add internal-service, high-port and second public-IP canaries; re-attest at task start |
| egress-workers | Direct-fetch fallback when egress env is unset (fail-open on missing config) | `services/youtube_availability.py:136-139, 176, 226-228`; `services/ocr_service.py:244-251` | Open. Fail closed when the egress role is unset in hosted environments |

### P2/P3 (short)

- canonical: no real Redis/Postgres proof of cache withdrawal in strict mode; concurrent lease vs supersede untested on real Postgres; no single-sequence replay to Memgraph; withdrawal-during-rail proven only for the breathing route, not chat/stream.
- privacy: governance ledger is append-only and accepts free-text `reason` (undeletable personal data risk; needs a payload allowlist and retention note); export pagination is not snapshot-consistent (draft RPC `docs/handoffs/PR133_EXPORT_SNAPSHOT_RPC_DRAFT_2026-12-08.sql` not applied; handler honestly reports `false`); `telemetry_events` keeps `session_id`/`tags` after `user_id` is nulled; follow-up deletion swallows missing-table errors and contradicts its migration comment; deletion is not transactional.
- evaluation: several jobs lack `timeout-minutes` (frontend, release-invariants, pre-commit, CodeQL, dependency-check and others; add a `lesson_guards` check); no CI runs `promtool`; load/SLO evidence is local fixture data; ablation packet lacks a corpus-level fingerprint; release corpus still has 273 lineage failures and 68 undecided rights rows.
- egress: unproxied aiohttp search session follows redirects (`web_search_service.py:453-456`); host-side yt-dlp with browser cookies (`cookie_helper.py:97-140`) must be unreachable in hosted roles; attestation cached by TTL.
- editorial-media: `runResearch` does not abort its predecessor and shares one `loading` flag (`EditorialWorkbenchPage.tsx:247-282`); intermittent 5 s excerpt failure in `tests/e2e/editorial-live-worker.spec.ts` undiagnosed; `check_wav` does not verify the data chunk (`infrastructure/media-sandbox/supervisor.py:196-209`); fake-sandbox test threads loop without a deadline; hosted, device, microphone and approved-corpus rows have no evidence.

### CI hang suspects ruled out locally

Media and PDF sandbox tests (5 files, 0.2-2.0 s each), `test_egress_gateway_client.py` (38 passed, 8.5 s; has unbounded `await entered.wait()`/`r.read()` worth wrapping) and `test_first_person_egress_readiness_20261205.py` (3 passed). Graph warm-up thread is daemon with a 300 s bounded atexit join since 2026-10-11, so not a new hang source. The hang is unnamed until the `d1c6997f8` CI run reports.

### Fresh checks run by the auditors (local, fixture-backed)

`test_fp_canonical_adapter_e2e_20261207.py`, `test_breath_teaching_grounding.py`, `test_evidence_supersede_admin_route.py`: 31 passed. `test_governed_retrieval_evaluation.py`, `test_retrieval_review_packet.py`: 33 passed. Five media/PDF sandbox files: 59 passed. `EditorialWorkbenchPage.test.tsx`: 17 passed. Egress files: 41 passed. No Docker, hosted, CI or human evidence was produced.

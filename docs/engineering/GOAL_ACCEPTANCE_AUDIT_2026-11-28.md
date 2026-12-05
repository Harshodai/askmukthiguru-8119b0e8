# AskMukthiGuru full-goal acceptance audit

## Refreshed checkpoint — 2026-12-03

This is a refreshed reconciliation of the three original specifications, the 10 implementation phases, §§25–28, and all 73 individually enumerated §26 criteria. The reviewed checkout is `codex/first-person-delivery-withdrawal` at **`74fa2a0975a8fba6385141717660e289fc22e344`**, based on local `origin/main` **`48f01321a5c5fee17ff62d80aa0e4cb36cb47817`**. This is the locally available Git state; it does not assert a fresh GitHub fetch, final PR checks, or a current Railway deployment. The worktree also contains in-progress changes outside this audit, so those are not counted as candidate acceptance.

| Scope | Verified | Pending engineering | Human or external | Total |
|---|---:|---:|---:|---:|
| §26 individually enumerated criteria | 23 | 42 partial | 8 | 73 |

The §26 count is exact for the statuses in the matrix below, but acceptance remains provisional until changed rows are replayed on the final exact candidate. **Within §26, no row is classified “open engineering”**: each unfinished criterion has meaningful implementation or fixture evidence and remains Partial. Four additional expansion outcomes remain pending (A §12 / B §13). All four product expansions are partial. Across 77 criteria this gives 23 verified, 46 partial, and 8 external. Organization workspaces moved to Partial after disposable PostgreSQL membership verification and focused editorial project-read authorization tests. The retreat row moved to Partial after the synthetic AAL2 browser-to-worker draft journey on the code published in `24e00aa0c`. The overall pending engineering count is 46. The 8 external §26 rows are 26.1.3, 26.1.4, 26.2.4, 26.7.8, 26.7.9, 26.8.1, 26.8.4 and 26.9.9. Hosted configuration, candidate deployment, approved-corpus evaluation and restore evidence are engineering/operational dependencies inside partial rows, not human approvals.

The earlier Antigravity tally of **23 verified / 82 partial / 5 open engineering / 10 external out of 120** belongs to revision `1f4ed657487ba261243343a54d1d7308054b5549`; it is not a current count. No refreshed, individually sourced 120-row ledger is available in this checkout, so those historical totals are not combined with the 73 §26 items or presented as current. The section map below reconciles the numbered specification sections, §§25, 27 and 28, and all phases without double-counting them.

Current CI/deployment limits: GitHub started checks for published head `fa7237181`, including the production dependency fix. Railway reports `SKIPPED` for the app and worker deployment of main `c5759ef71`. The latest successful hosted app and scheduled worker run are both from `48f01321a`. Public production remains **NO-GO**.

## Readiness and critical path

- **Merge:** HOLD pending checks on published head `fa7237181`, verification of the remaining engineering changes, and final independent Astra review.
- **Railway pre-release:** Candidate readiness remains open. The last successful app deployment and worker run use `48f01321a`. Verify candidate config, migrations, queue behavior, shared media storage, authenticated smoke, backup and rollback against the existing pre-release environment.
- **Faculty preview:** NOT READY to claim end-to-end acceptance. Local signed-in seeker and editorial journeys use disposable services and synthetic data, with some fixture APIs. A hosted authenticated journey on the candidate with an approved source corpus remains unverified.
- **Public production:** NO-GO while rights and attribution decisions, clinical and language review, gold labels, physical-device acceptance and operational recovery gates remain open.

Critical path: complete pending branch-local integration and exact-revision CI; independently review and fix the combined diff; verify the governed corpus builder/runtime parity; prepare the authorized pre-release migration/configuration, queue, shared-storage, smoke, backup and rollback rehearsal; collect external release decisions separately. Checkpoint ETAs are intentionally omitted because the current CI and hosted state have not been refreshed.

### Current integration and remaining workstream coverage

Draft PR #133 includes current main `c5759ef71`. Recent local work completed disposable shadow collection planning, build and lifecycle checks with PostgreSQL, Qdrant and cached ONNX embeddings, seeker graph export and signed erasure, and synthetic post-snapshot erasure replay across four stores. Hosted cutover, exact-head CI, service-backed restoration of personal stores and external acceptance remain open.

| Workstream | Current evidence | Remaining owner and acceptance action |
|---|---|---|
| Registry and release | Disposable shadow planner/builder lifecycle passed against PostgreSQL 16, Qdrant 1.20.1 and cached ONNX vectors, including interruption, resume, multiple teachers, correction and withdrawal. | Integration lead: replay on final candidate, review promotion boundaries, and connect normal worker/runtime reads to the versioned release. Approved corpus and hosted release remain gates. |
| Ontology and graph | Alias approval and runtime packaging fixes have focused tests; synthetic approved alias resolved in a derivative runtime image. | Integration lead: verify graph discovery paths and bounded tenant/rights behavior on the final candidate. Native locale approval and real approved-data coverage remain external. |
| Unified runtime and ingestion | Signed local chat/recovery, cross-store projection and timed caption intake have disposable evidence. | Integration lead: prove all legacy and new source/runtime entry points, partial outcomes, withdrawal, outage and replay together on final candidate. |
| Seeker and consent | Local Auth journeys covered consented learning, personal graph, JSON/HTML export and disposable multi-store erasure. | Integration lead: complete browser erasure/receipt journey and post-backup deletion-ledger restore test; verify hosted Auth separately. |
| Editorial and media | AAL2 local browser-to-worker journeys, application-restart persistence, real FFmpeg rendering, captions, voice emulation, and withdrawal tests are recorded. | Integration lead: verify current candidate, approved-source coverage and final browser-to-worker journey; live speech and physical-device checks remain external. |
| Evaluation and safety | Mechanical evaluator, synthetic ablation and regression packets exist. | Integration lead: run exact-fingerprint approved-corpus evaluation when labels/data are approved; continue cross-service failure and safety regression tests. Clinical approval remains external. |
| Reliability and operations | Four-store disposable restore and existing runbooks are evidenced. | Integration lead: finish exact-head CI, candidate tracing/load/failure checks, hosted backup verification, and authorized pre-release migration/config/rollback rehearsal. |
| Product expansions | Reviewed learning paths have a tenant-scoped API and a mobile fixture-backed browser journey using local Auth. | Terra: verify the signed browser-to-backend path and source withdrawal. Integration lead: verify learner progress with consent, export and erasure. Research dossier export passed browser download and withdrawal and real-store tenant isolation. Research collections and comparisons remain open. Retreat draft preparation passed the disposable AAL2 browser journey with synthetic sources. Durable retry, tailored session plans and follow-up remain open. Organization workspaces require explicit membership and learner-data isolation. |

On the `24e00aa0c` checkpoint, Luna owns the disposable real-broker lifecycle for canonical website intake and a separate Luna lane owns the signed learning-path browser journey. Terra owns the first organization scope and membership contract. The integration lead owns review, acceptance reconciliation and subsequent batches.

Astra's independent whole-goal review comes after the engineering workstreams have been integrated and the acceptance evidence has been collected on the exact candidate. Give Astra the combined diff, acceptance matrix, test results, and separately recorded external gates. Fix any findings and rerun the affected gates before signing off the candidate.

| Original ID | Priority | Workstream | Missing proof or fix |
|---|---|---|---|
| 26.1.2 | P1 | Registry and release | Lifecycle and audited serving carry source IDs and versions. Prove every legacy and new caller on the reconciled revision. [G][J] |
| 26.1.3 | Human gate | External acceptance | Rights register and release gate exist. Ordinary intake defaults to pending/unverified and the active resolver excludes it; the disposable website journey proved unverified and foreign-tenant evidence does not resolve. The database still allows trusted `service_role` updates to `licensed` with any nonempty `rights_basis_ref`, without checking an immutable reviewed rights decision. No machine-readable authority contract is defined, so code cannot invent licensing evidence. Owner rights dispositions and a reviewed authority contract remain unsigned/open. [G][H] |
| 26.1.4 | Human gate | External acceptance | Span-level reviewed attribution is exercised with fixtures. Independently auditable production evidence is unsigned. [G][H] |
| 26.1.5 | P1 | Registry and release | Canonical text, audio spans and captions matched synthetic artifact coordinates. Validate actual source material and speaker labels. [G][M] |
| 26.1.7 | P1 | Registry and release | SQL revocation, Qdrant, Memgraph, OKF, chat cache/queue and media denials have fixture evidence. Prove any remaining serving paths and deployed rollout together. [G][J][M] |
| 26.1.9 | P1 | Registry and release | Cross-store fixture projections are checked and governed retrieval detects Qdrant point drift. An approved-corpus reconciliation run across every projection remains open. [G][Q] |
| 26.1.10 | P1 | Registry and release | Scoped fingerprints and source rollback drill exist. Run validated release and rollback for the approved governed corpus. [G][Q][R] |
| 26.2.1 | P2 | Ontology and graph | Approved concept links passed locally. Confirm useful coverage of concept and topic relationships in representative approved teaching units. [G][A] |
| 26.2.2 | P2 | Ontology and graph | Automated inventory, normalization, unanimous-approval and conflicting-target tests pass; the runtime image resolved a synthetic approved alias. The real locale packet remains unsigned, and full candidate runtime plus native-speaker validation are still required. [A][G] |
| 26.2.3 | P2 | Ontology and graph | Governed fixture query paths enforce tenant, eligibility and bounded traversal. Cover every production discovery path on exact commit. [G][A] |
| 26.2.4 | Human gate | External acceptance | The specification explicitly requires real approved data. Rights and speaker-certified cross-video and book-to-video cases are unavailable in current evidence. [G][H] |
| 26.2.6 | P2 | Ontology and graph | Reviewed OKF projection, correction and withdrawal worked locally. Run scoped publishing lifecycle with approved content and deployment roles. [G][A] |
| 26.2.7 | P2 | Ontology and graph | The one-query synthetic ablation passed in disposable PostgreSQL, Qdrant, Memgraph and Redis on the PR #133 checkout. Contribution on a held-out approved corpus remains unmeasured. [Q] |
| 26.3.1 | P1 | Unified runtime | Signed local chat and governed teaching retrieval pass. First-person and legacy paths still require parity checks against current main and deployed config. [J][A] |
| 26.3.3 | P1 | Unified runtime | Semantic planner and source/teacher filters are wired. Measure compound, multilingual and source-aware behavior on held-out cases. [A][Q] |
| 26.3.5 | P1 | Unified runtime | Exact quotes, attribution, citation freshness and stale rejection passed targeted suites. Semantic entailment and independent source support remain incomplete. [G][J][E] |
| 26.3.6 | P1 | Unified runtime | The shared epistemic types and editorial mapping exist. Verify support labels and disclosures across actual runtime and consumers. [A][E] |
| 26.3.7 | P1 | Unified runtime | Stale and missing-evidence fixtures abstain. Release-scale answerable versus unanswerable and multilingual calibration remain open. [J][Q][H] |
| 26.3.8 | P1 | Unified runtime | Lane error handling, bounded timeouts and limited degradation tests exist. Run cross-service failure scenarios on the reconciled candidate. [G][Q][R] |
| 26.3.9 | P1 | Unified runtime | Governed runtime observes traces, budgets and queue controls. Reproduce live end-to-end correlation and deterministic replay on the candidate. [A][R] |
| 26.4.1 | P2 | Ingestion | Document and opted-in timed video/playlist use the canonical lifecycle. The normal playlist API passed through a real disposable Redis broker and separate Celery worker into PostgreSQL and Qdrant. Caption transport and vectors were fixture inputs. The normal website URL endpoint also passed real broker-to-registry retry, correction and withdrawal using a synthetic page. Remaining source adapters, scheduler and CLI scopes are open. [G] |
| 26.4.2 | P2 | Ingestion | Source retry and projection fencing passed in isolation. Prove durable checkpoints across the complete ingestion catalog. [G] |
| 26.4.3 | P2 | Ingestion | Timed-cue alignment and media offsets passed fixture tests. Representative ASR, alignment and segmentation quality measurements remain open. [G][M][Q] |
| 26.4.4 | P2 | Ingestion | The normal playlist task path proved corrected timed cues replace the old projection and withdrawal tombstones both revisions on disposable stores. The website adapter also registered a corrected revision with the same identity and recorded withdrawal. Activated website projections and other source adapters remain open. [G] |
| 26.4.5 | P2 | Ingestion | Malformed and missing tenant paths fail in timed intake and persist policy rejections. Demonstrate no partial-success reporting for all batch adapters. [G] |
| 26.4.6 | P2 | Ingestion | Lease replay and rendering recovery passed. The normal playlist retried through a real local Redis broker and separate Celery worker, and Qdrant projection retry passed on disposable evidence. Sustained cross-store delivery remains open. [G][M] |
| 26.4.7 | P2 | Ingestion | Test registry, outbox, citations and media manifest link synthetic originals to consumed records. Audit lineage for the release corpus. [G][J][M] |
| 26.5.5 | P2 | Seeker and consent | A signed Chromium journey on local Auth returned the consented synthetic personal subgraph; authenticated graph export rendered privately with `no-store`. Verify graph provenance and the complete journey on the final candidate and hosted Auth. [J][G] |
| 26.5.6 | P2 | Seeker and consent | Signed JSON and HTML graph exports passed authenticated browser checks. A disposable HTTP erasure returned a persisted completed receipt and verified representative deletion across SQL, Redis, Qdrant, Memgraph and Second Brain while preserving another account. Chromium passed the local Settings confirmation and completed receipt flow and verified the personal graph was empty. A disposable four-store drill replayed synthetic post-snapshot erasure. Verify actual receipt-backed replay before serving restored personal data. Retention remains disabled with TTLs unset. [J][G] |
| 26.6.3 | P2 | Editorial | Opportunity scorer and demand controls exist. Prove meaningful actual demand plus corpus coverage and privacy at production granularity. [E][A] |
| 26.6.7 | P2 | Editorial | Passed on this checkout via `bash backend/tests/integration/run_editorial_media.sh`: the disposable PostgreSQL/PostgREST test simulated an API restart by clearing the in-process service singleton and loading the project, script revision, reviewer and publication state through a fresh service. **2 passed in 5.49s.** [E][M] *(2026-12-04 note: now Verified in the §26.6 matrix; row kept here for history, no longer open.)* |
| 26.6.8 | P2 | Editorial | Secured MP4/VTT/SRT/JSON downloads passed locally. A real local browser and worker run also denied a caption export after withdrawal with its preview still open. Hosted delivery and production handoff remain unverified. [E][M] |
| 26.7.1 | P2 | Media and product UX | Clip discovery worked with approved synthetic evidence in the live Workbench. Validate against approved release corpus. [E][M] |
| 26.7.2 | P2 | Media and product UX | Ordered sequence, edit offsets and provenance are visible and tested. Validate learning objectives, pacing and evidence-based sequence explanation. [E][M] |
| 26.7.5 | P2 | Media and product UX | Signed chat route and browser source interactions have local evidence. The full deployed browser-to-real approved-corpus/provider journey remains unverified. [J] |
| 26.7.6 | Verified | Media and product UX | Signed local browser acceptance passed on `c7f2fa2db`. See the latest Personal Wisdom checkpoint below. [J][A] |
| 26.7.7 | P2 | Media and product UX | Capability, permissions and interruption checks pass with emulated transports. Live microphone, native STT/TTS and hosted transport checks remain. [H][J] |
| 26.7.8 | Human gate | External acceptance | Locale checks and emulation pass. Native-speaker review and language-specific approved acceptance artifacts remain external. [H] |
| 26.7.9 | Human gate | External acceptance | Desktop and mobile emulation have detailed evidence. Physical iOS and Android hardware sign-offs remain pending. [H] |
| 26.8.1 | Human gate | External acceptance | Review packets exist. An independent held-out gold set for critical scenarios remains unsigned. [Q][H] |
| 26.8.2 | P1 | Evaluation and safety | Fingerprint runner produced a disposable unsigned report with fixed vectors. Combined evaluator and real encoder hit memory limits, and approved answer-quality runs remain open. [Q] |
| 26.8.3 | P1 | Evaluation and safety | Local measures and targeted fixture assertions exist. No signed, release-wide citation and attribution measurement. [Q][H] |
| 26.8.4 | Human gate | External acceptance | Safety review packets exist. Qualified clinical sign-off remains mandatory and open. [H] |
| 26.8.7 | P1 | Evaluation and safety | Quality workflows and refusal gates exist. Prove complete candidate CI and reviewer thresholds before promotion. [Q][T][H] |
| 26.9.1 | P1 | Verification and operations | Frontend, backend, migration and fixture workflows exist. GitHub workflows were reported started for `74fa2a097`; no completed exact-head result is recorded here. A previous bulk backend run exited 137 without a failure summary, so full candidate backend acceptance remains open. [T][R] |
| 26.9.3 | P1 | Verification and operations | Trace and metric code plus historical correlation evidence exist. Confirm candidate coverage for chat, worker, outbox and media jobs. [R] |
| 26.9.4 | P1 | Verification and operations | Per-tier SLOs and metrics exist. Candidate-load distributions and staged alert validation are pending. [S][R] |
| 26.9.5 | P1 | Verification and operations | Historical load results and nightly jobs exist. Run bounded and sustained workload against the candidate and retain measurements. [S][R] |
| 26.9.6 | P1 | Verification and operations | Projection crash retry and media worker recovery passed locally. Required service/provider outage matrix is incomplete. [G][M][R] |
| 26.9.8 | P1 | Verification and operations | Railway baseline health and a successful scheduled Celery drain are verified. The daily hosted schedule differs from the five-minute cadence documented in the worker. Verify acceptable queue delay, shared artifact delivery, migration state and a rehearsal with a named rollback target. [R] |
| 26.9.9 | Human gate | External acceptance | Operational, rights, attribution, clinical and device approvals for the candidate remain open. [H][R] |

### December 4 continuation evidence

The local integration branch is at commit `16b85c3b8b10e1fc1aa0d40b3b8c9d70b5fcf6a7` with in-progress, uncommitted work. The local tracking ref `origin/main` is `c5759ef711fc0a2e63dbb8ea7795232493fa8898`; a live remote refresh failed because GitHub DNS was unavailable. On this checkout the matrix is **23 verified / 42 partial / 8 external** for §26, or **23 verified / 46 partial / 8 external** when four expansion items are counted. One criterion, 26.6.7, is newly fully verified on this checkout by its disposable PostgREST and restarted-worker integration run. Newer organization and authenticated learning-path journeys provide stronger partial evidence but still have learner/workspace lifecycle gaps, so they do not change the totals. There are no separate §26 rows currently classified `open engineering`; unfinished work is counted as partial. This is a classification choice in the audit, not a claim that engineering is closed.

The December 4 scheduled-ingestion change advances §26.4.1 and §26.4.5 but does not close them. Focused scheduler, governed playlist task-contract, and playlist quality-gate tests passed **39/39**; Ruff lint/format, Python compilation and `git diff --check` passed. The change routes weekly sync through the canonical timed-caption playlist worker, requires explicit playlist and tenant configuration, and rejects invalid video members or incomplete governed outcomes. It remains uncommitted. Real Redis/Celery dispatch, cross-process behavior, and registry/outbox projection have not been verified for this scheduler change. Do not count this as full integration evidence.

The receipt replay harness now rejects completed receipts with no store-count evidence. Its 12 focused validation tests passed, and `bash backend/tests/integration/run_erasure_restore_replay.sh` passed (**1 passed in 2.24s**) on newly created isolated PostgreSQL/PostgREST, Qdrant, Redis and Memgraph source/restore services. The drill restored synthetic pre-erasure records and replayed the original persisted receipt through the shared erasure core, verifying deletion from the restored stores and survival of an unrelated synthetic account. This strengthens §26.5.6 but does not close it: production ledger authenticity, actual hosted backup ingestion, and a startup serving fence remain unverified.


## §26 acceptance matrix

Across all **73** boxes, **23 are verified, 42 are partial, and 8 are external** (corrected 2026-12-04 from an earlier "22 / 43 / 8" that predated 26.6.7's promotion). No criterion is currently labeled open engineering; unfinished engineering criteria have partial implementation or fixture evidence. A verified row requires direct evidence within the environment stated. External rows have a human, physical-device, or approved-release-data dependency. Partial rows can still require hosted operations or fresh exact-candidate verification.

### §26.1 Canonical evidence and source governance

| Box | Original criterion | Status | Evidence and remaining scope |
|---|---|---|---|
| 26.1.1 | Canonical evidence is durably persisted. | Verified | Canonical rows persisted and joined across disposable PostgreSQL and PostgREST. [G][G] |
| 26.1.2 | Source identity and versioning are consistent across the application. | Partial | Lifecycle and audited serving carry source IDs and versions. Prove every legacy and new caller on the reconciled revision. [G][J] |
| 26.1.3 | Rights decisions come from an authoritative governance process. | External approval | Rights register and release gate exist. Release-manifest owner dispositions remain unsigned or incomplete. [G][H] |
| 26.1.4 | Speaker-verification decisions have independently auditable provenance. | External approval | Span-level reviewed attribution is exercised with fixtures. Independently auditable production evidence is unsigned. [G][H] |
| 26.1.5 | Exact quotations can be reconstructed from authoritative source material. | Partial | Canonical text, audio spans and captions matched synthetic artifact coordinates. Validate actual source material and speaker labels. [G][M] |
| 26.1.6 | Corrections preserve original evidence and version history. | Verified | Disposable correction created another version and preserved original text and source history. [G] |
| 26.1.7 | Source withdrawal propagates to all relevant stores. | Partial | SQL revocation, Qdrant, Memgraph, OKF, chat cache/queue and media denials have fixture evidence. Prove any remaining serving paths and deployed rollout together. [G][J][M] |
| 26.1.8 | Outbox delivery is durable, idempotent and restart-safe. | Verified | PostgreSQL leases and replay, projection crash retry and stale acknowledgement fencing were executed on disposable data. [G] |
| 26.1.9 | Reconciliation detects actual cross-store drift. | Partial | Cross-store fixture projections are checked and governed retrieval detects Qdrant point drift. An approved-corpus reconciliation run across every projection remains open. [G][Q] |
| 26.1.10 | Corpus releases are fingerprinted, validated and reversible. | Partial | Scoped fingerprints and source rollback drill exist. Run validated release and rollback for the approved governed corpus. [G][Q][R] |

### §26.2 Knowledge graph and ontology

| Box | Original criterion | Status | Evidence and remaining scope |
|---|---|---|---|
| 26.2.1 | Teaching units have useful, provenance-backed concept and topic relationships. | Partial | Approved concept links passed locally. Confirm useful coverage of concept and topic relationships in representative approved teaching units. [G][A] |
| 26.2.2 | Canonical concepts and multilingual aliases are consistent. | Partial | Automated checks cover the alias inventory, normalization, unanimous locale approval and conflict exclusion. A derivative runtime image resolved a synthetic approved alias. Native-speaker decisions and the full candidate runtime check remain pending. [A][G] |
| 26.2.3 | Graph traversal is bounded, tenant-safe and rights-aware. | Partial | Governed fixture query paths enforce tenant, eligibility and bounded traversal. Cover every production discovery path on exact commit. [G][A] |
| 26.2.4 | Cross-video and book-to-video discovery works against real approved data. | External approval | The specification explicitly requires real approved data. Rights and speaker-certified cross-video and book-to-video cases are unavailable in current evidence. [G][H] |
| 26.2.5 | Unverified graph relationships cannot appear as authoritative teaching evidence. | Verified | Governed graph returns identifiers. Canonical rules reject unverified or withdrawn records and downstream text cannot substitute for a quote. [G][E] |
| 26.2.6 | OKF has a functional reviewed publishing lifecycle. | Partial | Reviewed OKF projection, correction and withdrawal worked locally. Run scoped publishing lifecycle with approved content and deployment roles. [G][A] |
| 26.2.7 | Graph contribution is measured against vector-only retrieval. | Partial | The one-query synthetic ablation passed in disposable PostgreSQL, Qdrant, Memgraph and Redis on the PR #133 checkout. Contribution on a held-out approved corpus remains unmeasured. [Q] |

### §26.3 Unified AI runtime and harness

| Box | Original criterion | Status | Evidence and remaining scope |
|---|---|---|---|
| 26.3.1 | Normal chat uses the authoritative evidence contract. | Partial | Signed local chat and governed teaching retrieval pass. First-person and legacy paths still require parity checks against current main and deployed config. [J][A] |
| 26.3.2 | Editorial research uses the same evidence verification rules. | Verified | Live editorial Auth, server-side quote resolution and shared evidence rules passed the disposable browser-to-worker route. [E] |
| 26.3.3 | Retrieval planning uses semantic understanding and source-aware context. | Partial | Semantic planner and source/teacher filters are wired. Measure compound, multilingual and source-aware behavior on held-out cases. [A][Q] |
| 26.3.4 | Multiple evidence stores are fused and deduplicated correctly. | Verified | The Qdrant, Memgraph and OKF fixture resolves canonical IDs across stores, including replay and stale projection removal. Multi-source relevance is a separate open gate. [G][Q] |
| 26.3.5 | Claims and citations are verified against trusted evidence. | Partial | Exact quotes, attribution, citation freshness and stale rejection passed targeted suites. Semantic entailment and independent source support remain incomplete. [G][J][E] |
| 26.3.6 | Interpretation, synthesis and application remain epistemically distinct. | Partial | The shared epistemic types and editorial mapping exist. Verify support labels and disclosures across actual runtime and consumers. [A][E] |
| 26.3.7 | Missing evidence results in appropriate uncertainty or abstention. | Partial | Stale and missing-evidence fixtures abstain. Release-scale answerable versus unanswerable and multilingual calibration remain open. [J][Q][H] |
| 26.3.8 | Store failures produce measurable and honest degradation. | Partial | Lane error handling, bounded timeouts and limited degradation tests exist. Run cross-service failure scenarios on the reconciled candidate. [G][Q][R] |
| 26.3.9 | Runtime behavior is observable, bounded and replayable. | Partial | Governed runtime observes traces, budgets and queue controls. Reproduce live end-to-end correlation and deterministic replay on the candidate. [A][R] |

### §26.4 Unified ingestion and data engineering

| Box | Original criterion | Status | Evidence and remaining scope |
|---|---|---|---|
| 26.4.1 | Supported source formats use a common source-lifecycle contract. | Partial | Document and opted-in timed video/playlist use the canonical lifecycle. The normal playlist API passed through a real disposable Redis broker and separate Celery worker into PostgreSQL and Qdrant. Caption transport and vectors were fixture inputs. The normal website URL endpoint also passed real broker-to-registry retry, correction and withdrawal using a synthetic page. Remaining source adapters, scheduler and CLI scopes are open. [G] |
| 26.4.2 | Ingestion has durable checkpoints and idempotent retry. | Partial | Source retry and projection fencing passed in isolation. Prove durable checkpoints across the complete ingestion catalog. [G] |
| 26.4.3 | ASR, transcript alignment and segmentation have measured quality. | Partial | Timed-cue alignment and media offsets passed fixture tests. Representative ASR, alignment and segmentation quality measurements remain open. [G][M][Q] |
| 26.4.4 | Content corrections and source updates propagate correctly. | Partial | The normal playlist task path proved corrected timed cues replace the old projection and withdrawal tombstones both revisions on disposable stores. The website adapter also registered a corrected revision with the same identity and recorded withdrawal. Activated website projections and other source adapters remain open. [G] |
| 26.4.5 | Partial ingestion cannot silently become successful completion. | Partial | Malformed and missing tenant paths fail in timed intake and persist policy rejections. Demonstrate no partial-success reporting for all batch adapters. [G] |
| 26.4.6 | The system can resume safely after worker failure. | Partial | Lease replay and rendering recovery passed. The normal playlist retried through a real local Redis broker and separate Celery worker, and Qdrant projection retry passed on disposable evidence. Sustained cross-store delivery remains open. [G][M] |
| 26.4.7 | Source lineage can be reconstructed from original source to served evidence. | Partial | Test registry, outbox, citations and media manifest link synthetic originals to consumed records. Audit lineage for the release corpus. [G][J][M] |

### §26.5 Seeker Second Brain and learning

| Box | Original criterion | Status | Evidence and remaining scope |
|---|---|---|---|
| 26.5.1 | Personal memory is consent-controlled. | Verified | Signed consent receipt, revoke, export and erasure exercised against isolated PostgreSQL/PostgREST. [J] |
| 26.5.2 | Comprehension recovery is connected to the actual chat journey. | Verified | Chromium on `efe395b4f` with fixture diagnostics used local Supabase Auth and real SSE and ONNX retrieval. Consented feedback changed which teaching appeared on the next turn. [J][G] |
| 26.5.3 | Understanding and confusion feedback can be recorded through supported workflows. | Verified | Supported feedback endpoints and UI checks cover understanding/confusion, incognito denial and consent revocation. [J] |
| 26.5.4 | Future explanations can adapt to valid learning-state information. | Verified | The signed browser journey rendered an alternate teaching after feedback. After consent revocation and source withdrawal, it rendered the remaining teaching and then abstained after both releases were withdrawn. [J][G] |
| 26.5.5 | Personal knowledge relationships are separate from teacher knowledge. | Partial | A signed Chromium journey on local Auth returned the consented synthetic personal subgraph; authenticated graph export rendered privately with `no-store`. Verify graph provenance and the complete journey on the final candidate and hosted Auth. [J][G] |
| 26.5.6 | Memory deletion, export, retention and isolation are verified. | Partial | Authenticated Chromium verified signed JSON and HTML graph exports, Settings confirmation and the completed erasure receipt. The disposable HTTP test verified deletion across SQL, Redis, Qdrant, Memgraph and Second Brain and preservation of an unrelated account. Synthetic post-snapshot replay passed across four stores. `fcb72ffcf` also verified offline replay driven by the original receipt after PostgreSQL restore. A subsequent disposable run also restored synthetic records into separate Qdrant, Redis and Memgraph targets before original-receipt replay. Authenticating the production ledger, native production backup restoration, fencing hosted serving and enforcing approved retention remain open. [J][G] |
| 26.5.7 | Temporary conversations do not contaminate persistent memory. | Verified | Temporary or incognito turns were denied persistent feedback and excluded from personal learning in the signed journey. [J] |

### §26.6 Editorial Intelligence

| Box | Original criterion | Status | Evidence and remaining scope |
|---|---|---|---|
| 26.6.1 | Editorial projects and artifacts persist in the database. | Verified | Real PostgreSQL/PostgREST stores projects and atomic audit snapshots. [E] |
| 26.6.2 | Research dossiers use server-authoritative evidence. | Verified | Research and claim verification resolve server-side evidence and reject stale/revoked source references. [E] |
| 26.6.3 | Content opportunity discovery uses meaningful demand and corpus coverage data. | Partial | Opportunity scorer and demand controls exist. Prove meaningful actual demand plus corpus coverage and privacy at production granularity. [E][A] |
| 26.6.4 | Briefs and outlines retain source references. | Verified | Browser-to-API editorial journey exercised dossier, brief and outline source references. [E] |
| 26.6.5 | Scripts use claim-level evidence mapping. | Verified | Persisted revisions carry block-level claim/evidence identifiers, with exact quotes verified against the registry. Semantic fidelity remains separately open. [E] |
| 26.6.6 | Human approval is authenticated and auditable. | Verified | Real local AAL2 browser Auth enforced two actors, current revision and audited approval. [E] |
| 26.6.7 | Revisions and publication states survive application restarts. | Verified | `bash backend/tests/integration/run_editorial_media.sh` passed **2 tests in 5.49s** on this checkout. The PostgREST integration simulated API restart by clearing the service singleton, then loaded the published project with its approved script revision and reviewer through a fresh service and verified withdrawal blocks republishing. [E][M] |
| 26.6.8 | Editorial output can be securely exported and handed to production workflows. | Partial | Secured MP4/VTT/SRT/JSON downloads passed locally. Commit `17b922892` also verifies fresh authorization and preview clearing after withdrawal in the real local browser and worker journey. Hosted delivery and production handoff remain unverified. [E][M] |

### §26.7 Media and product experience

| Box | Original criterion | Status | Evidence and remaining scope |
|---|---|---|---|
| 26.7.1 | Clip discovery works against approved evidence. | Partial | Clip discovery worked with approved synthetic evidence in the live Workbench. Validate against approved release corpus. [E][M] |
| 26.7.2 | Pedagogical sequencing is explainable. | Partial | Ordered sequence, edit offsets and provenance are visible and tested. Validate learning objectives, pacing and evidence-based sequence explanation. [E][M] |
| 26.7.3 | Asynchronous media rendering works in an authorized test environment. | Verified | Authorized local Workbench called Celery and FFmpeg and rendered single and ordered clips. [M] |
| 26.7.4 | Rendered artifacts retain source provenance. | Verified | Preview manifests, cue and segment coordinates and source binding were tested, including withdrawal denial. [M] |
| 26.7.5 | Chat and source navigation work end to end. | Partial | Signed chat route and browser source interactions have local evidence. The full deployed browser-to-real approved-corpus/provider journey remains unverified. [J] |
| 26.7.6 | Personal Wisdom displays real relationships. | Verified | Signed local Chromium on `c7f2fa2db` displayed the stored reflection’s ownership and source relationship and a separately labeled concept mention. Keyboard interaction opened the node details and verified the conversation provenance link. Broader §11.3 and hosted acceptance remain open. [J][A][G] |
| 26.7.7 | Voice behavior accurately reflects the actual transport and supported capabilities. | Partial | Capability, permissions and interruption checks pass with emulated transports. Live microphone, native STT/TTS and hosted transport checks remain. [H][J] |
| 26.7.8 | Multilingual behavior has language-specific validation. | External approval | Locale checks and emulation pass. Native-speaker review and language-specific approved acceptance artifacts remain external. [H] |
| 26.7.9 | Supported mobile journeys have been tested. | External approval | Desktop and mobile emulation have detailed evidence. Physical iOS and Android hardware sign-offs remain pending. [H] |

### §26.8 Evaluation, safety and quality

| Box | Original criterion | Status | Evidence and remaining scope |
|---|---|---|---|
| 26.8.1 | Human-reviewed gold datasets exist for critical scenarios. | External approval | Review packets exist. An independent held-out gold set for critical scenarios remains unsigned. [Q][H] |
| 26.8.2 | Retrieval and answer evaluation are reproducible. | Partial | The fingerprinted paired evaluation passed with cached real ONNX BGE-M3 and disposable stores on the December 5 candidate. Synthetic evidence and one comparison case cover the mechanical path. Evaluation against approved answer-quality labels remains open. [Q][G] |
| 26.8.3 | Citation and attribution correctness are measured. | Partial | Local measures and targeted fixture assertions exist. No signed, release-wide citation and attribution measurement. [Q][H] |
| 26.8.4 | Crisis and distress behavior has appropriate qualified review. | External approval | Safety review packets exist. Qualified clinical sign-off remains mandatory and open. [H] |
| 26.8.5 | Cross-store and multi-turn regressions are covered. | Verified | Cross-store withdrawal and signed multi-turn regressions exist and were exercised locally. [G][J] |
| 26.8.6 | Adversarial and prompt-injection tests exist. | Verified | Dedicated adversarial and prompt-injection tests exist, including direct injection screening and graph-content boundaries. [T] |
| 26.8.7 | Quality gates prevent regressions from being silently promoted. | Partial | Quality workflows and refusal gates exist. Prove complete candidate CI and reviewer thresholds before promotion. [Q][T][H] |

### §26.9 Reliability and operations

| Box | Original criterion | Status | Evidence and remaining scope |
|---|---|---|---|
| 26.9.1 | Complete frontend and backend CI workflows run automatically. | Partial | Frontend, backend, migration and fixture workflows exist. GitHub workflows were reported started for `74fa2a097`; no completed exact-head result is recorded here. A previous bulk backend run exited 137 without a failure summary, so full candidate backend acceptance remains open. [T][R] |
| 26.9.2 | Security and dependency checks are integrated. | Verified | Repository workflows include CodeQL/security and dependency checks. This confirms integration of checks, with exact candidate CI tracked separately. [T] |
| 26.9.3 | Important workflows have distributed tracing and operational metrics. | Partial | Trace and metric code plus historical correlation evidence exist. Confirm candidate coverage for chat, worker, outbox and media jobs. [R] |
| 26.9.4 | SLOs are defined and measured. | Partial | Per-tier SLOs and metrics exist. Candidate-load distributions and staged alert validation are pending. [S][R] |
| 26.9.5 | Load and soak tests have documented results. | Partial | Historical load results and nightly jobs exist. Run bounded and sustained workload against the candidate and retain measurements. [S][R] |
| 26.9.6 | Failure-injection tests verify recovery. | Partial | Projection crash retry and media worker recovery passed locally. Required service/provider outage matrix is incomplete. [G][M][R] |
| 26.9.7 | Backup and isolated restoration have been demonstrated. | Verified | A clean disposable four-store restore verified PostgreSQL, Qdrant, Memgraph and Redis data and relationships. Hosted scheduled artifacts and restore from an actual hosted backup remain independently unverified. [R] |
| 26.9.8 | Deployment, rollback and recovery runbooks are accurate. | Partial | Railway baseline health and one scheduled Celery drain are verified. Confirm the intended worker cadence, shared artifact delivery, hosted migration state and a rehearsal with a named rollback target. [R] |
| 26.9.9 | Human and operational release approvals are recorded. | External approval | Operational, rights, attribution, clinical and device approvals for the candidate remain open. [H][R] |

## Numbered requirements by specification

| Expansion | Status | Evidence and remaining acceptance |
|---|---|---|
| Guided learning paths (A §12 / B §13) | Partial | Reviewed-path authoring, reader authorization and source withdrawal passed disposable PostgREST tests. Emulated mobile Chromium opened a reviewed path on the real FastAPI/PostgREST stack and lost its links after registry withdrawal. The browser used its unmodified disposable Supabase bearer, verified by the API against the public signing keys mounted read-only. Consent-bound learner progress, export and erasure remain open. |
| Retreat and program intelligence (A §12 / B §13.4) | Partial | The Workbench's synthetic AAL2 journey saved retreat context and generated a draft outline. Verify structured program planning, complementary teachings, facilitator follow-up and durable retry. |
| Research and discovery workspace (A §12 / B §13) | Partial | Saved dossier download and source withdrawal passed the browser journey. The PostgREST test denied foreign-tenant access and uncached withdrawn exports. Collections and comparison workflows remain open. |
| Organization workspaces (A §12 / B §13.7) | Partial | Disposable PostgreSQL verified membership, revocation and account-deletion cascade. The Workbench browser journey used disposable TOTP Auth with real editorial and organization routers and PostgREST. It verified foreign organization denial, foreign project isolation, no-store and revocation. Admin-role lookup was a fixture. Shared collections and project writes, learner-space isolation and hosted role verification remain open. |

Overlapping requirements retain their attachment labels. This section map reconciles coverage; it is not added to the 77 explicitly counted product acceptance rows.

| Attachment and section | Status | Evidence or remaining work |
|---|---|---|
| A §1 Primary mission | Partial | Real app and worker journeys exist. Whole product release acceptance remains open. [G] |
| A §2 Execution rules | Partial | Disposable services and preservation checkpoint are evidenced. Exact candidate gates remain. [G] |
| A §3 Architecture | Partial | Canonical registry and adapters operate. Hosted topology and some legacy routes remain. [A] |
| A §4 Critical trust | Partial | Rights, attribution, withdrawal, tenant, and citation controls have fixture evidence. Final adversarial regression remains. [G] |
| A §5 Knowledge base | Partial | Reviewed fixture ontology and evidence lifecycle work. Actual corpus coverage and independent attribution are pending. [G][H] |
| A §6 Unified runtime | Partial | Batch, direct SSE and queued SSE have focused evidence. Comparative and live hosted testing remain. [J] |
| A §7 Ingestion | Partial | Documents and timed video batch work. Restore, file-format breadth and operational scheduling need release evidence. [G] |
| A §8 Seeker intelligence | Partial | Consent and comprehension ranking were exercised. Personal knowledge graph end-to-end acceptance remains. [J] |
| A §9 Editorial Intelligence | Partial | Workbench, evidence-bound script, separate approval and media worker passed locally. Release content acceptance remains. [M] |
| A §10 Media | Partial | Real FFmpeg, captions, revocation, retry and operator retention controls verified on synthetic data. Physical playback and retention authorization remain. [M][H] |
| A §11 Seeker UX | Partial | Chromium and emulated mobile journeys exist. Native speech, language and physical access need acceptance. [H] |
| A §12 Expansion | Partial plus open engineering | Multilingual teaching, rights archive, demand intelligence and media discovery have partial foundations (26.2.2, 26.6.3, 26.7.1). Guided learning paths now have a reviewed-path API and a learner interface. Signed browser-to-backend verification, reviewed curriculum and learner progress remain open, along with retreats/program intelligence, research workspace and organizational workspaces. [A] |
| A §13 Safety and privacy | Partial | Local boundary, tenant, consent and stale evidence checks exist. Clinical and adversarial acceptance remain. [H][J] |
| A §14 Evaluation | Partial | Fingerprinted mechanical evaluation and unsigned packet exist. Independent gold and approved corpus remain. [Q] |
| A §15 Production engineering | Partial | Local worker and restore drills passed. Staged load, soak and alerts remain. [R] |
| A §16 Contract consistency | Partial | Public citation, SSE, admin and media contracts have focused checks. Candidate-wide compatibility remains. [T] |
| A §17 Strategy | Partial | All Phase 0–9 are mapped below. |
| A §18 Testing | Partial | Local suites and isolated drills exist. Exact candidate full gates remain. [T] |
| A §19 External approvals | External approval | Use owner and reviewer packets. [H] |
| B §11 Frontend, voice and mobile | Partial | Desktop and device emulation verified. Physical permissions, hardware speech and independent locale review remain. [H] |
| B §12 Media platform | Partial | Actual AAL2 browser-to-worker render and withdrawal passed. Pedagogical and release-media acceptance remain. [M] |
| B §13 Next product surfaces | Partial plus open engineering | Multilingual, rights archive, demand and media-library foundations are partial; guided learning paths have a verified local backend slice and a browser flow with fixture API responses. Signed end-to-end verification and progress remain open, along with retreats/program intelligence, research/discovery workspace, and organizational workspaces. [A] |
| B §14 Safety, privacy and trust | Partial | Consent, export, erase and crisis fixtures exist. Clinical and release privacy gates remain. [H][J] |
| B §15 Engineering evaluation | Partial | Machine evaluation and dataset fingerprints operate. Approved labels and real release corpus remain. [Q] |
| B §16 Reliability and scale | Partial | Retry, failure and local restore evidence exist. Hosted restore and soak remain. [R] |
| B §17 CI/CD | Partial | Workflows exist. Exact reconciled revision, complete backend shards and full browser verification remain. [T] |
| B §18 Migrations and infra | Partial | Disposable migrations and adapters ran. Isolated Railway environment and migration/rollback rehearsal remain. [R] |
| B §19 Observability | Partial | Existing signals and upstream logging fixes are present. Correlated candidate load and alert checks remain. [R] |
| B §20 Security and governance | Partial | RLS, AAL2, signed jobs, withdrawal and rights gates have local evidence. Full security and approval gates remain. [T][H] |
| B §21 End-to-end integration | Partial | Runtime, lifecycle, learner and editorial fixture journeys exist. Hosted whole-system and approved-source journeys remain. [G][J][M] |
| B §22 Strategy | Partial | Phases A–F are mapped below. |
| B §23 Autonomous execution | Verified within this worktree | Register, preservation snapshots, reproducible runs and active follow-through exist. [G] |
| B §24 Git and change management | Partial | Private snapshot and latest-main reconciliation are in progress. Clean candidate, CI and PR review remain. |
| B/C §25 Human approvals | External approval | §25.1 local work is authorized, §25.2 blockers remain identified, and §25.3 requires evidence before readiness claims. [H] |
| C §26 Definition of done | Partial | See the exact 73 rows above; the four separately listed expansion deliverables are outside the §26 denominator. |
| C §27 Final deliverables | Partial | §27.1 summary, §27.2 matrix, §27.3 architecture, §27.4 evidence, §27.5 verdicts and §27.6 owner actions have working artifacts. Final exact revision and release proof remain. [A][G][H] |
| C §28 Immediate execution | Partial | Specs, local topology, architecture and owner plan were reviewed. Implementation and verification continue through reconciliation and release gates. [A][G] |

## Implementation phases

| Phase | Status | Evidence and remaining work |
|---|---|---|
| 0 Ground truth | Partial | Local architecture and verified GitHub/Railway inspection exist. Refresh runtime inventory on candidate. |
| 1 Security and integrity | Partial | Canonical, citation, tenant and workflow safety tests. Final independent high-risk review remains. |
| 2 Durable data | Partial | Disposable lifecycle, rights controls and outbox. Staging migration and backfill decisions remain. |
| 3 Graph and ingestion | Partial | Three-store fixture projection and reviewed sub-cues. Independent ontology and release-corpus coverage remain. |
| 4 Real runtime | Partial | Governed runtime, correction and replay fixtures. Full candidate tests and staging live-browser evidence remain. |
| 5 Seeker intelligence | Partial | Consent, feedback, filtering and privacy fixtures. Hosted end-to-end and Personal Knowledge Graph verification remain. |
| 6 Editorial intelligence | Partial | Local two-actor workflow and worker passed. Candidate and real approved-content acceptance remain. |
| 7 Media | Partial | Real single, ordered and bounded FFmpeg, captions and withdrawal. Hosted durable storage and physical accessibility remain. |
| 8 Expansion and UX | Partial | Implemented foundations and emulated checks. Product expansions and hardware acceptance remain. |
| 9 Evaluation and release | Partial | Fixture evaluator and local restore passed. Complete candidate gates, approved evaluation and release decisions remain. |

B §22 Phase A maps to 0, B to 1–2, C to 3–4, D to 5–8, E to 9, and F to the remaining expansion scope in 8. All six remain partial. The eight goal directives are scoped in the approved plan, preservation and architecture evidence, workstream matrix, numbered sections, verification and release gates above. Expansion rows are tracked separately so they are not double-counted against §26. [A][G]

## Scope and confidence

The historical Antigravity 120-item classification is retained only as provenance in the checkpoint note above. The current itemized matrix is the 73 acceptance boxes in the supplied §26 specification, plus four explicitly separated expansion outcomes not represented as §26 boxes. Numbered section mappings, implementation phases and the final deliverable checklist below are coverage maps and do not increase the 77-row product acceptance subtotal. A row may be promoted only when its missing scope is verified on the candidate and its named environment; human and external decisions cannot be inferred from automated tests.

[A]: ../architecture/2026-11-26-master-audit-and-evolution.md
[E]: COMPREHENSIVE_REMEDIATION_PR_REGISTER.md
[G]: IMPLEMENTATION_MASTER_REGISTER.md
[H]: RELEASE_ACCEPTANCE_HANDOFF_2026-11-28.md
[J]: ../../backend/tests/integration/test_chat_learning_journey.py
[M]: EDITORIAL_MULTICLIP_AND_VOICE_ACCEPTANCE_HANDOFF_2026-11-27.md
[Q]: ../../scripts/ops/run_governed_retrieval_eval.py
[R]: IMPLEMENTATION_MASTER_REGISTER.md
[S]: IMPLEMENTATION_MASTER_REGISTER.md
[T]: ../../.github/workflows
[P]: RAILWAY_PRE_RELEASE_CHECKLIST_2026-11-28.md

## December 4 continuation evidence

The §26 count remains **23 verified / 42 partial / 8 external**. Across §26 plus four product expansions, **23 verified / 46 partial / 8 external**. No new broad §26 criterion was promoted: the latest work provides stronger acceptance evidence inside partial criteria, while the remainder of each criterion is still unmet. This is the refreshed 73-row matrix in this checkout, not the older 120-item snapshot tally. The working tree is still uncommitted on `codex/first-person-delivery-withdrawal`; exact candidate/remote-main/CI and hosted deployment have not been refreshed.

- Governed scheduled playlist: `rtk bash backend/tests/integration/run_scheduled_playlist_broker.sh` passed **1 test** on a disposable Redis broker and Celery worker. The real weekly scheduler and `ingest_playlist` task passed tenant/governed-flag propagation, canonicalized fixture URLs, deterministic weekly claim and duplicate suppression. The worker's downstream ingestion write was a reporter stub; canonical registry/outbox projection remains unverified in this scheduler journey.
- Normal website intake: `rtk bash backend/tests/integration/run_web_ingest_broker_disposable.sh` passed **1 test in 33.71s** on disposable PostgreSQL/PostgREST, Redis/Celery and fixture Qdrant. It covered actual admin route/worker retry, idempotent replay, one versioned correction, pending-rights and tenant isolation, and withdrawal exclusion plus durable Qdrant/Memgraph/OKF outbox events. Source fetching and outbox consumers were synthetic/fixture-backed; rights approval and actual downstream projections remain open.
- Ingest-job access: `rtk bash backend/tests/integration/run_ingest_jobs_security_disposable.sh` applied the new forward-only migration in disposable PostgreSQL and completed all SQL assertions for PUBLIC/anon/authenticated denial with service-role CRUD preserved. Admin-route regression passed one test. Wider caller-by-caller tenant/resource isolation remains open.
- Learner progress: disposable PostgREST testing reported one pass for active-consent receipt binding, tenant denial, revocation, stale-receipt rejection after re-consent and deletion; root's combined backend subset passed **93 tests**, and the Learning Paths/Wisdom Map frontend subset passed **25 tests** with `npm run typecheck` clean. `npm run i18n:check` passed **2,426 keys across six locales** after the progress strings were added; their native-speaker review is still external. An authenticated browser-to-progress runner passed syntax/Compose configuration validation, but its execution stopped before starting Docker because local Supabase Auth had no configuration and ports 54321/55321 were closed. The browser journey remains unverified, and privacy review remains open.
- Editorial source pairing: `rtk bash backend/tests/integration/run_editorial_live_e2e.sh` passed **one Playwright browser-to-worker journey in 24.9s** on synthetic evidence with local Auth, real local API/PostgREST, Qdrant, Memgraph, Redis/Celery and FFmpeg. It verified that quote text stays paired with its evidence ID through selection and render, alongside stale-revision and withdrawal denial.
- Rights authority review: ordinary web/document registration has no rights override and correctly creates pending/unverified releases; the resolver requires active + licensed + matching source checksum/version/URI. An additive enforcement that validates licensing against a distinct, immutable human-reviewed authority record cannot be implemented safely until the owner defines that record and its reviewer/signature semantics. A nonempty `rights_basis_ref` alone is not proof because trusted `service_role` can set it today. This is a human policy gate plus an associated engineering follow-up; no rights row was modified or approved.

## December 4 (evening) parallel-lane evidence

Additive entry; nothing earlier in this audit was removed. The full evidence and commands are in the [register's December 4 (evening) checkpoint](IMPLEMENTATION_MASTER_REGISTER.md). **Counts are unchanged: 23 verified / 42 partial / 8 external for §26 (23 / 46 / 8 with the four expansions).** Every row below gained stronger local evidence, but none had its whole remaining scope met.

| Row | New local evidence (2026-12-04 evening) | Still open in the row |
|---|---|---|
| 26.1.2 | Parity contract test across 12 serving callers; `source_id` preserved and mismatch refused | First-person spans have no canonical `source_id` mapping; hosted candidate |
| 26.3.1 / 26.3.5 | Withdrawal and revision rechecked at every response boundary, including WhatsApp and breath-teaching | Real-DB parity run; semantic entailment |
| 26.3.6 | "Related, not a direct answer" label survives the wire | No first-class epistemic category in seeker chat |
| 26.3.8 / 26.9.6 | 36-cell fault matrix; live Docker outage matrix; registry-down now `system_unavailable`; outbox failure fails the Celery task | Hosted outage drill; provider outage on live config |
| 26.3.9 / 26.9.3 | Outbox and media spans and counters; API→worker trace propagation; replay fingerprints on answer records. Commit `0e9ff6379` added the shared tracer provider to worker startup. | Trace received by a collector from a real API-to-worker request, ranking replay and candidate load |
| 26.4.1 / 26.4.5 | Scheduled playlist runs real governed intake through PostgREST and Qdrant; rejected member reports `partial` | Remaining adapters and CLI scopes on the release corpus |
| 26.4.2 / 26.4.4 | Partial reporting fixed across book, document, web, federated, bulk and host scripts; on-disk retry checkpoint; document correction versioning | Durable checkpoints across the whole catalog; real-registry propagation for every adapter |
| 26.4.6 / 26.4 projection | Website outbox projection recovers after a real Qdrant stop and restart | Sustained cross-store delivery; hosted worker |
| 26.5.6 | Restore serving fence with DB-enforced clear guard, automatic fence from the external ledger mark, and the restore drill passing with the fence | Hosted ledger authenticity; real backup ingestion; Redis-restored-equally-old ceiling; privacy re-review of the fixes |
| Expansions (research, retreat, organization, learning progress) | Collections and comparisons with RLS proven on disposable Postgres; retreat resume and program plans; organization writes by permission; learner-progress browser journey with consent revocation | Facilitator follow-up; organization approval; hosted roles; browser journeys for the new panels; native review of new strings |

New findings recorded during this pass:
- A duplicate migration version (`20261204020000`) was fixed and is now guarded.
- Celery overwrote our `correlation_id` header; it was renamed to `mg_correlation_id`.
- The sync rate limiter allowed every request when Redis errored; it now uses the bounded fallback.
- A governed playlist with a rejected member stuck its parent job; it now reports `partial`.
- The federated engine called `upsert_chunks` with the wrong signature.

### December 5 branch reconciliation

GitHub main `f02368f68` is an ancestor of local PR #133 checkout `512e80886`. The remote PR branch was at `eca817bb8` when checked. Local acceptance includes the working copy, with 323 pre-existing tracked changes at the start of this pass. Counts remain **23 verified / 42 partial / 8 external** across 73 §26 criteria, with four additional partial product expansions.

- **26.3.9 / 26.9.3:** Worker tracing wiring is present. A local fix prevents creating a second OTLP exporter when reusing the existing provider. The worker and API observability suites passed **28 tests**. Collector receipt, ranking replay and load remain unverified.
- **26.1.7 / 26.4.1:** The rights resolver outage and federated embedder wiring from `ec98a5c39` passed focused checks alongside the initial worker tracing suite (**15 tests combined**). This verifies route wiring and fail-closed behavior under fixtures. The full federated ingestion and release lifecycle remains partial.
- **26.5.6 / guided learning expansion:** Terra reran **19 frontend tests** for progress, consent, sign-out, export and deletion behavior. The tests use component fixtures. Browser and database evidence from prior revisions is recorded separately in the register.
- **26.5.6 restore fence:** **22 focused tests** and a fresh **1-test disposable four-store restore run** passed. This reproduces the personal-data serving fence and receipt replay using synthetic PostgreSQL/PostgREST, Redis, Qdrant and Memgraph. Hosted receipt authenticity, scheduled backup artifacts and retention remain open.
- **26.4.1 / 26.4.4 / 26.4.6:** All three phases of the website ingestion and outbox drill passed. The Celery worker recovered pending delivery after a real Qdrant stop and restart, then propagated correction and withdrawal. Other adapters, sustained delivery and the hosted worker remain open.
- **26.5.6 and guided learning, subsequent run:** Authenticated mobile Chromium passed save, full reload, consent withdrawal and a consent-specific 403 on replay through the real API and disposable PostgreSQL/PostgREST. A separate signed API integration passed real fence enforcement for progress reads/writes and continued source availability. Hosted privacy lifecycle evidence remains open.
- **26.3.9 / 26.9.3, subsequent run:** The disposable Redis/Celery/Jaeger test collected the worker task span and child workflow span under the producer's synthetic trace, and verified privacy redaction before export. The actual HTTP producer journey, measured load and ranking replay remain open.
- **Editorial research expansion, subsequent run:** Real authenticated Chromium verified collection persistence, exact comparison membership, evidence removal after withdrawal and refresh, alongside the existing script and media worker workflow. Organization write coverage, hosted evidence and idle-view withdrawal remain open. The overall status counts remain unchanged.
- **Organization workspace expansion, subsequent run:** Two authenticated Chromium tests against disposable PostgreSQL verified editor project creation and reload, read-only and revoked write denial, foreign resource isolation, and UI clearing after revocation. A focused regression also covered a write completing after the user switches workspaces. Hosted role mapping and organization learner space remain open.
- **Retreat and program expansion:** The real Workbench browser journey verified loading an empty plan, saving a structured session, retaining facilitator notes on edit, and hiding withdrawn evidence after refresh. Curated learning objectives and facilitator follow-up remain open.
- **26.3.9 / 26.9.3:** The actual application telemetry initializer connected a synthetic HTTP request to Redis/Celery and Jaeger in one trace. The full served chat and load/replay proofs remain open.
- **26.5.5 / 26.5.6 / 26.7.6:** Two signed Chromium seeker tests passed against disposable stores. The embedded map displayed the consented synthetic reflection, its real graph relationship and its stored conversation link. The same suite verified signed data export, erasure receipt, and actual retrieval fallback and abstention after fixture withdrawal. Hosted corpus and privacy acceptance remain open. No goal-wide count changed.
- A test leaked into the local dev Qdrant `test_collection`. The leak is fixed; the collection itself is left for the owner to decide on.

### December 5 Antigravity handoff verification

- **26.2 / 26.8:** A disposable paired retrieval evaluation with the real ONNX encoder passed after separating deliberate vector-only behavior from store failures. Both comparison arms now contribute evidence to the final registry check. Approved grading labels and hosted collection acceptance are still pending.
- **26.5.5 / 26.5.6 / 26.7.6:** Two signed Chromium journeys passed on the handoff checkout, including consent and feedback, withdrawal and abstention, and memory erasure with a completed receipt. Synthetic accounts and sources were used.
- **Privacy engineering:** Focused checks passed for exception reporting with device privacy signals and withdrawn consent, and for native push opt-out when local storage rejects writes. With storage unavailable, opt-out lasts for the current app session.
- **Source inspection:** The route now rejects a licensed projection when the corresponding authoritative record is unverified. The focused governance file passed all 15 tests.
- Counts remain **23 verified, 42 partial and 8 external** across §26, with four additional partial expansions. See the [implementation register](IMPLEMENTATION_MASTER_REGISTER.md) for commands and test scope.

### December 5 review against published branch 845d3d26f

GitHub advertised main `ef4ab48b7` and PR #133 branch `845d3d26f` during this review. Recounting the 73 numbered rows gives **23 verified, 42 partial, 0 open engineering, and 8 external approval**. Four additional expansions remain partial. Here, Partial includes engineering work still required. The following updates add evidence without treating local fixtures as hosted acceptance.

| Criterion | Current evidence and remaining acceptance |
|---|---|
| 26.1.9 / 26.1.10 / 26.8.2 | The published shadow builder and paired evaluator share a point, payload and vector digest. The real-store fixture passed, and the exact same collection snapshot can now be required by evaluation. Approved-corpus serving parity with both existing read paths and roll-forward/rollback are still open. |
| 26.3.1 / 26.3.5 | The reconciled direct first-person, quota, shadow and canonical-parity suites passed 46 tests. The deployed approved-corpus journey and release-wide semantic support checks remain open. |
| 26.3.8 / 26.9.6 | The five-case disposable chat outage matrix passed for Redis loss, Qdrant loss, PostgREST loss and API restart. Memgraph and provider-specific failure drills remain open. |
| 26.5.6 | PostgreSQL now validates the supplied restore inventory and the restore drill proved replay without minting receipts. Signed PostgREST tests and disposable SQL checks covered profile/chat, activity, memory relations and memory search. The independent authenticated full-account journal and hosted erasure lifecycle are still open. |
| 26.6.8 | The browser-to-worker evidence covers secured downloads and withdrawal on refresh. The newer component checks cover stale MP4 and caption responses on project switch. Hosted production handoff and idle-browser withdrawal remain open. |
| 26.7.5 / 26.7.6 | The signed post-reconciliation seeker rerun passed locally, with real ONNX and disposable services. The register also records interactive graph relationships and stored conversation provenance. Hosted acceptance with the candidate remains open. |

Unowned parallel verification slice for Antigravity: reproduce passive editorial withdrawal in the existing disposable browser-to-worker journey while the affected project remains open and idle. Start from the published PR head and own a new editorial e2e spec only. Cover the already visible excerpt, rendered preview and caption/export actions, then verify an unaffected project still works. Return the base SHA, patch, exact disposable command, results, and any backend or UI gap separately. Use approved synthetic fixture rights and leave hosted settings unchanged.

### Personal Wisdom acceptance on c7f2fa2db

**Current §26 count: 24 verified, 41 partial, 0 open engineering, 8 external approvals.** Four additional expansions remain partial. This supersedes the count at `845d3d26f`.

`bash backend/tests/integration/run_seeker_live_chat_e2e.sh` passed both Chromium cases in 45.6 seconds on the clean candidate `c7f2fa2db`. Local Auth, PostgreSQL/PostgREST, Qdrant, Memgraph, Redis and ONNX served synthetic evidence. The first test proved §26.7.6 by opening a real stored reflection with the keyboard and verifying its displayed relationship and conversation provenance. The concept mention comes from matching the stored text and is explicitly labeled as a mention. The broader §11.3 graph requirements and hosted acceptance retain their existing open status. The second case exercised signed memory erasure and its completed receipt.

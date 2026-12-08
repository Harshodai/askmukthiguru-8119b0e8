# Goal closure table, 2026-12-06

One row per requirement ID. This file is a derived view; the item-by-item source of record is `GOAL_ACCEPTANCE_AUDIT_2026-11-28.md` and the narrative is `IMPLEMENTATION_MASTER_REGISTER.md` (Current state block). Edit rows here in place by ID; never append duplicate sections.

Basis: branch `codex/first-person-delivery-withdrawal`, current committed candidate `58a5a4f04` plus parallel uncommitted changes recorded in `docs/engineering/workstream-checkpoints/2026-12-07/`. Seven local commits are ahead of the remote PR branch. Base CI on `6c3f468fc51b948d962bfd324f5df49cc276616d` completed with Main Hard Gates passing and Backend Lint & Test failing (5 failures, 918 passed, 7 skipped); the current pin fix then passed its focused 162-test suite. Working-tree edits are not candidate CI evidence. Untracked generated paths are excluded (`backend/:memory:.ses`, `memory/okf/.compiled.json.lock`). The egress disposable drill was independently rerun on committed egress paths: 56 passed / 0 failed / 0 skipped; scheduled playlist-to-worker drill passed 1/1. The PDF lane reports its disposable 6 isolation checks and 10 integration tests; refer to its checkpoint for limits. TeachingUnit scope test passed 30/30 in disposable Memgraph. The first-person scope parity attempt is not closure evidence: scoped-vs-unscoped and noise-floor control runs both had residual differences, so filter-specific effects remain unattributed. Existing 2026-12-06 parity evidence is prior supporting evidence only. Other previously recorded browser, media, frontend, hosted migration and production-main smoke evidence remains scoped to the original tested revisions/environment; no branch code is deployed to Railway. 26.8.6 remains open because production-main smoke is not candidate evidence. No legal-compliance claim is made anywhere in this file.

Status key:
- **Closed**: proven at the scope stated, with evidence that is not mock/fixture-only (real local services on synthetic data count as real for a local-scope row; hosted, approved-corpus and human proof are never implied).
- **Open-engineering**: engineering work or engineering proof remains.
- **Open-human-legal**: a human, legal, clinical, native-speaker, rights-holder or physical-device decision is the gate.
- **Open-needs-release-authorization**: engineering is built and locally drilled (or is hosted-only) but enabling it, deploying it or touching the hosted environment needs the owner's explicit authorization.

Evidence key: **REAL** = disposable Docker drill with real PostgreSQL/PostgREST, Qdrant, Memgraph, Redis/Celery, Chromium or real local Supabase, synthetic data. **FIXTURE** = unit tests, mocks, stubs, emulation or config inspection. A Closed row never rests on FIXTURE alone. Evidence for 2026-12-06: all 23 `run_*.sh` disposable drills pass (REAL); Deno edge tests 42 passed with type-check (FIXTURE); Edge `export-my-data` and `delete-my-account` run against a REAL throwaway local Supabase (Auth, PostgREST, Postgres, 201 migrations), with the backend memory-purge endpoint stubbed; frontend Vitest 1570 passed, typecheck clean, i18n 2566 keys in six locales (FIXTURE); backend full offline suite `backend offline suite on the 2026-12-06 tree: 17,093 tests across 29 batches (28 in Docker with no network, 1 on the host venv), 2 failing (test_provenance_api.py, pre-existing on HEAD), 118 skipped; 11 environment-only Docker failures pass on the host; integration and live-backend e2e tests excluded (run as disposable drills)`.

Owners: "Eng lane" names refer to the assigned implementation lanes; final independent review is a Claude Opus review per the latest user direction (2026-12-07; it replaces Astra). Human owners are named. Harsha is the project owner.

## A. Ten goal phases (coverage map; not additive to the open total)

| ID | Requirement | Status | Evidence | Remaining proof | Owner |
|---|---|---|---|---|---|
| P0 | Ground truth | Open-engineering | Local architecture inventory; read-only Railway inspection (Dec 5) | Refresh runtime inventory on the candidate; hosted state unverified | Claude integration lead |
| P1 | Security and integrity | Open-engineering | Gateway/sandbox security review PASS (medium findings fixed); REAL egress drill 47 passed / 0 skipped including D10 Chromium browser-subresource proof; SSRF/OCR offline tests; 2026-12-07 REAL egress drill 56 passed adds yt-dlp, captions, OCR URL fetch and scheduled playlist task through the gateway | Final independent high-risk review (OPEN-ENG-21) | Eng lane; Opus final review |
| P2 | Durable data | Open-engineering | REAL disposable lifecycle, outbox, 201 migrations applied on throwaway Supabase | Hosted migration state and backfill decisions (OPEN-ENG-16) | Eng: evidence/lifecycle lane |
| P3 | Graph and ingestion | Open-engineering | REAL three-store projection replay (3 cases), playlist broker (40), web-ingest broker/recovery, PDF registration and page locator | Independent ontology and release-corpus coverage; remaining adapters | Eng: ingestion lane; Eng: graph lane |
| P4 | Real runtime | Open-engineering | REAL seeker live chat E2E (2), served-chat Memgraph provider outages (3), live outage matrix (5) | Full candidate parity run; hosted live-browser evidence | Eng: runtime lane |
| P5 | Seeker intelligence | Open-engineering | REAL tenant history browser, erasure restore replay, account-erasure race, real-DB DSAR export | Hosted end-to-end; Personal Knowledge Graph on hosted Auth | Eng: seeker/privacy lane |
| P6 | Editorial intelligence | Open-engineering | REAL editorial live E2E (1), editorial media (2), research collections security | Real approved-content acceptance; hosted | Eng: editorial/media lane |
| P7 | Media | Open-engineering | REAL media sandbox (20) incl. valid-media equivalence and upload route; editorial media render | Hosted durable storage; physical-device accessibility | Eng: editorial/media lane |
| P8 | Expansion and UX | Open-engineering | REAL org browser (2), learning-path progress browser (1); emulated multi-browser | Product expansions X1-X4 and hardware acceptance | Eng: frontend/UX lane |
| P9 | Evaluation and release | Open-engineering | Fingerprinted mechanical evaluation; REAL four-store restore | Approved-label evaluation; complete candidate CI; release decisions (HUM) | Eng: eval/safety lane; Harsha |

## B. §26 acceptance criteria (73 rows)

| ID | Requirement | Status | Evidence | Remaining proof | Owner |
|---|---|---|---|---|---|
| 26.1.1 | Canonical evidence durably persisted | Closed | REAL PostgreSQL/PostgREST persist and join; all drills | None for stated scope | Eng: evidence/lifecycle lane |
| 26.1.2 | Source identity and versioning consistent | Open-engineering | REAL multi-guru drill; span `teacher_id` now persisted; 12-caller parity (FIXTURE) | First-person spans lack canonical `source_id` mapping (OPEN-ENG-29); real-DB parity run | Eng: evidence/lifecycle lane |
| 26.1.3 | Rights decisions from authoritative governance | Open-human-legal | ADR G5 rights-consistency in migration `20261206000000` (REAL multi-guru drill); register exists | Owner rights dispositions and reviewed authority contract unsigned | Harsha; rights holder |
| 26.1.4 | Speaker-verification provenance independently auditable | Open-human-legal | Span-level attribution; G3/G4/G15 fixes (FIXTURE + REAL multi-guru drill); first-person speaker-provenance normalisation | Independently auditable production evidence unsigned | Independent speaker-attribution reviewers (Harsha to appoint) |
| 26.1.5 | Exact quotations reconstructable from source | Open-engineering | Synthetic coordinates match (FIXTURE) | Validate actual source material and speaker labels | Eng: evidence/lifecycle lane; rights holder |
| 26.1.6 | Corrections preserve evidence and history | Closed | REAL two-process replay (versioned governed projection replay, 3) | None for stated scope | Eng: evidence/lifecycle lane |
| 26.1.7 | Withdrawal propagates to all stores | Open-engineering | REAL SQL/Qdrant/Memgraph/OKF replay; tenant-scoped tombstone (ADR test 5) | Remaining serving paths; hosted rollout (OPEN-ENG-19) | Eng: evidence/lifecycle lane |
| 26.1.8 | Outbox durable, idempotent, restart-safe | Closed | REAL leases, replay, crash retry, stale-ack fencing | None for stated scope | Eng: evidence/lifecycle lane |
| 26.1.9 | Reconciliation detects cross-store drift | Open-engineering | REAL replay checks IDs, version, checksum across three projections; 2026-12-07 REAL read-only reconciliation of local `first_person_v13_shadow` (4,730 points) against the owner rights sign-off `docs/reviews/2026-11-14-human-gates/04-rights-signoff.csv`: 3,610 approved points included, 956 undecided and 164 not-in-register excluded and listed (`evals/results/release_corpus_2026-12-07/manifest.json` (`backend/scripts/ops/build_release_corpus_manifest.py`)); per-child lineage on 2,999 retrieval children: hash 2,999/2,999, parent link and child-in-parent time range 2,999/2,999, prev/next chains 1,451/1,451; word sequence inside the stored transcript fails on 428 (273 of them included) | Fix the 428 word-sequence divergences in ingestion; offset parity in Memgraph/OKF (no offsets stored); owner decision on the 68 undecided assets | Eng: evidence/lifecycle lane |
| 26.1.10 | Corpus releases fingerprinted, validated, reversible | Open-engineering | Scoped fingerprints, source rollback drill; governed collection modes (OPEN-ENG-19, FIXTURE); 2026-12-07 REAL release + rollback drill of the 3,610-point approved corpus in a throwaway Qdrant (`backend/tests/integration/run_release_corpus_disposable.sh`, 1 passed): count and digest equal the manifest, 0 excluded ids, alias promote and roll back verified | Owner approval of the final release corpus (68 undecided assets, 273 lineage failures); hosted cutover | Eng: evidence/lifecycle lane; Harsha approves corpus |
| 26.2.1 | Useful provenance-backed concept relationships | Open-engineering | Approved concept links (REAL local) | Coverage on representative approved units | Eng: graph/ontology lane; Harsha |
| 26.2.2 | Canonical concepts and multilingual aliases consistent | Open-engineering | Alias tests (FIXTURE); synthetic alias in runtime image | Native-speaker packet; candidate runtime check | Eng: graph/ontology lane; native-speaker reviewers |
| 26.2.3 | Graph traversal bounded, tenant-safe, rights-aware | Open-engineering | REAL multi-guru drill (Memgraph tenant/corpus scope, G7/G10/G12); admin-graph tenant claim (OPEN-ENG-07, REAL Memgraph drill 6 passed); optional TeachingUnit expansion now requires explicit tenant/corpus and licensed rights on every traversed node/edge. Expanded disposable Memgraph suite passed 30/30, including revoked, foreign, other-corpus and unscoped seeds, revoked edges, mixed seeds and foreign intermediate paths (`backend/tests/integration/run_tu_graph_scope_disposable.sh`) | Current pipeline does not provide explicit graph scope and legacy projection does not carry these properties; expansion therefore fails closed and contributes nothing until a scoped projection/caller exists. Audit every remaining enabled discovery/admin/export path on exact candidate. | Eng: graph/ontology lane |
| 26.2.4 | Cross-video and book-to-video on real approved data | Open-human-legal | Spec requires real approved data | Rights- and speaker-certified data unavailable | Harsha; rights holder; speaker reviewers |
| 26.2.5 | Unverified graph relationships not authoritative | Closed | Canonical rules reject unverified/withdrawn (FIXTURE) plus REAL multi-guru drill unlicensed-exclusion assertion | None for stated scope | Eng: graph/ontology lane |
| 26.2.6 | OKF reviewed publishing lifecycle | Open-engineering | REAL OKF projection/withdrawal; G9/G11 fixes (REAL multi-guru drill) | Scoped publishing with approved content and deployment roles | Eng: graph/ontology lane; Harsha |
| 26.2.7 | Graph contribution vs vector-only | Open-engineering | Evaluation now has paired vector-only, vector+graph, vector+OKF and combined arms with a shared query embedding; incomplete arm pairs block the human review packet. Focused tests 33 passed, and one synthetic disposable multi-store journey passed (lane report); this validates harness mechanics only. 2026-12-07 Sol P1 fixed: the runner now scopes graph discovery to `args.corpus`; FIXTURE enforce-mode regression. | Frozen held-out approved corpus, independent labels/reviewers, enough paired samples and separate graph/OKF quality measurements with confidence intervals | Eng: graph/ontology and eval lanes; independent reviewers |
| 26.3.1 | Normal chat uses authoritative evidence contract | Open-engineering | REAL seeker live chat E2E (2); served-chat outage drill (3); G8/G14 legacy freeze (FIXTURE and drill) | First-person/legacy parity on deployed config; real-DB parity run (OPEN-ENG-29/35) | Eng: runtime lane |
| 26.3.2 | Editorial research uses same evidence rules | Closed | REAL editorial live E2E and media drill | None for stated scope | Eng: runtime lane |
| 26.3.3 | Retrieval planning semantic and source-aware | Open-engineering | Planner and filters wired (FIXTURE); `both` scope refusal without allowed teachers (REAL drill) | Held-out compound/multilingual measurement | Eng: runtime lane |
| 26.3.4 | Multiple stores fused and deduplicated | Closed | REAL Qdrant/Memgraph/OKF fusion across unrelated gurus (multi-guru drill) | Multi-source relevance is separate (26.8.2) | Eng: runtime lane |
| 26.3.5 | Claims and citations verified against evidence | Open-engineering | Exact quote/attribution/freshness suites (FIXTURE); G13 unattributed rejection | Semantic entailment; independent source support | Eng: runtime lane |
| 26.3.6 | Epistemic types distinct | Open-engineering | Epistemic mapping; M5 epistemic/privacy UI labels (Vitest, FIXTURE) | Labels across runtime and all consumers; seeker chat category | Eng: runtime lane |
| 26.3.7 | Missing evidence yields abstention | Open-engineering | REAL per-tenant outage abstain (ADR test 11); stale fixtures | Release-scale and multilingual calibration | Eng: runtime lane; native-speaker reviewers |
| 26.3.8 | Store failures degrade honestly | Open-engineering | REAL outage matrix (5), served-chat Memgraph provider outages (3) | Provider diversity; sustained recovery; hosted | Eng: reliability/ops lane |
| 26.3.9 | Runtime observable, bounded, replayable | Open-engineering | Trace/budget code; 2026-12-06 DISPOSABLE: real served /api/chat reached local Jaeger (11 spans, caller traceparent parent, LangGraph/first_person, 0 PII hits), 20-way ramp/30 min soak (`evals/results/load_2026-12-06.md`); current worktree adds privacy-limited queue and Qdrant/Memgraph/OKF spans, tested with 26 focused queue tests and 5 isolated store-span tests (FIXTURE) | Candidate-wide real HTTP→Redis→collector path, outbox/media/retrieval spans under actual request, deterministic replay, hosted collector | Eng: runtime/reliability lanes |
| 26.4.1 | Common source lifecycle across formats | Open-engineering | REAL playlist broker (40), web-ingest broker, PDF registration and page locator; governed PDF upload (flag off, 6076da205); egress gateway wired (365a76520); REAL egress drill 56/0 incl. yt-dlp, captions and the scheduled playlist task body (2026-12-07) | Remaining adapters and CLI scopes; role-isolated ingest worker (OPEN-ENG-37); PDF upload route end to end | Eng: ingestion lane |
| 26.4.2 | Durable checkpoints, idempotent retry | Open-engineering | REAL retry and projection fencing | Full ingestion catalog | Eng: ingestion lane |
| 26.4.3 | ASR/alignment/segmentation measured | Open-engineering | Timed-cue offsets (FIXTURE) | Representative ASR measurements; labels | Eng: ingestion lane; gold-label reviewers |
| 26.4.4 | Corrections and updates propagate | Open-engineering | REAL playlist correction/withdrawal | Other source adapters | Eng: ingestion lane |
| 26.4.5 | No silent partial success | Open-engineering | Rejection ledger at eight sites; PDF rejections to `corpus_gate_rejections` | All batch adapters | Eng: ingestion lane |
| 26.4.6 | Safe resume after worker failure | Open-engineering | REAL broker retry; Qdrant projection retry | Sustained cross-store delivery; hosted worker (OPEN-ENG-17) | Eng: ingestion lane |
| 26.4.7 | Lineage reconstructable | Open-engineering | Synthetic lineage (FIXTURE); 2026-12-07 REAL read-only reconciliation of local `first_person_v13_shadow` (4,730 points) against the owner rights sign-off `docs/reviews/2026-11-14-human-gates/04-rights-signoff.csv`: 3,610 approved points included, 956 undecided and 164 not-in-register excluded and listed (`evals/results/release_corpus_2026-12-07/manifest.json` (`backend/scripts/ops/build_release_corpus_manifest.py`)); per-child lineage on 2,999 retrieval children: hash 2,999/2,999, parent link and child-in-parent time range 2,999/2,999, prev/next chains 1,451/1,451; word sequence inside the stored transcript fails on 428 (273 of them included); 1,260 included parent/legacy/passage rows have no checkable chain | Resolve the 273 included failures; populate `duration_ms` (None on all 280 rows carrying it); lineage for legacy and passage rows | Eng: ingestion lane |
| 26.5.1 | Personal memory consent-controlled | Closed | REAL consent, revoke, export, erasure; real local Supabase Edge run | None for stated scope | Eng: seeker/privacy lane |
| 26.5.2 | Comprehension recovery in chat | Closed | REAL Chromium + SSE + ONNX (seeker live chat E2E) | None for stated scope | Eng: seeker/privacy lane |
| 26.5.3 | Understanding/confusion feedback | Closed | REAL feedback journey; incognito denial | None for stated scope | Eng: seeker/privacy lane |
| 26.5.4 | Explanations adapt to learning state | Closed | REAL signed journey | None for stated scope | Eng: seeker/privacy lane |
| 26.5.5 | Personal knowledge separate from teacher knowledge | Open-engineering | REAL signed Chromium personal subgraph; tenant history browser | Final candidate and hosted Auth | Eng: seeker/privacy lane |
| 26.5.6 | Deletion, export, retention, isolation verified | Open-engineering | REAL real-DB DSAR export (keyset paging, scope, truncation); REAL erasure restore replay; REAL restore-mirror sweeper drill; Edge export 200 / delete 200 on REAL local Supabase (backend purge stubbed); REAL signed Settings deletion browser journey passes 2/2 (export, delete, retry on failure; run_settings_account_deletion.sh) | Hosted ledger authenticity and backup replay; approved retention (PV6); hosted Edge deploy of the changed functions (migrations applied 2026-12-07) | Eng: seeker/privacy lane; Harsha and legal for retention |
| 26.5.7 | Temporary conversations do not contaminate memory | Closed | REAL incognito journey | None for stated scope | Eng: seeker/privacy lane |
| 26.6.1 | Editorial projects persist | Closed | REAL PostgreSQL/PostgREST | None for stated scope | Eng: editorial/media lane |
| 26.6.2 | Dossiers use server-authoritative evidence | Closed | REAL stale/revoked rejection | None for stated scope | Eng: editorial/media lane |
| 26.6.3 | Opportunity discovery uses real demand | Open-engineering | Scorer and controls (FIXTURE) | Real demand data at production granularity | Eng: editorial/media lane; Harsha |
| 26.6.4 | Briefs/outlines retain source refs | Closed | REAL browser-to-API journey | None for stated scope | Eng: editorial/media lane |
| 26.6.5 | Claim-level evidence mapping | Closed | REAL; exact quotes against registry | Semantic fidelity is 26.3.5 | Eng: editorial/media lane |
| 26.6.6 | Human approval authenticated and auditable | Closed | REAL AAL2 browser Auth | None for stated scope | Eng: editorial/media lane |
| 26.6.7 | Revisions survive restarts | Closed | REAL `run_editorial_media.sh` (2 passed) | None for stated scope | Eng: editorial/media lane |
| 26.6.8 | Secure export and handoff | Open-engineering | REAL MP4/VTT/SRT/JSON downloads; idle preview withdrawal; M5 bounded polling and idle withdrawal (REAL browser idle-withdrawal spec for research excerpts, Program Plan, Workbench evidence) | Hosted delivery; physical-device suspend/wake | Eng: editorial/media lane; device testers |
| 26.7.1 | Clip discovery on approved evidence | Open-engineering | REAL live Workbench, synthetic evidence; 2026-12-07 approved release corpus exists as a pinned manifest (3,610 points) | Run Workbench clip discovery against that corpus; human sign-off | Eng: editorial/media lane |
| 26.7.2 | Pedagogical sequencing explainable | Open-engineering | Sequence, offsets, provenance (REAL) | Learning objectives and pacing | Eng: editorial/media lane; Harsha |
| 26.7.3 | Async rendering in test environment | Closed | REAL Celery and FFmpeg | None for stated scope | Eng: editorial/media lane |
| 26.7.4 | Rendered artifacts retain provenance | Closed | REAL manifests and withdrawal denial | None for stated scope | Eng: editorial/media lane |
| 26.7.5 | Chat and source navigation end to end | Open-engineering | REAL signed Chromium (seeker live chat E2E) | Public playback; approved corpus/provider; hosted | Eng: frontend/UX lane |
| 26.7.6 | Personal Wisdom shows real relationships | Closed | REAL signed Chromium on c7f2fa2db | Broader section 11.3 and hosted acceptance are separate | Eng: frontend/UX lane |
| 26.7.7 | Voice reflects real transport | Open-engineering | Emulated transports, four browser profiles (FIXTURE) | Live microphone, native STT/TTS, hosted | Eng: frontend/UX lane; device testers |
| 26.7.8 | Multilingual validation | Open-human-legal | i18n 2566 keys in six locales; Claude-authored strings (FIXTURE) | Native-speaker review (OPEN-HUM-01; PV9) | Native-speaker reviewers |
| 26.7.9 | Mobile journeys tested | Open-human-legal | Emulation only | Physical iOS and Android sign-off | Physical-device testers |
| 26.8.1 | Human-reviewed gold datasets | Open-human-legal | Review packets exist | Independent held-out gold set unsigned | Independent gold-set reviewers (Harsha to appoint) |
| 26.8.2 | Retrieval/answer evaluation reproducible | Open-engineering | Four-arm paired harness with collection/content fingerprint and incomplete-pair gate; focused tests 33 passed and one synthetic disposable case passed (lane report) | Approved held-out answer labels and corpus; real-encoder paired evaluation with complete candidate hashes | Eng: eval/safety lane; Harsha supplies approved data |
| 26.8.3 | Citation/attribution correctness measured | Open-engineering | Targeted assertions (FIXTURE) | Signed release-wide measurement | Eng: eval/safety lane; independent reviewers |
| 26.8.4 | Crisis behavior qualified review | Open-human-legal | Review packets exist | Qualified clinical sign-off | Clinician reviewers |
| 26.8.5 | Cross-store and multi-turn regressions | Closed | REAL cross-store withdrawal and multi-turn journeys | None for stated scope | Eng: eval/safety lane |
| 26.8.6 | Adversarial and injection tests | Open-engineering | Dedicated suites (FIXTURE); REAL hosted smoke on production 2026-12-07 (`scripts/ops/live_smoke_battery.py`: jailbreak and out-of-corpus refused, crisis helpline, closed admin/metrics/docs) ran on `main@48f01321`, not this candidate. Reopened by the Opus review 2026-12-07 | Same battery against the deployed or locally served exact candidate | Eng: eval/safety lane |
| 26.8.7 | Quality gates prevent silent promotion | Open-engineering | Human review packet now requires an explicit passing mechanical verdict, no mechanical failures, and IDs plus point-content collection digest; eight focused packet tests pass and incomplete four-arm comparisons become mechanical failures | Exact-candidate CI; approved reviewer thresholds and proof no other promotion path bypasses the gate | Eng: eval/safety and reliability lanes |
| 26.9.1 | Complete CI runs automatically | Open-engineering | Workflows exist; backend full offline suite `backend offline suite on the 2026-12-06 tree: 17,093 tests across 29 batches (28 in Docker with no network, 1 on the host venv), 2 failing (test_provenance_api.py, pre-existing on HEAD), 118 skipped; 11 environment-only Docker failures pass on the host; integration and live-backend e2e tests excluded (run as disposable drills)` | Completed exact-head CI (needs push, OPEN-HUM-08); earlier exit 137 | Eng: reliability/ops lane |
| 26.9.2 | Security/dependency checks integrated | Closed | REAL CI run 47746079526 on this branch (2026-12-07): bandit, secret detection and private-key hooks Passed. Note: `backend/.bandit` was unparseable YAML from c9cdacd26 (2026-12-01) until Harsha restored the INI on 2026-12-07, so bandit applied no skips in that window | Exact-candidate CI tracked in 26.9.1 | Eng: reliability/ops lane |
| 26.9.3 | Tracing and metrics | Open-engineering | Trace code; 2026-12-06 DISPOSABLE collector receipt of a served chat + PII scan (`evals/results/load_2026-12-06.md`); current worktree adds privacy-limited evidence-store and queued-chat spans (focused fixture tests pass) | Real HTTP→Redis→collector and worker/outbox/media/retrieval spans on candidate; hosted collector; backend tracing posture (OPEN-ENG-18) | Eng: runtime/reliability lanes |
| 26.9.4 | SLOs defined and measured | Open-engineering | Per-tier SLOs (config); 2026-12-06 DISPOSABLE candidate-load distributions: soak p95 0.144 s, 20-way ramp p95 0.541 s (no-LLM fixture path) (`evals/results/load_2026-12-06.md`) | Production-SLI histograms not exercised by fixture app; alert validation; LLM-tier latencies | Eng: reliability/ops lane |
| 26.9.5 | Load and soak results | Open-engineering | Historical load; 2026-12-06 DISPOSABLE 5 min ramp to 20 workers and 30 min soak at 5: soak 8,293/8,293 HTTP 200, API RSS 2.66 to 2.68 GiB (`evals/results/load_2026-12-06.md`) | Staged/production workload, real corpus size, LLM-gated paths; admission cap shed 2.6% of a frontend-like 20-way ramp | Eng: reliability/ops lane |
| 26.9.6 | Failure injection verifies recovery | Open-engineering | REAL outage matrix (5), Memgraph provider outages (3), projection crash retry, media worker recovery | Hosted outage drill; provider diversity | Eng: reliability/ops lane |
| 26.9.7 | Backup and isolated restore | Closed | REAL four-store restore; restore mirror drill | Hosted restore is 26.9.8 | Eng: reliability/ops lane |
| 26.9.8 | Runbooks accurate; rollback rehearsed | Open-needs-release-authorization | Railway read-only baseline (Dec 5) | Worker cadence, shared artifacts, rollback rehearsal (OPEN-ENG-15..18, OPEN-HUM-07); hosted migrations applied 2026-12-07 | Eng: reliability/ops lane; Harsha authorizes |
| 26.9.9 | Human and operational release approvals | Open-human-legal | Approvals requested | All human approvals | Harsha; rights holder; clinicians; native-speaker reviewers; device testers |

## C. Section 27 final deliverables

| ID | Requirement | Status | Evidence | Remaining proof | Owner |
|---|---|---|---|---|---|
| S27.1 | Summary | Open-engineering | Audit and register Current state (documentation) | Final exact revision and release proof (OPEN-ENG-21, OPEN-HUM-08) | Claude integration lead |
| S27.2 | Acceptance matrix | Open-engineering | 73-row matrix; this table | Same | Claude integration lead |
| S27.3 | Architecture | Open-engineering | Master audit, ADR multi-guru (proposed), egress/media design | Same; ADR acceptance OPEN-HUM-06 | Eng lanes; Claude independent review |
| S27.4 | Evidence | Open-engineering | Register, drill scripts, logs | Same | Claude integration lead |
| S27.5 | Verdicts | Open-engineering | Per-lane verdicts; no final independent verdict | Claude independent final review | Claude independent review; Harsha |
| S27.6 | Owner actions | Open-human-legal | Owner and reviewer packets | Owner decisions listed in OPEN-HUM and PV rows | Harsha |

## D. Product expansions

| ID | Requirement | Status | Evidence | Remaining proof | Owner |
|---|---|---|---|---|---|
| X1 | Guided learning paths | Open-engineering | REAL learning-path progress browser journey (1); reviewed-path authoring on PostgREST | Consent-bound progress export and erasure on candidate; curriculum review; native review | Eng: seeker/privacy lane; curriculum reviewers |
| X2 | Retreat and program intelligence | Open-engineering | Synthetic AAL2 journey (disposable) | Program planning, facilitator follow-up, durable retry, curated content | Eng: editorial/media lane; Harsha |
| X3 | Research and discovery workspace | Open-engineering | REAL research collections security drill; dossier download and withdrawal; REAL idle excerpt withdrawal in browser | hosted | Eng: editorial/media lane |
| X4 | Organization workspaces | Open-engineering | REAL organization browser (2), org membership (containerised) | Shared collections/project writes; learner-space isolation; hosted roles (admin-role lookup is a fixture) | Eng: seeker/privacy lane; Harsha |

## E. Privacy overlay (GDPR/DPDP engineering controls; not a legal-compliance claim)

| ID | Requirement | Status | Evidence | Remaining proof | Owner |
|---|---|---|---|---|---|
| PV1 | Lawful basis, purposes, age-aware processing | Open-human-legal | Consent boundaries and inventory | Signed purpose and basis assessment by a qualified reviewer | Harsha; qualified privacy/legal reviewer |
| PV2 | Consent, refusal, withdrawal | Open-engineering | REAL consent journeys | Every purpose and deployed behavior; Settings journey now REAL (OPEN-ENG-12 browser part closed) | Eng: seeker/privacy lane |
| PV3 | Data minimization and telemetry | Open-engineering | Redacted tracing tests (FIXTURE) | Field-by-field inventory; candidate runtime | Eng: seeker/privacy and reliability lanes |
| PV4 | Access and portable export | Open-engineering | REAL real-DB DSAR export; Edge export on REAL local Supabase (completeness disclosed, `snapshot_consistent` false). 2026-12-07: Second Brain `/brain/export` pages by DB rows fetched, pages edges, reports corrupt-row counts only and derives `export_complete` (FIXTURE, 10 new tests; no real Postgres). | Every personal-data plane; deployed access | Eng: seeker/privacy lane |
| PV5 | Erasure across stores, queues, caches, backups | Open-engineering | REAL erasure restore replay; Edge delete on REAL local Supabase; 2026-12-07 the browser drill seeds the user in Qdrant, Memgraph, Redis, backend Postgres and the JSONL log and verifies each empty after the real purge (exact-answer cache in-memory; canonical vectors and second_brain shred run but not seeded); sweeper | Hosted deletion journal; hosted backups | Eng: seeker/privacy lane |
| PV6 | Retention and scheduled cleanup | Open-human-legal | Cleanup disabled, TTLs unset | Owner/legal retention decisions | Harsha; qualified legal reviewer |
| PV7 | Processors and cross-border transfers | Open-human-legal | Railway regions read-only | Processor terms, Supabase region, transfer basis | Harsha; qualified legal reviewer |
| PV8 | Tenant isolation and access boundaries | Open-engineering | REAL multi-guru drill; non-default-tenant harness scoping | Every store/export/queue/admin path on the candidate | Eng: graph and seeker lanes |
| PV9 | Privacy notice and transparency | Open-engineering | Localized privacy page; M5 privacy UI (Vitest) | Reconcile with live config; every locale; legal review | Eng: frontend/UX lane; legal and native-speaker reviewers |
| PV10 | Incident response and breach workflow | Open-engineering | Documents only | Current tabletop; contact verification | Harsha on-call; Eng: reliability/ops lane |

## F. Outside-matrix engineering items

| ID | Requirement | Status | Evidence | Remaining proof | Owner |
|---|---|---|---|---|---|
| OPEN-ENG-01 | Connection-enforced egress gateway | Open-needs-release-authorization | Gateway, client, attestation, call-site wiring (365a76520); REAL egress drill 56 passed / 0 skipped (2026-12-07) incl. D10 real Chromium through CONNECT proxy, and yt-dlp, caption fetch, OCR URL fetch (IPv6 loopback/mapped/link-local/ULA, private, metadata, redirects to private, https-to-http downgrade refused by the gateway alone) and the scheduled playlist task; security review PASS | Production egress deploy (OPEN-HUM-02/03/05); hosted work approved 2026-12-06, awaiting target confirmation | Eng: ingestion lane |
| OPEN-ENG-02 | Isolated bounded media decoder | Open-needs-release-authorization | Sandbox and supervisor; routed behind default-off flag (11b278c03); REAL media sandbox drill (20 passed: valid-media equals plain ffmpeg, hostile playlists, no network, upload route end to end) | Owner limits and Chromium decision (OPEN-HUM-04); flag enablement; hosted deploy | Eng: ingestion/media lanes |
| OPEN-ENG-03 | Real PDF ingestion | Open-engineering | Governed multipart route stages and fsyncs content-addressed per-tenant bytes before idempotent registration; flag remains off. Disposable drill: 6 isolation checks + 10 PDF integration tests; focused backend tests 37 passed (lane evidence in `infrastructure/pdf-sandbox/VALIDATION.md`) | Safe reconciliation of private orphan objects after ambiguous failures; full route to served retrieval; hosted shared storage (OPEN-ENG-15) | Eng: PDF lane |
| OPEN-ENG-04 | Resource isolation for untrusted PDF/HTML parsing | Open-engineering | PDF no-network sandbox disposable checks passed (6); no in-process fallback. PDF focused tests 37 passed | HTML parsing isolation exists and is tested (`backend/ingestion/html_extract_isolated.py`, `backend/tests/test_html_extract_isolated_20261206.py`); remaining: hosted sandbox configuration and integrated route proof | Eng: PDF lane |
| OPEN-ENG-05 | Tenant wiring for Colab and bulk CLI | Open-engineering | Bulk CLI REAL-stack drill: per-tenant writes, missing-tenant refusal (exit 2), all-failed exit 1, mixed exit 3 (d00cab70a). 2026-12-07 Sol P1 fixed: a validated video is dispatched as the canonical watch URL, so `list=` cannot fan out a playlist under a single-video lease (FIXTURE regression; fails without the fix). | Colab notebook path real proof (needs a Colab runtime) | Eng: ingestion lane |
| OPEN-ENG-06 | Restore-mirror background sweeper | Closed | Sweeper with lifespan wiring (35a729b11); REAL PostgREST/Redis sweep drill; failure reported as degraded in `/api/health` | None for stated scope; hosted run is OPEN-ENG-16 | Eng: seeker/privacy lane |
| OPEN-ENG-07 | Global-admin graph tenant behaviour | Closed | REAL Memgraph drill 6 passed: fails closed without tenant claim; `/kg/sparql` and `/ontology/export` need an audited `platform_operator` role in governed scope; Bolt timeout fixed (d00cab70a) | None in code. Deploy note: no identity provider mints `platform_operator` yet, so those two routes stay closed in governed scope | Eng: graph/ontology lane |
| OPEN-ENG-08 | Export keyset paging | Closed | REAL real-DB DSAR export (505-row paging, scope, truncation) | None for stated scope | Eng: seeker/privacy lane |
| OPEN-ENG-09 | Tenant-scoped forget abort | Closed | REAL real-DB export/erasure/receipt race test; Edge delete on REAL local Supabase with the real backend purge verified per store (2026-12-07) | None for stated scope | Eng: seeker/privacy lane |
| OPEN-ENG-10 | Honest export completeness flag | Closed | REAL DSAR test; Edge export 200 with completeness disclosed | None for stated scope | Eng: seeker/privacy lane |
| OPEN-ENG-11 | Remove offset paging fallback | Closed | Keyset-only paths exercised by REAL DSAR and learning-path pagination tests | None for stated scope | Eng: seeker/privacy lane |
| OPEN-ENG-12 | Signed Settings deletion browser journey; hosted migration | Open-needs-release-authorization | REAL signed browser journey passes 2/2 (run_settings_account_deletion.sh); Edge delete on REAL local Supabase; mocked component tests | Hosted Edge deploy of `delete-my-account` and a hosted run (migrations applied 2026-12-07) | Eng: seeker/privacy lane |
| OPEN-ENG-13 | Research-view expiry strings | Open-human-legal | Claude-authored strings in six locales; i18n check passes (FIXTURE). Reopened 2026-12-07: a passing check is not the approved translation workflow | Native review (OPEN-HUM-01); counted inside OPEN-HUM-01 | Eng: frontend/UX lane |
| OPEN-ENG-14 | Local full stack on this candidate | Open-engineering | Prior 23 disposable drills and 2026-12-06 Qdrant parity are supporting evidence only. Lead exact-search scoped-vs-unscoped run on 205 synthetic questions against local Qdrant exited 1: v13 had 5 hydrated/22 raw mismatches; v12 had 0/29. Noise-floor control (scope stripped from both sides) also varied: v13 3 hydrated/21 raw; v12 0/27. Run-to-run variation means filter-specific deltas remain unattributed; this is not accepted as parity. | Establish stable repeated controls and explain filter-specific deltas; rebuild persistent stack from the integrated exact candidate; rerun smoke/parity with stable Qdrant reads and verify outputs; avoid paid/hosted targets | Eng: reliability lane |
| OPEN-ENG-15 | Shared artifact storage on Railway | Open-needs-release-authorization | Read-only inspection; design only (`docs/architecture/shared-object-storage-design-2026-12-07.md`: object-store port, private S3 bucket, put-if-absent, verify-on-read; nothing built or provisioned) | Build the port, prove app-writes/worker-reads against a disposable MinIO, then provision and prove worker-to-app delivery | Eng: reliability/ops lane; Harsha |
| OPEN-ENG-16 | Hosted migration state, candidate smoke, DNS | Open-needs-release-authorization | Baseline health only | Rehearsal in an authorized environment | Eng: reliability/ops lane; Harsha |
| OPEN-ENG-17 | Worker cadence | Open-needs-release-authorization | One scheduled drain verified (read-only) | Decide cadence and verify | Eng: reliability/ops lane; Harsha |
| OPEN-ENG-18 | Rollback rehearsal, stale patch, tracing off | Open-needs-release-authorization | Read-only inspection | Rehearsal; owner-approved tracing | Eng: reliability/ops lane; Harsha |
| OPEN-ENG-19 | Governed collection cutover | Open-needs-release-authorization | Collection modes and admin replay (offline, FIXTURE); REAL versioned projection replay (3) | Hosted cutover on an approved corpus | Eng: evidence/lifecycle lane; Harsha |
| OPEN-ENG-20 | Idle withdrawal for remaining consumers | Closed | M5 code (210863587) with Vitest (FIXTURE); REAL idle editorial preview withdrawal; REAL `editorial-idle-withdrawal-live.spec.ts` passes for research excerpts, Program Plan, Workbench evidence | Physical-device suspend/wake is tracked under 26.7.9 (device testers) | Eng: editorial/media lane |
| OPEN-ENG-21 | Claude Opus independent final whole-goal review (replaces Astra, owner direction 2026-12-07) | Open-engineering | Security reviews of gateway/sandbox: PASS; see the 2026-12-07 handoff for the Opus review verdict | Final verdict on exact integrated candidate | Claude Opus |
| OPEN-ENG-22 | ADR G1 neutral-bucket widening | Closed | Fix in 301e67036; REAL multi-guru drill (neutral decoy excluded); ADR test 2 | None for stated scope | Eng: evidence/lifecycle lane |
| OPEN-ENG-23 | ADR G2 `both` scope | Closed | REAL drill: `both` without allowed teachers abstains (`ambiguous_teacher_scope`) | None for stated scope | Eng: evidence/lifecycle lane |
| OPEN-ENG-24 | ADR G3 hard-coded teacher identity | Closed | Registry-driven identity (ADR test 9); REAL drill | None for stated scope | Eng: evidence/lifecycle lane |
| OPEN-ENG-25 | ADR G4 speaker review free text | Closed | Migration and store checks (ADR test 4); REAL drill | None for stated scope | Eng: evidence/lifecycle lane |
| OPEN-ENG-26 | ADR G5 rights basis names no holder | Closed | Migration `20261206000000`; ADR test 4; REAL drill | Rights decisions themselves stay 26.1.3 (human) | Eng: evidence/lifecycle lane |
| OPEN-ENG-27 | ADR G6 scope fails open | Closed | Unscoped callers fail closed (ADR test 3); REAL drill | None for stated scope | Eng: evidence/lifecycle lane |
| OPEN-ENG-28 | ADR G7 tenant index and embedding profile | Closed | Embedding-profile guard (ADR test 6); REAL drill | None for stated scope | Eng: evidence/lifecycle lane |
| OPEN-ENG-29 | ADR G8 first-person store lacks scope | Closed | Spans carry `source_id`/`tenant_id`/`corpus_id`; frozen collections serve unscoped points to the default tenant only (REAL disposable Qdrant: same ids, same order); other collections need full scope on read and write; hydrated parents re-checked (5e9e3d98a; Sonnet review PASS) | Adjacency stays inside one parent unit, which is not separately scope-checked per sibling (low risk; parent written under one scope) | Eng: evidence/lifecycle lane |
| OPEN-ENG-30 | ADR G9 OKF `both` | Closed | OKF teacher/tenant scope, no substring match (ADR test 7); REAL drill | None for stated scope | Eng: graph/ontology lane |
| OPEN-ENG-31 | ADR G10 Memgraph corpus scope | Closed | REAL drill Memgraph raw hits scoped | None for stated scope | Eng: graph/ontology lane |
| OPEN-ENG-32 | ADR G11 OKF similarity vector check | Closed | Rank-only fusion and profile guard (ADR tests 6, 7); REAL drill | None for stated scope | Eng: graph/ontology lane |
| OPEN-ENG-33 | ADR G12 two isolation mechanisms | Closed | Legacy collection path frozen (ADR test 8); REAL drill | Retiring the legacy path is an ADR option, not required here | Eng: evidence/lifecycle lane |
| OPEN-ENG-34 | ADR G13 unattributed evidence passes harness | Closed | Harness rejects unattributed (ADR test 12); REAL drill | None for stated scope | Eng: evidence/lifecycle lane |
| OPEN-ENG-35 | ADR G14 legacy chat bypasses fence | Closed | Legacy clips without `evidence_id` pass the tenant, withdrawal and rights fence via `source_releases`; registry error and missing client in governed posture fail closed; exact-cache re-check uses the same fence (5e9e3d98a; REAL drill refusal on withdrawal/rights) | Never-registered legacy sources still serve to the default tenant, as ADR 4.5 allows | Eng: evidence/lifecycle lane |
| OPEN-ENG-36 | ADR G15 ingestion defaults to P&K | Closed | Unmatched sources `unattributed` (a594b6598); ADR test 12; REAL drill | None for stated scope | Eng: evidence/lifecycle lane |
| OPEN-ENG-37 | Role-isolated ingest worker for untrusted fetches | Open-engineering | Committed `e5057fe66` adds `ingest_untrusted` queue/role, Compose isolation and routing; lead reran disposable egress drill **56/56**. Lane reports real disposable Redis/Celery/PostgreSQL/Qdrant broker-role drill **1/1**, including leaky-worker terminal refusal and retry/duplicate checks; scheduled APScheduler playlist job-to-worker drill passed **1/1** (`infrastructure/egress-gateway/VALIDATION-2026-12-07.md`, `workstream-checkpoints/2026-12-07/egress.md`) | Prove complete task routing and internal state-service reachability with enforced network boundaries, remaining fetch paths, and hosted worker/network enforcement | Eng: egress lane |
| OPEN-ENG-38 | Five consent-settings strings untranslated | Open-needs-release-authorization | Main merge (c6a91fba6) kept main's settings panel; "Accept all", "Reject all", "Save choices", "Necessary — always on" and the analytics label are English literals because the approved sync (`npm run i18n:sync`) calls a paid model | Owner authorizes the sync, then native review (OPEN-HUM-01); counted inside OPEN-HUM-01 | Eng: frontend/UX lane; Harsha |
| OPEN-ENG-39 | Two CI-only timing relaxations | Open-engineering | `test_first_person_async_lane.py::test_c20` skips its thread-shape baseline and `test_quote_weaver.py` allows 10 ms (2 ms locally) when `GITHUB_ACTIONS=true`, added 2026-12-06 to unblock CI. 2026-12-07: replaced by deterministic tests: `test_c20` asserts with a barrier LLM that all 20 answerability and 20 scorer calls are in flight together and that sync store calls run off the loop thread; `test_match_okf_entries_is_one_vectorised_dot` asserts one vectorised `np.dot` per search. No wall clock, no `GITHUB_ACTIONS` branch; 73 passed in 3 of 3 local runs | Green CI on the head that contains them (counted under 26.9.1) | Eng: reliability/ops lane |

Closure of OPEN-ENG-22..28, 30..34, 36 is engineering-only: the ADR is still "proposed" (OPEN-HUM-06), the migration is not applied to any hosted database, and the item-to-test mapping follows the drill and test titles. Claude independent review should confirm it on the final diff.

## G. Outside-matrix human items

| ID | Requirement | Status | Evidence | Remaining proof | Owner |
|---|---|---|---|---|---|
| OPEN-HUM-01 | Native review of research-view expiry strings | Open-human-legal | Strings committed; no review | Native-speaker sign-off or corrections | Native-speaker reviewers |
| OPEN-HUM-02 | Egress design O1/O2 (outbound deny on Railway; provider traffic via gateway) | Open-human-legal | Design doc; gateway drilled locally | Owner decisions | Harsha |
| OPEN-HUM-03 | Egress allowlist confirmation | Open-human-legal | Design doc | Human confirms allowlist | Harsha; rights holder |
| OPEN-HUM-04 | Media sandbox owner limits (Chromium sandbox, cgroup numbers) | Open-human-legal | Design doc; REAL sandbox drill | Owner confirmation | Harsha |
| OPEN-HUM-05 | Who runs the nightly egress drill | Open-human-legal | Design doc | Owner/CI decision | Harsha |
| OPEN-HUM-06 | Accept or amend multi-guru ADR; name rights holders | Open-human-legal | ADR proposed; engineering landed (301e67036) | Owner acceptance | Harsha |
| OPEN-HUM-07 | Authorize hosted Railway changes | Open-needs-release-authorization | None; no hosted write | Per-change authorization | Harsha |
| OPEN-HUM-08 | Unblock push and take PR #133 out of draft | Open-needs-release-authorization | PR #133 draft; branch pushed (commits and pushes authorized) | Harsha takes PR #133 out of draft after green CI on the exact head | Harsha |

## H. Goal §5 mandated Docker journeys (coverage map; not additive to the open total)

Added 2026-12-07 from a read-only evidence audit. The Codex goal requires these ten journeys and the infrastructure checks on the local Docker stack. Each line points at existing evidence and its open rows. Nothing in this section was re-run on the current head. No single run covers journeys 1-9 on one frozen candidate with the approved corpus, so none is end-to-end accepted.

| ID | Journey / check | Evidence class | Strongest evidence | Remaining | Rows |
|---|---|---|---|---|---|
| J1 | Teaching question, evidence-backed answer | REAL local | `run_seeker_live_chat_e2e.sh` (2 passed, 2026-12-06); `run_live_outage_matrix.sh` abstain | First-person parity unstable (OPEN-ENG-14); approved corpus; hosted | 26.3.1, 26.3.7 |
| J2 | Source, attribution, citations | REAL local, partial | Signed Chromium source-player check (26.7.5); `source-navigation.spec.ts` not yet cited as evidence | Public playback; semantic entailment; 273 lineage failures | 26.7.5, 26.3.5, 26.4.7 |
| J3 | Contextual follow-ups | REAL local | `test_chat_learning_journey.py`; 26.8.5 Closed | Anonymous follow-up hint is unit-level only | 26.8.5, 26.5.4 |
| J4 | Comprehension recovery, learning state | REAL local | Seeker live chat E2E (26.5.2-26.5.4 Closed) | Re-run on final candidate; hosted Auth | 26.5.2-26.5.4 |
| J5 | Consent-controlled memory | REAL local | `run_settings_account_deletion.sh` (2/2), real-DB DSAR export, erasure restore replay, erasure race | Hosted ledger/backups, retention approval (PV6); Edge purge to backend stubbed | 26.5.5, 26.5.6 |
| J6 | Editorial project to approval | REAL local | `run_editorial_live_e2e.sh` exit 0 (2 specs, `e5057fe66`+dirty) | One undiagnosed intermittent failure at `editorial-live-worker.spec.ts:160`; approved content; real demand | 26.6.3, P6 |
| J7 | Ingest authorized source through all stores | REAL local, partial | Web/playlist/PDF broker and recovery drills; egress drill 56 passed | Versioned replay exit not captured; remaining adapters; OPEN-ENG-03/04/37 | 26.4.1, 26.4.2, 26.4.6 |
| J8 | Correction and revocation propagation | REAL local, partial | Playlist correction/withdrawal drill; TU graph scope 30/30 | Other adapters; remaining serving paths; graph expansion has no scope at its caller | 26.1.7, 26.4.4, 26.2.3 |
| J9 | Video composition, rendered artifact | REAL local | Editorial E2E FFmpeg render and download; media sandbox 20 passed | Approved corpus/provider; hosted durable storage | 26.7.1, 26.6.8 |
| J10 | Outages, restarts, retries, recovery | REAL historical; latest re-run FAILED | Outage matrix 5 passed earlier; Memgraph provider outages 3 passed | Latest outage-matrix re-run: seed exited 137 before tests; queued-trace run: Memgraph unhealthy at start. Re-run on frozen candidate with capacity | 26.3.8, 26.9.6, OPEN-ENG-17 |
| JI | Infra: migrations, Redis/queue, Qdrant, Memgraph, workers, outbox, restarts | REAL local | 201 migrations on throwaway Supabase; Celery/Redis queued-trace drills; release-corpus promote/rollback; four-store restore | Real `/api/chat` queue path never run; `test_cross_store_reconcile_disposable.py` has no recorded result; hosted migration history (OPEN-ENG-16); hosted worker queues (OPEN-ENG-17) | 26.3.9, 26.1.9, 26.9.8 |

## I. Code audit of open rows (2026-12-07; coverage map, no status changed)

Three read-only Claude Sonnet auditors checked every non-Closed row in sections B, E and F against the code at HEAD `0ae8f0d3c`. They read code and confirmed tests exist; they did not run tests, so no row is promoted. Result: **0 rows provably closable from code alone.** Most rows wait on human, legal, hosted or real-data evidence. The concrete code gaps found are listed below; they are new engineering work, not regressions.

| Row | Finding (class) | Evidence |
|---|---|---|
| 26.2.3 | CODE-GAP: teaching-unit graph expansion is called without tenant/corpus scope, so it always takes the `missing_scope` branch and returns nothing (fails closed, contributes nothing). `expand_query_concepts` takes no scope at all. | `backend/services/first_person_pipeline.py:3333,3452-3459`; `backend/services/first_person_graph_expansion.py:136,187-215` |
| 26.1.2 / OPEN-ENG-29 | CODE-GAP: canonical first-person adapter is built and tested but has no runtime caller. | `backend/services/first_person_canonical_adapter.py:116,217`; `backend/tests/test_first_person_canonical_adapter.py:161` |
| 26.1.9 | CODE-GAP: teaching-unit graph projection stores no word/time offsets. OKF compile code has none either (`compiled.json` content not checked). | `backend/scripts/ops/build_teaching_unit_graph.py` |
| 26.3.6 | CODE-GAP (small): `/api/teachings` carries no epistemic label; `chat.py:1813` hardcodes `verbatim_evidence`. | `backend/app/api/teachings.py`; `backend/app/api/chat.py:1813` |
| 26.1.7 | UNVERIFIED: withdrawal guards exist on teachings, search and bridge; other serving paths were not enumerated. | `backend/app/api/teachings.py:340`; `backend/app/api/search_routes.py:92`; `backend/app/pipeline/stages/first_person_bridge.py:2182` |
| 26.4.1 / 26.4.4 | MIXED: video, social, web-scraper, audio, re-ingest and book adapters do not join the canonical lifecycle; under canonical flags their routes refuse with 503. | `backend/app/api/ingest.py:850,1255`; `backend/ingest/book_ingest.py:229` |
| 26.4.5 | CODE-GAP: those adapters write nothing to the rejection ledger, and existing ledger writes log rather than raise on failure. | `backend/ingest/pipeline.py:129-132`; `backend/ingest/quality_gate.py:915-920` |
| 26.4.7 | CODE-GAP: `duration_ms` is set only by `ingest_corpus_gaps_v13.py:309`; v9 builder and canonical builders never set it (matches the 280 empty lineage rows). | `backend/scripts/ops/build_fp_context_from_v9.py`; `backend/services/first_person_canonical_adapter.py` |
| 26.4.3 | MIXED: ASR comparison tool exists with no test; no WER/alignment-error scoring against gold labels. | `backend/scripts/ops/compare_asr_models.py` |
| PV3 | CODE-GAP: data inventory is per store, not per field (telemetry, traces, logs). | `docs/operations/memory-plane-inventory.json` |
| PV4 | MIXED: Second Brain export is fail-closed; `snapshot_consistent` is always `False`; coverage of every personal-data plane not shown. | `backend/services/second_brain/second_brain_service.py:735-770` |
| PV6 | UNVERIFIED: inventory marks scheduled cleanup `destructive: true`, the row says cleanup is disabled. | `docs/operations/memory-plane-inventory.json` |
| OPEN-ENG-04 | Row text stale: HTML parser isolation is implemented (child process, `-I`, timeout, RLIMIT) and tested. Production sandbox config and an integrated route proof remain (hosted). | `backend/ingestion/html_extract_isolated.py`; `backend/tests/test_html_extract_isolated_20261206.py:40-68` |
| OPEN-ENG-03 | MIXED: read-only orphan inventory done and tested; destructive collector needs a registration fence that does not exist. | `backend/ingest/pdf_reconciliation.py:1-30`; `backend/tests/test_pdf_reconciliation.py` |
| OPEN-ENG-37 | CODE-GAP: only `orchestrate_ingestion` and `ingest_playlist` route to `ingest_untrusted`; `ingest_first_person_video_task`, `ingest_book_task`, `ingest_url_task` and the contextual re-ingest task have no route. Railway worker queues omit `editorial` and `ingest_untrusted`, and no isolated worker is defined there. | `backend/celery_config.py:154-190`; `backend/tasks/web_ingest_tasks.py:55`; `.railway/railway.ts:237` |
| 26.9.3 | MIXED: spans on outbox, media and evidence retrieval are done and tested; no span on chat retrieval (`rag/nodes/retrieval.py`). | `backend/app/workflow_telemetry.py:111`; `backend/tests/test_observability_coverage_20261204.py` |
| 26.9.4 | Code done (SLO histogram wired, tested); remainder is measurement on a real stack. | `backend/app/metrics.py:79,124`; `backend/tests/test_slo_observed.py` |
| X1 | Export done and tested; erasure of `learning_path_progress` has no unit test. | `supabase/functions/delete-my-account/handler.test.ts` |
| X2 | CODE-GAP: no facilitator follow-up code; durable retry not traced. | `backend/app/api/organization_workspace.py:569-605` |
| X4 | Code done for shared collections; admin-role lookup only exercised via a scripted RPC fixture. | `backend/tests/test_research_workspace_api.py:59-91` |
| 26.7.2, 26.8.7, OPEN-ENG-15 | UNVERIFIED: possible code work (pacing, gate-bypass audit, storage port), not read. | — |

All other open rows are non-code: signatures, approved corpus or labels, native/clinical review, hosted deploy, or real-data measurement.

## J. Code-gap fixes after the section I audit (2026-12-07; FIXTURE plus noted disposable runs; no status promoted)

Every code gap listed in section I, plus four found by a follow-up audit of the rows section I left unverified, has a code change with tests in the working tree. The rows stay open: each still needs the non-code evidence its "Remaining proof" names (hosted, approved corpus, human review or real-data measurement). Statuses change only with non-fixture evidence.

| Row | Change | Evidence |
|---|---|---|
| 26.2.3 | Both graph walks (`expand_teaching_units`, `expand_query_concepts`) now receive the request's tenant/corpus (`_graph_scope`); a missing scope skips the walk (fail closed). `rag/kg_expansion.py` excludes other-corpus edges when a corpus is given. | `tests/test_fp_graph_scope_and_canonical_wiring_20261207.py`; disposable Memgraph `run_tu_graph_scope_disposable.sh` 30 passed |
| OPEN-ENG-29 | Canonical first-person adapter wired into serving behind default-off `first_person_canonical_adapter_enabled`. On: served spans carry the registry `source_id`; missing row, inactive evidence or text drift abstains. Off: unchanged. | `tests/test_fp_canonical_adapter_e2e_20261207.py` (through `FirstPersonPipeline.execute`) |
| 26.1.9 | Teaching-unit graph projection carries `start_ms`/`end_ms`/`word_*`/`char_*` when the span has them; absent stays null. | `tests/test_teaching_unit_graph_builder.py::TestOffsetProjection` |
| 26.4.7 | v9 builder and canonical adapter copy `duration_ms` only from a real source recording length (never derived from `end_ms`). Open: `ingest_corpus_gaps_v13.py:309` still writes clip length into `duration_ms`. | `tests/test_fp_context_builder_from_v9.py`, `tests/test_first_person_canonical_adapter.py` |
| 26.3.6 | `/api/teachings` tips carry `epistemic_category` (`paraphrase`; no per-span hash). `chat.py:1813` verified correct and commented. | `tests/test_teachings_epistemic_and_retrieval_span_20261207.py` |
| 26.9.3 | `chat.retrieve` workflow span around Qdrant hybrid retrieval; no query text in attributes. | same file |
| X1 | Erasure of `learning_path_progress` unit-tested. | `supabase/functions/delete-my-account/handler.test.ts` (deno, 11 passed) |
| 26.4.5 | Video, social, web, audio, contextual re-ingest and book adapters record rejections in the existing ledger. A failed ledger write now raises `RejectionLedgerPersistenceError` (the indexer used to log and continue); the rejected item is never accepted. | `tests/test_gate_rejection_ledger.py` |
| PV3 | Field-level telemetry/trace/log inventory with a drift test over sink payloads, span attributes and safety-event fields. Open: `chat_sessions`, `telemetry_events`, `ingestion_runs` have no retention plane (`unscheduled`). | `docs/operations/telemetry-field-inventory.json`, `tests/test_telemetry_field_inventory.py` |
| OPEN-ENG-37 | `ingest_first_person_video_task` and `ingest_url_task` route to `ingest_untrusted`; both dispatch routes refuse with 503 unless a worker consumes that queue. Railway worker now drains `editorial`; `ingest_untrusted` stays off Railway by design (no egress denial there). | `tests/test_worker_queue_config.py`, `tests/test_untrusted_ingest_role.py` |
| OPEN-ENG-03 | Durable, generation-based orphan deletion fence: uploader lease before publish, non-expiring claim, identity and hash re-check before unlink, crash recovery, terminal tombstone reopened only by a newer lease. Deletion stays disabled unless explicitly enabled and fence version 3 is present. Deploy order: migration before uploader. | `tests/test_pdf_reconciliation*.py`; disposable Postgres+PostgREST `run_pdf_source_registration_disposable.sh` 2 passed |
| OPEN-ENG-15 | `services/object_store.py` port (local default, S3-compatible) with tenant-prefixed, hash-verified keys; PDF intake writes through it. Open: boto3 is not in requirements (needs owner approval); MinIO disposable test not run (image pull refused); editorial media not wired. | `tests/test_object_store_20261207.py` |
| X2 | Facilitator follow-ups (org/project scoped, read/write scopes, 200 cap) plus migration with RLS. Durable retry confirmed for media render. Open: learner view, erasure of follow-up rows, real-Postgres drill. | `tests/test_facilitator_followups.py` |
| 26.1.7 | Withdrawal checks added to `/api/ritual/today` (skips withdrawn quotes, falls back to a practice prompt), local-review query (abstains), saved answers and notebook items (quote blanked, marked withdrawn). `corpus_takedown` wrote to a non-existent column inside `except: pass`; it now marks `message_citations` and reports failures. Open: KG subgraph needs per-source provenance; ritual quotes lack `evidence_id`, so governed posture serves only practice prompts. | `tests/test_withdrawal_ritual_local_review_26_1_7.py`, `tests/test_withdrawal_saved_notebook_takedown_26_1_7.py` |
| 26.7.2 | Reviewer-authored objectives and pacing required at approval and echoed in compiled paths; new nullable columns. | `tests/test_learning_paths*.py` |
| 26.8.7 | `atomic_alias_swap` requires a verified promotion packet (mechanical pass, intact inputs, matching collection fingerprint); `reindex_corpus.py` called a non-existent `swap_alias` and now uses it with `--packet`. Default-off startup check (`first_person_require_promotion_packet`, name-only at boot). AST guard against alias writes outside `qdrant_aliases.py`. Packets built earlier must be rebuilt. | `tests/test_promotion_packet_gate.py`, `tests/test_qdrant_aliases.py` |

Migrations added (not applied to any hosted database): `20261207120000_pdf_orphan_deletion_fence.sql`, `20261207143000_facilitator_followups.sql`, `20261207150000_learning_path_objectives_pacing.sql`.

## K. Astra-finding fixes, Claude lanes (2026-12-08; disposable runs noted; no status promoted)

Claude Code lanes on the uncommitted tree over `b7fe631ab`, reviewed by Claude Opus (BLOCK then PASS; not an Astra or Sol review). Findings 1, 2, 4 and 5 are a separate writer's lane and are not covered here. Checkpoints: `docs/engineering/workstream-checkpoints/2026-12-07/claude-lane-{3,6,7,8a,8b,8c}.md`.

| Finding / row | Change | Evidence |
|---|---|---|
| Astra 3 (promotion) | Rollback without a packet only to the ledger's immediate predecessor with matching fingerprint and unmoved alias; otherwise the promotion packet is required | `tests/test_promotion_packet_gate.py`, `tests/test_qdrant_aliases.py` (35 passed); real Qdrant v1.20.0 `tests/integration/test_alias_rollback_disposable.py` (1 passed). Ledger moved to a table in section L |
| Astra 6 (takedown) | Collections from aliases and registry; paged reads; readback per write; frozen legacy collections matched by default scope, foreign scope refused or skipped; unknown-scope citations withdrawn; success only with a persisted receipt | 19 unit passed; disposable Qdrant+Redis+Postgres runner passed (530 citation rows, 1,061 and 300 scope-less points). Receipt moved to a table in section L |
| Astra 7 (enqueue/supersede) | New unapplied migration `20261207180000`: locked, idempotent `enqueue_evidence_delivery_successor`; refuses withdrawn or unlicensed releases; link table SELECT/INSERT only | Disposable Postgres+PostgREST+Memgraph replay 6 of 6 (four concurrent callers give one successor; two claimers never share a lease) |
| 26.4.5 | Rejection ledger in video, audio, re-ingest and pipeline artifact gates; write failure raises | `tests/test_gate_rejection_ledger.py` (mocked) |
| 26.4.7 | `duration_ms` from the source recording or null, never clip length (both corpus-gap scripts) | `tests/test_ingest_corpus_gaps_v13_payload.py` |
| OPEN-ENG-37 | Contextual re-ingest and image-URL ingest on `ingest_untrusted`; census test fails on any unrouted fetching task. Railway has no such worker, so these routes return 503 there | `tests/test_ingest_dispatch_lane_8a.py`, `tests/test_worker_queue_config.py` |
| Bulk dispatch | `watch?v=X&list=Y` is one video; only `/playlist?list=` fans out | `tests/test_ingest_dispatch_lane_8a.py`, `tests/test_bulk_ingest_stale_checkpoint.py` |
| 26.3.6 | `/api/teachings` items carry `directness: related_not_direct`, `is_direct_answer: false` | `tests/test_teachings_epistemic_and_retrieval_span_20261207.py` |
| X1 / X2 | Follow-ups erased on project, org (new unapplied migration `20261207182000`) and account deletion, not on memory erasure; learning-path progress already erased | Real-Postgres drill passed; Deno handler 13 passed |
| 26.2.3 / 26.1.9 | Every graph walk checks tenant, corpus, rights and review on every node and edge; teaching-unit and OKF offsets match canonical spans | Disposable Memgraph 41 passed. Builder scope gap closed in section L |
| OPEN-ENG-04 | Row text corrected: HTML isolation exists and is tested | Row above |

## L. Remaining Astra findings and owner decisions (2026-12-08; no status promoted)

Owner said on 2026-12-08: apply `20261207180000` and `20261207182000` to production, finish the other writer's findings 1, 2, 4 and 5, make TU topic and concept nodes per tenant, and move the alias ledger and takedown receipt into one table. Reviewed by Claude Opus (not Astra or Sol).

| Finding / decision | Change | Evidence |
|---|---|---|
| Prod migrations | `20261207180000` (successor enqueue) and `20261207182000` (follow-up org cascade) applied to Supabase `ozmjeuqbholoxypfxixb` via MCP | Post-apply read: FK `ON DELETE CASCADE`; function and link table grants `service_role` only |
| Astra 1, 2, 4 | Scope to final delivery, cache bypass with the canonical adapter on, breathing recheck after the output rail (other writer's code, finished and tested here) | 16 Codex-area test files: 406 passed, 2 skipped (8 failing fakes updated to the new scope arguments; no code defect found) |
| Astra 5 (PDF fence) | The in-place edit of applied migration `20261207120000` was reverted; the change is the new forward migration `20261208070000_pdf_orphan_fence_v4.sql` (permanent watermarks, SECURITY DEFINER RPCs, no direct DML for `service_role`). Not applied to production | Disposable Postgres+PostgREST: 6 passed plus the SQL role probe, on HEAD `120000` followed by v4 |
| Decision 1 (TU scope) | Builder requires `--tenant-id` and `--corpus-id`; every TU node and edge carries tenant, corpus and rights; topic, concept, guru, video and unit identity is per (tenant, corpus); a payload naming another scope is rejected | `tests/test_teaching_unit_graph_builder.py` 28 passed; disposable Memgraph 33 passed, including the real builder run for two tenants sharing a topic name |
| Graph bugs found by the drill | `rag/nodes/tools.py` read child properties from a Bolt relationship stub (always empty); `rag/retrieval/federated_engine.py` passed `query=` into `Session.run` (always empty) | Same Memgraph run |
| Review fixes (Opus BLOCK then fixed) | Stream, queued-job, orchestrator, engine and graph-stage final evidence checks now carry the user's corpus claim (the re-entered scope had reset to the default corpus); the resolver call passes scope directly instead of probing test-mock signatures; alias swap reads the ledger before moving the alias; one-off `import_legacy_ledger_file` copies the old file ledger; TU tenant lowercased | `tests/test_fp_scope_and_breath_race_20261207.py` 6 passed; resolver-related files 329 passed; drills rerun (8 and 33 passed) |
| Decision 2 (durable ledger) | New table `governance_audit_ledger` (migration `20261208080000`, append-only, `service_role` SELECT/INSERT); alias ledger and takedown receipt write there by default with readback; a local file only when a path is passed. Not applied to production | Unit 55 passed; disposable Postgres+PostgREST 2 passed (append, readback, UPDATE/DELETE denied, a fresh manager sees the predecessor) |

## Counts

| Status | Rows |
|---|---:|
| Closed | 45 |
| Open-engineering | 74 |
| Open-human-legal | 19 |
| Open-needs-release-authorization | 12 |
| **Total rows** | **150** |

Breakdown of Closed (45): 23 §26 rows (26.1.1, 1.6, 1.8, 2.5, 3.2, 3.4, 5.1, 5.2, 5.3, 5.4, 5.7, 6.1, 6.2, 6.4, 6.5, 6.6, 6.7, 7.3, 7.4, 7.6, 8.5, 9.2, 9.7) and 22 outside-matrix engineering items (OPEN-ENG-06, 07, 08, 09, 10, 11, 20, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36).

Per section: phases 10 Open-engineering; §26 23 Closed / 41 Open-engineering / 1 Open-needs-release-authorization (26.9.8) / 8 Open-human-legal; §27 5 Open-engineering / 1 Open-human-legal; expansions 4 Open-engineering; privacy 7 Open-engineering / 3 Open-human-legal; OPEN-ENG 22 Closed / 7 Open-engineering / 9 Open-needs-release-authorization / 1 Open-human-legal (OPEN-ENG-13); OPEN-HUM 6 Open-human-legal / 2 Open-needs-release-authorization.

## Reconciliation to the deduplicated open total

The earlier total was 82 (2026-12-05). Thirteen standalone, counted engineering items closed on 2026-12-06 (OPEN-ENG-22..28, 30..34, 36), then OPEN-ENG-29 and OPEN-ENG-35 (5e9e3d98a), so the total was 67 (53 engineering, 14 human/legal). On 2026-12-07 OPEN-ENG-37 (role-isolated ingest worker, found by the goal re-audit) was added as a standalone engineering item, so the total became 68; the Opus review then reopened 26.8.6 (a §26 row, counted), so the total is now **69 (55 engineering, 14 human/legal)**. OPEN-ENG-13 reopened and OPEN-ENG-38 is new, but both are counted inside OPEN-HUM-01; OPEN-ENG-39 is counted inside 26.9.1. OPEN-ENG-07 and OPEN-ENG-20 also closed, but they were sub-items, so the total does not move for them. Rows open in this table: 150 - 45 = 105. The 36-row difference to 69 is items counted once inside another row:

| Not counted separately | Rows |
|---|---:|
| Ten phase rows (coverage map) | 10 |
| S27.2-S27.6 (S27 counts as one) | 5 |
| Overlapping privacy controls PV4, PV5, PV8, PV10 | 4 |
| Open engineering sub-items (OPEN-ENG-01, 03, 05, 12, 15, 16, 17, 18, 19) | 9 |
| Open human sub-items (OPEN-HUM-01, 02, 03, 05, 07) | 5 |
| Sub-items added 2026-12-07 (OPEN-ENG-13, 38 inside OPEN-HUM-01; OPEN-ENG-39 inside 26.9.1) | 3 |
| **Total** | **36** |

105 - 36 = 69. The 69 = 42 §26 Partial + 8 §26 External + 1 S27 + 4 expansions + 6 non-overlapping privacy controls (PV2, PV3, PV9; PV1, PV6, PV7) + 5 standalone engineering (OPEN-ENG-02, 04, 14, 21, 37) + 3 standalone human (OPEN-HUM-04, 06, 08). Status-class labels differ from the audit's gate labels: 26.9.8 is Partial in the audit and Open-needs-release-authorization here, and OPEN-ENG-02, OPEN-HUM-07 and OPEN-HUM-08 are re-labelled the same way; none of this changes the open total. No §26 row was promoted; 26.8.6 was demoted, so §26 is 23 Verified / 42 Partial / 8 External (23 / 46 / 8 across 77).

## Every open row with owner

**§26 Open-engineering (41):** 26.1.2, 26.1.5, 26.1.7, 26.1.9, 26.1.10, 26.2.1, 26.2.2, 26.2.3, 26.2.6, 26.2.7, 26.3.1, 26.3.3, 26.3.5, 26.3.6, 26.3.7, 26.3.8, 26.3.9, 26.4.1, 26.4.2, 26.4.3, 26.4.4, 26.4.5, 26.4.6, 26.4.7, 26.5.5, 26.5.6, 26.6.3, 26.6.8, 26.7.1, 26.7.2, 26.7.5, 26.7.7, 26.8.2, 26.8.3, 26.8.6, 26.8.7, 26.9.1, 26.9.3, 26.9.4, 26.9.5, 26.9.6. Owners are the lane named in each row above (Eng: evidence/lifecycle, graph/ontology, runtime, ingestion, seeker/privacy, editorial/media, frontend/UX, eval/safety, reliability/ops); sign-off by Harsha or the named reviewer where the row says so.

**§26 Open-needs-release-authorization (1):** 26.9.8 (Eng: reliability/ops lane; Harsha authorizes).

**§26 Open-human-legal (8):** 26.1.3 (Harsha; rights holder), 26.1.4 (independent speaker-attribution reviewers), 26.2.4 (Harsha; rights holder; speaker reviewers), 26.7.8 (native-speaker reviewers), 26.7.9 (physical-device testers), 26.8.1 (independent gold-set reviewers), 26.8.4 (clinician reviewers), 26.9.9 (Harsha, rights holder, clinicians, native-speaker reviewers, device testers).

**§27:** S27.1-S27.5 Open-engineering (Claude integration lead; Claude independent review for S27.3 and S27.5); S27.6 Open-human-legal (Harsha).

**Expansions:** X1 (Eng: seeker/privacy lane; curriculum reviewers), X2 (Eng: editorial/media lane; Harsha), X3 (Eng: editorial/media lane), X4 (Eng: seeker/privacy lane; Harsha).

**Privacy:** PV1 (Harsha; qualified privacy/legal reviewer), PV2, PV3, PV4, PV5, PV8 (Eng: seeker/privacy lane with graph and reliability lanes where named), PV6 (Harsha; legal reviewer), PV7 (Harsha; legal reviewer), PV9 (Eng: frontend/UX lane; legal and native-speaker reviewers), PV10 (Harsha on-call; Eng: reliability/ops lane).

**Outside-matrix engineering, Open-engineering (7):** OPEN-ENG-03, 04, 05, 14, 37, 39 (their lanes as named above), OPEN-ENG-21 (Claude Opus independent review).

**Outside-matrix engineering, Open-needs-release-authorization (9):** OPEN-ENG-01, 02, 12, 15, 16, 17, 18, 19, 38 (Eng lanes; Harsha approved hosted work 2026-12-06, execution waits on target confirmation).

**Outside-matrix human (8):** OPEN-HUM-01 (native-speaker reviewers; includes OPEN-ENG-13 and OPEN-ENG-38), 02, 03, 04, 05, 06 (Harsha; rights holder for 03), 07 and 08 (Harsha, release authorization).

Phases P0-P9 are Open-engineering coverage rows owned by the Claude integration lead.

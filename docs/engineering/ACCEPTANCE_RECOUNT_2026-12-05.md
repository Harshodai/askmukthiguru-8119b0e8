# Acceptance recount, 2026-12-05

**Current state (2026-12-06, HEAD `210863587` plus uncommitted reviewed fixes):** this file mirrors the audit matrix and was refreshed in place on 2026-12-06. **No §26 row was promoted or demoted**: 24 Verified / 41 Partial / 8 External across 73 (24 / 45 / 8 across 77 with the four expansions). Today's REAL disposable drills (all 23 `run_*.sh` pass) and the Edge runs on a REAL local Supabase strengthen Partial rows but each keeps a hosted, approved-corpus or human remainder; see the audit "Current state (2026-12-06)" and `GOAL_CLOSURE_TABLE_2026-12-06.md` (147 rows, one status class per ID). The deduplicated open total is now **69** (was 82): 13 standalone ADR engineering items closed. The rest of this file keeps the 2026-12-05 table text with Dec 6 notes added to the affected rows.

Sources: `docs/engineering/GOAL_ACCEPTANCE_AUDIT_2026-11-28.md` (§26 matrix, four expansions, §27 mapping, GDPR/DPDP overlay) and `docs/engineering/IMPLEMENTATION_MASTER_REGISTER.md` (partial/external ID lists, checkpoints, lane notes). Statuses are copied as recorded. Evidence and remaining-scope text is shortened. Owners were assigned in the 2026-12-05 pass (engineering lanes run on Claude Sonnet; independent review is Claude Opus; human owners are named).

Status key: Verified, Partial (pending engineering), External (human, legal or approved-data gate). Labels in the register such as "Human gate" or "Partial plus open engineering" are mapped to these three classes and noted in the conflicts section.

## Group 1: §26.1 Canonical evidence and source governance

| ID | Short requirement | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate |
|---|---|---|---|---|---|---|---|---|
| 26.1.1 | Canonical evidence durably persisted | Verified | Rows persisted and joined across disposable PostgreSQL and PostgREST | None recorded | Eng: evidence/lifecycle lane | disposable (local real services) | none | ENG |
| 26.1.2 | Source identity and versioning consistent | Partial | Lifecycle and audited serving carry source IDs and versions; parity test across 12 serving callers | Prove every legacy and new caller on reconciled revision; first-person spans lack canonical source_id mapping (Dec 6: span teacher_id now persisted, REAL multi-guru drill passes; still Partial) | Eng: evidence/lifecycle lane | disposable + mock-fixture | reconciled revision; OPEN-ENG-29 (G8) first-person span source_id | ENG |
| 26.1.3 | Rights decisions from authoritative governance | External | Rights register and release gate exist; ordinary intake stays pending/unverified | Owner rights dispositions and reviewed authority contract unsigned; service_role can set licensed with any nonempty rights_basis_ref (Dec 6: ADR G5 rights-consistency check in migration 20261206000000, REAL multi-guru drill; owner dispositions still unsigned) | Harsha (owner); rights holder | mock-fixture | Harsha (owner) rights dispositions; OPEN-ENG-26 (G5) | HUM |
| 26.1.4 | Speaker-verification provenance independently auditable | External | Span-level reviewed attribution exercised with fixtures | Independently auditable production evidence unsigned | independent speaker-attribution reviewers (appointed by Harsha) | mock-fixture | independent speaker-attribution reviewers; OPEN-ENG-24/25/36 (G3/G4/G15) | HUM |
| 26.1.5 | Exact quotations reconstructable from authoritative source | Partial | Canonical text, audio spans, captions matched synthetic coordinates | Validate actual source material and speaker labels | Eng: evidence/lifecycle lane; rights holder for source access | mock-fixture | approved source material and speaker labels | ENG then HUM sign-off |
| 26.1.6 | Corrections preserve evidence and version history | Verified | Correction created new version; two-process replay kept v1 unchanged | None recorded | Eng: evidence/lifecycle lane | disposable (local real services) | none | ENG |
| 26.1.7 | Withdrawal propagates to all relevant stores | Partial | SQL, Qdrant, Memgraph, OKF, chat cache/queue, media denials have fixture evidence | Remaining serving paths and deployed rollout proven together | Eng: evidence/lifecycle lane | disposable (local real services) | hosted rollout; OPEN-ENG-19 | ENG |
| 26.1.8 | Outbox delivery durable, idempotent, restart-safe | Verified | Leases, replay, crash retry, stale-ack fencing on disposable data; fresh process drained outbox | None recorded | Eng: evidence/lifecycle lane | disposable (local real services) | none | ENG |
| 26.1.9 | Reconciliation detects cross-store drift | Partial | Fixture projections checked; two-process replay checks IDs, version, checksum across three projections | Approved-corpus reconciliation; character-offset parity across projections | Eng: evidence/lifecycle lane | disposable (local real services) | approved corpus; OPEN-ENG-19 | ENG then HUM sign-off |
| 26.1.10 | Corpus releases fingerprinted, validated, reversible | Partial | Scoped fingerprints and source rollback drill exist | Validated release and rollback for approved governed corpus | Eng: evidence/lifecycle lane; Harsha (owner) approves corpus | disposable (local real services) | approved governed corpus; OPEN-ENG-19; owner approval of corpus | ENG then HUM sign-off |

## Group 2: §26.2 Knowledge graph and ontology

| ID | Short requirement | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate |
|---|---|---|---|---|---|---|---|---|
| 26.2.1 | Useful concept and topic relationships with provenance | Partial | Approved concept links passed locally | Coverage in representative approved teaching units | Eng: graph/ontology lane; Harsha (owner) | disposable (local real services) | approved teaching units (rights/speaker certified) | ENG then HUM sign-off |
| 26.2.2 | Canonical concepts and multilingual aliases consistent | Partial | Alias inventory, normalization, unanimous-approval and conflict tests; runtime image resolved synthetic alias | Real locale packet unsigned; native-speaker validation; full candidate runtime check | Eng: graph/ontology lane; native-speaker reviewers | mock-fixture | native-speaker packet decisions; candidate runtime check | ENG then HUM sign-off |
| 26.2.3 | Graph traversal bounded, tenant-safe, rights-aware | Partial | Governed fixture query paths enforce tenant, eligibility, bounded traversal | Every production discovery path on exact commit | Eng: graph/ontology lane | disposable (local real services) | OPEN-ENG-07 (offline test only); OPEN-ENG-28/31/33 (G7/G10/G12) closed 2026-12-06 on REAL multi-guru drill | ENG |
| 26.2.4 | Cross-video and book-to-video discovery on real approved data | External | Specification requires real approved data | Rights- and speaker-certified cases unavailable | Harsha (owner); rights holder; speaker reviewers | mock-fixture | rights- and speaker-certified real data (none available) | HUM |
| 26.2.5 | Unverified graph relationships cannot be authoritative | Verified | Graph returns identifiers; canonical rules reject unverified or withdrawn records | None recorded | Eng: graph/ontology lane | mock-fixture | none | ENG |
| 26.2.6 | OKF has functional reviewed publishing lifecycle | Partial | Reviewed projection, correction, withdrawal worked locally | Scoped publishing lifecycle with approved content and deployment roles | Eng: graph/ontology lane; Harsha (owner) deployment roles | disposable (local real services) | approved content; deployment roles; OPEN-ENG-30/32 (G9/G11) closed 2026-12-06 | ENG then HUM sign-off |
| 26.2.7 | Graph contribution measured against vector-only | Partial | One-query synthetic ablation on disposable stores | Contribution on held-out approved corpus | Eng: graph/ontology lane; Eng: eval/safety lane | disposable (local real services) | held-out approved corpus (26.8.1 gold labels) | ENG then HUM sign-off |

## Group 3: §26.3 Unified AI runtime and harness

| ID | Short requirement | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate |
|---|---|---|---|---|---|---|---|---|
| 26.3.1 | Normal chat uses authoritative evidence contract | Partial | Signed local chat and governed retrieval pass; withdrawal rechecked at response boundaries | First-person and legacy parity against current main and deployed config; real-DB parity run | Eng: runtime/harness lane | disposable + mock-fixture | OPEN-ENG-29/35 (G8/G14, still open: frozen to default tenant, not scoped); deployed config; real-DB parity run | ENG |
| 26.3.2 | Editorial research uses same evidence rules | Verified | Live editorial Auth and server-side quote resolution on disposable browser-to-worker route | None recorded | Eng: runtime/harness lane | disposable (local real services) | none | ENG |
| 26.3.3 | Retrieval planning semantic and source-aware | Partial | Semantic planner and source/teacher filters wired | Held-out compound, multilingual, source-aware measurement | Eng: runtime/harness lane | mock-fixture | held-out labelled set (26.8.1) | ENG then HUM sign-off |
| 26.3.4 | Multiple evidence stores fused and deduplicated | Verified | Qdrant, Memgraph, OKF fixture resolves canonical IDs; replay and stale removal | Multi-source relevance is a separate open gate (not part of the verified scope) | Eng: runtime/harness lane | disposable (local real services) | none for stated scope; multi-source relevance is a separate open gate (26.8.2) | ENG |
| 26.3.5 | Claims and citations verified against trusted evidence | Partial | Exact quotes, attribution, citation freshness, stale rejection suites | Semantic entailment; independent source support; release-wide checks | Eng: runtime/harness lane | mock-fixture | semantic-entailment evaluation (26.8.3 labels) | ENG |
| 26.3.6 | Interpretation, synthesis, application epistemically distinct | Partial | Epistemic types and editorial mapping; "Related, not a direct answer" label survives the wire | Support labels and disclosures across runtime and consumers; no first-class epistemic category in seeker chat | Eng: runtime/harness lane | mock-fixture | consumer wiring across runtime | ENG |
| 26.3.7 | Missing evidence yields uncertainty or abstention | Partial | Stale and missing-evidence fixtures abstain | Release-scale answerable vs unanswerable and multilingual calibration | Eng: runtime/harness lane; native-speaker reviewers | mock-fixture | 26.8.1 gold set; multilingual labels | ENG then HUM sign-off |
| 26.3.8 | Store failures produce measurable, honest degradation | Partial | Lane error handling, bounded timeouts; 36-cell fault matrix; five-case disposable chat outage drill | Cross-service failure scenarios on reconciled candidate; provider diversity; sustained recovery (Dec 6: REAL outage matrix and Memgraph provider outage drills pass) | Eng: reliability/ops lane | disposable (local real services) | reconciled candidate; hosted/provider diversity | ENG |
| 26.3.9 | Runtime observable, bounded, replayable | Partial | Traces, budgets, queue controls; outbox and media spans; API-to-worker trace propagation | Live end-to-end correlation at a collector; deterministic ranking replay; candidate load | Eng: reliability/ops lane | disposable + mock-fixture | collector receipt; candidate load | ENG |

## Group 4: §26.4 Unified ingestion and data engineering

| ID | Short requirement | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate |
|---|---|---|---|---|---|---|---|---|
| 26.4.1 | Supported source formats use common lifecycle | Partial | Document and opted-in timed video/playlist use canonical lifecycle; playlist via real Redis broker and Celery into PostgreSQL and Qdrant | Remaining adapters, scheduler and CLI scopes; website fetching deliberately refused pending egress (Dec 6: gateway wired in 365a76520, REAL egress drill 46 passed / 1 skipped for D10; governed PDF upload behind a default-off flag 6076da205; production egress deploy and D10 open) | Eng: ingestion lane | disposable (local real services) | OPEN-ENG-01/03/05 (open); OPEN-HUM-02/03/05 | ENG |
| 26.4.2 | Durable checkpoints and idempotent retry | Partial | Source retry and projection fencing passed in isolation | Durable checkpoints across complete ingestion catalog | Eng: ingestion lane | disposable (local real services) | full ingestion catalog | ENG |
| 26.4.3 | ASR, alignment, segmentation measured quality | Partial | Timed-cue alignment and media offsets fixture tests; rejected-cue coordinates persisted | Representative ASR, alignment, segmentation measurements | Eng: ingestion lane; gold labels from reviewers | mock-fixture | representative ASR data; OPEN-ENG-02 media decoder | ENG then HUM sign-off |
| 26.4.4 | Corrections and source updates propagate | Partial | Corrected timed cues replace old projection; withdrawal tombstones both revisions | Activated website projections and other source adapters | Eng: ingestion lane | disposable (local real services) | other source adapters; OPEN-ENG-01 | ENG |
| 26.4.5 | Partial ingestion cannot silently succeed | Partial | Malformed and missing-tenant paths fail; durable rejection ledger at eight gate call sites; partial reporting across several adapters | Partial-success reporting for all batch adapters | Eng: ingestion lane | disposable (local real services) | all batch adapters | ENG |
| 26.4.6 | Resume safely after worker failure | Partial | Lease replay, rendering recovery; playlist retry via Redis broker; Qdrant projection retry after stop and restart | Sustained cross-store delivery; hosted worker | Eng: ingestion lane | disposable (local real services) | hosted worker; OPEN-ENG-17 | ENG |
| 26.4.7 | Source lineage reconstructable to served evidence | Partial | Test registry, outbox, citations and media manifest link synthetic originals to records | Lineage audit for the release corpus | Eng: ingestion lane | mock-fixture | release corpus | ENG then HUM sign-off |

## Group 5: §26.5 Seeker Second Brain and learning

| ID | Short requirement | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate |
|---|---|---|---|---|---|---|---|---|
| 26.5.1 | Personal memory consent-controlled | Verified | Consent receipt, revoke, export, erasure on isolated PostgreSQL/PostgREST | None recorded | Eng: seeker/privacy lane | disposable (local real services) | none | ENG |
| 26.5.2 | Comprehension recovery connected to chat | Verified | Chromium with local Auth and real SSE/ONNX; consented feedback changed next teaching | None recorded | Eng: seeker/privacy lane | disposable (local real services) | none | ENG |
| 26.5.3 | Understanding and confusion feedback recorded | Verified | Feedback endpoints and UI checks; incognito denial; revocation | None recorded | Eng: seeker/privacy lane | disposable (local real services) | none | ENG |
| 26.5.4 | Future explanations adapt to learning state | Verified | Signed journey rendered alternate teaching; abstained after withdrawal | None recorded | Eng: seeker/privacy lane | disposable (local real services) | none | ENG |
| 26.5.5 | Personal knowledge relationships separate from teacher knowledge | Partial | Signed Chromium returned consented synthetic personal subgraph; private no-store export | Graph provenance and full journey on final candidate and hosted Auth | Eng: seeker/privacy lane | disposable (local real services) | final candidate; hosted Auth | ENG |
| 26.5.6 | Memory deletion, export, retention, isolation verified | Partial | Signed exports; completed erasure receipt; four-store restore replay; restore fence; Edge assistant cleanup (10 Deno tests) | Production ledger authenticity; hosted backup replay and fencing; approved retention; full-account journal; signed Settings deletion journey (Dec 6: REAL real-DB DSAR export, restore-mirror sweeper and erasure restore replay drills pass; Edge export/delete 200 on a REAL local Supabase with backend purge stubbed; OPEN-ENG-06/08/09/10/11 closed; remainder unchanged) | Eng: seeker/privacy lane; Harsha (owner) + legal for retention | disposable + mock-fixture | OPEN-ENG-06/08/09/10/11/12; retention decision PV6 (Harsha/legal) | ENG (retention part HUM) |
| 26.5.7 | Temporary conversations do not contaminate memory | Verified | Incognito turns denied feedback and excluded from learning | None recorded | Eng: seeker/privacy lane | disposable (local real services) | none | ENG |

## Group 6: §26.6 Editorial Intelligence

| ID | Short requirement | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate |
|---|---|---|---|---|---|---|---|---|
| 26.6.1 | Editorial projects and artifacts persist | Verified | Real PostgreSQL/PostgREST stores projects and audit snapshots | None recorded | Eng: editorial/media lane | disposable (local real services) | none | ENG |
| 26.6.2 | Research dossiers use server-authoritative evidence | Verified | Server-side resolution; stale and revoked references rejected | None recorded | Eng: editorial/media lane | disposable (local real services) | none | ENG |
| 26.6.3 | Opportunity discovery uses meaningful demand and coverage | Partial | Opportunity scorer and demand controls exist | Actual demand plus corpus coverage and privacy at production granularity | Eng: editorial/media lane; Harsha (owner) data access | mock-fixture | real demand data at production granularity | ENG then HUM sign-off |
| 26.6.4 | Briefs and outlines retain source references | Verified | Browser-to-API journey exercised dossier, brief, outline references | None recorded | Eng: editorial/media lane | disposable (local real services) | none | ENG |
| 26.6.5 | Scripts use claim-level evidence mapping | Verified | Block-level claim and evidence IDs; exact quotes verified against registry | Semantic fidelity separately open | Eng: editorial/media lane | disposable (local real services) | none for claim mapping; semantic fidelity separately open (26.3.5) | ENG |
| 26.6.6 | Human approval authenticated and auditable | Verified | Local AAL2 browser Auth enforced two actors, current revision, audited approval | None recorded | Eng: editorial/media lane | disposable (local real services) | none | ENG |
| 26.6.7 | Revisions and publication survive restarts | Verified | `run_editorial_media.sh`: 2 tests passed; simulated restart reloads state | None recorded | Eng: editorial/media lane | disposable (local real services) | none | ENG |
| 26.6.8 | Secure export and handoff to production workflows | Partial | Secured MP4/VTT/SRT/JSON downloads; withdrawal denial in real browser; idle editorial preview withdrawal passed at fac5ef0ae | Hosted delivery and production handoff; idle research excerpts (M5 code in 210863587, Vitest fixture only); physical-device suspend/wake | Eng: editorial/media lane; physical-device testers | disposable (local real services) | hosted delivery; OPEN-ENG-20; physical device | ENG then HUM sign-off |

## Group 7: §26.7 Media and product experience

| ID | Short requirement | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate |
|---|---|---|---|---|---|---|---|---|
| 26.7.1 | Clip discovery works against approved evidence | Partial | Clip discovery with approved synthetic evidence in live Workbench | Validate against approved release corpus | Eng: editorial/media lane | disposable (local real services) | approved release corpus | ENG then HUM sign-off |
| 26.7.2 | Pedagogical sequencing explainable | Partial | Ordered sequence, edit offsets, provenance visible and tested | Learning objectives, pacing, evidence-based sequence explanation | Eng: editorial/media lane; Harsha (owner) | disposable (local real services) | educator/owner learning objectives | ENG then HUM sign-off |
| 26.7.3 | Asynchronous media rendering in authorized test environment | Verified | Local Workbench called Celery and FFmpeg; single and ordered clips rendered | None recorded | Eng: editorial/media lane | disposable (local real services) | none | ENG |
| 26.7.4 | Rendered artifacts retain source provenance | Verified | Preview manifests, cue and segment coordinates, source binding; withdrawal denial tested | None recorded | Eng: editorial/media lane | disposable (local real services) | none | ENG |
| 26.7.5 | Chat and source navigation end to end | Partial | Signed Chromium: cited URL, video, timestamp, source-player dialog, focus return; consent, feedback, withdrawal fallback | Public playback; approved-corpus and provider journeys; hosted journeys | Eng: frontend/UX lane | disposable (local real services) | hosted journeys; approved corpus; public playback | ENG |
| 26.7.6 | Personal Wisdom displays real relationships | Verified | Signed Chromium on c7f2fa2db: ownership, source relationship, keyboard node details, conversation provenance | Matrix text also says broader §11.3 and hosted acceptance remain open (see conflicts) | Eng: frontend/UX lane | disposable (local real services) | none for stated scope; broader §11.3 and hosted acceptance open | ENG |
| 26.7.7 | Voice reflects actual transport and capabilities | Partial | Capability, permission and interruption checks with emulated transports; voice E2E passed on four browser profiles | Live microphone; native STT/TTS; hosted transport | Eng: frontend/UX lane; physical-device testers | mock-fixture | physical microphone and native STT/TTS | ENG then HUM sign-off |
| 26.7.8 | Multilingual behavior language-specific validation | External | Locale checks and emulation pass | Native-speaker review; language-specific approved artifacts. The 12 missing locale-sync messages were closed by Claude-authored translations in d15a99bfc; native review of those strings is OPEN-HUM-01. | native-speaker reviewers | mock-fixture | native-speaker review incl. OPEN-HUM-01; PV9 | HUM |
| 26.7.9 | Supported mobile journeys tested | External | Desktop and mobile emulation evidence | Physical iOS and Android hardware sign-off | physical-device testers | mock-fixture | physical iOS/Android hardware | HUM |

## Group 8: §26.8 Evaluation, safety and quality

| ID | Short requirement | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate |
|---|---|---|---|---|---|---|---|---|
| 26.8.1 | Human-reviewed gold datasets for critical scenarios | External | Review packets exist | Independent held-out gold set unsigned | independent gold-set reviewers (appointed by Harsha) | mock-fixture | independent reviewers | HUM |
| 26.8.2 | Retrieval and answer evaluation reproducible | Partial | Fingerprinted paired evaluation with cached ONNX BGE-M3 and disposable stores | Evaluation against approved answer-quality labels | Eng: eval/safety lane | disposable (local real services) | approved answer-quality labels (26.8.1) | ENG then HUM sign-off |
| 26.8.3 | Citation and attribution correctness measured | Partial | Local measures and targeted fixture assertions | Signed, release-wide citation and attribution measurement | Eng: eval/safety lane; independent reviewers | mock-fixture | signed release-wide measurement (26.8.1) | ENG then HUM sign-off |
| 26.8.4 | Crisis and distress behavior qualified review | External | Safety review packets exist | Qualified clinical sign-off | clinician reviewers | mock-fixture | qualified clinician | HUM |
| 26.8.5 | Cross-store and multi-turn regressions covered | Verified | Cross-store withdrawal and signed multi-turn regressions exercised locally | None recorded | Eng: eval/safety lane | disposable (local real services) | none | ENG |
| 26.8.6 | Adversarial and prompt-injection tests exist | Verified | Dedicated adversarial and injection suites, graph-content boundaries | None recorded | Eng: eval/safety lane | mock-fixture | none | ENG |
| 26.8.7 | Quality gates prevent silent promotion | Partial | Quality workflows and refusal gates exist | Complete candidate CI and reviewer thresholds before promotion | Eng: eval/safety lane; Eng: reliability/ops lane | config inspection (no run) | complete candidate CI; reviewer thresholds | ENG then HUM sign-off |

## Group 9: §26.9 Reliability and operations

| ID | Short requirement | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate |
|---|---|---|---|---|---|---|---|---|
| 26.9.1 | Complete frontend and backend CI runs automatically | Partial | Workflows exist; reported started for 74fa2a097 | Completed exact-head result; full backend acceptance (earlier bulk run exited 137; Dec 6 full offline suite: `backend offline suite on the 2026-12-06 tree: 17,093 tests across 29 batches (28 in Docker with no network, 1 on the host venv), 2 failing (test_provenance_api.py, pre-existing on HEAD), 118 skipped; 11 environment-only Docker failures pass on the host; integration and live-backend e2e tests excluded (run as disposable drills)`) | Eng: reliability/ops lane | config inspection (no run) | completed exact-head CI; backend OOM fix (exit 137) | ENG |
| 26.9.2 | Security and dependency checks integrated | Verified | Repository workflows include CodeQL, security and dependency checks | Exact candidate CI tracked separately | Eng: reliability/ops lane | config inspection (no run) | none for check integration; exact-candidate CI tracked in 26.9.1 | ENG |
| 26.9.3 | Distributed tracing and operational metrics | Partial | Trace and metric code; historical correlation evidence; Jaeger test with worker span | Candidate coverage for chat, worker, outbox, media; collector receipt from a real request | Eng: reliability/ops lane | disposable + mock-fixture | collector receipt; OPEN-ENG-18 (backend tracing off) | ENG |
| 26.9.4 | SLOs defined and measured | Partial | Per-tier SLOs and metrics exist | Candidate-load distributions; staged alert validation | Eng: reliability/ops lane | config inspection (no run) | candidate-load distributions; alert validation | ENG |
| 26.9.5 | Load and soak tests have documented results | Partial | Historical load results and nightly jobs | Bounded and sustained workload on candidate | Eng: reliability/ops lane | mock-fixture | candidate workload; staged environment | ENG |
| 26.9.6 | Failure injection verifies recovery | Partial | Projection crash retry; media worker recovery; chat outage drill | Memgraph and provider-specific drills; hosted outage drill (Dec 6: REAL live outage matrix 5 and Memgraph provider outages 3 pass on disposable containers; hosted outage drill and provider diversity remain) | Eng: reliability/ops lane | disposable (local real services) | Memgraph/provider drills; hosted outage drill | ENG |
| 26.9.7 | Backup and isolated restoration demonstrated | Verified | Clean disposable four-store restore: PostgreSQL, Qdrant, Memgraph, Redis | Hosted artifacts and restore from an actual hosted backup independently unverified (see conflicts) | Eng: reliability/ops lane | disposable (local real services) | none for disposable four-store drill; hosted restore independently unverified (26.9.8) | ENG |
| 26.9.8 | Deployment, rollback and recovery runbooks accurate | Partial | Railway baseline health; one scheduled Celery drain verified | Worker cadence (daily, not the five-minute doc), shared artifact delivery, migration state, named rollback rehearsal | Eng: reliability/ops lane; Harsha (owner) authorizes hosted changes | hosted read-only control-plane | OPEN-ENG-15/16/17/18; OPEN-HUM-07 hosted-change authorization | ENG then HUM sign-off |
| 26.9.9 | Human and operational release approvals recorded | External | Approvals requested | Operational, rights, attribution, clinical and device approvals | Harsha (owner); rights holder; clinician and native-speaker reviewers; device testers | mock-fixture | all human approvals | HUM |

## Four product expansions (no §26 IDs; labels X1 to X4 are added here)

| Label | Expansion | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate |
|---|---|---|---|---|---|---|---|---|
| X1 | Guided learning paths (A §12 / B §13) | Partial | Reviewed-path authoring, reader authorization, withdrawal on PostgREST; mobile Chromium on FastAPI/PostgREST; learner-progress consent revocation journey | Consent-bound learner progress, export and erasure; native review of new strings | Eng: seeker/privacy lane; curriculum reviewers (Harsha to appoint) | disposable + mock-fixture | native-speaker review (OPEN-HUM-01 pattern) | ENG then HUM sign-off |
| X2 | Retreat and program intelligence (A §12 / B §13.4) | Partial | Synthetic AAL2 journey saved context and draft outline; structured session saved; withdrawn evidence hidden | Structured program planning; complementary teachings; facilitator follow-up; durable retry; curated objectives | Eng: editorial/media lane; Harsha (owner) content | disposable | Facilitator and curated retreat content from Harsha (owner) | ENG then HUM sign-off |
| X3 | Research and discovery workspace (A §12 / B §13) | Partial | Saved dossier download and withdrawal passed browser journey; foreign-tenant denial; collections with RLS on disposable Postgres | Collections and comparisons (matrix text: remain open); idle research excerpts | Eng: editorial/media lane | disposable | OPEN-ENG-20 | ENG |
| X4 | Organization workspaces (A §12 / B §13.7) | Partial | Disposable PostgreSQL membership, revocation, cascade; browser checks for foreign-org denial, no-store, revocation; permission-based writes | Shared collections and project writes; learner-space isolation; hosted role verification; admin-role lookup is a fixture | Eng: seeker/privacy lane; Harsha (owner) hosted roles | disposable (admin-role lookup is a fixture) | Hosted roles; OPEN-HUM-07 | ENG then HUM sign-off |

## §27 final deliverables (one recorded row; labelled S27)

| Label | Requirement | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate |
|---|---|---|---|---|---|---|---|---|
| S27 | C §27 Final deliverables (§27.1 to §27.6) | Partial | §27.1 summary, §27.2 matrix, §27.3 architecture, §27.4 evidence, §27.5 verdicts, §27.6 owner actions have working artifacts | Final exact revision and release proof | Claude integration lead; Claude Opus final review; Harsha (owner) | mock-fixture / documentation | OPEN-ENG-21; OPEN-HUM-08 | ENG then HUM sign-off |

## GDPR/DPDP privacy overlay (10 controls; labels PV1 to PV10 (renamed from G1-G10 to avoid clashing with ADR gaps G1-G15); not part of §26 totals)

| Label | Control | Recorded status | Evidence cited (short) | Remaining proof / blocker (as recorded) | Owner | Test kind | Dependency | Gate | §26 overlap (counted there) |
|---|---|---|---|---|---|---|---|---|---|
| PV1 | Lawful basis, purposes, age-aware processing | External | Consent boundaries and inventory exist | Signed purpose and legal-basis assessment; qualified review | Harsha (owner); qualified privacy/legal reviewer | mock-fixture | qualified privacy reviewer; Harsha (owner) purpose decisions | HUM | none (non-overlapping) |
| PV2 | Consent, refusal and withdrawal | Partial | Cookie, memory, learning-progress, telemetry controls have local tests | Validate every processing purpose and deployed behavior | Eng: seeker/privacy lane | disposable | deployed behavior per purpose; Settings journey OPEN-ENG-12 | ENG | none (non-overlapping); local scope already verified in 26.5.1/26.5.3/26.5.7 |
| PV3 | Data minimization and privacy-safe telemetry | Partial | Browser diagnostic consent and redacted worker tracing have focused tests | Field-by-field inventory; candidate runtime verification | Eng: seeker/privacy lane; Eng: reliability/ops lane | mock-fixture | field-by-field inventory; candidate runtime | ENG | none (non-overlapping) |
| PV4 | Access and portable export | Partial | Signed exports and authenticated routes work on fixtures | Reconcile every personal-data plane against export output and deployed access | Eng: seeker/privacy lane | disposable + mock-fixture (Deno fixtures) | all personal-data planes; deployed access | ENG | 26.5.6 (counted there); sub-items OPEN-ENG-08/09/10/11 |
| PV5 | Erasure across stores, queues, caches, restored backups | Partial | Disposable erasure and restore replay across PostgreSQL, Redis, Qdrant, Memgraph, Second Brain | Authentic hosted deletion journal; exact replay inventory; serving-fence rehearsal against hosted backups | Eng: seeker/privacy lane | disposable + mock-fixture | hosted deletion journal; hosted backups | ENG | 26.5.6 and 26.1.7 (counted there); OPEN-ENG-06/12 |
| PV6 | Retention periods and scheduled cleanup | External | Cleanup disabled; TTLs unset | Owner/legal retention decisions; backup lifetimes and derived artifacts | Harsha (owner); qualified legal reviewer | none (decision missing) | Harsha (owner) / legal retention decisions | HUM | none (non-overlapping); 26.5.6 consumes the decision |
| PV7 | Processors, subprocessors, cross-border transfers | External | Railway app and data services shown in us-west2 | Legal processor terms; Supabase region; transfer basis; subprocessor list | Harsha (owner); qualified privacy/legal reviewer | hosted read-only control-plane | legal processor terms; Supabase region; transfer basis | HUM | none (non-overlapping) |
| PV8 | Tenant isolation and access boundaries | Partial | Signed local tests cover selected user and organization paths | Every store, export, queue and admin path on the same candidate | Eng: graph/ontology lane; Eng: seeker/privacy lane | disposable | every store/export/queue/admin path on candidate | ENG | 26.2.3 and ADR gaps OPEN-ENG-22..36 (counted there) |
| PV9 | Privacy notice and user transparency | Partial | Localized privacy page and controls exist | Reconcile claims with live configuration; test every locale; legal review | Eng: frontend/UX lane; qualified legal reviewer; native-speaker reviewers | mock-fixture | reconcile claims with live config; every locale; legal review | ENG then HUM sign-off | none (non-overlapping); related to 26.7.8 locale review |
| PV10 | Incident response and breach workflow | Partial | Incident response doc and privacy runbooks exist | Current tabletop and recovery exercise; verify contacts and escalation timing | Harsha (owner) on-call/safety reviewer; Eng: reliability/ops lane | none (documents only) | tabletop exercise; contact verification | ENG then HUM sign-off | 26.9.8 runbooks (counted there) |

## Counts per group

Counted from the tables above. Each §26 ID is counted once.

| Group | Verified | Partial | External | Other | Total |
|---|---:|---:|---:|---:|---:|
| §26.1 | 3 | 5 | 2 | 0 | 10 |
| §26.2 | 1 | 5 | 1 | 0 | 7 |
| §26.3 | 2 | 7 | 0 | 0 | 9 |
| §26.4 | 0 | 7 | 0 | 0 | 7 |
| §26.5 | 5 | 2 | 0 | 0 | 7 |
| §26.6 | 6 | 2 | 0 | 0 | 8 |
| §26.7 | 3 | 4 | 2 | 0 | 9 |
| §26.8 | 2 | 3 | 2 | 0 | 7 |
| §26.9 | 2 | 6 | 1 | 0 | 9 |
| **§26 total** | **24** | **41** | **8** | **0** | **73** |
| Four expansions (X1 to X4) | 0 | 4 | 0 | 0 | 4 |
| §27 (S27) | 0 | 1 | 0 | 0 | 1 |
| GDPR/DPDP overlay (G1 to G10) | 0 | 7 | 3 | 0 | 10 |

Combined view: §26 plus expansions gives 24 / 45 / 8 across 77, matching the register. The overlay, §27 and any section-map rows are not added to these totals.

## Conflicts and mismatches

Status conflicts (same ID, different recorded status in different places):
- **26.6.7:** matrix says Verified. The Dec 3 "Missing proof" table in the register still lists it as an open P2 row, with a note that it is now Verified and kept for history. The matrix governs; counted as Verified. Earlier subtotals of 23 verified / 42 partial are superseded by the 24 / 41 correction.
- **Historical tallies (not current, not combined):** the Antigravity 120-item tally (23 verified / 82 partial / 5 open engineering / 10 external) and the 23/42 subtotal. Current matrix uses 24/41/8 across 73 and reports 0 separately labelled "open engineering".

Label-only differences (same status class):
- **26.1.3, 26.1.4, 26.2.4, 26.7.8, 26.7.9, 26.8.1, 26.8.4, 26.9.9:** matrix says "External approval"; register missing-proof table says "Human gate". Both counted as External.
- **Expansions:** numbered-requirements table says "Partial"; A §12 and B §13 rows say "Partial plus open engineering". Both counted as Partial.
- **§27 and §23 rows:** B §23 reads "Verified within this worktree" and is not a matrix ID; not counted.
- **Register missing-proof table "Priority" column** (P1, P2, Human gate, Verified) is not a status; statuses taken from the matrix.

Evidence conflicts (status unchanged, text disagrees):
- **26.7.6:** Verified, but the row text also says broader §11.3 and hosted acceptance remain open.
- **26.9.7:** Verified, but the row text says hosted backup restoration is independently unverified. Scope of the Verified claim is the disposable four-store drill.
- **26.4.1:** Dec 3 register says the website URL endpoint passed broker-to-registry correction and withdrawal. Dec 5 matrix says website fetching is now refused and the broker rerun with test-only bypass is pending.
- **26.6.8:** Register (fac5ef0ae) says idle editorial preview withdrawal passed. Matrix text still lists idle-browser withdrawal as open.
- **26.1.3:** matrix gap is "release-manifest owner dispositions unsigned"; register gap is "service_role can set licensed with any nonempty rights_basis_ref". Both are External; the remaining-gap text differs.
- **X3 (research workspace):** matrix says collections and comparisons remain open. Dec 4 evening and Dec 5 register entries say collections and comparisons have RLS proof and a Chromium persistence check. Status Partial in both.
- **X1 (learning paths) owner:** register line 154 gives Terra the signed browser-to-backend verification; line 156 says a separate Luna lane owns that browser journey. Recorded as both; not resolved here.
- **26.5.6 / Settings deletion:** matrix describes a completed Settings erasure receipt; a later register entry says the immediate-deletion path was fixed in the working tree and the signed browser journey remains open. Status Partial in both.

ID-list reconciliation:
- Register partial list (line 88, and line 74) has 41 IDs. All 41 match the matrix Partial rows exactly, with none missing and none extra.
- Register external list has 8 IDs. All 8 match the matrix External rows exactly.
- Matrix has 73 unique §26 IDs, each appearing once in the matrix. No ID is listed in the register but absent from the matrix, and none is in the matrix but absent from the lists.
- Expansions (four) and §27 are named in the register and audit but have no matrix IDs; labels X1 to X4 and S27 are added in this file for reference only.

Dec 6 contradictions found while reconciling (status kept, text corrected in place):
- **Audit "Open items" and Dec 5 prose said the egress gateway, media sandbox and PDF caller were "design only" or "no production caller"**; commits `365a76520`, `11b278c03` and `6076da205` land them (PDF and uploaded-video routing default-off). Rows OPEN-ENG-01/02/03 now carry the new evidence and stay open.
- **Recount header named HEAD `d15a99bfc`**; current HEAD is `210863587` plus uncommitted fixes.
- **ADR status vs code:** the multi-guru ADR is "proposed" (OPEN-HUM-06) while its engineering fixes are committed; the 13 closed items are engineering-only and say so.
- **OPEN-ENG-29/35 (G8, G14):** M4 froze those paths to the default tenant; that is containment, so they stay open and 26.1.2/26.3.1 stay Partial.
- **Label difference:** the closure table calls 26.9.8, OPEN-ENG-02, 15-19 and OPEN-HUM-07/08 "Open-needs-release-authorization"; the audit gate column still reads ENG/HUM. Open totals are identical.
- **Closure-table row total (147) vs 69 open:** 104 open rows minus 35 rows counted inside another row (10 phases, 5 S27 sub-rows, 4 overlapping privacy controls, 16 open sub-items) = 69; no unexplained delta.

Owners:
- Owners are now recorded per row in the audit matrix (2026-12-05 pass); older Terra/Luna lane notes are history (those GPT lanes are retired).

## Deduplicated open-item total (mirrors the audit)

| Category | Open | New to earlier counts |
|---|---:|---|
| §26 Partial | 41 | no |
| §26 External | 8 | no |
| §27 (S27) | 1 | yes |
| Expansions X1-X4 | 4 | no |
| Privacy overlay non-overlapping, engineering (PV2, PV3, PV9) | 3 | yes |
| Privacy overlay non-overlapping, human/legal (PV1, PV6, PV7) | 3 | yes |
| Outside-matrix engineering, standalone (OPEN-ENG-02, 04, 14, 21, 29, 35; 13 ADR items closed 2026-12-06) | 6 | yes |
| Outside-matrix human, standalone (OPEN-HUM-04, 06, 08) | 3 | yes |
| **Total** | **69** | 53 earlier + 16 new (was 82 with 29 new) |

Not added: overlapping privacy controls PV4, PV5, PV8, PV10; 16 open sub-items (OPEN-ENG-01, 03, 05, 07, 12, 15-20; OPEN-HUM-01, 02, 03, 05, 07) inside counted rows; closed sub-items OPEN-ENG-06, 08, 09, 10, 11, 13. Closed 2026-12-06 and removed from the total: OPEN-ENG-22..28, 30..34, 36. By gate the 69 are 55 engineering and 14 human/legal. Item definitions and owners are in the audit table "Open items outside the matrix".

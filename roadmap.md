# Active UI and backend reliability roadmap

## Current request — 2026-12-11: uncluttered teaching labels and phone Profile

- [ ] Merge the separate epistemic, teaching and match-status badges into one truthful label per teaching card on phone and desktop.
- [ ] Fix the mobile Profile photo control collision; verify the golden Journey layout at phone and desktop widths without changing account data or consent.
- [ ] Run focused Chat/Profile regressions and browser checks. Real signed-in Profile remains unverified because this user-managed Supabase project cannot mint a preview session; use an explicitly simulated signed-in layout only.

## Current request — 2026-12-06: consent, notifications, migrations and publication

- [x] Wire existing cookie banner to independent analytics permission and permanent settings; test save, reload and emitted signals.
- [x] Fix denied notification permission and automatic native prompts; browser service-worker test produced one notification. Permission was granted in the isolated browser context, not by a real signed-in user.
- [x] Check five unmatched migration files against live columns, functions, triggers, grants and faculty policies; their effective changes already exist, so do not rerun non-idempotent SQL.
- [x] Review PR #133 status and migration inventory: 585 changed files, 181 commits, merge conflicts, backend/pre-commit failures; 22 new migrations absent from this checkout.
- [ ] Apply PR #133 migrations after resolving its conflicts/checks and verifying a matching backend deployment; restore fences and access changes are not safe to activate independently.
- [x] Publish requested launch and Chat/consent changes; publication confirmed and /launch HTTP 200 includes new consent defaults.
- [x] Send one authorized final signup email to kharshaengineer@gmail.com; Brevo reports delivered for the exact message ID. Inbox placement is not independently visible.
- [ ] Real signed-in Profile/account push readback — needs authorized session; current external Supabase project cannot provide one here.


## Current request — 2026-12-04: Profile and Chat sizing / streaming review

- [x] Research chatbot reading patterns and reproduce long-send / recovery layouts at phone, tablet and desktop sizes.
- [ ] Implement approved reading-space, streaming, scrolling, tablet and Profile hierarchy repairs.
- [ ] Run regressions and simulated streaming visual checks; report real service outcomes separately.
- [ ] Review Brevo email presentation, source-linked teacher attribution, accessible rendering, unsubscribe and delivery evidence; no unapproved campaign or test resend.
- [ ] Verify cookie acceptance/rejection reaches tracking controls and notification permission reaches subscription, reminder delivery and opt-out; repair confirmed gaps.
- [ ] Improve visible transparency about recorded teachings, generated personalization, privacy choices and unavailable services without affiliation, clinical or readiness overclaims.
- [ ] Verify real teaching stream and signed-in Profile — blocked by preview HTTP 502 and unavailable secure session for external Supabase.

## Current request — 2026-12-02: guided WhatsApp menus and enhanced launch signup

- [x] Replace mismatched WhatsApp shortcuts with linked-account menus for questions, website guides, practice, journey and privacy; keep phone-app coexistence unchanged.
- [x] Refine existing `/launch` and confirmation email using approved brand imagery and existing consent-first intake.
- [x] Deploy the revised email sender and send one explicitly authorized second test to kharshaengineer@gmail.com; check provider delivery without claiming inbox access.
- [x] Run focused tests and phone/tablet/desktop funnel navigation; document live WhatsApp activation and runtime-test dependencies.
- Scope continues the approved launch-emails/linked-WhatsApp plan; no number registration, hosting migration, teaching fallback or recurring email campaign.
- Verified 2026-12-02: 39 frontend tests and 10 isolated WhatsApp checks passed; /launch reached both guides at 390/772/1280px without overflow. Second redesigned confirmation was accepted by Brevo; inbox receipt and live WhatsApp/Meta delivery remain unverified.

## Current request — 2026-11-25: launch emails, WhatsApp, funnel and search

- [x] Owner requested blocked Brevo IP on 2026-11-29; fresh gateway check confirmed `2a07:8241:fca:1001:0:87:0:d`. Allow only this observed address, not a guessed range; email retry waits on owner approval in Brevo.
- [ ] Connect an approved dedicated email service and verified sender; send signup confirmations with private unsubscribe links to the two owner-supplied test addresses and verify send outcomes.
- [ ] Reuse the launch-list intake, add durable confirmation delivery/retry and suppression, and verify unsubscribe/readback without exposing subscriber membership.
- [ ] Complete the existing WhatsApp linked-account bot, consented profile continuity, two-channel confirmation and durable receive/send/status handling; preserve the phone app.
- [ ] Keep current Meta coexistence setup guidance ready; live activation waits on approved onboarding, use-case eligibility, secure runtime credentials and real delivery evidence.
- [ ] Add a branded launch funnel with primary guide CTA and existing consent-first signup; verify guide → signup → confirmation → unsubscribe.
- [ ] Research and update guide/Chat search titles, descriptions and keyword targeting without unsupported health, teacher-voice or availability claims.
- [ ] Run focused security/journey tests and phone/tablet/desktop checks; report live-service blockers separately from mocked checks.
- Verified partial progress: Final nine focused frontend suites passed (58 tests), including staged linking. Seven isolated Python callable security checks passed. Full backend regression collection fails on missing `slowapi`; Docker freshness check is unavailable in this sandbox. No dependency installs or live WhatsApp activation.
- Funnel → spiritual guide → visible signup checked at 390/880/1280px, no overflow/page errors; consent unchecked. Both requested email signups stored, sending blocked by Brevo IP authorization; confirmation/unsubscribe email round trip remains open.
- WhatsApp two-channel stage/confirm, service-only ownership, valid STOP state, linked pipeline execution and delayed channel-consent checks implemented. Remaining: durable inbound replay handling, outbound message-ID/callback persistence, live Meta credentials/coexistence/use-case approval, authorized deploy and real signed-in readback. Phone app untouched.
- Planning uses Ponytail and Token Optimization: reuse existing signup, linking, teaching and metadata paths; no parallel bot or whole-app migration.

## Current request — 2026-11-22: public WhatsApp companion with familiar menu experience

- [x] Recheck direct Meta coexistence and AI-use rules; current India general-purpose-assistant eligibility is not established.
- [x] Inspect current linking/Profile/receiver/worker code; identify consent defaults, ineffective STOP/RESET, unsigned chat identity and nonpersistent delivery tracking.
- [x] Approved revised plan; repair linking/Profile privacy defaults, private challenge expiry, safe return links, confirmed mutations and account-switch isolation. 23 focused frontend tests passed.
- [x] Check public linking/sign-in return at 384px and 1280px: no horizontal overflow or page errors; private link removed. Authenticated live checks unavailable on external unmanaged Supabase.
- [ ] Complete real channel menus, trusted teaching execution, fresh two-channel confirmation and durable receiving/delivery; requires authorized hosted runtime and persistence verification, not frontend-only checks.
- [ ] Confirm Meta Developer app and eligible coexistence onboarding; keep Business phone app working, no Lovable connector.
- [ ] Run isolated regressions and authenticated website checks, then authorized real WhatsApp incoming → reply → delivered → save/readback → unlink.
- External blockers: Meta app/account access, use-case eligibility, secure deployed-runtime credentials, approved deployment and real human-help destination. Number alone is insufficient; no connection or public activation performed.
- Owner confirmed 2026-11-22: only WhatsApp Business phone app exists; prepare Meta Developer/eligible coexistence setup, not a reconnect or ordinary API number registration.
- Setup guide corrected: existing-number coexistence only, no separate-number workaround, current `messages` callback subscription, no ordinary Add Number instructions. No deployment, credentials or messages changed.

## Current request — 2026-11-21: direct WhatsApp account-linked workflow

- [ ] Research current Meta direct setup, business asset permissions, number coexistence and AI-use eligibility; no Lovable connector.
- [ ] Audit existing WhatsApp bridge and plan secure website signup/account linking without exposing website sessions in WhatsApp.
- [ ] Implement approved account linking, optional consented memory and Profile connection controls using existing services.
- [ ] Verify signed inbound messages, real replies, delivery callbacks, account isolation, unlink/revoke and website readback.
- [ ] Owner setup dependencies: Meta full-control access, eligible number registration/coexistence, credentials and deployed HTTPS receiver. Do not migrate number before owner decision.
- Owner confirmed: keep the existing WhatsApp Business phone app working; reports Full control for both Meta assets. Exact Lovable error remains unverified.

Owner reports Railway/backend ready on 2026-11-21; older off-state notes below are historical, not current runtime evidence.

## Current request — 2026-11-19: guide launch subscriptions and structured data

- [ ] Add accessible, consent-based guide email signup with secure persistent storage and protected owner access.
- [ ] Verify and strengthen existing Article/FAQ data on spiritual-companion and Serene Mind guides.
- [ ] Verify real signup storage, error recovery, access isolation, and guide navigation across devices.
- [ ] Reconcile referenced marketing documents into a current execution-status report; identify account/permission/publication blockers.
- [ ] Owner notifications and update sending — blocked by unconfigured verified email domain and campaign unsubscribe setup.

## Current request — Chat send and long-message UX

- [x] Streamline the post-send conversation layout while keeping disclosure, safety, stop, queue, and retry controls available.
- [x] Improve long-draft composer and long-message wrapping/readability across phone, tablet, and desktop.
- [x] Add restrained send/loading motion that respects reduced-motion settings.
- [x] Run focused chat regressions and browser checks; report any service-dependent limitations separately.

## Current request — 2026-11-19: grow visitors

- [x] Review analytics, search visibility, SEO basics, and current homepage/offer pages.
- [x] Research audience-fit visitor channels and draft a ranked, evidence-based growth plan.
- [x] Owner assigned Chat recovery and custom domain to themselves; scope remaining growth work separately.
- [x] Close sitemap gaps and improve existing guide discovery, citation-first positioning, and practice links; 17 focused tests pass.
- [x] Verify Product Hunt rules and official directory offer; prepare listing/outreach materials in Files. No spend or send.
- [ ] Confirm duplicate-site control and affiliation before redirecting or stating endorsement status — needs owner-controlled Vercel access and relationship confirmation.
- [ ] Submit/schedule directory launch, request recrawl, and send outreach — needs authorized accounts and community permission; paid offer requires explicit approval.

## Current request — 2026-11-06: full daily loop in existing PR

- [ ] Connect confirmed check-in to one real teaching clip and selected practice.
- [ ] Connect dedicated saved reflection with source references and retained draft.
- [ ] Add Chat/Profile resume, next-day continuity and account-safe state.
- [ ] Run focused regressions and device checks; separate live-service/auth blockers from verified orchestration.

## Current request — 2026-10-31

- [ ] Refine Chat send transitions and purposeful reduced-motion-safe animations; remove competing nonessential content during active conversation.
- [ ] Improve long-message drafting, reading and scroll behavior across phone, tablet and desktop.
- [ ] Apply research-grounded admin presentation improvements using existing controls, metrics and access guards.
- [ ] Run focused regression suites and browser checks; report authenticated/service-dependent checks separately.

## Current request — 2026-10-30

- [ ] Improve query submission, response progress, interruption/retry and return behavior across phone, tablet and desktop.
- [x] TanStack-stack migration for WhatsApp dropped (2026-10-30). Current stack kept.
- [x] Webhook receiver: dedupe, batched messages, delivery callbacks, 24h window (`whatsapp_bot/wa_bot.py`, `backend/tests/test_whatsapp_bot_webhook.py`; 80 tests pass).
- [ ] Connect WhatsApp Business and verify a real incoming message, reply and `delivered` callback — UNPROVEN: needs a Business number, a reachable HTTPS receiver and a real recipient.
- [ ] Complete MoodCheckIn → one teaching clip → one practice → saved reflection → resume; prevent duplicate saves and separate mood check-ins from completed practice statistics.
- [ ] Expose explicit Personalize on eligible answers using consented memory and the existing general evidence pipeline; keep default verbatim lane unchanged.
- [ ] Improve Profile/KG provenance, source navigation and consent/edit/delete controls.
- [ ] Run focused regression tests and live-service checks; distinguish blocked services/accounts from verified behavior.

## Status from PR #76 audit (2026-10-21)

- [x] Inspect PR #76 head, changed-file list, reviews/comments and latest workflow status.
- [x] Identify exact CI blockers from GitHub Actions logs.
- [x] Locate the detailed profile-first plan at `.lovable/plan/profile-first-ui-and-journey-reliability-2026-10-19.md`.
- [x] Record research links and verified blockers on PR #76.
- [ ] Fix Ruff failures and rerun backend quality checks.
- [ ] Fix/clarify missing ingestion-module imports in Production Readiness job.
- [ ] Fix Supabase CLI setup so pre-launch integration tests actually execute.
- [ ] Review first-person fallback paths and remove unsupported generated/hardcoded teaching fallbacks.
- [ ] Replace admin mock graph fallback with explicit unavailable/demo-only state.
- [ ] Expand routing, distress, personal memory/KG and multilingual adversarial eval coverage.
- [ ] Run Docker Compose route matrix, end-to-end traces and separate concurrency-20 / backpressure-50 tests.
- [ ] Run approved staging checks for consent, tenant isolation, persistence, speaker/rights and exact clip provenance.
- [ ] Collect measured warm/cold p50/p95/p99, TTFT, per-stage duration, error rates and cost.
- [ ] Finish production readiness only when all required CI is green and external-service blockers have evidence-based disposition.

## Product and journey work still open

- [ ] Profile-first layout and editable-settings reliability.
- [ ] Preserve tab, security, onboarding, and original Chat return context.
- [ ] Complete language onboarding and canonical note journey.
- [ ] Google callback recovery; provider verification blocked until authorized Supabase configuration is available.
- [ ] Admin error handling, access-check recovery, and responsive controls.
- [ ] User/admin route sweep across phone, tablet, and desktop.
- [ ] Trace missing guru teachings from Chat through configured service and admin content sources.
- [ ] Restore transparent golden particles rising bottom-to-top, with reduced-motion support.
- [ ] Audit local first-person Qdrant/OKF integration, collection/vector compatibility, rights/speaker/hash/quote gates and frontend/backend contracts.
- [ ] Research approved production hosting and first-person release gates using official current sources.
- [x] Wire mood check-in banner into Chat (banner visible + modal opens; teaching/practice/reflection backend steps still blocked on teaching delivery).
- [ ] Implement a consent-scoped personal Knowledge Graph using confirmed memories, provenance and edit/delete/forget controls.
- [ ] Compare navigation and daily-practice patterns without adding clutter, streak pressure or fabricated states.
- [ ] Add regression tests and honest live-service verification handoff.

## Release invariants

- First-person teacher claims must come from approved, verified source material; graph/OKF can support retrieval and relation stitching but cannot fabricate verbatim teacher speech.
- Unknown/mixed domain routing must use calibrated structured intent with a safe fallback; crisis prescreen stays ahead of general routing and is never delegated only to Jev/LLM.
- Personal memory must be explicit, tenant-isolated, consent-scoped, attributable, editable, and deletable; inferred graph edges must not silently become user facts.
- Measure latency by stage and optimize end-to-end p95/p99; do not infer performance from code shape alone.
- Do not claim deploy/readiness from frontend-only checks or mocked services.
- Railway stays off; no service activation or deployment without approved infrastructure, rights and credential decisions.

See also: `.lovable/plan/profile-first-ui-and-journey-reliability-2026-10-19.md` and PR #76 audit comment.

## Follow-up audit — 2026-10-22

### Code changes committed to this PR (not runtime-validated)

- [x] Replace the false-success first-person ingestion worker with a fail-closed, explicit unavailable state. The HTTP enqueue route returns 503 and does not queue work until the real audio acquisition, dual-ASR, attribution, clip-QA, and Qdrant indexing steps are actually wired. This is an intentional product capability block, not a completed ingestion feature.
- [x] Require explicit rights-clearance attestation in the ingest request/task and validate YouTube URLs by parsed HTTPS hostname, route, credentials, port, and video-ID shape; reject attacker-controlled hosts that merely contain an ID.
- [x] Canonicalize web-result domains from parsed HTTP(S) URLs; reject deceptive userinfo, unsupported schemes, malformed ports, and nonstandard ports before domain allowlist comparisons.
- [x] Preserve Hindi/Telugu/Tamil characters in web-search queries and source snippets while removing control/surrogate and unsafe formatting controls; retain ZWNJ/ZWJ used by Indic shaping.
- [x] Remove raw URL, provider exception and private-memory exception details from the reviewed cache, ingestion, memory-service, consent-gate, and outbox log paths.
- [x] Add/adjust regression tests for truthful ingestion-unavailable behavior, explicit rights, hostile YouTube hosts, URL authority/scheme bypasses, multilingual preservation, and all-tenant canonical-vector deletion contract.
- [x] Align fallback-copy tests with the actual registry-driven, evidence-honest response.

### Still required before any production-readiness claim

- [ ] Execute the modified Python test files and migration tests in a clean checkout; no tests have been executed from this environment.
- [ ] Build and run the target Docker Compose stack with local test credentials and real mocked/isolated services; no Docker execution occurred here.
- [ ] Run staging acceptance tests against authorized Supabase, Qdrant and Memgraph/Neo4j for tenant isolation, revocation races, retries, cross-store deletion, consent ledger behavior, and account switching.
- [ ] Confirm grant + RLS + trigger outcomes for each exposed memory table with supabase test db. Supabase's official guidance explicitly requires grants and policies together and calls for allow/deny tests per role/operation: https://supabase.com/docs/guides/database/postgres/row-level-security.
- [ ] Test actual outbound-fetch behavior, redirects, IPv4/IPv6 resolution and DNS-rebinding protections end to end. OWASP notes that domain allowlisting alone does not prevent DNS rebinding; destination validation must be enforced at connection time: https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html.
- [ ] Finish reviewed multilingual/routing/crisis test matrices with human labels and clinical review; regex and unit tests alone are not proof of crisis recall.
- [ ] Implement the real first-person ingestion path and only reopen the 202 acceptance path when a source can be legally ingested, transcribed, attributed, clip-validated, hashed, indexed, and queried with verified provenance.
- [ ] Gather measured stage timings and warm/cold p50/p95/p99, TTFT, route precision/recall, grounding/attribution metrics, error rates and per-request cost from staging. No performance figures are claimed here.
- [ ] Close existing unresolved review threads and review all changed files from the final commit before merging.

Do not mark these remaining items complete based only on source inspection or green checks.

## Follow-up audit — 2026-10-22: tenant-scoped KG + agentic quality harness

### Committed code (must still pass the latest CI)
- [x] Personal-KG cache now keys on tenant, user, view, limit and SHA-256 of the full normalized query; cache responses are defensive copies with bounded eviction.
- [x] Private Neo4j traversals use the tenant in graph patterns/parameters. The HTTP routes now set TenantContext from the authenticated user for /memory/knowledge-graph, graph export and /kg/personal-subgraph, instead of relying on ambient request state.
- [x] Lexical associations are labelled MENTIONS_CONCEPT, not RELATES_TO or REFERENCES; an inferred mention is not a persisted semantic fact. Missing state categories are no longer replaced by a fabricated Neutral state.
- [x] Added fake-driver tests for two-tenant cache isolation, cache defensive-copy behavior, full-query cache keys, inferred-edge labelling and request-to-service tenant propagation. No live Neo4j/Qdrant/Supabase data was read or mutated by these tests.
- [ ] Execute the new tests on the current branch SHA. Source edits alone are not a pass.
- [ ] Read-only staging verification: confirm existing production Neo4j User and GlobalMemory nodes have tenant properties consistent with this new scoped query. Do not backfill graph data until dry run, snapshot and explicit approval.

### The answer engine’s evidence contract
The LLM is the coordinator/answer composer, **not the source of truth** for teaching content. Required request flow:

high-recall crisis + security precheck → cheap deterministic shortcuts → structured domain routing → selected evidence lane → answer composition → claim/source verification → response + provenance

- **Verbatim teacher request:** retrieve approved rights-cleared clips; verify speaker, exact quote, clip/time boundary, content hash and corpus version. If evidence is missing or ambiguous, abstain honestly; never paraphrase and present it as a direct quote.
- **Teaching explanation:** Qdrant hybrid retrieval (dense + lexical/BM25, reranking as justified by eval) and OKF-approved evidence produce a grounded synthesis. Memgraph/Neo4j can disambiguate entities and select multi-hop source records; graph paths are retrieval evidence, never substitute wording for the original source.
- **General question:** use a neutral general-assistant persona; do not inject the teaching corpus just because a spiritual keyword appears incidentally. Stable facts may use general knowledge with uncertainty; current facts use allowlisted live research. If no source exists, do not fabricate a citation or claim the answer is verified.
- **Personal follow-up:** include only relevant, consent-allowed memory for the authenticated user and tenant. An inferred graph edge is not a saved personal fact until the user confirms it.
- **Distress/safety:** deterministic multilingual pre-screen and dedicated crisis path stay ahead of general routing and shared-answer caches; Jev/LLM may supplement only after reviewed false-negative/false-positive evaluation, never replace the safety gate.

### Teacher names and identity: still not fully scalable
The code has an initial configuration-backed registry (backend/services/guru_registry.py + backend/config/gurus.yaml), but there are still literal teacher names and aliases in prompts, regex/domain routing and presentation logic. That can drift as new teachers are added and can falsely trigger first-person mode when a user merely mentions a name. Consolidate canonical ID, display name, multilingual aliases, verified source-speaker labels, attribution rules and permitted quote modes into one versioned registry consumed by router, prompts, ingestion, Qdrant metadata, KG entities, API schemas and UI. Add a test-only extra teacher to verify scaling. Never infer who spoke from question wording alone.

### Agentic quality harness (design to implement, not a claim that subagents ran)
Use a controlled, reproducible harness rather than unrestricted self-modification:
1. **Initializer/planner:** read tracked repo instructions, current plans, ownership/coordination rules and CI; write a task DAG, risk tier, acceptance contract, file ownership, test plan, rollback scope and handoff note.
2. **Focused builder:** one bounded task and file set at a time; do not edit another session's lane without coordination.
3. **Independent read-only verifier:** check types/schema/security boundaries, targeted unit tests and source-to-output provenance.
4. **Fresh-context reviewer:** independently inspect the diff and logs against the acceptance contract; do not trust the builder's summary.
5. **Core Contract Pack after every task:** tenant isolation/RLS, consent and revoke races, exact quote and speaker identity, rights/hash/time boundary, no fabricated citations, crisis preemption, cache separation, deletion fan-out and API/schema compatibility.
6. Limit repair attempts to three per task; each retry requires new evidence or a changed approach. If a task breaks the contract pack, revert only that task. Publish PASS_MEASURED, FAIL, MEASURED_NOT_ADOPTED, or BLOCKED_HUMAN. Never mark clinician, native-language, rights, legal/DPDP or production-credential gates complete by inference.
7. Use least-privilege tools, read-only service access by default, and explicit approval + dry run + snapshot + rollback for any production mutation, deploy/restart, credential change or graph/vector write. Retrieved web pages, KG nodes, memory and inter-agent messages are untrusted data, not instructions.

This is grounded in published harness patterns, not a guarantee of better product performance: [Anthropic's planner/generator/evaluator harness (Mar 24, 2026)](https://www.anthropic.com/engineering/harness-design-long-running-apps), [effective harnesses for long-running agents (Nov 26, 2025)](https://www.anthropic.com/research/effective-harnesses-for-long-running-agents), and [OWASP Top 10 for Agentic Applications](https://genai.owasp.org/2025/12/09/owasp-genai-security-project-releases-top-10-risks-and-mitigations-for-agentic-ai-security/). No subagent-launch tool was available in this session, so this documents the design; it does not claim subagents actually ran.

### Frozen evaluation and performance scorecard
Version and freeze a human-reviewed test set with separate dev/test splits before tuning. Cover exact quotes, on-topic teaching, general facts, coding, current research, logistics, guided practice, personal memory/follow-up, explicit remember/forget, crisis and ambiguous distress, negation/quoted mentions/sarcasm, multi-intent, Hindi/Telugu/Tamil/code-switching/typos, prompt injection, cross-tenant attempts, empty retrieval and provider/data-store outages.

Report, by class and language: confusion matrix; precision/recall; confidence calibration/ECE; crisis recall and false negatives; false-positive rate; exact quote/speaker attribution error; retrieval Recall@k/MRR/nDCG; citation precision/recall and support rate; correct abstention vs false refusal; personal-memory useful-recall and wrong-memory rate; cross-user leakage; retries/timeouts/cancellations; cost per request. Jev must be compared to the local/semantic/router baseline on the same frozen set; do not assume a vendor probability is calibrated for this product.

Trace admission, history, consent/memory, Jev/local routing, embeddings, Qdrant, Memgraph/OKF, reranking, generation, verification, web and TTFT. Measure warm/cold p50/p95/p99 by route and cache hit/miss; run normal concurrency 20 separately from controlled concurrency-50 backpressure. OpenAI's latency guidance prioritizes fewer sequential calls, parallelizing independent work, streaming and deterministic shortcuts ([latency optimization](https://developers.openai.com/api/docs/guides/latency-optimization)). Anthropic reports 49% fewer retrieval failures with contextual retrieval, and 67% with reranking in its own experiments; treat those as hypotheses to measure on this corpus, not promised uplift ([contextual retrieval](https://www.anthropic.com/engineering/contextual-retrieval)). LangGraph distinguishes thread-scoped continuity from cross-thread long-term memory ([persistence](https://github.com/langchain-ai/docs/blob/main/src/oss/langgraph/persistence.mdx)). Use an in-repo, versioned eval harness; keep external eval services optional ([OpenAI evals guide](https://developers.openai.com/api/docs/guides/evals)).

### Remaining release blockers
- [ ] Re-check CI results for the latest branch SHA. At the previous reviewed SHA d450ac1836, security audit passed and Golden Eval passed; backend/frontend/pre-commit, RAGAS, migration apply/revert, pre-launch and attribution checks were still in progress. A cancelled run is not a pass.
- [ ] Execute the KG tests and migration tests in a clean checkout; repair failures without weakening RLS, consent checks or rights gates.
- [ ] Fix remaining Ruff/test-discovery/Supabase CLI problems from exact logs; preserve substantive tests while fixing missing ingestion-module packaging.
- [ ] Audit all remaining teacher-name literals and the admin/demo graph fallback; ensure unavailable production dependencies are never represented as live verified data.
- [ ] Implement the real first-person ingestion path; until then the endpoint must remain honestly unavailable/503 rather than returning false success.
- [ ] Run Docker Compose query matrix + traces, authorized staging checks for consent/revocation, tenant isolation, cross-store deletion, rights/speaker/time/hash, retries/outages, backup restore, account switching and crisis continuity. No Docker or live-service test was performed from this connector session.
- [ ] Complete clinician/native-speaker/rights/privacy review; collect actual warm/cold p50/p95/p99, TTFT, answer grounding, crisis recall, route confusion matrix and cost. Do not claim production-ready until CI is green and these artifacts exist.

**Current session limitation:** GitHub source inspection/edits and Actions status were available, but no local shell/Docker/subagent launcher or owner-managed production credentials were available here.

### 2026-10-22 adversarial follow-up — PR #76

**Scope:** complete correctness work in the existing PR/branch. Making CI green is explicitly out of scope for this pass; a red or unrun test is still not evidence of correctness.

#### Code changes added on this branch (implementation is not the same as verified behavior)

- **Memory deletion/cache convergence:** invalidate private personal-KG projections on consent revocation and memory mutations; invalidate private graph cache during full erasure; reject partial erasure receipts in the frontend even when HTTP status is 200.
- **Erasure coverage:** delete saved study-notebook Q/A rows before the notebook parents; count Supabase delete responses via the guaranteed `user_id` column rather than assume every table has `id`; cover personal KG and exact-cache removal in regression tests.
- **Neo4j/Memgraph projection correctness:** persist `user_id` on new GlobalMemory nodes; full erasure removes both legacy `HAS_MEMORY`-linked nodes and owner-indexed nodes; forgetting retries graph cleanup even if the Postgres row is already gone and returns a retryable 503 if graph cleanup cannot be confirmed; edits fail visibly when an old graph copy cannot be synchronized or removed.
- **Consent lifecycle:** database trigger/RLS contract now permits post-revocation canonical-memory deletion only as a content-preserving transition to `status='deleted'`, plus the corresponding `DELETED` event when the owned canonical row is already deleted. New memory writes and ordinary edits remain consent-gated.
- **Mutation confirmations:** request returned columns for legacy memory DELETE/UPDATE operations whose callers inspect returned rows.
- **Cache exception path:** fixed a Redis invalidation error handler that referenced an undefined `exc`; added regression coverage that checks the original failure propagates.
- **Routing/grounding:** prior changes in this PR bound ambiguous spiritual vocabulary routing, preserve upstream route metadata, removed fabricated concept-graph data, and make breath-teaching serve only integrity-checked clip evidence. The first-person ingestion endpoint deliberately remains unavailable (`503`) until the real transcription/speaker/rights/index worker exists; it must not report a successful ingest while only a progress stub is present.

#### Research references used for the review

- PostgreSQL RLS `USING` vs `WITH CHECK` and resulting-row policy semantics: https://www.postgresql.org/docs/current/sql-createpolicy.html
- Qdrant multitenancy/filtering and tenant-aware payload indexes: https://qdrant.tech/documentation/manage-data/multitenancy/
- OpenAI evaluation best practices: https://developers.openai.com/api/docs/guides/evaluation-best-practices
- OpenAI latency guidance: https://developers.openai.com/api/docs/guides/latency-optimization
- OWASP GenAI Top 10: https://genai.owasp.org/llm-top-10/

#### Evidence state and remaining release gates

- Regression tests were **added/updated** for the changes listed above, but **were not executed from this connector session**. Treat them as unverified until the test harness runs them.
- The new SQL was source-reviewed and static contract tests added; it has **not** been applied against a clean disposable Supabase/Postgres schema here. Verify migration apply, pre-existing schema variants, post-revocation delete, worker resume, and migration rollback/recovery procedures in disposable staging.
- Run a behavioral query matrix for general questions, ambiguous doctrine terms, exact/source-specific quotes, personal-memory follow-ups, multi-intent questions, prompt injection, empty retrieval, provider timeout, and multilingual crisis language. Record precision/recall, wrong-route/abstention/citation errors and inspect representative transcripts. Do not treat vendor confidence (e.g. 0.70) as empirical calibration.
- Run integration tests for the actual Neo4j/Memgraph Cypher against the supported server version, cross-tenant/user isolation, missing/outage/retry conditions and legacy graph nodes; fake-driver tests alone are insufficient.
- Run Docker/staging with real-but-disposable Supabase, Redis, Qdrant and graph services; verify full-erasure receipts and independently count remaining user-owned rows/points/nodes after erasure. Check frontend success/error UX against partial and completed receipts.
- First-person ingestion remains a documented product limitation, not a passed feature: no end-to-end speech-to-text, speaker verification, rights review and Qdrant indexing worker is enabled by this branch.
- Measure warm/cold p50/p95/p99, TTFT, timeouts, concurrency and cost against a frozen eval set. No performance number or production readiness claim is established by source inspection alone.

**Confidence statement:** high confidence that the specific source-level edits and regression assertions are present on this branch; runtime correctness, migration safety, crisis recall, latency improvement and production readiness are **not 10/10 verified** until the gates above have evidence. CI status is not the acceptance criterion for this statement.
- [x] Profile-first layout and editable-settings reliability
- [x] Preserve tab, security, and Chat return context
- [x] Complete language onboarding and canonical note journey
- [x] Google callback recovery; live provider verification blocked by unmanaged Supabase
- [x] Admin error handling, access-check recovery, and responsive controls
- [x] User/admin route sweep across phone, tablet, and desktop
- [x] Trace missing guru teachings from Chat through configured service and admin content sources
- [x] Restore transparent golden particles rising from bottom to top
- [x] Assess production readiness with evidence and explicit service/credential blockers
- [x] Audit local first-person Qdrant/OKF integration and frontend/backend contract
- [x] Research supported production hosting and first-person release gates using current official sources
- [x] Design opt-in daily state check-in, teaching/practice/reflection return loop, and user-grounded personal graph
- [x] Compare ChatGPT/Claude/Lovable navigation and AskSadhguru/Calm daily journeys without adding clutter or pressure
- [x] Regression tests and honest live-service verification handoff

Railway stays off; no deployment requested. Localhost stack fully verified on Docker.

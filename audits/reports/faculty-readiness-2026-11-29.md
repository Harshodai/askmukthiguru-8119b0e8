# AskMukthiGuru faculty-readiness audit — 2026-11-29

**Decision: NO-GO / HOLD for faculty handoff.** This reflects unresolved user-facing and telemetry reliability blockers; it is not a claim that the application is wholly unavailable.

**Branch:** `codex/faculty-readiness-audit-2026-11-29`, created from fetched `origin/main` at `bbfc62712`. **Audit window:** 2026-11-29, approximately 01:25–01:55 Asia/Kolkata.

## Executive finding

The two reported problems are reproducible in production. A fresh chat showed a composer, but the currently selected populated thread, **“Exploring the Beautiful State,”** has no message field or send control. One user-authorized production question did receive a sourced clip, but the authenticated admin Query Insights page and Overview both showed zero questions for the last-hour window, including the test turn. A branch-only backend remediation now makes primary trace-storage failures visible and keeps a failed Redis-stream item pending rather than advancing/trimming it. It is not deployed, and production readback is still absent. Do not hand the current live build to faculty as-is.

## Live application evidence

- **Chat composer:** The signed-in chat at [askmukthiguru.lovable.app/chat](https://askmukthiguru.lovable.app/chat) displayed the transcript in the populated thread but no composer input or send button. Earlier inspection of a blank conversation showed the composer. The current branch’s `ChatInterface.tsx` has a composer in non-landing mode, and its focused regression test passed; no speculative UI edit was made. The discrepancy points to a route/state or published-bundle mismatch, but the served bundle has not been compared to this branch, so the root cause remains unconfirmed.
- **One bounded production question:** With the user’s authorization, submitted **“What is the Beautiful State?”** The response was a verbatim, source-attributed Sri Preethaji clip, clearly labeled **“Related, not a direct answer.”** This confirms one answer path, not overall answer quality or reliable latency. It also created a production conversation named “Exploring the Beautiful State.” An empty “New conversation” created during earlier inspection may remain in the account. No other production question was submitted.
- **Latency signal:** The live UI displays the question at about 1:34 AM and the answer at about 1:43 AM—roughly a nine-minute timestamp gap. These are browser-rendered event times, not a server-measured pipeline duration; nevertheless, this is alarming and must be reconciled against a trace before faculty exposure.
- **Admin telemetry:** Authenticated Query Insights showed “Role Verified” and prior historical rows on a wider interval. On refresh, the last-hour window (displayed as Nov 29, 00:45–01:45) showed “No queries match your filters.” Admin Overview showed 0 queries, 0 seekers, 0 events, zero recent queries, and zero-period charts. The bounded production test was not visible there. This demonstrates that immediate end-to-end telemetry capture is not verified; it does not prove that all historical telemetry is absent.
- **Other checked admin surfaces:** Overview, Data Sources, and RAG Flow loaded. Data Sources reported Qdrant green (10 collections, 35,185 points), Neo4j 10,610 nodes / 29,472 relations, and LightRAG initialized. RAG Flow rendered its graph. This was a focused surface check, **not** a complete route-by-route audit or mobile/short-viewport review.

## Railway and health evidence

Inspection was read-only; no variables, deployments, services, schema, aliases, or production data were changed.

- The canonical Railway API health endpoint, `https://askmukthiguru-8119b0e8-production.up.railway.app/api/health`, returned `ready=true` and `status=healthy` during the earlier probe.
- Railway CLI showed the API deployment `SUCCESS` with one running replica. A recent bounded 15-minute API log sample contained 172 lines, no errors/tracebacks, three warnings, and no telemetry-specific message. Those logs did not establish that the telemetry consumer was running or provide current feature-flag values.
- Memgraph, Qdrant, and Redis deployments reported success with running replicas; the authenticated Data Sources page also displayed green/ready statuses.
- `celery-worker` reported a successful deployment but **zero running replicas** and no recent log lines. It is distinct from the chat telemetry consumer: repository wiring starts `TelemetryWorker` in the API process. The checked-in Railway IaC declares one worker replica when Celery is included, while deployment tooling also supports opting out/pausing it. Therefore this is an unresolved background-queue posture discrepancy, not a proven cause of missing chat traces. Confirm owner intent and required Celery queues before faculty use.
- An earlier startup warning reported five first-person context-expansion flags enabled even though current code defaults them off. The recent log window did not expose the current values. Treat live posture as unverified; do not change flags from this audit.

## Confirmed code defects and branch remediation

1. `get_recent_traces` previously returned `[]` when Supabase was unconfigured or a query failed; the admin then rendered a normal empty state. It now raises `TelemetryBackendError`; trace-list, operations-snapshot, and live-feed admin paths translate that to HTTP 503. Trace-detail retrieval now also raises when no database client exists, avoiding a misleading 404.
2. The Redis stream sink previously suppressed primary Supabase write failures while the consumer still advanced its cursor and trimmed the stream. The direct writer now returns an explicit success boolean; on a false/exception outcome the consumer leaves the failed item pending, does not advance/trim, and retries after a five-second delay.
3. Regression coverage was added for missing/failed trace reads, write failure, cursor/trim behavior, and the admin 503 response.

These are **branch-only changes**. They have not been deployed or live-verified. Retry remains at-least-once; the multi-table write is not transactional, and some child telemetry tables still use insert semantics, so partial-write replay/duplicate handling requires follow-up. Other aggregate admin helpers (`get_kpis`, timeseries, and related analytics) still contain zero/empty fallbacks when storage is unavailable. This change does not claim that every telemetry surface is fail-visible.

## Validation

- Focused telemetry reliability tests: **5 passed** before the final trace-detail missing-client case was added. That newly added case has not been executed; dependency-complete rerun is required.
- Admin HTTP 503 regression: **1 passed**. Focused frontend composer-availability test: **1 passed**.
- Full frontend unit suite: **215 test files passed, 1 skipped; 1,347 tests passed, 6 skipped**.
- Latest frontend static gates: `npm run lint`, `npm run typecheck`, and `npm run build` all exited successfully. ESLint emitted non-fatal existing warnings (hook dependencies and fast-refresh exports); build emitted a dynamic-import chunk warning and prerendered 28 routes.
- Earlier `git diff --check` and Python syntax compilation passed; rerun after final edits before commit.
- Full backend suite was **not run**. The repository requires the host Python 3.12 venv (`backend/.venv/bin/python`), which is absent; only system Python 3.9 is available. No dependencies were installed, per repository rules. The repo explicitly treats local syntax checks as insufficient replacement for dependency-complete tests.

## Release gates before faculty use

1. Fix or publish the frontend so a populated conversation reliably has a composer; verify the exact published Lovable bundle and test fresh + existing conversations at desktop and short/mobile viewport sizes.
2. After the backend remediation is deployed through the owner’s normal release process, submit a bounded test question and confirm its trace appears in Query Insights with consistent timestamps; exercise storage-unavailable behavior and verify HTTP 503 is shown rather than an empty dashboard.
3. Reconcile the approximate nine-minute UI timestamp gap with server logs and a trace; require an acceptable response-time result, not merely a successful answer.
4. Confirm the intended Celery worker posture and verify required queue consumers; separately verify the API-owned telemetry worker startup and health.
5. Run dependency-complete backend tests/CI on the final branch and address the remaining aggregate telemetry empty/zero fallbacks before claiming the admin telemetry suite is reliable.
6. Complete the remaining user/admin route and responsive audit. No deployment or production setting change was performed as part of this branch task.

**Bottom line:** the app can answer a question, and major data-source views appeared healthy, but the live populated-thread composer is missing and the test question was not discoverable in admin telemetry. Faculty handoff remains **NO-GO** until these are fixed and re-verified in the published production build.

## Continuation verification — 2026-11-29

- **Source-side composer fix:** `ChatInterface.tsx` already contains the flexbox hardening that keeps the message scroll region shrinkable and the sticky non-landing composer shrink-protected. A new regression test loads a populated two-message conversation and asserts both the textbox and send control are rendered; the focused file passed (**6 tests**).
- **Published bundle:** the authenticated Chrome session still rendered the populated “Exploring the Beautiful State” transcript without any textbox, form, or send control. This is not below-fold clipping: the browser accessibility tree had no composer controls, and the page had no pixels below the viewport. The live bundle therefore remains stale relative to the branch.
- **Practices/Profile:** authenticated browser checks reached `/practices` from the Profile sidebar, `/profile?tab=profile` from the Profile tab dock, and `/#gurus` from Practices navigation. These flows worked in the published session; no speculative navigation edit was added beyond the existing cross-route hash-link fix.
- **License:** `LICENSE.md` now states the proprietary all-rights-reserved status, attribution to the repository owner, AI pair-programming assistance, and the separate third-party dependency exception policy. It grants no open-source rights.

The decision remains **NO-GO / HOLD**. The branch is ready for review and push, but production faculty handoff still requires publishing the frontend bundle, repeating the populated-thread test in the exact published build, and completing post-deploy telemetry trace readback and dependency-complete backend validation.

## Final branch continuation — 2026-11-29

- **Confirmed remediation:** the populated-thread composer dock is now explicitly anchored to the chat viewport (`absolute inset-x-0 bottom-0`) with `pb-32` reserved in the message scroller, plus stable test IDs for browser/regression inspection. This fixes the source layout for the Chrome discrepancy; it is not a claim about the currently published bundle.
- **Confirmed remediation:** retention now handles `retrieval_events` through stale `chat_queries.id` batches and deletes/counts child rows by `query_id` before parent cleanup. The prior Railway `created_at` failure is addressed in source without changing Railway state.
- **Validation:** frontend typecheck and Python syntax compilation passed; `git diff --check` passed. Focused backend pytest remains unexecuted locally because collection hits the repository splitter-shadow guard and the environment denies the test harness network bind. No packages were installed.
- **Status:** fixed in branch, live post-publish proof unavailable; faculty decision remains **NO-GO / HOLD**.

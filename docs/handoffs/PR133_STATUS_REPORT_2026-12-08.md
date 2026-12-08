# PR #133 Engineering and Repository Status Report

**Date:** 2026-12-08
**Branch:** `codex/first-person-delivery-withdrawal`
**HEAD:** `acc742241b4ed7d0726a46412aea69570f286ec2`
**Remote tracking:** `origin/codex/first-person-delivery-withdrawal` points to the same HEAD

## Executive status

PR #133 is **not fully committed and is not yet release-ready**.

The branch itself is synchronized with its remote tracking branch, but the working tree is dirty:

1. `backend/tests/integration/test_graph_scope_walk_and_offsets_disposable.py` has an unstaged, pre-existing two-line modification adding `tenant_id="a"` and `corpus_id="one"` to a disposable graph test.
2. `docs/handoffs/PR133_NONHUMAN_ENGINEERING_AUDITS_2026-12-08.md` is an untracked audit handoff containing the completed remaining-lane audit append.
3. `docs/handoffs/PR133_STATUS_REPORT_2026-12-08.md` is this newly created, untracked status report.
4. `.claude/tasks/PR133_EVALUATION_RELIABILITY_AUDIT_2026-12-08.md` exists in the workspace but is not tracked by Git.

No commit, staging operation, push, merge, deployment, production mutation, hosted-system mutation, or human-review packet edit was performed in this status pass.

## Git verification

The following checks were run on the current repository:

| Check | Result |
|---|---|
| Current branch | `codex/first-person-delivery-withdrawal` |
| Current HEAD | `acc742241b4ed7d0726a46412aea69570f286ec2` |
| Remote alignment | Local HEAD equals `origin/codex/first-person-delivery-withdrawal` |
| Worktree | Dirty: one modified tracked test and two untracked audit documents now visible |
| `git diff --check` | Passed |
| Corrected Ruff check on inspected audit paths | Passed |
| Commit readiness | Not ready to claim committed until intended files are reviewed, staged, and committed |

The latest committed history includes `acc742241 docs: record real qdrant rollback evidence`, preceded by the PR #133 evidence and governance commits shown by `git log -8 --oneline --decorate`. The new audit documentation is not part of that history.

## Engineering audit results

The five previously completed groups were not rerun: ingestion-lifecycle, graph-ontology, runtime-serving, editorial-media, and egress-workers. The three remaining non-duplicated lanes were audited on the current HEAD with bounded local checks.

### 1. Canonical evidence — `PARTIAL`

**Fresh evidence:** 168 passed, 4 skipped in 3.44 seconds across the canonical adapter, first-person parity, grounding, evidence contract/governance, supersede-route, and governed Memgraph projection tests.

**What is working:**

- Canonical adapter checks refuse incomplete or mismatched release identity, evidence identity, source version, content hash, quote text, speaker identity, rights, and unverified chunker metadata.
- Citation freshness and legacy withdrawal fencing are implemented.
- Cached first-person results can be bypassed and retried after canonical drift.
- Dead-letter recovery requires a strictly higher pending successor and records an append-only supersession audit row.

**Open blockers:**

- No current exact-candidate real-store delivery replay was run.
- No concurrent lease-expiry, claim, supersede, stale-cache, or withdrawal race was proven.
- No hosted migration/version or hosted withdrawal evidence was collected.
- The prior advisory malformed first-person output-rail concern remains unresolved until the complete current-head matrix is run.

### 2. Privacy and erasure — `PARTIAL`

**Fresh evidence:** 117 passed in 3.16 seconds across compliance logging, memory erasure, GDPR parity, Second Brain export pagination, canonical-memory APIs, learning-path stores, and learning-path APIs.

**What is working:**

- User/tenant-scoped canonical-memory operations and stable cursor-based export helpers are present.
- Second Brain vector and database deletion paths are explicit and retry-aware at the local contract level.
- Compliance-log erasure and retention behavior is covered by focused tests.
- Learning-path consent and user scoping are covered by focused tests.

**Open blockers:**

- The Edge export explicitly reports `snapshot_consistent: false` and `export_complete: false`.
- The Edge export documents omitted queue payload fields and excludes encrypted Second Brain vault nodes/relationships.
- No hosted Edge invocation or full cross-store account-deletion drill was run.
- Queue, pending-extraction, worker-retry, cache, compliance-log, vault, vector, and external-projection erasure was not proven as one idempotent hosted workflow.
- Privacy-owner/legal sign-off is still required for retention and pseudonymous tombstone behavior.

### 3. Evaluation and reliability — `PARTIAL`

**Fresh evidence:** 115 passed in 6.42 seconds across governed retrieval evaluation, review packets, collection fingerprints, release manifests, alerting, observability, outage matrix, and CI invariant tests.

**What is working:**

- Review-packet creation requires a nonempty collection fingerprint.
- Paired graph-ablation arms require stable replays and reject mechanical failures.
- Evaluation records evidence fingerprints and marks human quality as unverified until human review exists.
- CI contains explicit timeouts, pytest fault-handler timeouts, load-concurrency gates, and workflow cancellation controls.

**Open blockers:**

- No fresh exact-candidate Qdrant collection fingerprint or graded manifest was produced.
- No approved human answer, citation, or attribution labels were available.
- No complete CI workflow run was executed in this audit.
- No hosted SLO, alert-routing, provider-outage, or production-load evidence was collected.
- Workflow cancellation may discard in-flight evaluation artifacts unless cancellation/partial-artifact state is made explicit.

## Validation notes

The corrected Ruff invocation passed for all inspected canonical, privacy, evaluation, reliability, and associated test paths. `git diff --check` passed. The focused pytest processes emitted background graph-warmup logging-after-capture errors after assertions completed; these did not alter the pass counts but remain a reliability limitation to address in a full candidate/CI run.

Prior checkpoint evidence that references `e5057fe6636c0c5d4dcf692bf3791540c6874988` is historical and must not be treated as exact-current-HEAD evidence.

## Readiness decision

**Engineering audit disposition:** The remaining lanes are documented, but all three are `PARTIAL`.
**Git disposition:** The branch is synchronized with origin but the worktree is dirty and the audit artifacts are not committed.
**Release disposition:** Do not claim PR closure, release authorization, hosted readiness, privacy/legal certification, or production readiness.

## Next actions required

1. Review the pre-existing graph test modification and decide whether it belongs in this PR or should be reverted separately.
2. Review and stage the completed audit handoff and this status report if they are intended repository artifacts.
3. Decide whether the untracked audit plan should be committed, ignored, or retained only as workspace provenance.
4. Run the exact-candidate canonical delivery/withdrawal race and full cross-store privacy erasure drill.
5. Generate a fresh governed-retrieval collection fingerprint, complete approved human review packets, and run the relevant CI/disposable reliability gates.
6. Only after those results are reviewed should an authorized user request a commit and, separately, any push or release action.

## Current implementation amendment — 2026-12-08

The report above records the pre-implementation state. Since the audit-report commit, the Edge export has been updated locally to conditionally integrate the existing owner-authenticated Second Brain export at `/api/brain/export`. It now reports `vault_export_status`, `vault_export_complete`, and `second_brain_vault`, forwards only the caller authorization and optional request-scoped unlock header, rejects redirects/unsafe endpoint schemes, times out, and withholds payloads containing server or wrapped key material. The prior unconditional vault omission is therefore addressed in code, subject to deployment configuration and hosted verification.

The focused Deno privacy contract suite now passes 14/14, including complete vault inclusion, locked-vault fail-closed behavior, and key-material non-leakage. `git diff --check` also passes. The database snapshot blocker is not closed: the export still uses independent PostgREST reads and truthfully retains `snapshot_consistent: false` and `export_complete: false`. No hosted Edge invocation, security-definer snapshot RPC, immutable export job, or cross-store erasure drill was performed. The privacy lane remains `PARTIAL` and PR #133 is not release-ready.

Current worktree intent is unchanged: do not stage `backend/tests/integration/test_graph_scope_walk_and_offsets_disposable.py`. The privacy implementation, updated handoff, updated status report, and plan are separate working-tree changes awaiting explicit authorization for a separate implementation commit.

## Ruthless current-head verification update — 2026-12-08

The stale counts above were re-run on the current pushed branch. The combined local privacy, erasure, evaluation, reliability, and withdrawal suite passed **256 tests with 1 skip in 10.14 seconds**. The current-head canonical/evidence matrix passed **168 tests with 4 skips in 3.43 seconds**. A background graph-warmup logger emitted post-test closed-stream messages after the canonical assertions; these did not change the result and remain a reliability limitation.

Disposable integration evidence was also collected. The account-erasure assistant race passed on disposable PostgreSQL; the multi-store erasure/restore replay passed with 1 test; and the disposable Redis/Qdrant/PostgREST/Memgraph outage matrix passed **5 tests**. Ruff passed on the inspected privacy, erasure, evaluation, reliability, and outage paths, and virtualenv `compileall` passed. The first broader canonical command was corrected after it referenced a nonexistent test and was blocked before execution by local network-bind policy; the corrected matrix is the 168-pass result above.

The snapshot blocker is not closed. No security-definer RPC has been wired to replace the handler's complete multi-read path, so `snapshot_consistent: false` remains correct. A token-only RPC would be invalid evidence. A real closure still requires an owner-scoped function that assembles every exported section in one SQL snapshot, explicit projections and grants, handler consumption of that RPC result, and adversarial database tests.

Hosted Supabase/function-version evidence, production SLO and alert-routing evidence, approved human-review decisions, and a fresh exact-candidate Qdrant fingerprint remain unavailable from this local workspace. They are not inferred from the passing local/disposable tests. PR #133 therefore remains **PARTIAL** and not release-ready.

# Handoff 2026-12-08: PR #133 session (2026-12-07 07:15 UTC to 2026-12-08)

PR: https://github.com/Harshodai/askmukthiguru-8119b0e8/pull/133, branch `codex/first-person-delivery-withdrawal`.
State at write time: head `f357e6db8`, **draft**, mergeable, 221 commits ahead of `main` (`071b29fe9`), 0 behind, 821 files, +167,938 / -7,665. Working tree clean. Nothing merged, nothing deployed from this branch.

## 1. Blocker nobody has fixed: backend CI has not passed on this branch

`Backend Lint & Test` (`.github/workflows/lint-test.yml`) has not completed successfully on any commit since the 2026-12-07 integration:

| Commit | Result |
| --- | --- |
| `24738532b` (integration) | failure |
| `67dd9c322` .. `b7fe631ab` | cancelled |
| `b7fe631ab` | ran 15:14 to 21:19 UTC = **6 h 05 min, stuck in the pytest step**, cancelled. That is GitHub's 6-hour job limit, not a test failure. |
| `1117b2347`, `e8fd79f91` | cancelled (superseded by the next push) |
| `d2727fe8b` | **in progress**, pytest step since 02:53 UTC 2026-12-08. If it hangs the same way it is cancelled about 08:53 UTC. |
| `f357e6db8` (docs only) | backend job did not run |

The 6 green checks on the PR page (frontend, guards, production contract, load-test policy, Vercel comments; Supabase Preview skipped) do not include backend tests. **"CI green" is false until this job passes.**

Locally the full suite passed on the final code tree (17,458 passed, 2 known failures: `tests/e2e/test_tier1_feature_coverage.py` needs the live stack; `test_concept_graph_requires_aal2_and_blocks_cross_tenant` and `test_ingest_playlist_chord` are order-dependent). So the hang is CI-specific: most likely a test that waits on a network service (Supabase, Memgraph, Redis, Qdrant, MinIO) with no timeout, or a deadlock that only shows under CI's ordering.

Next step: cancel the `d2727fe8b` run, then rerun pytest with `--timeout` (pytest-timeout) or `faulthandler_timeout` so the hung test is named. Add `timeout-minutes` to the job so a hang fails in minutes, not 6 hours. Fix the test, do not raise limits.

## 2. Production changes made this session (all owner-approved in chat)

Supabase prod `ozmjeuqbholoxypfxixb`, applied via MCP. All 32 migrations added on this branch are now in prod (checked with `list_migrations` on 2026-12-08). Ten were applied in this session:

| Repo file | Prod version | When |
| --- | --- | --- |
| `20261207013000_graph_projection_character_coordinates` | `20261207152620` | 12-07 |
| `20261207120000_pdf_orphan_deletion_fence` | `20261207152659` | 12-07 |
| `20261207143000_facilitator_followups` | `20261207152718` | 12-07 |
| `20261207150000_learning_path_objectives_pacing` | `20261207152721` | 12-07 |
| `20261207160000_evidence_delivery_supersede` | `20261207152754` | 12-07 |
| `20261207180000_evidence_enqueue_successor_atomic` | `20261208011304` | 12-08 |
| `20261207182000_facilitator_followups_org_cascade` | `20261208011308` | 12-08 |
| `20261208070000_pdf_orphan_fence_v4` | `20261208024107` | 12-08 |
| `20261208080000_governance_audit_ledger` | `20261208024110` | 12-08 |
| `20261208090000_drop_remaining_user_archives` | `20261208062646` | 12-08 (owner: "drop both archives and apply to prod"; 4 rows permanently deleted, 0 `*archive_2026*` tables left) |

Risks:
- **Version drift.** The ten prod versions differ from the repo file timestamps. A later `supabase db push` / `migration up` compares by version, sees the repo timestamps as unapplied and tries to run them again. Before any CLI push, repair the history (`supabase migration repair`) or apply nothing via CLI. Do not edit applied migration files (Astra finding 5: `20261207120000` was edited in place once; reverted, change moved to `20261208070000`).
- **Schema ahead of code.** Prod schema matches this branch; Railway runs `main`. Checked: `main` code does not reference `pdf_orphan_deletions`, `pdf_source_objects` or `governance_audit_ledger`, so the v4 grant changes (service_role SELECT-only, writes only through SECURITY DEFINER RPCs) do not break `main`. `claim_evidence_delivery` was checked against its prior body before replacement on 12-07.
- Post-apply reads (12-08): `pdf_orphan_fence_version()` = 4; six PDF RPCs SECURITY DEFINER, EXECUTE for `postgres`/`service_role` only; `pdf_fence_seq` has no `service_role` access; state CHECK includes `available`; `deleted_seq` NOT NULL; `governance_audit_ledger` RLS on, `service_role` SELECT/INSERT only, **0 rows**.

Edge function `delete-my-account` (owner: "Patch it now", 2026-12-08): prod version 14 = the live version 13 (deployed 2026-12-02, single `index.ts`) plus `token_usage` in its delete list, nothing else. It is NOT the branch `handler.ts`: that one requires `restore_protection: "confirmed"` from `/api/account/purge-memory`, which only this branch's backend returns (`backend/app/api/memory.py:511`), so deploying it before the merge would fail every account deletion. Deploy the branch version right after PR #133 is merged and Railway runs it. Rollback: redeploy version 13. Smoke: OPTIONS 200, unauthenticated POST 401 `Missing Authorization header`; no authenticated deletion was run.

Railway: per the 2026-12-07 read-only `railway_live_audit.py`, it runs `48f01321a` (on `main`), all services up, no findings. Not rechecked on 12-08. Root `CLAUDE.md` still says Railway is stopped; that line is stale if the 12-07 audit holds.

## 3. What this session shipped on the branch (by commit group)

| Commits | What |
| --- | --- |
| `383636814`..`c78ab2061` | CI fixes (hermetic tests, redacted load seed, fp-write guard false positives), merge of `main`, unified consent stores, analytics denied by default, scope parity check (OPEN-ENG-14), real account-deletion purge drill, egress drill extended to yt-dlp/captions/OCR/playlist task |
| `23684ec0f`, `94504caa4` | Goal re-audit; Opus review acted on (real collection digest, 26.8.6 reopened) |
| `6c3f468fc`..`e5057fe66` | Deterministic tests replace CI timing relaxations (OPEN-ENG-39); release corpus manifest + lineage + rollback drill; network-less PDF parser sandbox (OPEN-ENG-04); fail closed on unsandboxed PDF uploads; PDF bytes stored before registration; untrusted-ingest worker isolated |
| `8ddd6602b`..`b89580b7c` | Release artifact pins fixed; object-storage and Railway egress gateway designs (design only, not built) |
| `24738532b`, `67dd9c322` | Integration of the 12-07 workstreams + Sol P1 boundary fixes (a bulk item keeping playlist params can no longer fan out under a single-video lease) |
| `e0ebbfc63`..`ce92eb70f` | Vercel removed from the repo; root cleaned and Clean Root Policy guarded |
| `663559dc7`, `ca44bc8b4`, `c96360bec`, `49cda9159`, `b7fe631ab` | Code audit of open goal rows; 16 code gaps closed with tests (closure table §J); S3 store proven on real MinIO; governed ritual quotes; evidence delivery supersede; reviewed takedown writes marked for the fp-write guard |
| `1117b2347`, `e8fd79f91` | Astra findings 1-8 fixed with tests. Owner decisions implemented: TU topic/concept graph per tenant+corpus (`tu_graph_v2`, builder requires `--tenant-id --corpus-id`); alias rollback ledger and takedown receipt moved to the durable append-only `governance_audit_ledger`; corpus claim carried into final evidence checks (Opus BLOCK fixed) |
| `d2727fe8b`, `f357e6db8` | Docs: migrations recorded as applied; decision not to import the legacy alias ledger |

Detail per row: `docs/engineering/GOAL_CLOSURE_TABLE_2026-12-06.md` sections I-L. Earlier handoffs from this session: `HANDOFF_2026_12_07_PR133_REVIEW.md` (review brief, scope `b7fe631ab`), `HANDOFF_2026_12_07_CHATGPT_CONTINUATION.md`, `HANDOFF_2026_12_08_ALIAS_LEDGER.md`.

Evidence on the final code tree (local, not CI): focused tests 787 passed / 5 skipped; full suite above; disposable PDF + ledger drill 8 passed + SQL role probe; disposable Memgraph drill 33 passed; ruff 0.15.13 (CI pin) `check` and `format --check` clean.

## 4. Owner decisions taken in this session (do not re-ask)

- Regular merge commit for #133, **never squash**. Merge only with CI green on the head (backend job included), never while pending: Railway deploys from `main` without waiting for CI.
- Remove Vercel from the repo (done). The GitHub "Vercel Preview Comments" check still runs: that is the GitHub app integration, outside the repo.
- TU graph nodes per tenant and corpus (done).
- Alias ledger and takedown receipt in one durable DB table (done).
- Prod migrations: the nine above (done).
- Legacy alias ledger file: **do not import** (29 entries, all test residue; see `HANDOFF_2026_12_08_ALIAS_LEDGER.md`).
- Ritual quotes: no invented `evidence_id`s; registering those clips needs owner corpus approval.
- `FIRST_PERSON_LLM_FALLBACK_ENABLED` stays false.

## 5. Open, in order

1. **Backend CI hang** (section 1). Nothing else matters until this passes.
2. **Independent Astra/Sol review of the final head.** Only Claude Opus reviewed the post-Astra fixes (BLOCK, then fixed). Brief: `HANDOFF_2026_12_07_PR133_REVIEW.md`; update its scope from `b7fe631ab` to the final head.
3. **Review P3, not fixed:** an assistant corpus override is applied without a conflict check, and a missing `assistant_authorized` is treated as authorized. Fix with a test or record an owner decision.
4. Merge authorization from Harsha, then `gh pr ready 133` and `gh pr merge 133 --merge`, then `python3 scripts/ops/railway_live_audit.py`.
5. Before the first alias promotion on Railway: read its Qdrant `/aliases`.
6. Admin re-ingest returns 503 on Railway by design (no ingest worker there).
7. Goal totals (closure table, 2026-12-08): 150 rows; 45 closed, 74 open-engineering, 19 open-human-legal, 12 need release authorization; deduplicated open total 69 (55 engineering, 14 human/legal). No row was promoted in this session.
8. Human gates, unchanged: rights sign-off, native-speaker and clinician review, 299-pair gold labels, speaker sign-off (50 rows), faculty invitations, helpline call verification.

## 6. Traps seen in this session

- Read legacy data before importing it into an append-only table (lesson `L-READ-LEGACY-STATE-BEFORE-IMPORTING-INTO-APPEND-ONLY-1`).
- `TenantContext.scope(tenant)` without a corpus resets to the default corpus; pass the user's corpus claim into final evidence checks. Pass only `corpus_id` at orchestrator/chat_engine, or the explicit `tenant_id` can conflict with the rate-limit middleware's tenant.
- Bolt: a collected relationship's `end_node` is a property-less stub; return child nodes separately. `Session.run`'s first parameter is named `query`; pass Cypher params as a dict.
- Local ruff is 0.17.1, CI pins 0.15.13; run the pinned one before pushing.
- Commit with `/usr/bin/git` and output to a file; the `rtk` wrapper stalls on the post-commit hook. Stage explicit paths only; no force-push.

## 7. Later on 2026-12-08: audit follow-up, final Docker drills (status)

- **Done (detail: closure table section M):** assistant corpus conflict refused; account-erasure guard, `token_usage` erasure, two archives dropped in prod; `delete-my-account` v14 in prod; hosted egress fail-closed and wider attestation canaries; security workflows on every PR, job timeouts and guard; real-store cache-withdrawal and lease-race tests.
- **Docker drills:** all 13 pass on the final working tree. Run drills one at a time; J10 needs the main backend stopped on the 7.7 GiB Docker VM (lesson `L-DOCKER-DRILLS-NEED-A-MEMORY-BUDGET-1`).
- **Still open before merge:** backend CI green on the pushed head (the hang is bounded now; name and fix whatever `--timeout=300` reports), Opus/Astra final review, Harsha's merge go-ahead. After merge: deploy branch `delete-my-account`, run `railway_live_audit.py`, repair Supabase migration history (ten version mismatches).
- **Open engineering, not blocking merge:** URL/book/document/re-ingest tasks do not re-attest egress at task start; OCR URL fetch and cookie extraction are refused on Railway until an egress gateway exists there (YouTube availability stays a direct fetch, it is on the serving path); editorial `runResearch` abort race; `check_wav` data-chunk check; ablation corpus fingerprint; load/SLO evidence is local only.

## 8. Merged and deployed (2026-12-08)

- PR #133 merged to `main` as `c917564b2` (merge commit) at 12:47 UTC, after `Backend Lint & Test` passed on `86b7aa4a2`: 9 batches, 48-240 s each, 29 min job, coverage 75%. No batch hung; the earlier 6 h runs were 25 small batches each re-importing the app.
- Railway: backend and `celery-worker` deployed `c917564b2` (SUCCESS). Startup log: `Serving posture: first_person(route=True bridge=True collection=first_person_v13_shadow fallback=False weak_match=True min_score=2 model=anthropic/claude-haiku-5.5)`. `railway_live_audit.py`: no findings except the memory-cost note. Public backend `https://askmukthiguru-8119b0e8-production.up.railway.app`: `/api/healthz` 200 in 0.47 s; `/api/account/purge-memory` 401 unauthenticated.
- Edge `delete-my-account` version 15 = repo `handler.ts` (needs the backend's `restore_protection: "confirmed"`, now live). OPTIONS 200, unauthenticated POST 401. No authenticated deletion was run.
- Secrets: owner rotated the Sarvam key; `backend/.env.optimized` only ever held an empty `OPENROUTER_API_KEY`; review in `docs/security/HISTORICAL_DOTENV_REVIEW.md`.
- Domain (owner decision 2026-12-08): stay on the Railway domain `askmukthiguru-8119b0e8-production.up.railway.app`; no custom domain is bought until faculty validate and sign off. `api.askmukthiguru.com` stays attached in Railway with no DNS record (NXDOMAIN) and is left as is, because `RAILWAY_PUBLIC_DOMAIN` reads it and detaching it could change behaviour; revisit at purchase.
- Supabase migration history repaired (2026-12-08): 15 rows recorded under apply-time versions were renamed to their repo file versions in `supabase_migrations.schema_migrations` (metadata only, one transaction, matched on old version and name): the five Nov 26-28 evidence/faculty migrations and the ten from this PR. Prod now has 211 rows = the 210 repo migrations + legacy `20260511 create_daily_teachings_bucket`, which has no repo file and is left alone. `supabase db push` no longer sees the repaired migrations as unapplied.
- Open: human gates unchanged (rights, native-speaker and clinician review, gold labels, speaker sign-off, faculty validation).

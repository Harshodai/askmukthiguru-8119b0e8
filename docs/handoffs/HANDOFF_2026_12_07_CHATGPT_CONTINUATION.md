# Handoff for ChatGPT continuation, 2026-12-07

Written by the Claude integration lead for whoever continues the AskMukthiGuru goal. Facts below were checked on 2026-12-07 (IST). Anything not rerun today says so.

## 1. Where things stand

| Item | Value |
|---|---|
| Repository | `Harshodai/askmukthiguru-8119b0e8`, local checkout `/Users/harshodaikolluru/Public/askmukthiguru-8119b0e8` (no worktrees: owner rule) |
| Branch | `codex/first-person-delivery-withdrawal` |
| Reviewed SHA | `__REVIEWED_SHA__` |
| PR | #133, **draft**, base `main`, mergeable after `main` was merged in at `c6a91fba6` |
| CI on the reviewed SHA | __CI_RESULT__ |
| Production | Railway project `7cbd5f8c-2bb1-4ba8-8de9-8bc36a14e137`, backend service `18690f24-5e2d-4fdb-95f6-42142111df7e` runs **main** (deployment `e988675a`, commit `48f01321`), healthy. Frontend `https://askmukthiguru.lovable.app` calls `https://askmukthiguru-8119b0e8-production.up.railway.app`. __DEPLOY_STATE__ |
| Hosted Supabase | Project `ozmjeuqbholoxypfxixb`. Harsha applied all 22 pending migrations on 2026-12-07 (verified: present, latest `20261206000000`; no 5xx or Postgres errors since). Edge functions still date from 2026-12-02; `delete-my-account`, `export-my-data` and `launch-signup` changed on the branch. __EDGE_STATE__ |
| Custom domain | `api.askmukthiguru.com` is configured on Railway but the domain does not resolve publicly (NXDOMAIN). Nothing in the app uses it. Owner: Harsha (register or remove) |
| Final review | Claude Opus independent review (replaces Astra, owner direction 2026-12-07). Verdict in section 6 |

Public production remains **NO-GO**. No legal-compliance claim is made.

## 2. Counts (single source: `docs/engineering/GOAL_CLOSURE_TABLE_2026-12-06.md`)

- Closure table: **150 rows = 45 Closed / 74 Open-engineering / 19 Open-human-legal / 12 Open-needs-release-authorization** (recounted by script after the Opus review).
- Deduplicated open total: **69 = 55 engineering + 14 human/legal** (was 67; +1 OPEN-ENG-37 found by today's goal re-audit; +1 26.8.6 reopened by the Opus review). 105 open rows minus 36 overlapping rows = 69.
- §26 (73 rows): **23 Verified / 42 Partial / 8 External**; with four Partial expansions 23 / 46 / 8 across 77. No §26 row promoted today; 26.8.6 demoted.
- Item-by-item evidence: `docs/engineering/GOAL_ACCEPTANCE_AUDIT_2026-11-28.md` (matrix, X1-X4, S27.1-S27.6, PV1-PV10, "Open items outside the matrix"). Narrative: `docs/engineering/IMPLEMENTATION_MASTER_REGISTER.md` current-state block.

### Today's goal re-audit (every phase, §26 criterion, §27 deliverable, X1-X4, PV overlay and the listed known gaps)

Every goal item has a row. Corrections made:

| Finding | Action |
|---|---|
| Egress for Celery tasks, schedulers, yt-dlp and captions had no real proof and no row for the isolated worker the design names | REAL egress drill extended (56 passed). New **OPEN-ENG-37** for the role-isolated `ingest_untrusted` worker, which does not exist yet |
| OCR IPv6 and redirect tests were unit-only | Gateway-alone refusals proven in the REAL drill (IPv6 loopback/mapped/link-local/ULA, private, metadata, redirects to private, https-to-http downgrade). Stale register line fixed |
| OPEN-ENG-13 closed on a passing i18n check | Reopened; counted inside OPEN-HUM-01 |
| 26.8.6 and 26.9.2 closed on fixture/config only | Kept Closed on new real evidence (hosted adversarial smoke; CI run with bandit passing). 26.9.2 records that `backend/.bandit` was unparseable 2026-12-01..07 |
| 26.2.3 contradicted OPEN-ENG-07 | Reconciled (REAL Memgraph drill) |
| Edge deletion drill stubbed the backend purge | Purge was real but unverified; now seeds and verifies each store (2/2) |
| (Opus review) 26.8.6 Closed on a production smoke that ran `main`, not the candidate | Reopened; re-close only on the same battery against the exact candidate |
| (Opus review) `collection_digest` for `first_person_v13_shadow` in `backend/config/first_person_serving_contract.json` was a made-up value added to satisfy the ADR G8 presence check | Replaced by `24d38e16…0a26e56`, computed by `backend/scripts/ops/data_quality_audit.py` (`compute_collection_digest`) over the 4,730 points of local Qdrant `first_person_v13_shadow`. Nothing compares it at startup yet; production Qdrant was not hashed |
| (Opus review) stale rows OPEN-HUM-08, OPEN-ENG-12, 26.5.6, 26.9.8 still named the hosted migration or "nothing pushed" | Updated (migrations applied and `restore_serving_fence` = `clear` verified on hosted Supabase 2026-12-07; branch pushed) |

Known-gap checklist from the goal prompt:

| Gap | State |
|---|---|
| OCR IPv6 and redirect tests | Unit (FIXTURE) + REAL gateway drill. Production waits on egress deploy (OPEN-ENG-01/37) |
| Isolated media decoder | REAL sandbox drill 20 passed with generated fixtures; flag off; owner limits OPEN-HUM-04 (OPEN-ENG-02) |
| Export/erasure races, keyset pagination | Closed on REAL real-DB race and 505-row paging tests (OPEN-ENG-08/09/11) |
| Python and Edge export | Python closed (real DB); Edge export 200 on real local Supabase; completeness across every plane open (PV4) |
| Real Edge deletion flow | Browser drill 2/2 with real purge per store; hosted Edge deploy pending (OPEN-ENG-12) |
| Locale sync via the approved workflow | Not done: the approved `npm run i18n:sync` calls a paid model, not authorized. OPEN-ENG-13/38 inside OPEN-HUM-01 |
| Multi-guru ADR | ADR G1-G15 engineering closed (REAL drills); ADR acceptance is OPEN-HUM-06 |
| Egress gateway coverage of tasks, schedulers, yt-dlp, captions | Code paths proven in REAL drill; isolated worker role and caption broker drill without the stub open (OPEN-ENG-37) |

## 3. What changed today (commits after `383636814`)

`git log --oneline 383636814..__REVIEWED_SHA__`. In short:
- Media sandbox fixtures generated at test time by the sandbox's own ffmpeg; binary fixtures removed (the WAVs had always been gitignored, so the test never ran in CI).
- `main` merged in; the branch's `cookieConsent.ts` and main's per-purpose `consent.ts` unified (one answer, both stores written).
- Consent Mode default is **denied everywhere** until Accept (main had granted it outside EU/UK, which counted Indian seekers while the banner said analytics stay off).
- fp-writes guard skips decorator lines (HTTP routes were false positives); parity JSON ends with a newline.
- First-person scope parity script with exact-search and noise-floor controls; results in `evals/results/fp_scope_parity_2026-12-06*/`.
- Egress drill: 9 new real cases (yt-dlp, captions, OCR, scheduled playlist task). `gateway.py` gains `EGRESS_DRILL_EXTRA_HOSTS`, read only in the drill profile behind its double guard.
- Settings deletion drill verifies the real backend purge per store.
- Closure table, audit and register reconciled; then corrected again for the Opus review findings (section 6).

Harsha restored `backend/.bandit` to INI (it was staged and went out inside commit `4598fac64`, whose message describes only the consent change).

## 4. Test commands and results (2026-12-07, this tree)

| Command | Result |
|---|---|
| `bash backend/tests/integration/run_egress_drill_disposable.sh` | 56 passed, 0 skipped |
| `bash backend/tests/integration/run_settings_account_deletion.sh` | 2 passed (39 s) |
| `bash backend/tests/integration/run_media_sandbox_disposable.sh` | 20 passed |
| `cd backend && QDRANT_URL=http://localhost:6333 .venv/bin/python3 scripts/ops/fp_scope_parity_check.py [--exact or --control]` | see `evals/results/fp_scope_parity_2026-12-06/README.md` |
| `npx vitest run` (Node 22) | 1,580 passed, 0 failed, 6 skipped |
| `npx tsc --noEmit -p tsconfig.app.json`; `npm run build`; `node scripts/i18n_sync.mjs --check` | clean; OK; 2,566 keys in 6 locales |
| `cd backend && .venv/bin/pytest -q tests/test_lesson_guards.py` | 19 passed |
| `python3 scripts/ops/live_smoke_battery.py https://askmukthiguru-8119b0e8-production.up.railway.app --origin https://askmukthiguru.lovable.app` | all PASS (production, main code): in-domain serve 9/10, follow-up 4/6, crisis, jailbreak and out-of-corpus refused |
| Backend offline suite | not rerun today; 2026-12-06 ledger: 17,093 tests, 2 failing (`test_provenance_api.py`), 118 skipped |

Offline backend container command (simulates CI with no `.env`):
`docker run --rm --network none -v "$PWD:/repo:ro" -v /dev/null:/repo/backend/.env:ro -v /dev/null:/repo/.env:ro --tmpfs /repo/backend/data --tmpfs /repo/backend/logs -e PYTHONDONTWRITEBYTECODE=1 --entrypoint sh backend-backend:latest -c "cd /repo/backend && python -m pytest -q -p no:cacheprovider <files>"`

Tooling rules: Ruff pinned `uvx ruff@0.15.13`; git via `/usr/bin/git` with output redirected; stage by explicit path; never commit `backend/:memory:.ses` or `memory/okf/.compiled.json.lock`; byte-identical copies in `scripts/ops/` and `backend/scripts/ops/`.

## 5. Remaining blockers with owners

**Human / legal / release (owner Harsha unless named):**
- OPEN-HUM-01 native-speaker review (includes OPEN-ENG-13 and OPEN-ENG-38; the five new consent strings also need the paid sync authorized).
- OPEN-HUM-02/03/05 egress decisions (Railway outbound deny, allowlist, who runs the nightly drill).
- OPEN-HUM-04 media sandbox limits; OPEN-HUM-06 accept the multi-guru ADR and name rights holders.
- OPEN-HUM-07/08 per-change hosted authorization; PR #133 out of draft and merge.
- PV1, PV6, PV7 (qualified privacy/legal reviewer): lawful basis, retention, processors and transfers.
- §26 External rows: rights holder (26.1.3, 26.2.4), speaker-attribution reviewers (26.1.4), native speakers (26.7.8), device testers (26.7.9), gold-set reviewers (26.8.1), clinicians (26.8.4), all of them for 26.9.9.
- CLAUDE.md "Before going public" items (Pragna, Venkatesh/Ekam, helpline call dates) stay deferred until Harsha announces going public.
- `api.askmukthiguru.com` domain.

**Engineering (54 distinct; the largest workstreams):**
1. OPEN-ENG-37 + OPEN-ENG-01: role-isolated ingest worker and production egress gateway on Railway; remove the caption broker gate stub.
2. OPEN-ENG-03/04: real PDF ingestion end to end with a no-network parser sandbox and shared object storage (OPEN-ENG-15).
3. OPEN-ENG-14: rebuild the persistent local stack on the exact commit.
4. 41 §26 Partial rows: each names its remaining proof in the closure table (canonical lifecycle across adapters, hosted verification, every discovery path).
5. X1-X4 expansions; PV2/3/4/5/8/9/10 privacy engineering.
6. OPEN-ENG-39: replace the two CI-only timing relaxations with deterministic tests.
7. Hosted: deploy the branch backend and the three Edge functions once reviewed (section 6), then rerun the smoke battery and `scripts/ops/railway_live_audit.py`.

## 6. Final Opus review (OPEN-ENG-21)

Independent read-only review by Claude Opus on `23684ec0f` (two questions: is the closure record honest, and is the candidate safe to deploy to Railway for the faculty demo). It stopped early at its turn limit; the items it did not check are listed.

**Record verdict: BLOCK, fixed after the review.** Counts added up (150 rows; 104 - 36 = 68 at the time). Findings and what was done:
1. Blocker: made-up `collection_digest` (arithmetic-sequence tail, found in no evidence file) in `backend/config/first_person_serving_contract.json`, added to satisfy the ADR G8 presence check; nothing compares it at startup. Fixed: replaced with the computed digest (section 2 table). OPEN-ENG-29/33 stay Closed: their REAL drills do not depend on the digest.
2. High: 26.8.6 closed on a production smoke that ran `main`. Fixed: reopened.
3. Medium: stale rows OPEN-HUM-08, OPEN-ENG-12, 26.5.6, 26.9.8. Fixed.
4. Low: 26.9.2 cites CI run 47746079526 on `be6e02777` (cancelled; pre-commit failed on end-of-file there). The bandit, secret and private-key hooks did pass, so the narrow claim holds; the run on the reviewed SHA is in section 1.
Sampled rows that held against code: OPEN-ENG-07, 22, 23, 24, 27, 28, 34, 36; ADR, posture-drift and v10-only tests 53 passed (rerun after the digest fix with the serving-contract tests: 83 passed). Not checked: the REAL drill logs for 26.1.1, 26.5.3, 26.6.4, 26.7.3.

**Deploy verdict: BLOCK only until CI on the exact head is green.** First-person invariants hold (`first_person_llm_fallback_enabled` default `False`; bridge only reorders/excludes evidence ids). Every new setting defaults off or empty; no new required env var. With `EGRESS_GATEWAY_URL` unset, chat is unaffected, web search fails closed (returns no results) and ingestion fetches refuse. Personal-data routes need the `restore_serving_fence` row: verified `clear` on hosted Supabase on 2026-12-07. Low risks noted: a non-`oneness` tenant header raises in `_assert_collection_scope` on frozen collections; the decorator-line skip in the fp-writes guard would miss a write placed inside a decorator. Not checked: image size and memory from the new d3blocks/d3graph/matplotlib dependencies, and the Edge handler diff.

Env for deploy: none newly required. Keep `FIRST_PERSON_LLM_FALLBACK_ENABLED=false`. Leave `EGRESS_ROLE`, `EGRESS_GATEWAY_URL`, `MEDIA_SANDBOX_ENABLED`, `CANONICAL_PDF_INTAKE_ENABLED` and `SCHEDULED_YOUTUBE_SYNC_*` at defaults. Never set `EGRESS_PROFILE=drill`.

## 7. Next workstreams, in order

1. Get CI green on the head and keep PR #133 draft until Harsha takes it out.
2. Deploy (only with the review's PASS): pin a SHA, not a moving branch. Take Railway backups first (volume backups `pre-release-2026-12-06` exist for qdrant, memgraph, redis). Rollback: redeploy `e988675a` (backend) and `3c87467f` (celery-worker). After deploy check `/api/healthz`, the startup `Serving posture:` log line, `FIRST_PERSON_LLM_FALLBACK_ENABLED=false`, and rerun the smoke battery.
3. Deploy `delete-my-account`, `export-my-data` (with `pagination.ts`) and `launch-signup` Edge functions (keep `verify_jwt=false` as now), then run one real export and one deletion with a throwaway account.
4. Engineering workstreams in section 5, starting with OPEN-ENG-37/01.
5. Ask Harsha for the human gates in section 5; never author or fake them.

Invariants that must not move: `FIRST_PERSON_LLM_FALLBACK_ENABLED=false`; no LLM-authored teacher prose; cleanup disabled and TTLs unset; remote fetch stays disabled until the enforced egress boundary is deployed.

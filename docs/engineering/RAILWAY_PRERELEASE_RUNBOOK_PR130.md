# Railway Pre-Release Runbook & Blocked External Gates (PR #130)

> **Environment note:** Railway environment `production` in project `resilient-embrace` (`7cbd5f8c-2bb1-4ba8-8de9-8bc36a14e137`) currently serves as the owner's pre-release staging target.
> **Boundary rule (§25):** This document was prepared from read-only inspection (`railway status --json`, `gh api`). Do **not** merge PR #130, apply live migrations, trigger deployments, enable public flags, set media retention TTLs, or mutate live stores without explicit owner authorization.

---

## 1. Read-Only Deployed State & Merge Trigger

Observed read-only on `2026-11-29`:

| Component | Current Verified State |
|---|---|
| GitHub `main` branch protection | `protected: False`, `required_status_checks: []` (PR CI checks do not hard-block merge in GitHub settings) |
| API service (`askmukthiguru-8119b0e8`, `18690f24-5e2d-4fdb-95f6-42142111df7e`) | Deploy `47b942a8-6549-4c9c-8b55-34fecdf2af20` (`53dbb7dc1fbc35c798151358c4c77470ee667441`), `branch=main`, `sleepApplication=true`, `startCommand="python start_railway.py"`, `healthcheckPath="/api/healthz"`, `healthcheckTimeout=330`, `drainingSeconds=60`, `2 vCPU / 6 GB` |
| Worker service (`celery-worker`, `9ac523d7-4eae-4db5-9b2a-37906634203b`) | Deploy `33e819f9-023e-4858-bf36-c3d2d8fe9238` (`53dbb7dc1`), `SERVICE_TYPE='celery-on-demand'`, **`cronSchedule="0 0 * * *"`**, `restartPolicyType="NEVER"`, `CELERY_CONCURRENCY=1`, `CELERY_SHUTDOWN_GRACE_SECONDS=20`, `drainingSeconds=30`, `2 vCPU / 3 GB` |
| Managed stores (`resilient-embrace` / `production`) | `Redis` (`0.5 vCPU / 500 MB`, `--save 60 1`), `Memgraph` (`1 vCPU / 1 GB`), `Qdrant` (`1 vCPU / 1.5 GB`) |

### Merge Impact & Safe-to-Merge Guard
- Merging PR #130 into `main` triggers immediate Railway builds/deploys for both `askmukthiguru-8119b0e8` and `celery-worker` because both watch `/backend/**` on `branch="main"`.
- New flags in `backend/app/config.py` default off/empty (`CANONICAL_EVIDENCE_COLLECTION=""`, `CANONICAL_EVIDENCE_*_ENABLED=false`, `CANONICAL_CHAT_LOCAL_ENABLED=false`, `EDITORIAL_MEDIA_ROOT=""`, `EDITORIAL_MEDIA_RETENTION_ENABLED=false`, `EDITORIAL_MEDIA_*_TTL_HOURS=None`). While un-provisioned, production serving remains strictly fail-safe (no canonical Qdrant write, no media retention deletions), yet PR #130 MUST NOT be merged (`NO-GO`) until the owner authorizes the Railway pre-release window or pauses auto-deploy on `main` while applying the 13 migrations (`20261126130000`–`20261128121000`), switching `celery-worker` from `0 0 * * *` cron to continuous mode, and attaching shared `EDITORIAL_MEDIA_ROOT` storage.
- See [GOAL_ACCEPTANCE_AUDIT_2026-11-28.md](GOAL_ACCEPTANCE_AUDIT_2026-11-28.md) for the historical pre-reconciliation baseline; current PR #130 verification lives on the exact head commit status checks and `docs/engineering/IMPLEMENTATION_MASTER_REGISTER.md`.

---

## 2. Required New Settings & Secret Separation (No Values)

- **Preserve existing secrets untouched:** `ANON_SESSION_HMAC_SECRET`, `BENCHMARK_SECRET` *(API)*, `BRAIN_KEK`, `FACEBOOK_CLIENT_SECRET`, `GOOGLE_CLIENT_SECRET`, `HF_TOKEN`, `JWT_SECRET`, `MEMGRAPH_PASSWORD`, `META_VERIFY_TOKEN` *(API)*, `METRICS_SCRAPE_TOKEN`, `NEO4J_PASSWORD`, `NIM_API_KEY`, `OPENROUTER_API_KEY`, `QDRANT_API_KEY`, `QDRANT_READ_ONLY_API_KEY` *(API)*, `QDRANT_WRITE_API_KEY` *(Worker only)*, `REDIS_PASSWORD` *(API)*, `REDIS_URL`, `SARVAM_API_KEY`, `SMTP_PASSWORD`, `SUPABASE_ANON_KEY`, `SUPABASE_KEY`, `WHATSAPP_VERIFY_TOKEN` *(API)*.
- **Pre-release canonical/editorial variables (absent live on `2026-11-29`):**
  - `CANONICAL_EVIDENCE_COLLECTION` -> dedicated `governed_evidence_*` Qdrant collection (`1024`-dim `passage_dense`, never `first_person_v*` or `spiritual_wisdom_contextual`).
  - `CANONICAL_EVIDENCE_DOCUMENT_INTAKE_ENABLED`, `CANONICAL_EVIDENCE_TIMED_CAPTION_INTAKE_ENABLED`, `CANONICAL_EVIDENCE_MEMGRAPH_PROJECTION_ENABLED`, `CANONICAL_EVIDENCE_OKF_PROJECTION_ENABLED` -> keep `"false"` until `PROJECTION_CONSTRAINT` and schema migrations exist; opt in per rehearsal scope.
  - `CANONICAL_CHAT_LOCAL_ENABLED` -> leave `"false"` on `IS_PRODUCTION=true` until canonical collection is populated.
  - `EDITORIAL_MEDIA_ROOT` -> configure shared durable path across API and worker before enabling live renders.
  - `EDITORIAL_MEDIA_RETENTION_ENABLED="false"`, `EDITORIAL_MEDIA_COMPLETED_TTL_HOURS` unset, `EDITORIAL_MEDIA_SUPERSEDED_TTL_HOURS` unset (mandatory pending owner approval).

---

## 3. Preconditions, Ordered Migrations & Recovery Evidence (§25.2)

### Verified Isolated Dry-Run & Recovery Commands
- Local 4-store recovery drills: `python3 scripts/ops/drill_postgres_recovery.py` & `python3 scripts/ops/drill_evidence_recovery.py` (`PG 0.585s, Qdrant 0.331s, Redis 13.129s, Memgraph 0.231s`).
- Live Prometheus/Alertmanager rule syntax check (without mutating live monitor):
  `docker run --rm --entrypoint promtool -v "$(pwd)/infrastructure/prometheus:/etc/prom:ro" prom/prometheus:v2.51.0 check rules /etc/prom/alerting-rules.yml` (`17 rules found`, `SUCCESS`) and `promtool check config /etc/prom/prometheus.prod.yml` (`SUCCESS`).
- Read-only retention guard check: `python3 backend/scripts/ops/cleanup_editorial_media.py` (never pass `--apply` while retention is disabled).

### Preconditions Before Pre-Release Deployment
1. Fresh verified Supabase PostgreSQL backup (`pg_dump -Fc` + `pg_dumpall --roles-only --no-role-passwords`), Qdrant snapshot, Memgraph backup, and Redis RDB snapshot.
2. Apply PR #130 SQL migrations in exact timestamp order (`20261126130000` through `20261128121000`, 13 files):
   1. `20261126130000_evidence_governance.sql`
   2. `20261126131000_evidence_graph_reviews.sql`
   3. `20261126132000_evidence_qdrant_projection.sql`
   4. `20261126133000_evidence_document_intake.sql`
   5. `20261126134000_evidence_okf_reviews.sql`
   6. `20261126140000_editorial_atomic_commit.sql` (`editorial_projects_tenant_required NOT VALID`)
   7. `20261126150000_seeker_feedback.sql`
   8. `20261127020000_editorial_media.sql`
   9. `20261127030000_editorial_multi_clip_media.sql`
   10. `20261127040000_editorial_media_captions_retention.sql`
   11. `20261128000000_scope_conversation_history.sql` (`conversations_verified_tenant` RLS)
   12. `20261128010000_timed_caption_batch_intake.sql`
   13. `20261128121000_scope_whatsapp_history.sql`
3. Provision Memgraph `PROJECTION_CONSTRAINT` and dedicated Qdrant `governed_evidence_*` (`passage_dense` `size=1024`) collection before enabling projections.

### Post-Deploy Smoke Checks & Rollback
1. Verify `GET /api/healthz` -> 200, `GET /api/ready` -> 200, startup logs (`Serving posture:`, `log_budget_headroom`).
2. Run authenticated `/api/chat` and `/api/chat/stream` smoke (`ReleaseManifestPublic` check, withdrawal denial, tenant history isolation) and AAL2 Editorial Workbench save/publish/restart/render smoke.
3. **Rollback:** Roll back Railway binaries to API deploy `47b942a8-6549-4c9c-8b55-34fecdf2af20` and Worker deploy `33e819f9-023e-4858-bf36-c3d2d8fe9238` (`53dbb7dc1`), keep `CANONICAL_*_ENABLED=false` / `EDITORIAL_MEDIA_RETENTION_ENABLED=false`, do **not** globally flush Redis (X35). Note that additive schema tables remain harmlessly unused, while `editorial_projects_tenant_required` (`NOT VALID` CHECK) and `conversations.tenant_id` triggers remain active in PostgreSQL.

---

## 4. Production Verdict & External Owner Action Queue (§27.5–§27.6)

- **Production Readiness Verdict (§27.5):** **`NO_GO`** *(GitHub PR review ready & kept draft; merge NO-GO until authorized; Railway pre-release `PRE_STAGING` conditional on backup + provisioning + smoke; public production `NO_GO`)*.

| Owner / External Gate | What Is Needed | Waiting On / Command Once Ready |
|---|---|---|
| **Rights & IP Sign-Off (`§26.1.3`)** | Dispose `68/751` blank rows in `docs/reviews/2026-11-14-human-gates/04-rights-signoff.csv`, confirm UI/demo media licenses, decide on `99805e84` git-history scrub. | Corpus promotion; re-verify `docs/rights/CONTENT-RIGHTS.md` manifest parity. |
| **Speaker Verification (`§26.1.4`, `§26.2.4`)** | Adjudicate `0/50` in `src/admin/data/speakerValidationPacket.json`, `0/45` speaker conflicts, and `docs/attribution/*.csv`. | Public attribution & approved cross-source eval. |
| **Clinical & Helpline Review (`§26.8.4`)** | Complete `0/8` clinician fields (`docs/safety/FACULTY_CLINICIAN_REVIEW_SIGN_OFF.md`) & live-call verify `03-helplines.csv`. | Clinical release gate (`evals/run_safety_scenarios.py`). |
| **Native-Speaker Indic Review (`§26.7.8`, `§26.2.2`)** | Independent validation across `hi`, `ta`, `te`, `kn`, `ml`, `mr`, `bn` (`02-native-speaker.csv`) & approved Indic ontology aliases. | Multilingual release certification. |
| **Gold Labels & Ablation Eval (`§26.8.1`, `§26.8.3`, `§26.2.7`)** | Complete 3-rater labels for `evals/gold_set_v1/questions.jsonl` (`206` qns), `05-gold-labels.csv`, `06-answer-sample.csv`, draft cases (`X41`). | Run `python3 scripts/ops/run_governed_retrieval_eval.py --ablation ...` on approved corpus. |
| **Physical Device Sign-Off (`§26.7.9`)** | Execute 6-scenario matrix on physical iOS Safari & Android Chrome (`docs/engineering/PHYSICAL_DEVICE_ACCEPTANCE_CHECKLIST_2026-11-27.md`). | Mobile voice & playback approval. |
| **Retention TTLs, Staging Load & Hosted DR (`§26.9.5`–`§26.9.9`)** | Owner approval for `EDITORIAL_MEDIA_COMPLETED_TTL_HOURS` / `_SUPERSEDED_TTL_HOURS`, encrypted backup target, and staging cutover window. | Run `scripts/benchmarks/load_test.py` (`10–100` concurrent) + hosted backup/restore drill against staging. |

# Release Acceptance Handoff — Editorial Production, Voice Mobile & Human Review Gates (2026-11-28)

- **Status:** STAGED FOR OWNER, REVIEWER, AND PHYSICAL-DEVICE SIGN-OFF
- **Companion Evidence:** `docs/engineering/PHYSICAL_DEVICE_ACCEPTANCE_CHECKLIST_2026-11-27.md`, `docs/engineering/EDITORIAL_MULTICLIP_AND_VOICE_ACCEPTANCE_HANDOFF_2026-11-27.md`
- **Binding Rule (Invariant X41):** Unsigned or hardware-untested rows remain pending (`PENDING_DEVICE` / blank); no agent may fabricate device results, assign rights, approve translations, certify speakers, or label gold cases on behalf of reviewers.

---

## 1. Physical iOS Safari & Android Chrome Test Matrix

Status taxonomy:
- `EMULATED_PASS`: Verified automatically via Vitest (`src/test/voiceMobileAcceptance.test.tsx`, `src/test/EditorialRenderPlayer.test.tsx`) and Chromium / emulated device profiles (`tests/e2e/voice-mobile-acceptance.spec.ts`, `tests/e2e/editorial-live-worker.spec.ts`) using mocked `MediaRecorder` / `speechSynthesis` or local test streams.
- `PENDING_DEVICE`: Requires physical iPhone (iOS Safari) and physical Android phone (Android Chrome) with real microphone, speaker/Bluetooth hardware, soft keyboard, and authorized local `/api/speech/stt` & `/api/speech/tts` services. **No physical device tests were executed in this sandbox.**

| Scenario | iOS Safari (Physical iPhone) | Android Chrome (Physical Android) | Current Automated Coverage |
|---|---|---|---|
| **1. Real Microphone Permission Prompt & Denial Recovery** | `PENDING_DEVICE` — Exercise Allow vs Deny on Safari permission sheet, flip Settings -> Safari -> Microphone back on, and verify `useSpeechRecognition` / `VoiceModeModal` clears spinner cleanly on denial. Record iOS version & build. | `PENDING_DEVICE` — Exercise Allow vs Deny on Chrome permission prompt and reset via Site Settings; verify `aria-pressed` resets to `false` and retry works after grant. Record Android & Chrome versions. | `EMULATED_PASS` (`NotAllowedError` mock in `voice-mobile-acceptance.spec.ts` and `voiceMobileAcceptance.test.tsx`) |
| **2. Observed Recording MIME Type & Authorized Local STT/TTS** | `PENDING_DEVICE` — Record `MediaRecorder.mimeType` (expected `audio/mp4` AAC), confirm `/api/speech/stt` accepts & strips `;codecs=...` parameters against authorized local STT, and confirm `/api/speech/tts` unlocks audio inside the tap gesture. | `PENDING_DEVICE` — Record `MediaRecorder.mimeType` (expected `audio/webm` / `audio/webm;codecs=opus`), verify authorized local `/api/speech/stt` transcription accuracy, and verify `/api/speech/tts` speaker/Bluetooth output. | `EMULATED_PASS` (MIME header sanitization & fallback unit-tested; no paid Sarvam calls executed) |
| **3. Playback Interruption & Barge-In** | `PENDING_DEVICE` — Start Voice/Read-Aloud TTS (and editorial video playback), speak mid-utterance and tap `Interrupt` / `Stop reading`; confirm Safari audio session yields cleanly with AirPods/Bluetooth HFP routing intact. | `PENDING_DEVICE` — Start TTS/playback, trigger voice barge-in and manual `Interrupt`; confirm Android audio focus yields cleanly without feedback loop or stuck playback state. | `EMULATED_PASS` (stubbed `speechSynthesis` & abort handle unit/E2E tested) |
| **4. Background / Foreground Recovery** | `PENDING_DEVICE` — Switch away or lock iOS screen mid-recording, mid-TTS, and mid-editorial video preview; resume Safari tab and confirm clean recovery + next turn works. | `PENDING_DEVICE` — Background Chrome / switch apps mid-recording or stream; return to foreground and verify `visibilitychange` cleanup and next turn succeeds. | `EMULATED_PASS` (`visibilitychange` `hidden`->`visible` & aborted SSE recovery in `voice-mobile-acceptance.spec.ts`) |
| **5. Soft-Keyboard & Viewport Resizing** | `PENDING_DEVICE` — Open iOS keyboard in portrait & landscape on chat composer and Editorial Workbench forms; verify `visualViewport`, `100dvh`, and `safe-area-inset-bottom` keep inputs & primary buttons clickable with zero horizontal overflow. | `PENDING_DEVICE` — Open Gboard / Samsung IME with suggestion strip; verify viewport resize keeps `ChatComposer`, Send button, and Workbench controls unobstructed (`>= 44px` tap targets). | `EMULATED_PASS` (`height: 420` reduced viewport, `scrollWidth <= innerWidth`, touch-target size checks) |
| **6. Caption Accessibility on Mobile Playback** | `PENDING_DEVICE` — Toggle editorial `<video>` native captions and in-player caption readout (`Toggle captions`) with VoiceOver enabled; confirm segment `aria-live` updates announce transitions, caption contrast meets WCAG AA in landscape/portrait, and `Download VTT` / `Download SRT` / `Download JSON` work in Safari. | `PENDING_DEVICE` — Verify TalkBack announcements on `Toggle captions`, `Next Segment`, `Previous Segment`, `missing-caption-coverage` warning banner, and native `<video>` fullscreen captions + file downloads in Chrome. | `EMULATED_PASS` (`EditorialRenderPlayer.test.tsx`, `editorial-multiclip-ui.spec.ts`, live `editorial-live-worker.spec.ts` desktop Chromium) |

### Hardware Sign-Off Template (To Complete on Real Devices)

| Device | OS & Browser Version | Observed `MediaRecorder.mimeType` | Scenarios Passed (`1..6`) | Tester & Date | Failures / Notes |
|---|---|---|---|---|---|
| Physical iPhone | `PENDING_DEVICE` | `PENDING_DEVICE` | `PENDING_DEVICE` | — | — |
| Physical Android | `PENDING_DEVICE` | `PENDING_DEVICE` | `PENDING_DEVICE` | — | — |

---

## 2. Owner Editorial Media Retention Decisions

Editorial render artifact retention is implemented in `backend/services/editorial/media_retention.py` and `backend/scripts/ops/cleanup_editorial_media.py`, wired into `backend/app/config.py:2804-2810`.

### Repository Defaults

| Env Variable (`backend/app/config.py`) | Current Value | Notes |
|---|---|---|
| `EDITORIAL_MEDIA_RETENTION_ENABLED` | `false` (`False`) | Must remain `false` until owner explicitly approves TTL policy. |
| `EDITORIAL_MEDIA_COMPLETED_TTL_HOURS` | **unset (`None`)** | Awaiting owner decision. The completed TTL applies only to artifacts that are no longer authorized for preview. |
| `EDITORIAL_MEDIA_SUPERSEDED_TTL_HOURS` | **unset (`None`)** | **Awaiting owner decision.** Controls expiration of prior renders superseded by a newer script revision (`script_id`). |
| `EDITORIAL_MEDIA_FAILED_GRACE_SECONDS` | `0` | Prunes orphaned artifacts from `failed` jobs once older than grace window (only when retention enabled). |
| `EDITORIAL_MEDIA_INVALIDATED_GRACE_SECONDS` | `0` | Prunes artifacts invalidated by source withdrawal (`withdrawn` / `invalidated`). |
| `EDITORIAL_MEDIA_WITHDRAWN_GRACE_SECONDS` | `0` | Immediate cleanup of withdrawn-source render artifacts once retention is enabled. |
| `EDITORIAL_MEDIA_STAGING_ORPHAN_GRACE_SECONDS` | `900` | Removes abandoned temporary `.part` / staging files older than 15 minutes when enabled. |

### Consequences of Setting the Two Pending TTLs

1. **`EDITORIAL_MEDIA_COMPLETED_TTL_HOURS`** sets the age threshold for completed artifacts without current preview authorization. Playable authorized artifacts remain available.
2. **`EDITORIAL_MEDIA_SUPERSEDED_TTL_HOURS`** sets the age threshold for prior revisions whose exports are already denied. Job and audit rows remain in PostgreSQL.

### Dry-Run Verification & Rollback

- **Dry-run verification command (must always run before any `--apply` execution; performs zero deletions):**
  ```bash
  cd backend && .venv/bin/python scripts/ops/cleanup_editorial_media.py
  ```
  Verify output counts (`completed`, `superseded`, `failed`, `invalidated`, `withdrawn`, `staging_orphans`) match expectation before passing `--apply` (which also still requires `EDITORIAL_MEDIA_RETENTION_ENABLED=true`).
- **Rollback:**
  1. Immediately set `EDITORIAL_MEDIA_RETENTION_ENABLED=false` (and unset `EDITORIAL_MEDIA_COMPLETED_TTL_HOURS` / `EDITORIAL_MEDIA_SUPERSEDED_TTL_HOURS` if revising policy).
  2. Disable any scheduled cron invoking `cleanup_editorial_media.py --apply`.
  3. Any deleted render artifact whose script & source releases remain approved/licensed can be regenerated cleanly by re-queueing the render in the Editorial Workbench (canonical text, cue timings, and source master clips in `/media/sources` are never pruned by render retention).

---

## 3. Human Review Packets Inventory (Unaltered Blank Decision Fields & Provenance)

Per Invariant **X41**, **no packet decision fields were edited or auto-filled**, and source hashes in `docs/reviews/2026-11-14-human-gates/PROVENANCE.json` remain intact.

| Packet / Artifact Path | Scope & Counts | Recorded Entries vs Missing Inputs / Reviewers | Blocking Owner / Reviewer Action |
|---|---|---|---|
| `docs/reviews/2026-11-14-human-gates/01-clinician-crisis-copy.md` + `docs/safety/FACULTY_CLINICIAN_REVIEW_SIGN_OFF.md` | 2 served crisis/distress English copy blocks; Faculty Clinical Protocol 3 open policy decisions + sign-off table (`FACULTY_CLINICIAN_REVIEW_SIGN_OFF.md` Section 6) | `01-clinician-crisis-copy.md`: 2/2 filled by `Harsha (Owner)` (`2026-11-15`). **`FACULTY_CLINICIAN_REVIEW_SIGN_OFF.md` Section 6: 0/8 fields signed (ALL BLANK `[  ]` / `_____`).** | External consulting psychiatrist / clinical psychologist must complete Section 6 (`FACULTY_CLINICIAN_REVIEW_SIGN_OFF.md`) and independently review `01-clinician-crisis-copy.md`. |
| `docs/reviews/2026-11-14-human-gates/02-native-speaker.csv` (+ `evals/first_person/native_language_review_sheet.csv`) | 11 Indic/Romanized safety/prompt-injection/crisis probes (`hi`, `ta`, `te`, `kn`, `ml`; plus `mr`, `bn` in `native_language_review_sheet.csv`) | `02-native-speaker.csv`: 11/11 filled `OK` by `Harsha (Owner)` (`2026-11-15`). No external native-speaker linguist signatures recorded. | Independent native speakers per target Indic language (`hi`, `ta`, `te`, `kn`, `ml`, `mr`, `bn`) needed if independent external sign-off is required before regional launch. |
| `docs/reviews/2026-11-14-human-gates/03-helplines.csv` | 14 India/US/UK crisis & domestic-violence helpline rows | 14/14 rows carry `live_call_made_yyyy_mm_dd=2026-11-15`, `caller=Harsha`, `reached_a_person_yes_no=yes`; legacy `last_verified_by_call` field only populated on row 1 (`Tele-MANAS`). | Re-verify live call currency before production cutover and backfill `last_verified_by_call` if required by audit script. |
| `docs/reviews/2026-11-14-human-gates/04-rights-signoff.csv` + `docs/rights/CONTENT-RIGHTS.md` | 751 media assets across the corpus manifest | **683/751 approved by `Harsha (Owner)` (`2026-11-15`); `68/751` rows BLANK** (empty `decision_approve_exclude_hold`, `reviewer`, `date`, `reason`, including `no_registry_entry` / `UNKNOWN` & external channels such as `Times Now`). Additionally `CONTENT-RIGHTS.md` lists `src/assets/hero-spiritual.jpg`/`.webp` and `public/media/askmukthiguru-product-demo-instrumental.mp3` as unconfirmed and notes 2 third-party PDFs remain in git history (`commit 99805e84`). | Owner must fill the **68 blank rows** in `04-rights-signoff.csv` (`approve`/`exclude`/`hold`), supply written Ekam/Times Now/asset provenance or replace the 2 unconfirmed UI/demo assets, and decide on git-history scrub for `99805e84`. |
| `docs/reviews/2026-11-14-human-gates/06-answer-sample.seed.txt` & `evals/gold_set_v1/*` (+ `evals/first_person/`) | `05-gold-labels.csv` and `06-answer-sample.csv` are **not materialized** inside `2026-11-14-human-gates/` (only 6-line `06-answer-sample.seed.txt` exists). `evals/gold_set_v1/questions.jsonl` contains **206 questions** (`make_task_files.py`, `three_rater.py`, `score_gold.py`, `fit_threshold.py`); SGR policy (`docs/safety/SGR_PILOT_RISK_POLICY_2026_11_21.md`) requires $k \ge 59$ consecutive zero-error validations (5% pilot) / $k \ge 299$ (1% public). | 0 gold-rater verdict files filled here; `evals/first_person/conversation_cases_draft.jsonl` (25 cases), `unanswerable38_draft.jsonl` (38), and `unanswerable60_draft.jsonl` (86) remain `draft` pending owner review (X41). | Materialize `05-gold-labels.csv` / `06-answer-sample.csv` from a fingerprinted live eval run, run 3-rater gold labeling (`evals/gold_set_v1/three_rater.py`), and adjudicate owner review on draft first-person eval rows. |
| `src/admin/data/speakerValidationPacket.json` & `docs/safety/SPEAKER_GATE_SIGNOFF_LEDGER_2026_11_21.md` | Stratified 50-clip voice attribution verification ledger (threshold $\ge 48/50 = 95.0\%$) | **0/50 rows signed** (`initial_correct`, `initial_reviewer`, `initial_notes` all empty). | Human evaluators listen via `/admin/evals?tab=human-gates` (or YouTube timestamp links), complete all 50 verdicts (`y`/`n`/`?`), and export signed ledger. |
| `docs/attribution/*.csv` & `audits/evidence/public_release_phase4_speaker_conflict_review_v2_2026-10-22.md` | `label_40clips_UlOt31lBhLY.csv` (39 clips), `label_UlOt31lBhLY_15min.csv` (152 slices), `pilot_audit_60_quotes.csv` (60 quotes), plus 45 Phase-4 speaker-conflict quarantines (`40` `krishnaji->preethaji`, `5` `preethaji->krishnaji`). | **0/39, 0/152, 0/60, and 0/45 decisions filled**; all 45 conflicts remain `all_quarantined: true` (`public_release_phase4_speaker_conflict_summary_v2_2026-10-22.json`). | Human reviewer must adjudicate the 45 quarantined speaker conflicts and fill speaker verification sheets before lifting quarantine or re-pointing `first_person` collection aliases. |

---

## 4. Hosted Railway Pre-Release Readiness & Named Rollback Plan (`26.9.8`, `OPEN-ENG-15..18`, `OPEN-HUM-07`)

Read-only control-plane check (`railway status`, `railway variables --kv | cut -d= -f1`, `railway deployment list --limit 5` on `2026-12-06`; zero mutations, zero secret values logged):

| Item | Verified Read-Only State (`resilient-embrace` / `production`) | Owner / Pre-Cutover Decision (`OPEN-HUM-07`) |
|---|---|---|
| **Service & Deployment Baseline** | `askmukthiguru-8119b0e8` (`18690f24-5e2d-4fdb-95f6-42142111df7e`) Online in US West at `https://api.askmukthiguru.com` (deployment `e988675a-9b78-4991-8933-c3b348b3279c`); recent `2026-12-03..2026-12-05` deploy entries on API & `celery-worker` are `SKIPPED`. | Authorize target deployment window and candidate SHA; pause auto-deploy on `main` during migration cutover. |
| **`OPEN-ENG-15` (Shared Artifact Storage)** | `EDITORIAL_MEDIA_ROOT` key is defined on API and `celery-worker`, but neither service has a mounted volume or shared object bucket (volumes exist only on `memgraph` and `qdrant`, plus `Redis`; `backend/app/config.py:896`). `CANONICAL_EVIDENCE_*` and `EDITORIAL_MEDIA_RETENTION_*` remain absent (fail-safe off). | Provision private shared object storage or single-service media ownership before enabling live editorial rendering or governed PDF upload. |
| **`OPEN-ENG-16` (Migration Order, DNS, Health)** | Repo contains **201** migrations in `supabase/migrations/` (39 files from `20261126130000` through `20261206000000` vs 165 hosted on Nov 29). | Diff `supabase migration list`, rehearse on isolated backup (`restore_fence*` before API/Edge; `pdf_source_registration` before PDF intake; `multi_guru_evidence_isolation` before multi-guru serving), and verify `api.askmukthiguru.com` DNS + `/api/healthz` + `/api/ready`. |
| **`OPEN-ENG-17` (Worker Cadence)** | `celery-worker` runs on cron `0 0 * * *` (daily UTC midnight `celery-on-demand` in `backend/start_railway.py`), allowing up to ~24h queue wait vs `.railway/railway.ts` continuous `celery-worker` + 1 `celery-beat`. | Confirm daily batch cadence for staging OR approve promotion to continuous worker + single Beat (or 5-minute cron) before live multi-user testing. |
| **`OPEN-ENG-18` (Tracing & Staged Patch)** | `OTEL_ENABLED` is set on API and absent on `celery-worker` (defaults `"true"`), while `OTEL_EXPORTER_OTLP_ENDPOINT` is absent on both (defaults `http://jaeger:4317`, unreachable in Railway). `PrivacyRedactionSpanProcessor` enforces allowlist/blocklist redaction before export. | Configure a reachable OTLP collector or explicitly set `OTEL_ENABLED=false` on both services; clear any stale Railway staged patch before cutover. |

### Named Rollback Plan Summary (`26.9.8`)
Full executable checklist lives in `docs/engineering/RAILWAY_PRE_RELEASE_CHECKLIST_2026-11-28.md` ("Named Rollback Plan") and `docs/runbooks/MIGRATION_ROLLBACK.md` / `docs/runbooks/rollback-release.md`:
1. **Freeze & Inspect:** Pause `main` auto-deploy, halt queued render/ingestion triggers, and discard any unapplied stale Railway staged changeset.
2. **Rollback Services & Flags:** Redeploy the recorded last-known-good `askmukthiguru-8119b0e8` (baseline `e988675a-9b78-4991-8933-c3b348b3279c` / Nov 29 `47b942a8`) and `celery-worker` deployments, revert `FIRST_PERSON_SERVING_POSTURE` to the prior pinned posture (`v13_shadow` / `v10_only` / `v8_bridge`), and keep `CANONICAL_*_ENABLED=false` and `EDITORIAL_MEDIA_RETENTION_ENABLED=false` (`TTL`s unset).
3. **Preserve Withdrawals & Flush Scoped Caches Only:** Keep `source_releases` revocations and `restore_fence` watermarks intact; flush only `mukthiguru:cache`, `mukthiguru:semcache`, and `cache:first_person_exact` via `scripts/ops/flush_cache.py` (never Redis `FLUSHALL`, Invariant X35).
4. **Schema Safety:** Never auto-run `-- REVERT:` SQL; additive tables/columns stay inert on prior binaries, and destructive recovery uses the pre-cutover PostgreSQL/Qdrant/Memgraph backup only if corruption occurred.
5. **Verify:** Confirm `GET /api/healthz` -> 200, `GET /api/ready` -> 200, `Serving posture:` + `log_budget_headroom` boot logs, and revoked-release exclusion under `RELEASE_FILTER_MODE=enforce`.

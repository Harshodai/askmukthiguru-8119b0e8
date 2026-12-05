# GDPR & DPDP Privacy Data Inventory & Engineering Runbook

## Refreshed engineering evidence — 2026-12-05

- **Ordinary account erasure now invokes local compliance-log scrubbing.** The `/api/memory/all` and `/api/account/purge-memory` paths run the logger off the event loop, include the scrubbed-record count in the deletion receipt, and refuse a completed response when the logger is absent or reports an error. A real HTTP-to-JSONL test verifies a preexisting record's raw user ID and nested response/error fields are removed while unrelated safe metadata remains. Both ordinary and admin erasure require a persisted receipt ID, matching status and timezone-aware `deleted_at` before recording the restore high-water marker; a naïve timestamp never reaches that marker.
- **Local JSONL handling:** new writes use a scalar allowlist and omit caller-supplied session IDs and response/error content. Rewrites scrub known nested content and old session IDs from both raw-ID and already-pseudonymized rows; append, retention cleanup and rewrite share process/thread locks; atomic replacement, explicit directory enumeration, primary plus `./logs` fallback handling, Unicode JSONL line handling, and strict failure behavior have focused tests. Admin retry reads only validated failed-tenant metadata from raw or pseudonymous rows, ordered by event time; audit export does not reveal rows under pseudonymous IDs.
- **Honest limit:** `erased:<sha256-prefix>` IDs and prompt hashes are linkable pseudonyms, not anonymization. Tombstone retention is currently durable and has no owner-approved TTL; retention for both fallback and configured paths remains an owner decision. This is a local JSONL safeguard, not proof of erasure from databases, Qdrant, Memgraph, Redis, worker queues, backups, provider processors or hosted logs. GDPR/DPDP legal compliance is not certified.
- **Admin deletion:** requires an audit scrub implementation before beginning. Scrub failure produces an incomplete status and a retryable tenant record; a receipt must return persisted `id`, matching `status` and timezone-aware `deleted_at` evidence. Redis restore-marker errors are surfaced as incomplete for admin deletion. Ordinary account erasure logs a restore-marker error after the durable database receipt is verified; hosted restore behavior during Redis unavailability remains unverified.
- **Evidence:** focused combined local backend suite across 15 files passed **175 tests**; Ruff check and formatting checks passed on changed Python files, as did `git diff --check`. Pytest exits 0 with the known post-exit optional-graph warm-up logging noise. Tests used local files, fakes and disposable fixtures; no hosted deletion, retention change or backup restore was performed.

> **Scope & Truthfulness Notice:** This runbook documents **implemented technical controls** observed in the repository alongside **external legal, DPO, and owner governance gates**. Passing unit/integration tests verify code-level behavior against mocks or local fixtures; they do **not** constitute legal certification of GDPR or DPDP Act 2023 compliance.

## December 5 local evidence correction

- Sign-out/session-expiry browser controls clear account-bound profile, voice, reminder and practice-history preferences while retaining theme/language; focused frontend tests and typecheck passed on the local branch. This does not establish deletion of server-side data.
- Historical checkpoint: at that point ordinary account deletion did not scrub compliance logs. The **Refreshed engineering evidence** above supersedes that implementation status and records the actual route-to-JSONL test and current limitation.
- The earlier 12-, 162-, 174-, 236- and 248-test counts are historical only. The refreshed combined focused suite passed 175 tests; Sol's independent subset passed 102 tests before the final dedicated Redis-failure regression. These are local code tests, not a hosted data-plane audit. Retention/TTL, legal basis, notices, processor/transfer inventory, backup/queue/cache erasure completeness and incident exercises remain open. Jurisdiction-specific conclusions require qualified human review.

---

## 1. Personal Data Planes & Storage Inventory

### 1.1 Relational Tables (Supabase / PostgreSQL)
Verified against `supabase/schema_snapshot.sql` and `supabase/migrations/`.

| Table | Personal Data Category | Erasure (`DELETE /api/memory/all`) | Erasure (`DELETE /api/compliance/audit/sessions/{user_id}` / `cascade_erasure`) | Erasure (`delete-my-account` Edge Function) | Export Coverage |
| --- | --- | --- | --- | --- | --- |
| `profiles` | Account profile metadata (`id = user_id`) | Auth-owned (`delete-my-account`) | Yes (`CASCADE_DELETION_ORDER`) | Yes | `export-my-data` (`profile`) |
| `user_profiles` | Spiritual level, language, topics, favorite teachings | Yes | Yes (`PRIMARY_26_TABLES`) | Yes | `export-my-data` (`user_profiles`) |
| `conversations`, `chat_messages` | Conversation threads & turn history | No (kept unless account deleted) | Yes (`CASCADE_DELETION_ORDER`) | Yes (`deleteConversations`, child first) | `export-my-data` |
| `canonical_memories` | Extracted user memory statements | Yes | Yes (`PRIMARY_26_TABLES`) | Yes | `export-my-data`, `/api/memory/export` |
| `canonical_memory_events` | Memory change audit trail | Yes | Yes (`PRIMARY_26_TABLES`) | Yes | `export-my-data`, `/api/memory/export` |
| `canonical_memory_compaction_snapshots` | Memory rollback snapshots | Yes | Yes (`PRIMARY_26_TABLES`) | Yes | `export-my-data` |
| `memory_audit_events` | Legacy memory state snapshots | Yes | Yes (`PRIMARY_26_TABLES`) | Yes | `export-my-data` |
| `memory_compaction_snapshots` | Legacy compaction snapshots | Yes | Yes (`EXTENDED_USER_TABLES`) | Yes | `export-my-data` |
| `guru_core_memory`, `guru_memories`, `guru_session_summaries` | Legacy core/episodic/summary memory | Yes | Yes (`EXTENDED_USER_TABLES`) | Yes | `export-my-data` (`guru_memories`) |
| `conversation_memories` | Session continuity insights | Yes | Yes (`PRIMARY_26_TABLES`) | Yes | `export-my-data` |
| `user_episodes` | Verbatim Q&A episode log | Yes | Yes (`PRIMARY_26_TABLES`) | Yes | `export-my-data` (`user_episodes`) |
| `study_notebooks`, `study_notebook_items` | Saved study notebooks & Q&A items | Yes (items via `notebook_id` first) | Yes (`PRIMARY_26_TABLES`, items first) | Yes (`deleteStudyNotebooks`, items first) | `export-my-data` (`study_notebooks`, `study_notebook_items`) |
| `user_brain_nodes`, `user_brain_edges`, `user_brain_keys` | Encrypted Second Brain graph & wrapped DEK | Yes (`second_brain.crypto_shred`) | Yes (`second_brain` + `PRIMARY_26_TABLES`) | Yes (`purgeBackendMemory` + table loop) | `/api/brain/export` (requires unlocked vault) |
| `user_personas`, `user_scene_blocks`, `user_skills` | L3 persona, scene blocks, learned skills | Yes | Yes (`EXTENDED_USER_TABLES`) | Yes | `export-my-data` |
| `pending_extractions` | Queued extraction payloads | Yes | — (erased via `/api/memory/all` + `delete-my-account`) | Yes | — (transient queue) |
| `memory_outbox` | Durable memory outbox | Yes (`outbox.delete_user_rows`) | Yes (`EXTENDED_USER_TABLES`) | Yes | Not exported; disclosed as transient processing data |
| `memory_consent_receipts` | Consent grant/revoke ledger | Retained while account active | Yes (`PRIMARY_26_TABLES` on account wipe) | Yes | `export-my-data`, `/api/memory/export` |
| `memory_deletion_receipts` | Erasure attestation receipts | Writes new receipt; retains ledger | Yes (`EXTENDED_USER_TABLES` on account wipe) | Yes | `export-my-data` |
| `seeker_comprehension_signals` | Consent-bound learning comprehension signals | Yes (tolerates unapplied `42P01`/`PGRST205`) | Yes (`erase_seeker_signals` + `CASCADE_DELETION_ORDER`) | Yes | `export-my-data`, `/api/memory/export` |
| `learning_path_progress` | Consent-bound learning path events | Yes (tolerates unapplied `42P01`/`PGRST205`) | Yes (`CASCADE_DELETION_ORDER`) | Yes | `export-my-data`, `/api/memory/export` |
| `whatsapp_account_links` | Masked/encrypted/hashed WhatsApp phone link & consents | Account-level (kept on `/memory/all`) | Yes (`EXTENDED_USER_TABLES` & `CASCADE_DELETION_ORDER`) | Yes | `export-my-data` exports masked number and consent metadata only; ciphertext and linkage hash are excluded |
| `user_healing_progress`, `user_course_progress`, `user_streaks`, `user_retention_cards`, `retention_events` | Course/healing/streak state | — (retained unless account deleted) | Yes (`PRIMARY_26_TABLES` / `EXTENDED_USER_TABLES`) | Yes | `export-my-data` |
| `meditation_sessions`, `notes`, `feedback_events` | Meditation logs, user notes, feedback | — (retained unless account deleted) | `meditation_sessions` in `EXTENDED_USER_TABLES` | Yes | `export-my-data` |
| `chat_sessions`, `chat_queries`, `exit_surveys`, `save_offers`, `cancellations`, `user_roles` | Session, billing exit, RBAC metadata | — (retained unless account deleted) | `chat_sessions`, `chat_queries` in `EXTENDED_USER_TABLES` | Yes | `export-my-data` (`roles` via `export_own_account_roles`) |
| `assistant_access`, user-created `assistants` | Assistant grants and authored assistant content | Auth-owner cascade | Yes | Yes | `export-my-data`; excludes assistant invite codes |
| `push_subscriptions`, `push_devices`, `whatsapp_link_challenges` | Push credentials and one-time linking credentials | Yes or expiry | `push_*` in `EXTENDED_USER_TABLES` | Yes | Not exported; response names the credential/temporary-data exclusions |

> **Schema Integrity Note:** `cascade_erasure.py` also lists historical/aspirational table names (`user_sadhana`, `daily_practices`, `user_pre_practice_logs`, `user_notes`, `user_reflections`, `mood_entries`, `spiritual_journal`, `user_saved_teachings`, `user_notebook_notes`, `memory_entities`) and treats missing relations (`relation ... does not exist`) as 0 rows. Those 10 tables are **not** present in `supabase/schema_snapshot.sql` or `supabase/migrations/`, so `delete-my-account/index.ts` intentionally excludes them so fail-closed deletion does not fail on missing tables.

> **SQL Grant Note (`service_role` DELETE):** `supabase/migrations/20260911000000` and `20260912000000` / `20260912000001` granted `SELECT, INSERT` (without explicit `DELETE`) to `service_role` on `canonical_memory_events`, `memory_audit_events`, `memory_consent_receipts`, and `memory_deletion_receipts`. In Supabase managed runtime, `auth.admin.deleteUser(userId)` triggers `ON DELETE CASCADE` from `auth.users(id)` for FK-linked tables, and `delete_all_memory_endpoint` / `delete-my-account` also issue explicit deletes; verify `service_role` `DELETE` grants in any migration audit before relying on direct PostgREST `DELETE` calls in production.

### 1.2 Vector, Graph, Cache & Local Filesystem Planes

| Plane | Store | User-Owned Data | Erasure Mechanism | Retention Policy |
| --- | --- | --- | --- | --- |
| Global & tenant memory vectors | Qdrant (`global_memory`, `*_memory`, `__tenant_*`) | Embedded personal facts | Filtered delete (`user_id == <uid>`, `wait=True`) in `/memory/all` and `cascade_erasure` | 365d inactivity (`cleanup_stale_qdrant_memories`) |
| Canonical memory vectors | Qdrant (`canonical_memory*`) | Embedded canonical statements | `CanonicalMemoryVectorIndex.delete_all_user(..., all_tenants=True)` + `cascade_erasure` filter delete | 365d inactivity |
| Second Brain vault vectors | Qdrant (`second_brain_vault`) | Encrypted-payload vault embeddings | `SecondBrainService.crypto_shred(user_id)` (`_drop_collection` before DEK delete) | Protected while active; shredded on erasure |
| Personal knowledge graph | Memgraph C++ (Bolt 7687) | `:User {id}` & `:GlobalMemory {user_id}` nodes/edges | `DETACH DELETE` in `/memory/all` and `cascade_erasure` | Deleted on erasure |
| Ephemeral session memory | Redis (`ephemeral:*:{user_id}:*`) + `_lru_fallback` | Turn context | `MemoryServiceV2.clear_ephemeral(user_id, all_tenants=True)` + `SCAN` (`scan_iter`) in `cascade_erasure` | 24h idle (`cleanup_redis_keys`) |
| Seen-clip diversity state | Redis (`fp_seen:{tenant_id}:{user_id}:*`) + `_LOCAL_STORE` | Served clip/video IDs | `_clear_user_seen_clips` in `/memory/all`, `erase_seeker_signals`, and `cascade_erasure` | 90d TTL (`SEEN_CLIPS_TTL_SECONDS`) |
| Exact-answer & personal KG caches | Redis / `exact_cache` + `MemoryServiceV2._KG_CACHE` | Personalized answers & graph projections | `invalidate_user_exact_cache(..., all_tenants=True)` + `invalidate_personal_knowledge_graph_cache` | TTL-bounded; evicted immediately on revoke/erase |
| Compliance JSONL audit logs | Local filesystem (`compliance_audit_YYYY-MM-DD.jsonl`) | `user_id`, SHA-256 `prompt_hash`, operational metadata and deletion status; new records omit response/error text | `ComplianceLogger.pseudonymize_user(user_id)` replaces `user_id` with `erased:<sha256[:16]>` and removes legacy `response_preview`/`error` fields for the target user while preserving event counts and other users | 90d file purge (`cleanup_compliance_audit_files`) |
| Frontend localStorage | Browser (`serene_mind_resume_v1`, `askmukthiguru_profile`) | Meditation resume state, account profile and preferences | Explicit sign-out and session expiry clear account-bound profile, voice, reminder and practice-history fields; only theme/language are preserved. Meditation resume is cleared at sign-out. | 24h TTL on resume payload |

### 1.3 Restore Serving Fence (Rollback Protection)
- **Table:** `public.restore_serving_fence` & `public.restore_replay_markers` (`20261204100000_restore_serving_fence.sql`).
- **Mechanism:** `delete_all_memory_endpoint` and `request_data_deletion` mirror `memory_deletion_receipts.deleted_at` to Redis via `record_ledger_high_water`. If a database backup restore rolls back past the external ledger mark, `auto_fence_if_ledger_behind` closes the fence (`503`) for all personal-data routes until receipts since `snapshot_watermark` are replayed.

---

## 2. Retention & Minimization Rules

- **Authoritative retention schedule:** `docs/runbooks/RETENTION.md` and `docs/operations/memory-plane-inventory.json`, executed daily by Celery Beat (`tasks.retention_tasks.cleanup_retention_data`, 86,400 s).
- **Logging minimization:**
  - `ComplianceLogger` stores SHA-256 `prompt_hash` (`sha256:...`), **never** plaintext user prompts, and no longer writes response or error text. `write_record` also strips legacy `response_preview` and `error` keys from direct callers.
  - Completed admin deletions (`DELETE /api/compliance/audit/sessions/{user_id}`) call `ComplianceLogger.pseudonymize_user(user_id)` so audit line counts (`GET /api/compliance/audit/stats`) are preserved without retaining raw `user_id` or legacy response/error text for that user. Other users' rows remain intact. Session/tenant identifiers and prompt hashes still remain in metadata and need a complete retention/re-identification assessment.
  - `app.sanitization.sanitize_log_input` strips control/newline characters before logging identifiers.
  - Sentry session replay (`src/lib/sentry.ts`) enforces `maskAllText: true`, `blockAllMedia: true`, `maskAllInputs: true`, with `replaysSessionSampleRate: 0`.
  - `search_provenance` (`GET /api/compliance/provenance/search`) returns empty `results: []` (`count: 0`) when an artifact ID does not exist in `ProvenanceOntologyService`, rather than fabricating synthetic provenance manifests.

---

## 3. Third-Party Processors & Subprocessors

| Processor | Purpose in Codebase | Data Shared | Key Guardrails in Code |
| --- | --- | --- | --- |
| **Supabase** | Auth, PostgreSQL, Edge Functions | Account IDs, email, memories, consent/deletion receipts | RLS policies, `service_role` isolation, `export-my-data` (`private, no-store`) |
| **OpenRouter** | Primary LLM generation & Llama Guard input classification (`app/config.py`) | Prompts & consented personalized context | Incognito mode & revoked consent suppress durable personal memory injection |
| **Sarvam** | Optional LLM inference & TTS/STT speech (`app/config.py`) | Prompt/speech text | Watermarking/disclosure on synthetic audio (`WatermarkingService`) |
| **WhatsApp / Meta** | Companion chat & account linking (`20261121100000_whatsapp_account_links.sql`) | Phone hash, masked phone, encrypted phone, chat turns | Separate `sync_history_consent` & `memory_write_consent`; erased on `cascade_erasure` & `delete-my-account` |
| **Brevo (via Lovable Gateway)** | Launch-update confirmation emails (`supabase/functions/launch-signup/index.ts`) | Email address, unsubscribe token | Explicit `consent_to_contact`, email redaction in error logs, 12-month purge (`purge_launch_subscribers`) |
| **Sentry** | Production frontend error tracking & masked error replays (`src/lib/sentry.ts`) | Stack traces, route breadcrumbs, masked DOM snapshots | Gated on `VITE_SENTRY_DSN` + `PROD`; `maskAllText`, `blockAllMedia`, `maskAllInputs` |
| **Railway / Self-hosted Containers** | Backend API, Celery workers, Redis, Qdrant, Memgraph | Runtime state, embeddings, graph nodes, JSONL audit logs | Network/env isolation; retention & cascade erasure targets |

*(Note: PostHog is referenced in historical/evaluation planning documents only and is not integrated in runtime `backend/`, `src/`, or `supabase/` code.)*

---

## 4. Implemented Technical Controls vs. External Legal / Owner Gates

### Implemented Technical Controls (Code-Verified)
1. **Non-fabricated provenance search:** `GET /api/compliance/provenance/search` returns `count: 0` when an artifact is absent (`backend/app/api/compliance.py`).
2. **Consent-gated personal memory & signals:** Memory writes, comprehension signals, and learning-path progress require an active `memory_consent_receipts` row (`memory_consent.py`, `services/seeker/consent.py`, DB triggers).
3. **Multi-plane erasure parity:**
   - `DELETE /api/memory/all` and `DELETE /api/account/purge-memory` purge SQL memory/audit/notebook/signal/progress tables, Qdrant global/canonical/vault vectors, Memgraph nodes, Redis ephemeral & `fp_seen` keys, exact/KG caches, and Second Brain DEKs, writing a `memory_deletion_receipts` row and updating the restore-fence external ledger mark.
   - `DELETE /api/compliance/audit/sessions/{user_id}` runs `memory_service.purge_all_user_data`, `erase_seeker_signals`, `hard_cascade_account_erasure` (including `second_brain.crypto_shred`, `whatsapp_account_links`, non-blocking Redis `SCAN`, and `fp_seen` cleanup), mirrors `memory_deletion_receipts` + restore-fence high-water mark, and pseudonymizes `ComplianceLogger` JSONL records upon completion.
   - `supabase/functions/delete-my-account/index.ts` enforces backend memory purge first (`BACKEND_URL` required), deletes `chat_messages`/`conversations` and `study_notebook_items`/`study_notebooks` child-before-parent, deletes all verified user-owned Postgres tables, and deletes the `auth.users` identity.
4. **Paginated DSAR export:** `supabase/functions/export-my-data/handler.ts` returns owner-filtered relational sections with `Cache-Control: private, no-store`, bounded pagination, `omitted_service_role_sections` when an optional relation cannot be read, and `not_exported_sections` explaining withheld credentials and transient data. This route does **not** represent every personal-data plane: the encrypted Second Brain remains a separate, unlocked `/api/brain/export`; Qdrant, Memgraph, Redis, local files and processor-held records still need a complete access/export inventory and verified pathways. `SUPABASE_SERVICE_ROLE_KEY` is required for service-role-only sections. Local fixture tests do not prove hosted schema/role configuration.

### External Legal, DPO & Owner Gates (NOT Satisfied by Code/Tests Alone)
- **Executed Data Processing Agreements (DPAs)** and Standard Contractual Clauses (SCCs) / cross-border transfer mechanisms with Supabase, OpenRouter, Sarvam, WhatsApp/Meta, Brevo, Sentry, and Railway.
- **EU AI Act Article 50 & Risk Classification Sign-off:** Legal counsel review of Article 50 disclosures, provenance retention period (`retention_policy_days`), and spiritual/wellness risk-tier boundaries.
- **DPO / Grievance Officer Designation & Published Privacy Notice:** Official contact details, DPDP Act 2023 Data Fiduciary registration/thresholds, and SLA verification (e.g., statutory response timelines for DSAR/erasure).
- **Backup Expiry & Restore Drill Governance:** Scheduled verification that cold database/snapshot backups age out within policy and that the restore-fence replay procedure (`scripts/ops/restore_fence.py`) is executed after every restore.
- **Append-Only Receipt Ledger Cascade Behavior:** `memory_consent_receipts`, `memory_deletion_receipts`, `canonical_memory_events`, and `memory_audit_events` intentionally omit `service_role` `DELETE` grants (`test_service_role_grants_migration.py::test_receipts_stay_append_only`) and instead rely on `auth.users(id) ON DELETE CASCADE` during `delete-my-account` (`admin.auth.admin.deleteUser`); confirm `export-my-data` runtime env (`SUPABASE_SERVICE_ROLE_KEY`) is configured in the hosted Supabase project.
# December 5, 2026 privacy engineering checkpoint

- A follow-up audit found profile settings could survive sign-out when other profile fields were already defaults. Explicit sign-out and expired-session handling now reset account-bound profile, voice, reminder and pre-practice data while preserving browser theme/language. Focused tests passed **19** and TypeScript passed.
- New compliance JSONL entries omit response and error text. Erasure scrubs those fields from legacy target-user entries while preserving line counts and other users' rows. Focused erasure tests passed **12**. Session/tenant identifiers, prompt hashes, file backups and processor-held data still need a full inventory; this is not a compliance certification.

- The account export now includes answer text, citations and timestamps by deriving response scope from the authenticated user's exported `chat_queries` IDs. It batches query IDs at 200, paginates responses, excludes evaluator scores/flags/confidence/reasoning, and discloses unavailable sections. Targeted tests prove empty-ID behavior, a 205-ID batch boundary, foreign-query exclusion and 501-row response pagination.
- Account deletion cleans assistant access grants and owned assistants before Auth deletion; the `ON DELETE CASCADE` guard closes the cleanup-to-delete race. The isolated local PostgreSQL test verifies both concurrent FK lock orderings and preservation of curated NULL-owner and other-user rows.
- Research excerpts now have a short-lived signed view token bound to the current actor and organization scope. Revalidation checks live membership and canonical source ID/version/hash and returns no excerpt content. The UI clears on changed/withdrawn evidence or uncertainty and expires the view after 30 seconds.
- Remaining privacy engineering: reconcile the complete deployed schema and data-flow inventory for direct stores, queues, caches, logs, object storage and backups; verify hosted account export/erasure and receipt-backed restore before serving restored personal data; map subprocessors and cross-border transfers; implement and rehearse incident and access-request operations.
- Owner/legal gates: decide lawful basis and consent language per jurisdiction, notices and retention periods/TTLs, backup deletion windows and any legally required exception schedule. Retention remains disabled and TTLs remain unset until an owner decision. These checks do not establish legal compliance.

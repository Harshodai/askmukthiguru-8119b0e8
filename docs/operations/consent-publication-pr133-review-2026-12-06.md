# Consent, notifications, publication and PR #133

## Verified outcomes
- Cookie grant/reject persisted through reload and emitted analytics_storage updates. Permanent settings remain accessible. Necessary hosting and authentication remain independent.
- Preview Chat had no horizontal overflow or JavaScript errors at 390px; signed-out Profile correctly redirected to Auth.
- Isolated Chromium had notification permission granted and its real service worker produced one test notification. This is not signed-in account push or phone-delivery evidence.
- Profile device-save regression tests passed. Web-push tests cover signed-out refusal, authenticated user-scoped upsert and rollback on database refusal; database calls in those tests are mocked.
- Published /launch returned HTTP 200 with the new first-head consent defaults; publication settings confirmed the saved release.
- The exact final authorized signup email to kharshaengineer@gmail.com was reported delivered by Brevo. Provider open telemetry is not proof of human reading or inbox placement.
- Five unmatched older repository migration versions have their effective columns, functions, triggers, service grants and faculty policies already live. No non-idempotent SQL was replayed or version stamps fabricated.

## Remaining verification
- Real signed-in Profile/account push readback needs an authorized session; this external Supabase project cannot provide one here. Test permission, subscription save, remote delivery, destination and unsubscribe separately on a signed-in device.
- Local reminders run while the site is open and save on the device. Native delivery still needs a real phone and configured sender; automatic mount-time prompting was removed.
- Hosted Supabase leaked-password protection remains off. Enable it in Authentication → Password security. The latest scan returned this informational finding; ignored findings were untouched. A deep scan remains available before broad sharing.

## PR #133
https://github.com/Harshodai/askmukthiguru-8119b0e8/pull/133

Observed head: 849df471a82c815c46b18d47a45a2bb03e65e745. Open, conflicted (`mergeable=false`, `dirty`), 585 changed files and 181 commits. Backend Lint & Test and Validate Pre-commit Hooks failed; Supabase Preview skipped. This is a status and migration-inventory review, not a complete 585-file code review.

The following 22 migrations are absent from this checkout and live migration ledger. They introduce runtime-dependent restore fences, access changes and new consumers. No PR migration was applied and no PR was merged.

### Required sequence
1. Resolve branch conflicts and failed checks without bypassing guards.
2. Review complete migration sources, explicit grant order and consent/account-isolation invariants.
3. Run dependency-ordered apply and rollback/recovery checks in disposable staging.
4. Prepare a matching backend deployment, then apply approved migrations through the migration tool. Do not activate restore fences or changed access against the older runtime.

### Pending migration inventory
- 20261204010000_learning_path_reviews
- 20261204020000_grant_owner_scoped_export_reads
- 20261204030000_organization_membership_foundation
- 20261204040000_organization_discovery
- 20261204050000_harden_ingest_jobs_access
- 20261204060000_learning_path_progress
- 20261204090000_research_collections
- 20261204100000_restore_serving_fence
- 20261205110000_restore_fence_personal_data_reads
- 20261205113000_restore_fence_activity_reads
- 20261205120000_restore_fence_memory_rpc
- 20261205130000_restore_fence_memory_relation_reads
- 20261205140000_restore_replay_marker_integrity
- 20261205150000_restore_fence_inventory_guard
- 20261205160000_restore_replay_marker_fence_epoch
- 20261205170000_corpus_gate_rejection_source_coordinates
- 20261205180000_account_erasure_assistant_race_guard
- 20261205190000_sync_first_person_span_release_version
- 20261205200000_canonical_pdf_page_locators
- 20261205210000_restore_fence_mirror_receipts
- 20261205220000_pdf_source_registration
- 20261206000000_multi_guru_evidence_isolation
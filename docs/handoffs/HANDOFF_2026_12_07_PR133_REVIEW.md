# Handoff: PR #133 external review (2026-12-07)

For: ChatGPT / Codex (Astra or Sol review). Written by Claude Code at head `b7fe631ab`.

## What to review

- Repo: `Harshodai/askmukthiguru-8119b0e8`, PR #133, branch `codex/first-person-delivery-withdrawal`, base `main`.
- Scope: `git diff origin/main...b7fe631ab` (50 commits, 770 files, +157k/-6.8k; most of the size is docs, tests and fixtures).
- Head CI at handoff: every check green except `Backend Lint & Test` (still running at write time). Earlier head `49cda9159` had that job cancelled, not passed. Treat backend CI as unproven until GitHub shows it green on the reviewed head.
- PR is still a draft. Do not merge it: merging to `main` auto-deploys to Railway, which does not wait for CI.

## Highest-risk commits (review these first)

1. `ca44bc8b4` Close the code gaps found by the open-row audit (94 files)
   - `ingest_untrusted` queue routing and a dispatch refusal when no worker consumes it (`celery_config.py`, `ingest/youtube_loader.py::_require_untrusted_ingest_worker`, `app/api/admin.py`, `app/api/first_person.py`). Railway deliberately has no such worker, so web and first-person ingest return 503 there.
   - First-person: `_graph_scope` on graph walks (fail closed), canonical adapter behind `first_person_canonical_adapter_enabled` (default off, 3 s timeout).
   - Rejection ledger persistence: `ingest/quality_gate.py`, raising `RejectionLedgerPersistenceError`.
   - PDF orphan fence v3: `ingest/pdf_reconciliation.py`, `canonical_pdf_intake.py`, `scripts/ops/collect_pdf_orphans.py`, migration `20261207120000`.
   - Promotion gate: `atomic_alias_swap(..., promotion_packet=)` requires a verified packet (`services/qdrant_aliases.py`, `services/first_person_release.py`); rollback is exempt.
   - Withdrawal fences: ritual, feedback, notebook, `services/corpus_takedown.py`.
   - Learning paths gain objectives and pacing; facilitator follow-ups.
   - `boto3==1.43.91` added (S3 object store, default backend `local`).
2. `c96360bec`: S3 object store proven on real MinIO; the ritual serves governed quotes when canonical enforcement is on.
3. `49cda9159`: Evidence delivery supersede.
   - Migration `20261207160000` adds an append-only audit table where service_role gets only SELECT/INSERT, and `claim_evidence_delivery` now skips `superseded` rows.
   - Admin routes `/api/admin/evidence/projection/supersede` and `/enqueue-successor`; only SQLSTATE P0001 maps to 409.
   - Runbook: `docs/runbooks/evidence-delivery-supersede.md`.
   - The Memgraph strict `<` delivery-ID fence is unchanged.
4. `b7fe631ab`: `fp-write-ok` markers on two reviewed takedown lines in `corpus_takedown.py`.

## Non-negotiables to check against (from CLAUDE.md)

- No LLM-authored teacher prose at serve time; quotes are exact stored spans; no qualifying evidence means abstain.
- `FIRST_PERSON_LLM_FALLBACK_ENABLED` must stay `false` (binding owner directive 2026-11-23).
- Integrity gate fails closed. On v10+ the field is `source_text_hash`.
- Crisis pre-check and guardrails run before any router or short-circuit.
- FastAPI deps are `async`. Never relax `/metrics`. Admin routes use strict auth plus AAL2.
- The exception ratchet ceiling is 759; it must not rise without owner approval.
- Statuses in `docs/engineering/GOAL_CLOSURE_TABLE_2026-12-06.md` never change on FIXTURE evidence.

## Already verified (by Claude Code, local)

- Full backend suite at `ca44bc8b4`: 17,345 passed, 2 failed. Both failures are pre-existing and documented in `docs/agent/KNOWN_TEST_FAILURES_AND_RUNNING_TESTS.md`.
- Disposable stacks:
  - Memgraph: 30 passed.
  - Postgres+PostgREST PDF fence: 2 passed.
  - MinIO S3: 4 passed.
  - Supersede replay: 4 passed.
  - Queued trace: 12 spans, 0/6 leaks.
  - promtool: SUCCESS.
- Claude Opus reviews: the main diff and the supersede work both PASS, and the P2 findings were fixed.
- Targeted tests after the last fixes: 83 passed, 1 skipped. ruff 0.15.13 check and format are clean, and all lesson guards are clean on the PR files.

## Known gaps (do not report as new; do confirm)

- `enqueue_successor` and its route are mock-tested only, not against real Postgres. Concurrent leases on supersede are untested.
- 11 closure rows remain CODE-class. Each needs a real local drill, not just tests:
  - 26.1.2: canonical adapter run with the flag on.
  - 26.2.3: graph scoping on the other discovery, admin and export paths.
  - 26.3.6: `chat.py:1813` hardcodes `verbatim_evidence`.
  - 26.4.2 / 26.4.4 / 26.4.5: remaining ingestion adapters on the canonical lifecycle and the ledger.
  - 26.4.7: `ingest_corpus_gaps_v13.py:309` sets `duration_ms` from clip length.
  - 26.8.6: smoke battery against the local candidate.
  - OPEN-ENG-14: parity controls.
  - PV3: retention plane.
  - PV8: path inventory.
- 48 rows are HUMAN (rights, native-speaker, clinician, gold labels, speaker sign-off, owner decisions) and 31 are HOSTED. None can close from code.

## Production state changed on 2026-12-07 (already done, outside the PR)

Production Supabase (`ozmjeuqbholoxypfxixb`) received these 5 migrations via the Supabase MCP. They are recorded under new timestamps `20261207152620`..`20261207152754`:

- graph_projection_character_coordinates
- pdf_orphan_deletion_fence
- facilitator_followups
- learning_path_objectives_pacing
- evidence_delivery_supersede

The prod `claim_evidence_delivery` was checked to match the expected prior body before it was replaced. Railway runs `48f01321a` (on `main`), with all services up. The read-only `railway_live_audit.py` gave no findings.

## Asks for the reviewer

1. Correctness and security of the four commits above, especially migration grants and RLS, supersede ordering and locking, the PDF fence race, and the promotion-packet bypass paths.
2. Any path where first-person serving could emit non-verbatim teacher text or skip a gate.
3. Whether the deploy order is safe: migrations are already applied, then the merge deploys the code.
4. Report findings as file:line, severity (P0-P3), a failure scenario, and a fix. Do not edit or merge.

# Known test failures, flakes, and how to run the suite

**Read this before running tests or "fixing" a red test.** Last verified 2026-11-27 on the integrated branch `chore/railway-live-audit-2026-11-27`: full backend suite on the host = **15,773 passed, 1 failed, 77 skipped, 1 xfailed, 2 deselected** in 346 s. Add a row when you find a new one, with evidence; delete a row when it is fixed.

Rules: never weaken, delete or skip a test to make it green. Never raise a guard baseline or the exception ceiling (759) without the owner. Before blaming your change for a red test, rerun it on clean `origin/main` in a temporary worktree (`git worktree add --detach <dir> origin/main`, then remove it).

## How to run

```bash
cd backend && .venv/bin/python -m pytest -p no:cacheprovider -q          # full suite, ~6 min on the host
cd backend && .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_x.py   # one file
npm test -- --run                                                        # frontend (vitest)
```

- Use a **single `-q`**. `-q -q` suppresses pytest's summary line (passed/failed counts), which hid the result once.
- Use the **host venv** (`backend/.venv/bin/python`). Do not run the full suite or model-loading tests inside Docker while the Docker VM has little free memory: on 2026-11-27 measurement runs OOM-killed `mukthiguru-backend` twice (VM had 0.7 to 1.8 GB free, swap empty, other sessions' `codex-*` stacks running). Check `docker stats --no-stream` first; never touch `codex-*` containers or restart `mukthiguru-backend`.
- Run ruff **from `backend/` with relative paths** (CI pins ruff 0.15.13). Running it from the repo root with absolute paths produced garbage output.
- In **zsh**, an unquoted `$VAR` holding several paths is NOT split into arguments. Use `$(cat list.txt)` or an array.
- Start long runs with `run_in_background` and wait for the process; a launcher shell exiting is not the suite finishing.
- Commits run an i18n parity pre-commit hook. If it fails on stale locale keys, run `npm run i18n:sync`; a new UI key must be added to `src/locales/en.json` first. Never `--no-verify`.

## Expected skips (not failures)

- 6 cases in `tests/test_fast_tokenizer_equivalence_2026_11_27.py`: the host venv has `transformers` 4.57.6 and serving uses 5.19, so the 5.x cases skip. Closing this needs the in-image run: `scripts/ops/verify_fast_tokenizer_in_image.sh` (refuses below 3 GB free VM memory).
- 6 cases in `tests/test_model_server_equivalence.py`: they need the real models and only run in the backend image.

## Known failing or flaky tests

| Test | What happens | Evidence (2026-11-27) | What to do |
|---|---|---|---|
| `tests/test_first_person_async_lane.py::test_c20_async_lane_does_not_starve_the_executor` | Load-sensitive timing flake: asserts no asyncio slow-callback warning ("Executing … took 0.126 seconds", threshold 0.1 s). | Clean `origin/main`: passed 1 of 2 runs, failed 1 of 2. Integrated branch: failed 3 of 3 alone and once in the full run, with other sessions' Docker stacks loading the host; passed in an earlier full run. | Superseded 2026-12-07 (OPEN-ENG-39): the test no longer reads the clock or the slow-callback log; it asserts concurrency with a barrier. If it fails now, it is a real serialisation regression, not load. |
| `tests/test_flashrank_rerank.py::test_rerank_with_flashrank` | `assert len(results) == 2` gets 1: the reranker threshold (0.1) filtered one doc ("Keeping top-1, score 0.0122"). | Fails on clean `origin/main` locally and with either `ONNX_TOKENIZER_BACKEND` value when run alone; passed inside one full-suite run (order/state dependent). CI status of this test was not checked. | Pre-existing; not caused by the tokenizer or scaling changes. Investigate separately. |
| `tests/e2e/test_tier1_feature_coverage.py` (19 tests) | `LiveStackError: POST /api/chat transport failure: Connection refused`; every test calls a live backend on `localhost:8000`. | 2026-12-04/05 host full runs on `codex/first-person-delivery-withdrawal`: 19 failed both runs with no backend container on :8000; all other 16,587 tests passed. | Environment-dependent, not a code failure. Start the full stack (`cd backend && docker compose up -d --build`) before counting these, or exclude `tests/e2e` from host-only runs. |
| `tests/test_graph_isolation_okf_revoke_and_library_20261205.py::test_concept_graph_requires_aal2_and_blocks_cross_tenant` | `assert 403 == 401` on the unauthenticated request, only in a single-process full run. | 2026-12-07: fails in full host runs on committed HEAD `b89580b7c` and on the candidate; passes alone. Order-dependent state from an earlier test (auth override or dependency). | Not yet root-caused. CI runs 50-file chunks in fresh processes. Run the file alone to check it. |
| `tests/test_quality_gate.py::test_ingest_playlist_chord` | `ValueError: task_id must not be empty. Got None instead.` (Celery Redis backend), only in a single-process full run. | 2026-12-07: same on HEAD `b89580b7c` and on the candidate; passes alone. Celery app state leaks from an earlier test. | Not yet root-caused; same handling as above. |
| `tests/test_contradiction_resolver.py::TestGenerateAnswerMetadataPropagation::test_generate_answer_propagates_conflict_metadata` | Order-dependent: failed once inside a ~890-test batch. | Passes alone (18 passed). | Run it alone to confirm before treating as a regression; likely shared state with another test. |
| `tests/test_metrics_reachability.py` | Reports "checked 0 files" when run from a git worktree under `.claude/`, because it skips paths containing `.claude/`. | Seen by the scaling-audit agent in `.claude/worktrees/…`. | Run it from the main checkout or a worktree outside `.claude/`. |
| `tests/test_supabase_types_lint.py` | Fails if `src/integrations/supabase/types.ts` lists a table with no migration. | The out-of-band production table `user_brain_keys_archive_20261119` (archived wrapped keys) is re-added whenever types are regenerated from prod. | Remove that block from `types.ts`. Do not add a migration for it. |
| `tests/test_guru_literal_scan.py::test_baseline_matches_the_tree` and `scripts/guards/guru_literal_guard.py` | Fail when `scripts/guards/guru_literal_baseline.txt` is stale ("now 0, baseline 1" for `src/pages/ChatPage.tsx` and `src/pages/guides/SereneMindPracticePage.tsx` on some branches). | Seen on agent worktrees branched from older commits; PR 121 lowered the baseline from 574 to 572. | Lower the baseline to match (never raise it). |
| `src/test/useMetrics.test.tsx` "scopes cached metrics by user ID…" | Flaked once in CI ("expected 5 to be 20"): `waitFor(loading === false)` returns immediately because `useMetrics` starts with the previous user's in-memory cache (`useState(() => freshCacheData())`, `loading = metricsCache === null`), so the test asserted before the async fetch landed. | Passes 3 of 3 locally and on clean `origin/main`; failed once on a slow CI runner (run 46112376494). Test now waits for the final value. | Real product note, NOT changed: a second user can see the previous user's cached metrics for an instant after mount if the auth-transition cache reset (`useMetrics.ts` ~111-118) does not fire. Owner decision whether to start with `loading=true` until the session resolves. |
| Frontend `i18n-sync` / `i18nKeysInEnglish` vitest tests | Fail on a stale or missing locale key. | Brevo changes used 11 keys with no `en.json` entry. | Add the keys to `src/locales/en.json`, then `npm run i18n:sync`. |
| `tests/integration/test_release_corpus_disposable.py::test_release_and_rollback_drill` | `scripts/ops/release_corpus_drill.py` line 96: `assert len(src) == m["totals"]["included"]` fails (manifest totals disagree with the source rows). | 2026-12-10 host run on `feat/remediation-bundle-2026-12-09` with uncommitted work from two sessions; no changed file is in the drill's path. | Not yet root-caused; re-run on clean HEAD before treating it as new. |

## Guards that must stay green

`scripts/guards/config_lint.py`, `scripts/guards/exception_ratchet.py` (ceiling 759), `scripts/guards/pipeline_order_guard.py`, `backend/tests/test_settings_guards.py`, `backend/tests/test_repo_layout.py`. Also `backend/tests/test_exception_and_import_ratchets.py`: it contains the import-layer lint (`services/` must not import `rag`/`app.pipeline`/`app.api`; the allowlist `scripts/guards/import_layer_allowlist.txt` is at 24 of 25 slots, never add to it). A test selection by keyword (`openrouter|budget|...`) does NOT include it, so always run it by name before committing code under `services/`.

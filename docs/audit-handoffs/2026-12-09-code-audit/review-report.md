# Review of `feat/remediation-bundle-2026-12-09`

## Decision

**Do not merge yet.** The focused tests pass, but the branch has release-blocking rights and metadata-governance defects, plus gaps in the required ingestion behavior. No live Qdrant/Memgraph write or ingestion worker was run.

## Findings

### P0 — Rights authority can be widened by adjacent JSON files

`backend/services/qdrant/indexer.py:46-51, 71-105` automatically discovers every `supplemental_*rights_manifest*.json` beside the pinned manifest and treats `rights_status` or an `owner_review_status` prefix as sufficient to clear an asset. `backend/scripts/ops/build_release_corpus_manifest.py:101-113` does the same for every matching evidence file. There is no signature, hash pin, source-register join, schema assertion, or allowlist of approved supplemental files. A stray or tampered adjacent JSON can therefore make a source appear licensed. This conflicts with the repository rule that rights originate solely in the curated register and that missing rights never default to licensed. Use one explicitly named, provenance-verified register and fail closed for unapproved supplemental artifacts.

### P0 — Historical rights evidence was modified in place

The branch modifies `audits/evidence/public_release_phase4_rights_manifest_2026-10-22.json` while also adding `audits/evidence/supplemental_youtube_rights_manifest_2026-12-09.json`. The October artifact is a historical, source-hashed evidence object. Replacing or removing its assets breaks historical reproducibility and makes the recorded `asset_count`/evidence provenance depend on the current branch. Add a new dated manifest or leave the historical file byte-identical. The added CSV also fails `git diff --check` because lines 11–55 contain trailing whitespace.

### P1 — Certification synthesizes missing rights and chunker metadata

`backend/scripts/ops/ingest_gap_videos_gpu.py:549-553` substitutes `CHUNKER_VERSION` when a child has no `chunker_version` and substitutes `canonical_rights` when a child has no `domain_rights_status`. Parent aggregation repeats the problem at lines 714–720. `backend/services/first_person_context_store.py:625-630` also derives the parent chunker from the first child. Missing legacy chunker metadata must remain `unknown_legacy`; missing rights must remain unverified or abort. These fallbacks can stamp historical or incomplete points as current/relicensed data.

### P1 — Duplicate detection is not complete

`find_duplicate_transcript_video()` in `backend/scripts/ops/ingest_gap_videos_gpu.py:418-443` performs one Qdrant scroll with `limit=10` and never follows `next_page_offset`. If the first page contains only the current video or other points, a duplicate on a later page is missed. The required cross-video dedupe needs pagination or a query that returns all matching video IDs, with a test containing more than ten matching points.

### P1 — The pre-ASR rejection path does not provide the requested catchable error

The main loop at `ingest_gap_videos_gpu.py:842-868` persists a `no_speech_detected` row and continues. It does not raise a structured, catchable rejection object or return a structured result to its caller. The helper tests validate the ratio and persistence shape, but do not exercise `main()` or the actual pre-ASR control path. This leaves orchestration unable to distinguish a deliberate gate rejection from an ordinary failed item.

### P1 — Reverification leaves stale attribution on failed spans

`backend/scripts/ops/reverify_and_enrich_v13.py:186-200` sets `speaker_verified=False` and records failed scores, but does not reset `guru_id` and `speaker_id`. A previously attributed span can therefore remain labelled with a guru while its verification is false. The alternate certification path correctly writes shared/unverified attribution at `ingest_and_certify_corpus.py:212-235`; the reverify path should do the same for both pending and failed outcomes.

### P2 — `--language auto` can stamp the wrong payload language

`ingest_gap_videos_gpu.py:879-881` prefers the raw CLI value over the ASR-detected language. `_transcribe_wav()` correctly treats `auto` as no override and returns a detected language, but `main()` can replace that with `"auto"`. That can select the wrong sentence-termination/script rules downstream. Normalize `auto` to empty before payload construction and add a main-path test.

### P2 — Speaker-turn annotation is opt-in only

`ingest_gap_videos_gpu.py:916-923` invokes `annotate_speaker_turn_boundaries()` only with `--split-speaker-turns`. The function is tested, but the normal ingestion path does not use it. If the remediation requirement is that boundaries are part of every ingested corpus record, this is incomplete. If it is intentionally optional, the brief and operator documentation must say so.

### P2 — YouTube workflow guidance was not adopted

The `youtube-transcript` and `youtube-clipper` workflows recommend checking manual and auto captions before Whisper, preserving timestamps, deduplicating progressive auto-caption overlap, and using bounded error handling. This branch always downloads audio and runs Whisper in the GPU path. It does not inspect available captions first, and its transcript hash is computed from Whisper-derived segments. That is acceptable only if Whisper is explicitly the source of truth; otherwise caption-first ingestion and VTT deduplication are still missing requirements.

## Acceptance-criteria coverage

| Requirement | Result | Evidence |
|---|---|---|
| 12–40 second window band | Pass in unit coverage | `first_person_batch_pipeline.py:CHUNKER_VERSION`, tests 302–365 |
| Exact live chunker string | Pass | `boundary_v1:sentence_closing_12-40s` |
| Preserve historical chunker values | Partial | Runtime validation permits them, but stale checklist remains at `docs/first-person/2026-11-22-fp-context-v1-runner-review-checklist.md:56` |
| Indic danda and language threading | Partial | Batch tests pass; `auto` main-path stamping is unsafe |
| Shrink-only repair and floor/tail checks | Pass for covered cases | Tests 417–503 |
| Honest short-video/no-speech reasons | Partial | Batch tests pass; main pre-ASR path lacks structured catchable rejection and empty-window classification is broad |
| Rejection persistence | Pass in focused tests | Tests 125–224 |
| Pre-ASR energy/VAD gate | Partial | Implemented at `ingest_gap_videos_gpu.py:842-868`; main path not directly tested |
| Scoped reprocessing deletion | Pass for implementation shape | `delete_video_points()` filters by `video_id`; no live execution |
| Cross-video transcript dedupe | Fail | Single-page `limit=10`, no pagination |
| ECAPA success/failure score persistence | Partial | GPU and alternate certification paths persist scores; reverify clears pending score but leaves stale attribution |
| Parent metadata aggregation | Fail for missing metadata | Fallbacks synthesize chunker and rights values |
| Streaming audio slices | Pass in inspected paths | `soundfile.SoundFile` reads bounded slices |
| 900-second download/ffmpeg timeouts | Pass in implementation | `ensure_wav():249, 288` |
| Exactly one transient download retry | Pass in implementation | `ensure_wav():247-269`; no live download run |
| Required test and parity checks | Partial | 75 focused tests pass and three script pairs are byte-identical; whitespace check fails and dedupe/main-path gaps remain |

## Verification performed

- `75 passed in 1.22s` for `test_first_person_batch_pipeline.py`, `test_ingest_gap_videos_gpu.py`, `test_indexer_rights_register.py`, `test_asr_cleaner.py`, and `test_repo_layout.py`.
- `py_compile` passed for changed Python files.
- Ruff lint passed for changed Python files.
- Ruff format check passed: 19 files already formatted.
- `git diff --check` failed on trailing whitespace in `docs/reviews/2026-12-09-new-youtube-rights-signoff.csv` lines 11–55.
- Script parity passed for `ingest_gap_videos_gpu.py`, `ingest_and_certify_corpus.py`, and `reverify_and_enrich_v13.py`.
- JSON/CSV parsing passed: 54 supplemental assets, 30 approved, 24 pending.
- No ingestion worker, live Qdrant write, Memgraph write, deployment, or external service mutation was run.

## Changed scope

The branch has 22 tracked changed files: two Dockerfiles; `backend/domain/first_person_context.py`; ASR cleaner; release-manifest builder; three backend operation scripts; batch pipeline; context store; first-person pipeline; Qdrant indexer; text-quality filter; five focused test files; the new rights signoff CSV; and the three duplicated root scripts. It also has untracked `docs/audit-handoffs/` and `audits/evidence/supplemental_youtube_rights_manifest_2026-12-09.json`.

The branch therefore exceeds a narrow ingestion-only change. The Docker, serving, indexer, rights, text-quality, historical-manifest, and release-builder changes need separate owner approval or removal before merge.

## Merge blockers

1. Restore historical manifest immutability and replace wildcard supplemental discovery with an explicitly pinned, provenance-verified register.
2. Remove all missing-metadata fallbacks that synthesize current chunker or licensed rights values.
3. Paginate duplicate lookup and add a >10-match regression test.
4. Reset stale guru attribution on reverify failures and test that path.
5. Make the pre-ASR rejection contract structured and test `main()` control flow without external writes.
6. Fix CSV whitespace and update or explicitly classify the stale 18–25 second documentation reference.

## Implementation reference

The duplicate lookup fix follows Qdrant’s official Scroll API guidance: scroll results are paginated, the continuation is returned as `next_page_offset`, and the final page has a null continuation. Source: https://qdrant.tech/documentation/manage-data/points/

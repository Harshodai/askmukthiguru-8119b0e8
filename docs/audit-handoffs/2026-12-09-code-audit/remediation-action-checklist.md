# Remediation action checklist

## Merge decision

- [ ] Keep the branch blocked until every P0 and P1 item below is closed.
- [ ] Do not run the ingestion worker or any live Qdrant/Memgraph write as part of this remediation review.
- [ ] Re-run the focused suite, static checks, parity checks, and `git diff --check` after changes.

## 1. Remove metadata synthesis

### Child and parent `chunker_version`

- [ ] In `backend/scripts/ops/ingest_gap_videos_gpu.py:549-551`, remove `or CHUNKER_VERSION` for an existing child payload.
- [ ] Preserve a missing historical child value as exactly `unknown_legacy`.
- [ ] Do not infer a parent chunker from the first child in `backend/services/first_person_context_store.py:625-626`.
- [ ] When a parent has mixed child versions, reject the parent patch or record an explicit mixed/invalid state. Never silently choose one child’s value.
- [ ] In parent aggregation around `ingest_gap_videos_gpu.py:718-720`, use only an already-verified parent value or an explicitly computed value from complete, current children.
- [ ] Add tests for missing child metadata, `unknown_legacy`, mixed child versions, and a parent with no returned children.
- [ ] Confirm `scripts/ops/` and `backend/scripts/ops/` remain byte-identical after the edit.

### Child and parent rights status

- [ ] In `ingest_gap_videos_gpu.py:552-553`, remove `or canonical_rights` for a missing child `domain_rights_status`.
- [ ] Treat missing, malformed, or conflicting child rights as `unverified`, or abort the parent update with a durable rejection. Never convert missing status to `licensed`.
- [ ] In parent aggregation around lines 712–717, calculate `licensed` only when every expected child is present and explicitly licensed.
- [ ] Require the expected child count to equal `ordered_source_span_ids` before writing a licensed parent status.
- [ ] Add tests for missing child rights, a missing child, mixed licensed/unverified children, and a revoked child.
- [ ] Verify retrieval still filters on `domain_rights_status == "licensed"` after these changes.

## 2. Fix duplicate transcript detection

- [ ] Change `find_duplicate_transcript_video()` in `backend/scripts/ops/ingest_gap_videos_gpu.py:418-443` to follow Qdrant `next_page_offset` until exhaustion.
- [ ] Keep the filter restricted to `record_type == retrieval_child` and the exact `transcript_hash`.
- [ ] Ignore the current `video_id`, but return the first different non-empty video ID.
- [ ] Keep the read bounded with a per-page limit and stop safely on an empty page or repeated offset.
- [ ] Consider a server-side payload filter excluding the current video if supported, but retain client-side exclusion as a safety check.
- [ ] Add a regression test with at least 11 matching points where the only duplicate video appears after the first page.
- [ ] Add a test where the first page contains only the current video and the duplicate appears on page two.
- [ ] Add a test where the same transcript hash appears in multiple other videos and verify deterministic selection.
- [ ] Add a test where Qdrant returns `next_page_offset=None` and no duplicate.
- [ ] Add a test for an empty or malformed hash that performs no scroll or returns `None`.

## 3. Release-blocking rights governance

### Stop wildcard manifest authority

- [ ] Remove wildcard discovery of `supplemental_*rights_manifest*.json` from `backend/services/qdrant/indexer.py:46-51, 71-105`.
- [ ] Remove wildcard supplemental discovery from `backend/scripts/ops/build_release_corpus_manifest.py:101-113`.
- [ ] Use one explicitly named manifest/register path, or an allowlisted map of dated manifests approved in source control.
- [ ] Require the manifest’s declared schema, base-manifest identity, source-register path, and source hash to match expected values.
- [ ] Require every supplemental asset to join back to `docs/rights/CONTENT-RIGHTS.md` / `source_releases` before it can become licensed.
- [ ] Reject an adjacent file that is valid JSON but is not explicitly approved.
- [ ] Add tests proving that an unlisted supplemental file cannot grant `licensed` status.
- [ ] Add tests proving that a revoked or pending supplemental record cannot override a licensed base record.
- [ ] Add tests for malformed JSON, missing provenance, changed source hash, duplicate asset IDs, and conflicting decisions.
- [ ] Ensure the loader fails closed on unreadable or unverifiable rights evidence.

### Restore historical evidence immutability

- [ ] Revert `audits/evidence/public_release_phase4_rights_manifest_2026-10-22.json` to the branch base unless an owner explicitly authorizes a historical correction.
- [ ] Keep new December decisions in a new dated artifact.
- [ ] Do not use a new manifest to delete or rewrite the October record.
- [ ] Confirm the historical file’s SHA-256 and asset count match the archived evidence.
- [ ] Remove trailing whitespace from `docs/reviews/2026-12-09-new-youtube-rights-signoff.csv`.
- [ ] Re-run `git diff --check` and require a clean result.

## 4. Main-path tests required before merging

### Pre-ASR speech gate

- [ ] Invoke the actual batch processing path with a mocked low-ratio WAV.
- [ ] Assert ASR is never called.
- [ ] Assert exactly one durable rejection is attempted with `no_speech_detected:<ratio>` and audio-duration coordinates.
- [ ] Assert the caller receives a structured rejection/result that distinguishes a gate rejection from an exception.
- [ ] Assert `--reprocess-indexed` deletes only that video after the rejection and never performs an unscoped delete.
- [ ] Test persistence failure and verify the path aborts rather than continuing silently.

### ASR and language propagation

- [ ] Mock Whisper returning `language="hi"` while CLI language is empty and assert payload language is `hi`.
- [ ] Pass `--language auto`, mock detected Hindi, and assert payload language is `hi`, not `auto`.
- [ ] Assert Devanagari danda termination reaches the batch window builder through the main path.
- [ ] Test a missing language and an unsupported language with explicit fallback behavior.

### Rejection classification

- [ ] Test an audio file shorter than 12 seconds and assert `video_shorter_than_min_window`.
- [ ] Test long audio with an 11.999-second window and assert `window_duration_out_of_range`, not short-video rejection.
- [ ] Test non-empty ASR text that cannot produce sentence-closing windows and assert a distinct per-window reason rather than `no_speech_detected`.
- [ ] Assert every rejected item is persisted before any Qdrant write.

### Reprocessing and dedupe

- [ ] Test an indexed video with `--reprocess-indexed` and verify only its points are deleted before upsert.
- [ ] Test an indexed video rejected by the speech gate and verify its old points are deleted only when reprocessing is enabled.
- [ ] Test a cross-video duplicate found on page two and verify the candidate is rejected before deletion/upsert.
- [ ] Test a same-video hash during reprocessing and verify it is not treated as a cross-video duplicate.

### ECAPA and parent aggregation

- [ ] Test verified child: score, margin, method, calibration, and parent aggregation.
- [ ] Test failed child: score and margin are retained, verification is false, and attribution becomes shared/unverified.
- [ ] Test indeterminate child: score and margin are null, status is pending, and attribution becomes shared/unverified.
- [ ] Test reverify of a previously verified point that now fails; assert `guru_id` and `speaker_id` are reset.
- [ ] Test an unreadable/too-short audio slice and assert the failure metadata is still written.
- [ ] Test streaming reads across multiple spans and verify no whole-file load is used.
- [ ] Test parent aggregation with one missing child, mixed chunker versions, missing rights, and revoked rights.

### Download and retry behavior

- [ ] Mock yt-dlp timeout once, then success, and assert exactly two attempts.
- [ ] Mock two timeouts and assert failure after exactly two attempts.
- [ ] Mock a nonzero first attempt and success on the second, asserting no third attempt.
- [ ] Mock ffmpeg timeout/failure and assert no retry unless explicitly required by the brief.
- [ ] Assert both subprocess calls use a 900-second timeout.

## 5. Secondary merge cleanup

- [ ] Decide whether speaker-turn annotation is mandatory. If mandatory, invoke it in the normal path; if optional, document the flag and acceptance boundary.
- [ ] Decide whether caption-first YouTube ingestion is required. If yes, check manual/auto captions before Whisper, preserve timestamps, and deduplicate progressive VTT overlap before hashing. If no, record Whisper as the intentional source of truth.
- [ ] Update or explicitly classify the stale historical reference to `boundary_v1:sentence_closing_18-25s` in `docs/first-person/2026-11-22-fp-context-v1-runner-review-checklist.md:56`.
- [ ] Reassess the 22 tracked changed files and remove unrelated Docker, serving, text-quality, and historical-artifact changes unless separately approved.

## Required final verification

- [ ] Focused pytest suite passes with the new tests.
- [ ] Full relevant backend test selection passes in the dependency-complete environment.
- [ ] `py_compile` passes.
- [ ] Ruff lint and format checks pass.
- [ ] `git diff --check` passes.
- [ ] All three duplicated scripts are byte-identical.
- [ ] No ingestion worker, live Qdrant write, Memgraph write, deployment, or Railway action is run without separate explicit authorization.
- [ ] Review the final diff and confirm no historical rights artifact changed unintentionally.

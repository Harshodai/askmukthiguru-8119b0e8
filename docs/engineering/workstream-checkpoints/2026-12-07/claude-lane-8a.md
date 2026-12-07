# Lane 8a: ingestion, lineage, routing (PR #133)

- 26.4.5: gate rejections now recorded (raising on ledger failure) in video_pipeline (too-short, no_chunks, artifact), audio_transcriber (coverage), contextual_reingest (chunk gate), pipeline `_embed_and_index` artifact gate, plus pre-existing social/web/book. Tests: tests/test_gate_rejection_ledger.py (write-failure for each adapter, incl. book).
- 26.4.7: `duration_ms` is the source recording length or null. Fixed ingest_corpus_gaps_v13.py and resegment_gap_videos_v13.py (both copies, byte-identical). Playback cap (`first_person_legacy`, `build_fp_context_from_v9._source_duration_ms`) already treats null as no cap. Tests: tests/test_ingest_corpus_gaps_v13_payload.py.
- OPEN-ENG-37: contextual_reingest(+dry_run) moved to ingest_untrusted; ingest_book_task/post_ingestion_maintenance explicitly routed to ingestion (book reads a local JSON path, no remote fetch). /ingest image-URL dispatch now refuses (503) without an untrusted consumer. Census test tests/test_ingest_dispatch_lane_8a.py fails on any unclassified new task. Railway invariant (test_worker_queue_config.py) still passes.
- Bulk dispatch: `is_playlist_url` is true only for a list id with no video id; `watch?v=X&list=Y` dispatches one video.
- Needs owner of admin.py: admin dispatch refusals for contextual re-ingest are already asserted in test_untrusted_ingest_role.py (admin.py not edited by this lane).
- Synthetic: Celery tasks never run; ledger client and dispatch are fakes.

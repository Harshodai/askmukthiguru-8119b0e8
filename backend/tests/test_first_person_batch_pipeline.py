from __future__ import annotations

from qdrant_client.http.models import SparseVector

from services.first_person_batch_pipeline import (
    CHUNKER_VERSION,
    MAX_PARENT_DURATION_MS,
    SHARED_GURU_ID,
    _persist_rejection,
    build_context_records,
    build_sentence_closing_windows,
    encode_vectors,
    upsert_video,
)
from services.first_person_context_store import SPAN_INDEXES

SEGMENTS = [
    {"start_ms": 0, "end_ms": 9000, "text": "Awareness begins when we pause"},
    {"start_ms": 9000, "end_ms": 18000, "text": "Then we see the movement of thought"},
    {"start_ms": 18000, "end_ms": 24000, "text": "This seeing brings freedom."},
]


def _build(**overrides):
    kwargs = {
        "video_id": "video-1",
        "segments": SEGMENTS,
        "rights_resolver": lambda **_: "licensed",
    }
    kwargs.update(overrides)
    return build_context_records(**kwargs)


def test_windows_close_at_sentence_after_minimum_duration():
    windows = build_sentence_closing_windows(SEGMENTS)
    assert len(windows) == 1
    assert windows[0].start_ms == 0
    assert windows[0].end_ms == 24000
    assert windows[0].text.endswith("freedom.")


def test_context_records_are_deterministic_namespaced_and_unverified():
    artifact_hash = "a" * 64
    parents_a, spans_a, rejected_a = _build(
        ingest_namespace="official_channel_shadow_20261122",
        source_artifact_sha256=artifact_hash,
    )
    parents_b, spans_b, rejected_b = _build(
        ingest_namespace="official_channel_shadow_20261122",
        source_artifact_sha256=artifact_hash,
    )
    assert len(parents_a) == len(parents_b) == 1
    assert parents_a[0].parent_unit_id == parents_b[0].parent_unit_id
    assert [s.source_span_id for s in spans_a] == [s.source_span_id for s in spans_b]
    assert parents_a[0].guru_id == SHARED_GURU_ID
    assert parents_a[0].ingest_namespace == "official_channel_shadow_20261122"
    assert spans_a[0].ingest_namespace == "official_channel_shadow_20261122"
    assert spans_a[0].speaker_verified is False
    assert spans_a[0].speaker_verification_status == "pending_voice_check"
    assert spans_a[0].speaker_role.value == "unknown"
    assert spans_a[0].source_url == "https://www.youtube.com/watch?v=video-1"
    assert spans_a[0].chunker_version == CHUNKER_VERSION
    assert spans_a[0].source_artifact_sha256 == artifact_hash
    assert spans_a[0].first_person_eligible is True
    assert spans_a[0].quality_status == "auto_asr_candidate"
    assert rejected_a == rejected_b == 0
    assert parents_a[0].to_payload()["record_type"] == "parent_unit"
    assert spans_a[0].to_payload()["record_type"] == "retrieval_child"
    assert parents_a[0].to_payload()["ingest_namespace"] == "official_channel_shadow_20261122"
    assert spans_a[0].to_payload()["ingest_namespace"] == "official_channel_shadow_20261122"


def test_unscoped_payload_serialization_omits_optional_namespace():
    parents, spans, _ = _build()
    assert "ingest_namespace" not in parents[0].to_payload()
    assert "ingest_namespace" not in spans[0].to_payload()


def test_namespace_has_a_qdrant_payload_index():
    assert ("ingest_namespace", "keyword") in SPAN_INDEXES


def test_parent_groups_are_bounded_not_video_wide():
    segments = [
        {
            "start_ms": i * 30_000,
            "end_ms": (i + 1) * 30_000,
            "text": f"A complete thought number {i}.",
        }
        for i in range(6)
    ]
    parents, spans, rejected = build_context_records(
        video_id="video-groups",
        segments=segments,
        rights_resolver=lambda **_: "licensed",
    )
    assert len(spans) == 6
    assert len(parents) > 1
    assert rejected == 0
    for parent in parents:
        children = [span for span in spans if span.parent_unit_id == parent.parent_unit_id]
        assert len(children) <= 4
        assert parent.end_ms - parent.start_ms <= MAX_PARENT_DURATION_MS
        assert parent.ordered_source_span_ids == tuple(span.source_span_id for span in children)


def test_title_or_source_metadata_cannot_change_shared_attribution():
    parents, spans, _ = _build(source_url="/tmp/teacher-preethaji.wav")
    assert parents[0].guru_id == SHARED_GURU_ID
    assert all(span.speaker_id == "shared_unverified" for span in spans)
    assert spans[0].source_url == "https://www.youtube.com/watch?v=video-1"


def test_unlicensed_source_fails_closed():
    try:
        build_context_records(
            video_id="video-3", segments=SEGMENTS, rights_resolver=lambda **_: "unverified"
        )
    except ValueError as exc:
        assert "not licensed" in str(exc)
    else:
        raise AssertionError("unlicensed source was accepted")


def test_incomplete_window_must_be_persisted_before_any_write():
    incomplete = [{"start_ms": 0, "end_ms": 20_000, "text": "An unfinished thought"}]
    rejected = []
    try:
        build_context_records(
            video_id="video-incomplete",
            segments=incomplete,
            rights_resolver=lambda **_: "licensed",
            rejection_persistor=lambda **row: rejected.append(row) or True,
        )
    except ValueError as exc:
        assert "all ASR windows" in str(exc)
    else:
        raise AssertionError("incomplete ASR window was accepted")
    assert len(rejected) == 1
    assert rejected[0]["chunk_index"] == 0
    assert rejected[0]["source_url"].endswith("video-incomplete")
    assert rejected[0]["source_coordinates"] == "start_ms=0;end_ms=20000;word_start=0;word_end=3"


def test_out_of_range_window_is_rejected_with_source_coordinates():
    # 12 s floor: the first window is accepted, the 11 s tail window is not. The
    # video's total audio is far above the floor, so this is a per-window defect,
    # never ``video_shorter_than_min_window``.
    segments = [
        {"start_ms": 0, "end_ms": 7_000, "text": "A complete first sentence."},
        {"start_ms": 7_000, "end_ms": 14_000, "text": "A complete second sentence."},
        {"start_ms": 20_000, "end_ms": 31_000, "text": "A short tail thought."},
    ]
    rejected = []
    parents, spans, rejected_count = build_context_records(
        video_id="video-short-window",
        segments=segments,
        rights_resolver=lambda **_: "licensed",
        rejection_persistor=lambda **row: rejected.append(row) or True,
    )
    assert rejected_count == 1
    assert len(spans) == 1
    assert rejected[0]["chunk_index"] == 1
    assert "window_duration_out_of_range:11000ms" in rejected[0]["reason"]
    assert rejected[0]["source_coordinates"].startswith("start_ms=20000;end_ms=31000;")


def test_rejection_persistence_failure_aborts_batch():
    incomplete = [{"start_ms": 0, "end_ms": 20_000, "text": "An unfinished thought"}]
    try:
        build_context_records(
            video_id="video-no-ledger",
            segments=incomplete,
            rights_resolver=lambda **_: "licensed",
            rejection_persistor=lambda **_: False,
        )
    except RuntimeError as exc:
        assert "could not be persisted" in str(exc)
    else:
        raise AssertionError("batch continued without durable rejection evidence")


def test_rejection_row_stores_tier_reason_and_coordinates_without_new_columns(monkeypatch):
    import app.telemetry_db

    captured = {}

    class Insert:
        def insert(self, rows):
            captured["table"] = "corpus_gate_rejections"
            captured["row"] = rows[0]
            return self

        def execute(self):
            return None

    class Client:
        def table(self, name):
            assert name == "corpus_gate_rejections"
            return Insert()

    monkeypatch.setattr(app.telemetry_db, "_get_client", lambda: Client())
    assert _persist_rejection(
        source_url="https://www.youtube.com/watch?v=video-1",
        reason="window_duration_out_of_range:11000ms",
        chunk_index=0,
        matched_span="A complete short thought.",
        source_coordinates="start_ms=1000;end_ms=12000;word_start=0;word_end=5",
    )
    row = captured["row"]
    assert captured["table"] == "corpus_gate_rejections"
    assert row["gate_layer"] == "fp_context_batch_pipeline_tier_1"
    assert row["reason"] == "window_duration_out_of_range:11000ms"
    assert "start_ms=1000;end_ms=12000;word_start=0;word_end=5" in row["gate_reason"]
    assert set(row) <= {
        "source_url",
        "chunk_index",
        "gate_layer",
        "gate_verdict",
        "reason",
        "gate_reason",
        "matched_span",
        "point_id",
    }


def test_vector_mapping_uses_named_dense_and_sparse_vectors():
    _, spans, _ = _build(video_id="video-4")

    class Encoder:
        def encode_batch(self, texts):
            assert len(texts) == len(spans)
            return {"dense": [[1.0, 2.0] for _ in texts], "sparse": [{"3": 0.5} for _ in texts]}

    vectors = encode_vectors(Encoder(), spans)
    assert set(vectors) == {span.source_span_id for span in spans}
    assert vectors[spans[0].source_span_id]["passage_dense"] == [1.0, 2.0]
    assert isinstance(vectors[spans[0].source_span_id]["passage_sparse"], SparseVector)


def test_vector_mapping_rejects_mismatched_rows_and_dimensions():
    _, spans, _ = _build(
        video_id="video-5",
        segments=SEGMENTS
        + [{"start_ms": 24_000, "end_ms": 42_000, "text": "A second complete thought."}],
    )

    class ShortEncoder:
        def encode_batch(self, texts):
            return {"dense": [[0.1, 0.2]], "sparse": [{}]}

    class RaggedEncoder:
        def encode_batch(self, texts):
            return {"dense": [[0.1, 0.2], [0.3]], "sparse": [{}, {}]}

    for encoder in (ShortEncoder(), RaggedEncoder()):
        try:
            encode_vectors(encoder, spans)
        except ValueError:
            pass
        else:
            raise AssertionError("malformed encoder output was accepted")


def test_upsert_video_calls_indexes_and_upserts_typed_parent_groups():
    calls = {"upserts": []}

    class Store:
        def ensure_indexes(self):
            calls["indexes"] = True

        def upsert(self, parent, spans, vectors):
            calls["upserts"].append((parent, spans, vectors))
            return len(spans) + 1

    class Encoder:
        def encode_batch(self, texts):
            return {"dense": [[0.1, 0.2] for _ in texts], "sparse": [{} for _ in texts]}

    result = upsert_video(
        store=Store(),
        embedding_service=Encoder(),
        video_id="video-6",
        segments=SEGMENTS,
        source_url="https://example.invalid",
        ingest_namespace="official_channel_shadow_20261122",
        rights_resolver=lambda **_: "licensed",
    )
    assert calls["indexes"] is True
    assert result["status"] == "ok"
    assert result["points_written"] == result["spans_indexed"] + result["parent_units_indexed"]
    assert len(calls["upserts"]) == result["parent_units_indexed"]
    parent, spans, vectors = calls["upserts"][0]
    assert parent.ordered_source_span_ids == tuple(span.source_span_id for span in spans)
    assert all(span.ingest_namespace == "official_channel_shadow_20261122" for span in spans)
    assert set(vectors) == {span.source_span_id for span in spans}


# --- window contract: 12-40 s band, Indic terminators, head shrink --------------


def test_chunker_version_names_the_live_window_band():
    from services import first_person_batch_pipeline as pipeline

    assert pipeline.CHUNKER_VERSION == "boundary_v1:sentence_closing_12-40s"
    assert pipeline.MIN_WINDOW_MS == 12_000
    assert pipeline.MAX_WINDOW_MS == 40_000
    # Historical points stamped boundary_v1:sentence_closing_18-25s stay valid:
    # the version names the algorithm that built them, and nothing rewrites it.
    assert "18-25s" not in pipeline.CHUNKER_VERSION


def _rejections(**overrides):
    rows: list[dict] = []
    kwargs = {
        "video_id": "video-band",
        "rights_resolver": lambda **_: "licensed",
        "rejection_persistor": lambda **row: rows.append(row) or True,
    }
    kwargs.update(overrides)
    return rows, kwargs


LEAD_WINDOW = [
    {"start_ms": 0, "end_ms": 2_000, "text": "Opening."},
    {"start_ms": 2_000, "end_ms": 14_000, "text": "A complete first thought."},
]


def test_window_floor_accepts_12000_and_rejects_11999():
    rows, kwargs = _rejections(
        segments=LEAD_WINDOW + [{"start_ms": 20_000, "end_ms": 31_999, "text": "Another thought."}]
    )
    _, spans, rejected = build_context_records(**kwargs)
    assert rejected == 1
    assert "window_duration_out_of_range:11999ms" in rows[0]["reason"]
    assert (spans[-1].start_ms, spans[-1].end_ms) == (2_000, 14_000)

    rows, kwargs = _rejections(
        segments=LEAD_WINDOW + [{"start_ms": 20_000, "end_ms": 32_000, "text": "Another thought."}]
    )
    _, spans, rejected = build_context_records(**kwargs)
    assert rejected == 0
    assert (spans[-1].start_ms, spans[-1].end_ms) == (20_000, 32_000)


def test_window_ceiling_accepts_40000_and_rejects_40001():
    _, spans, rejected = build_context_records(
        video_id="video-ceiling",
        segments=[{"start_ms": 0, "end_ms": 40_000, "text": "This is a complete thought."}],
        rights_resolver=lambda **_: "licensed",
    )
    assert rejected == 0
    assert spans[0].end_ms - spans[0].start_ms == 40_000

    rows, kwargs = _rejections(
        segments=[{"start_ms": 0, "end_ms": 40_001, "text": "This is a complete thought."}]
    )
    try:
        build_context_records(**kwargs)
    except ValueError as exc:
        assert "all ASR windows" in str(exc)
    else:
        raise AssertionError("a 40.001 s window was accepted")
    assert "window_duration_out_of_range:40001ms" in rows[0]["reason"]


def test_video_shorter_than_min_window_is_its_own_reason_before_window_build():
    rows, kwargs = _rejections(
        video_id="video-too-short",
        segments=[{"start_ms": 0, "end_ms": 11_999, "text": "Too short to window."}],
    )
    try:
        build_context_records(**kwargs)
    except ValueError as exc:
        assert "video_shorter_than_min_window:11999" in str(exc)
    else:
        raise AssertionError("a sub-floor video was reported as a window defect")
    assert rows[0]["reason"] == "video_shorter_than_min_window:11999"
    assert rows[0]["source_coordinates"] == "total_audio_ms=11999;min_window_ms=12000"
    assert rows[0]["source_url"].endswith("video-too-short")


def test_no_speech_detected_reason_carries_the_measured_ratio():
    rows, kwargs = _rejections(video_id="video-silent", segments=[], speech_ratio=0.0421)
    try:
        build_context_records(**kwargs)
    except ValueError as exc:
        assert "no_speech_detected:0.0421" in str(exc)
    else:
        raise AssertionError("a silent video was accepted")
    assert rows[0]["reason"] == "no_speech_detected:0.0421"


def test_danda_terminated_devanagari_window_needs_a_declared_language():
    hindi = [{"start_ms": 0, "end_ms": 13_000, "text": "यह चेतना का परिवर्तन है।"}]

    parents, spans, rejected = build_context_records(
        video_id="video-hindi",
        segments=hindi,
        language="hi",
        rights_resolver=lambda **_: "licensed",
    )
    assert rejected == 0
    assert spans[0].verbatim_text.endswith("\u0964")

    rows, kwargs = _rejections(video_id="video-hindi", segments=hindi)
    try:
        build_context_records(**kwargs)
    except ValueError as exc:
        assert "all ASR windows" in str(exc)
    else:
        raise AssertionError("an English-only vocabulary accepted a danda terminator")
    assert "window_missing_sentence_terminator" in rows[0]["reason"]


def test_head_shrink_drops_one_leading_sentence_and_records_it():
    segments = [
        {"start_ms": 0, "end_ms": 6_000, "text": "and then the roof."},
        {"start_ms": 6_000, "end_ms": 20_000, "text": "A complete thought arrives here."},
    ]
    parents, spans, rejected = build_context_records(
        video_id="video-shrink",
        segments=segments,
        rights_resolver=lambda **_: "licensed",
    )
    assert rejected == 0
    assert len(spans) == 1
    span = spans[0]
    assert (span.start_ms, span.end_ms) == (6_000, 20_000)
    assert span.verbatim_text == "A complete thought arrives here."
    assert span.boundary_status.value == "repaired"
    assert span.tags == ("window_shrink_applied", "window_shrink_dropped_sentences=1")
    assert "window_shrink_applied" in span.to_payload()["tags"]


def test_head_shrink_refuses_when_the_remaining_span_falls_under_the_floor():
    segments = [
        {"start_ms": 0, "end_ms": 10_000, "text": "and then the roof."},
        {"start_ms": 10_000, "end_ms": 21_000, "text": "A complete thought arrives."},
    ]
    rows, kwargs = _rejections(video_id="video-shrink-refused", segments=segments)
    try:
        build_context_records(**kwargs)
    except ValueError as exc:
        assert "all ASR windows" in str(exc)
    else:
        raise AssertionError("an 11 s repaired span was accepted")
    assert "boundary_defects:head_lowercase,head_conjunction" in rows[0]["reason"]
    assert "window_shrink" not in rows[0]["reason"]


def test_shrunk_window_reports_its_counts_from_upsert():
    class Store:
        def ensure_indexes(self):
            return None

        def upsert(self, parent, spans, vectors):
            return len(spans) + 1

    class Encoder:
        def encode_batch(self, texts):
            return {"dense": [[0.1, 0.2] for _ in texts], "sparse": [{} for _ in texts]}

    result = upsert_video(
        store=Store(),
        embedding_service=Encoder(),
        video_id="video-shrink-count",
        segments=[
            {"start_ms": 0, "end_ms": 6_000, "text": "and then the roof."},
            {"start_ms": 6_000, "end_ms": 20_000, "text": "A complete thought arrives here."},
        ],
        rights_resolver=lambda **_: "licensed",
    )
    assert result["windows_shrunk"] == 1
    assert result["leading_sentences_dropped"] == 1


def test_leading_sentences_dropped_parses_multi_sentence_count():
    class Store:
        def ensure_indexes(self):
            return None

        def upsert(self, parent, spans, vectors):
            return len(spans) + 1

    class Encoder:
        def encode_batch(self, texts):
            return {"dense": [[0.1, 0.2] for _ in texts], "sparse": [{} for _ in texts]}

    result = upsert_video(
        store=Store(),
        embedding_service=Encoder(),
        video_id="video-shrink-multi",
        segments=[
            {"start_ms": 0, "end_ms": 3_000, "text": "and then."},
            {"start_ms": 3_000, "end_ms": 6_000, "text": "or maybe."},
            {"start_ms": 6_000, "end_ms": 20_000, "text": "A complete thought arrives here."},
        ],
        rights_resolver=lambda **_: "licensed",
    )
    assert result["windows_shrunk"] == 1
    assert result["leading_sentences_dropped"] == 2


def test_audio_duration_ms_overrides_transcript_span_for_short_check():
    rows, kwargs = _rejections(
        video_id="video-wav-long-transcript-short",
        segments=[{"start_ms": 0, "end_ms": 8_000, "text": "Too short window."}],
        audio_duration_ms=25_000,
    )
    try:
        build_context_records(**kwargs)
    except ValueError as exc:
        assert "all ASR windows" in str(exc)
    else:
        raise AssertionError("short window in long audio should fail per-window, not short video")
    assert "window_duration_out_of_range:8000ms" in rows[0]["reason"]
    assert "video_shorter_than_min_window" not in rows[0]["reason"]

    rows2, kwargs2 = _rejections(
        video_id="video-wav-actually-short",
        segments=[{"start_ms": 0, "end_ms": 15_000, "text": "Enough words here."}],
        audio_duration_ms=11_000,
    )
    try:
        build_context_records(**kwargs2)
    except ValueError as exc:
        assert "video_shorter_than_min_window:11000" in str(exc)
    else:
        raise AssertionError("audio shorter than min window must reject before window build")
    assert rows2[0]["reason"] == "video_shorter_than_min_window:11000"


def test_empty_windows_persists_no_speech_detected_rejection():
    rows, kwargs = _rejections(
        video_id="video-empty-windows",
        segments=[{"start_ms": 0, "end_ms": 15_000, "text": "   "}],
        speech_ratio=0.05,
        audio_duration_ms=15_000,
    )
    try:
        build_context_records(**kwargs)
    except ValueError as exc:
        assert "no_speech_detected:0.0500" in str(exc)
    else:
        raise AssertionError("empty windows must fail")
    assert rows[0]["reason"] == "no_speech_detected:0.0500"
    assert rows[0]["source_coordinates"] == "total_audio_ms=15000"


def test_ingest_rejects_serve_time_artifacts_and_mixed_script_loops():
    rows, kwargs = _rejections(
        video_id="video-restart-artifact",
        segments=[
            {
                "start_ms": 0,
                "end_ms": 16_000,
                "text": "When awareness deepens we see everything. everything. is held in peace.",
            }
        ],
    )
    try:
        build_context_records(**kwargs)
    except ValueError as exc:
        assert "all ASR windows" in str(exc)
    else:
        raise AssertionError("artifact_asr_restart must be rejected at ingest")
    assert "artifact_asr_restart" in rows[0]["reason"]

    rows2, kwargs2 = _rejections(
        video_id="video-mixed-script",
        segments=[
            {
                "start_ms": 0,
                "end_ms": 16_000,
                "text": "Awareness is the true state of being with शांति inside.",
            }
        ],
    )
    try:
        build_context_records(**kwargs2)
    except ValueError as exc:
        assert "all ASR windows" in str(exc)
    else:
        raise AssertionError("mixed-script garbage must be rejected at ingest")
    assert "asr_script_garbage" in rows2[0]["reason"]


def test_leading_ack_is_shrink_stripped_and_mid_ack_substantive_teaching_survives():
    parents, spans, rejected = build_context_records(
        video_id="video-ack-shrink",
        segments=[
            {"start_ms": 0, "end_ms": 1_500, "text": "Okay."},
            {
                "start_ms": 1_500,
                "end_ms": 15_000,
                "text": "When you act from a beautiful state of being, every relationship transforms.",
            },
        ],
        rights_resolver=lambda **_: "licensed",
    )
    assert rejected == 0
    assert len(spans) == 1
    assert spans[0].start_ms == 1_500
    assert spans[0].verbatim_text.startswith("When you act")
    assert "window_shrink_applied" in spans[0].tags

    parents2, spans2, rejected2 = build_context_records(
        video_id="video-ack-mid",
        segments=[
            {
                "start_ms": 306_900,
                "end_ms": 311_600,
                "text": "Being is the most important thing. What humanity is doing is only doing.",
            },
            {
                "start_ms": 313_700,
                "end_ms": 326_600,
                "text": (
                    "Okay. So you have to do from a beautiful state of being so that whatever "
                    "you do brings real peace and clarity."
                ),
            },
        ],
        rights_resolver=lambda **_: "licensed",
    )
    assert rejected2 == 0
    assert len(spans2) == 1
    assert (spans2[0].start_ms, spans2[0].end_ms) == (306_900, 326_600)


def test_parent_unit_carries_x40_lineage_fields_from_upsert(monkeypatch):
    from domain.first_person_context import ParentUnit
    from services.first_person_context_store import FirstPersonContextStore, _strip_record_type

    class RecordingClient:
        def __init__(self):
            self.upserted = []

        def create_payload_index(self, **_kwargs):
            return None

        def upsert(self, collection_name, points, wait=True):
            self.upserted.extend(points)

    monkeypatch.setattr(
        "services.qdrant.indexer.resolve_source_rights_status", lambda **_kw: "licensed"
    )
    client = RecordingClient()
    store = FirstPersonContextStore(
        client, "fp_context_test", tenant_id="oneness", corpus_id="askmukthiguru"
    )
    parents, spans, _ = _build(video_id="video-parent-lineage")
    # Supply required scope fields for non-frozen store
    scoped_spans = [
        s.model_copy(
            update={"tenant_id": "oneness", "corpus_id": "askmukthiguru", "source_id": "src-1"}
        )
        for s in spans
    ]
    vectors = {s.source_span_id: {"passage_dense": [0.1, 0.2]} for s in scoped_spans}
    store.upsert(parents[0], scoped_spans, vectors)
    parent_pts = [p for p in client.upserted if p.payload.get("record_type") == "parent_unit"]
    assert len(parent_pts) == 1
    pl = parent_pts[0].payload
    assert pl["chunker_version"] == CHUNKER_VERSION
    assert pl["domain_rights_status"] == "licensed"
    assert pl["speaker_verified"] is False
    validated = ParentUnit.model_validate(_strip_record_type(pl))
    assert validated.chunker_version == CHUNKER_VERSION

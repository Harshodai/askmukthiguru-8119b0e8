"""Contract tests for source-timed caption sub-cues and whole-passage compatibility."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from domain.evidence_contract import CanonicalEvidenceRecord, SourceType
from ingest.caption_timing_intake import (
    CaptionTimingIntakeError,
    attach_grounded_caption_cues,
    register_video_caption_track,
)
from services.editorial.media_captions import build_caption_bundle


def _span(
    text: str = "Observe the breath and allow each thought to pass.",
    *,
    start: int = 1000,
    end: int = 3000,
) -> CanonicalEvidenceRecord:
    return CanonicalEvidenceRecord(
        evidence_id="fixture-evidence-1",
        source_id="fixture-source-1",
        source_type=SourceType.VIDEO,
        source_title="Synthetic clip",
        canonical_uri="https://example.invalid/synthetic-clip",
        original_text=text,
        start_time_ms=start,
        end_time_ms=end,
        source_version="1",
        content_hash=hashlib.sha256(text.encode()).hexdigest(),
        chunker_version="boundary_v1:source_caption_cues",
    )


def test_phrase_subcues_preserve_exact_text_and_source_offsets() -> None:
    span = _span()
    cues = {
        span.evidence_id: [
            {"start_time_ms": 1000, "end_time_ms": 1800, "text": "Observe the breath"},
            {
                "start_time_ms": 1800,
                "end_time_ms": 3000,
                "text": "and allow each thought to pass.",
            },
        ]
    }

    updated, report = attach_grounded_caption_cues([span], cues)

    assert updated[0].provenance["caption_cues"] == cues[span.evidence_id]
    assert report["spans"][0]["coverage"] == "cue_backed"
    assert report["spans"][0]["uncovered_ranges"] == []


def test_subcue_bounds_reject_outside_timestamps_and_overlong_or_nul_text() -> None:
    span = _span("A" * 1300)
    raw = {
        span.evidence_id: [
            {"start_time_ms": 999, "end_time_ms": 1200, "text": "A" * 40},
            {"start_time_ms": 1200, "end_time_ms": 1600, "text": "A" * 1201},
            {"start_time_ms": 1600, "end_time_ms": 2000, "text": "A\u0000A"},
        ]
    }

    updated, report = attach_grounded_caption_cues([span], raw, strict=False)

    assert updated[0].provenance.get("caption_cues") is None
    assert [item["reason"] for item in report["rejected_cues"]] == [
        "cue_outside_span_bounds",
        "cue_text_out_of_bounds",
        "cue_text_out_of_bounds",
    ]


@pytest.mark.parametrize(
    "cue",
    [
        {"start_time_ms": None, "end_time_ms": 1500, "text": "Observe"},
        {"start_time_ms": True, "end_time_ms": 1500, "text": "Observe"},
        {"start_time_ms": 1200, "end_time_ms": 1200, "text": "Observe"},
    ],
)
def test_missing_or_malformed_subcue_timing_never_gets_guessed(cue: dict[str, Any]) -> None:
    span = _span("Observe the breath.")

    with pytest.raises(CaptionTimingIntakeError) as exc:
        attach_grounded_caption_cues([span], {span.evidence_id: [cue]})
    assert exc.value.cue_index == 0


def test_video_track_rejects_overlapping_source_cues_before_grouping() -> None:
    class Store:
        def register_source(self, **_kwargs: Any) -> str:
            raise AssertionError("overlapping source cues must be rejected before registration")

    with pytest.raises(CaptionTimingIntakeError) as exc:
        register_video_caption_track(
            Store(),
            corpus_id="fixture-corpus",
            tenant_id="fixture-tenant",
            video_id="synthetic01",
            title="Synthetic clip",
            language="en",
            tags=["fixture"],
            cues=[
                {"start_time_ms": 1000, "end_time_ms": 1700, "text": "Observe"},
                {"start_time_ms": 1600, "end_time_ms": 2000, "text": "the breath"},
            ],
        )

    assert exc.value.reasons == ["overlapping_or_out_of_order_cue"]
    assert exc.value.cue_index == 1


def test_track_registration_has_stable_subcue_identity_and_new_identity_on_correction() -> None:
    class Store:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def register_source(self, **kwargs: Any) -> str:
            self.calls.append(kwargs)
            return f"release-{len(self.calls)}"

    track = [
        {"start_time_ms": 1000, "end_time_ms": 1800, "text": "Observe the breath"},
        {"start_time_ms": 1800, "end_time_ms": 3000, "text": "and allow thought to pass."},
    ]
    store = Store()
    common = {
        "corpus_id": "fixture-corpus",
        "tenant_id": "fixture-tenant",
        "video_id": "synthetic01",
        "title": "Synthetic clip",
        "language": "en",
        "tags": ["fixture"],
    }

    first = register_video_caption_track(store, cues=track, **common)
    replay = register_video_caption_track(store, cues=track, **common)
    corrected = register_video_caption_track(
        store,
        cues=[track[0], {**track[1], "text": "and let thought pass."}],
        **common,
    )

    assert first == ("release-1", 1)
    assert replay == ("release-2", 1)
    assert corrected == ("release-3", 1)
    first_payload, replay_payload, corrected_payload = [call["spans"] for call in store.calls]
    first_ids = [span.evidence_id for span in first_payload]
    assert first_ids == [span.evidence_id for span in replay_payload]
    assert first_ids != [span.evidence_id for span in corrected_payload]
    assert first_payload[0].original_text == "Observe the breath and allow thought to pass."
    assert first_payload[0].provenance["caption_cues"] == track
    assert all(call["assign_timed_release_version"] is True for call in store.calls)


def test_whole_passage_and_legacy_no_subcue_paths_remain_usable() -> None:
    span = _span("Observe the breath and allow each thought to pass.")
    updated, report = attach_grounded_caption_cues(
        [span],
        {
            span.evidence_id: [
                {
                    "start_time_ms": span.start_time_ms,
                    "end_time_ms": span.end_time_ms,
                    "text": span.original_text,
                }
            ]
        },
    )
    assert report["spans"][0]["coverage"] == "cue_backed"
    assert updated[0].provenance["caption_cues"][0]["text"] == span.original_text

    job = {"id": "fixture-job", "script_id": "fixture-script", "job_kind": "single"}
    legacy = build_caption_bundle(
        job,
        {
            "evidence_id": span.evidence_id,
            "source_id": span.source_id,
            "teacher_id": "fixture-teacher",
            "language": "en",
            "text": span.original_text,
            "start_time": 1.0,
            "end_time": 3.0,
            "source_start_time_ms": 1000,
            "source_end_time_ms": 3000,
        },
    )
    assert legacy["segments"][0]["caption_coverage"] == "passage"
    assert legacy["cues"][0]["precision"] == "passage"

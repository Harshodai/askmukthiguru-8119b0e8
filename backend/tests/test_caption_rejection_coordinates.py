"""Regression coverage for source coordinates on timed-caption rejections."""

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
from ingest.pipeline import _caption_rejection_coordinates


def _span() -> CanonicalEvidenceRecord:
    text = "Observe the breath."
    return CanonicalEvidenceRecord(
        evidence_id="coordinate-fixture-evidence",
        source_id="coordinate-fixture-source",
        source_type=SourceType.VIDEO,
        source_title="Synthetic clip",
        canonical_uri="https://example.invalid/clip",
        original_text=text,
        start_time_ms=1000,
        end_time_ms=3000,
        source_version="1",
        content_hash=hashlib.sha256(text.encode()).hexdigest(),
        chunker_version="boundary_v1:source_caption_cues",
    )


@pytest.mark.parametrize(
    ("cue", "reason", "expected_start", "expected_end"),
    [
        (
            {"start_time_ms": 900, "end_time_ms": 1500, "text": "Observe the breath."},
            "cue_outside_span_bounds",
            900,
            1500,
        ),
        (
            {"start_time_ms": True, "end_time_ms": 1500, "text": "Observe the breath."},
            "malformed_cue_fields",
            None,
            1500,
        ),
    ],
)
def test_span_rejection_keeps_exact_integer_coordinates(cue, reason, expected_start, expected_end):
    with pytest.raises(CaptionTimingIntakeError) as exc:
        attach_grounded_caption_cues([_span()], {"coordinate-fixture-evidence": [cue]})

    error = exc.value
    assert error.reasons == [reason]
    assert error.cue_index == 0
    assert error.cue_start_time_ms == expected_start
    assert error.cue_end_time_ms == expected_end


def test_overlapping_source_track_rejection_keeps_offending_cue_coordinates() -> None:
    class Store:
        def register_source(self, **_kwargs: Any) -> str:
            raise AssertionError("invalid source track must not be registered")

    with pytest.raises(CaptionTimingIntakeError) as exc:
        register_video_caption_track(
            Store(),
            corpus_id="fixture-corpus",
            tenant_id="fixture-tenant",
            video_id="synthetic01",
            title="Synthetic clip",
            language="en",
            tags=[],
            cues=[
                {"start_time_ms": 1000, "end_time_ms": 1700, "text": "Observe"},
                {"start_time_ms": 1600, "end_time_ms": 2000, "text": "the breath"},
            ],
        )

    error = exc.value
    assert error.reasons == ["overlapping_or_out_of_order_cue"]
    assert error.cue_index == 1
    assert error.cue_start_time_ms == 1600
    assert error.cue_end_time_ms == 2000


def test_rejection_record_projection_uses_nullable_source_coordinate_columns() -> None:
    class Error:
        cue_start_time_ms = 1600
        cue_end_time_ms = 2000

    class MalformedError:
        cue_start_time_ms = True
        cue_end_time_ms = None

    assert _caption_rejection_coordinates(Error()) == {
        "source_start_time_ms": 1600,
        "source_end_time_ms": 2000,
    }
    assert _caption_rejection_coordinates(MalformedError()) == {}

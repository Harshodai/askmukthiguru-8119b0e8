"""Spec 12.2/12.3: explainable sequencing and loudness normalization (2026-12-10)."""

from services.video_composition import (
    CompositionManifest,
    MediaSegment,
    build_ffmpeg_concat_args,
    plan_sequence,
)


def _seg(i: int) -> MediaSegment:
    return MediaSegment(
        clip_id=f"c{i}",
        video_id="v",
        source_url=f"/tmp/s{i}.mp4",
        start_ms=0,
        end_ms=2000,
        speaker="s",
        verbatim_text="t",
        speaker_verified=True,
        rights_cleared=True,
        guru_id="g",
    )


def test_audio_is_loudness_normalized_for_single_and_multi_clip():
    for n in (1, 2):
        m = CompositionManifest(
            composition_id="x", query="", title="t", segments=[_seg(i) for i in range(n)]
        )
        graph = build_ffmpeg_concat_args(m, "/tmp/o.mp4")[
            build_ffmpeg_concat_args(m, "/tmp/o.mp4").index("-filter_complex") + 1
        ]
        assert graph.count("loudnorm=") == n


def test_plan_sequence_orders_explains_and_drops_redundant():
    clips = [
        {"point_id": "a", "verbatim_text": "Close your eyes and breathe.", "score": 5},
        {"point_id": "b", "verbatim_text": "Anxiety and fear are a struggle.", "score": 3},
        {"point_id": "c", "verbatim_text": "Anxiety and fear are a struggle.", "score": 1},
        {"point_id": "d", "verbatim_text": "We realize the truth of freedom.", "score": 2},
    ]
    plan = plan_sequence(clips)
    assert [p["point_id"] for p in plan] == ["b", "d", "a"]  # duplicate text c dropped
    assert all(p["why"] for p in plan)
    assert plan[0]["role"] == "obstacle"


def test_plan_sequence_single_clip_is_allowed():
    plan = plan_sequence([{"point_id": "a", "verbatim_text": "Be still.", "score": 1}])
    assert len(plan) == 1 and plan[0]["why"]

"""V7 (spec 12.3): xfade/acrossfade behind a default-off flag; timeline math stays exact."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from app.config import Settings
from services.editorial import media_captions
from services.editorial.media_render import _render_segments, _validate_render
from services.video_composition import (
    CompositionManifest,
    MediaSegment,
    build_ffmpeg_concat_args,
    compute_output_timeline,
    effective_overlap_ms,
    expected_output_ms,
    output_starts_ms,
    transition_digest,
)

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase/migrations/20261210500000_editorial_media_transition_dedupe.sql"
)


def _seg(i: int, start: int = 0, end: int = 2000, src: str = "x.mp4") -> MediaSegment:
    return MediaSegment(
        clip_id=f"c{i}",
        video_id="v",
        source_url=src,
        start_ms=start,
        end_ms=end,
        speaker="Sri Krishnaji",
        verbatim_text="t",
        speaker_verified=True,
        rights_cleared=True,
    )


def _manifest(n: int, overlap: int = 0, src: str = "x.mp4") -> CompositionManifest:
    return CompositionManifest(
        composition_id="j",
        query="",
        title="t",
        segments=[_seg(i, src=src) for i in range(n)],
        modality="stitched_mp4",
        video_resolution=(320, 180),
        transition_overlap_ms=overlap,
    )


def test_flag_defaults_off():
    assert Settings.model_fields["editorial_media_crossfade_enabled"].default is False


def test_env_example_documents_flags():
    text = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    assert "# EDITORIAL_MEDIA_CROSSFADE_ENABLED=false" in text


def test_filter_graph_uses_xfade_and_acrossfade():
    cmd = build_ffmpeg_concat_args(_manifest(3, 500), "o.mp4")
    g = cmd[cmd.index("-filter_complex") + 1]
    assert "xfade=transition=fade:duration=0.5:offset=1.5" in g
    assert "xfade=transition=fade:duration=0.5:offset=3.0" in g  # 4000-2*500
    assert g.count("acrossfade=d=0.5") == 2 and "concat=" not in g and "afade" not in g


def test_flag_off_unchanged():
    g = build_ffmpeg_concat_args(_manifest(2, 0), "o.mp4")
    g = g[g.index("-filter_complex") + 1]
    assert "concat=n=2" in g and "afade" in g and "xfade" not in g


def test_overlap_clamped_below_half_shortest():
    assert effective_overlap_ms([2000, 600], 500) == 299
    assert effective_overlap_ms([2000], 500) == 0
    assert effective_overlap_ms([2000, 2000], 0) == 0


@pytest.mark.parametrize("n", [1, 2, 3])
def test_output_offsets_exact(n):
    segs = [_seg(i) for i in range(n)]
    tl = compute_output_timeline(segs, 500)
    assert [t["output_start_ms"] for t in tl] == [i * 1500 for i in range(n)]
    assert output_starts_ms([2000] * n, 500) == [i * 1500 for i in range(n)]
    assert expected_output_ms([2000] * n, 500) == 2000 * n - (n - 1) * 500
    # source timestamps untouched
    assert all(t["start_ms"] == 0 and t["end_ms"] == 2000 for t in tl)
    assert [t["output_start_ms"] for t in compute_output_timeline(segs)] == [
        i * 2000 for i in range(n)
    ]


def test_digest_differs_by_mode_and_off_is_identity():
    assert transition_digest("abc", 0) == "abc"
    assert transition_digest("abc", 500) != "abc"
    assert transition_digest("abc", 500) != transition_digest("abc", 400)


def _caption_inputs():
    segs = [
        {
            "position": i,
            "evidence_id": f"e{i}",
            "source_id": "s",
            "text": f"word{i}",
            "start_time_ms": 0,
            "end_time_ms": 2000,
            "output_start_ms": i * 2000,
            "output_end_ms": i * 2000 + 2000,
        }
        for i in range(3)
    ]
    return {"id": "j", "script_id": "sc", "job_kind": "sequence", "sequence_digest": "d"}, {
        "segments": segs
    }


def test_caption_bundle_shifts_only_when_enabled(monkeypatch):
    from app.config import settings

    job, res = _caption_inputs()
    off = media_captions.build_caption_bundle(job, res)
    monkeypatch.setattr(settings, "editorial_media_crossfade_enabled", True)
    monkeypatch.setattr(settings, "editorial_media_crossfade_ms", 500)
    on = media_captions.build_caption_bundle(job, res)
    assert [s["output_start_ms"] for s in off["segments"]] == [0, 2000, 4000]
    assert [s["output_start_ms"] for s in on["segments"]] == [0, 1500, 3000]
    assert on["total_duration_ms"] == 5000 and off["total_duration_ms"] == 6000
    assert on["sequence_digest"] != off["sequence_digest"] == "d"


def test_migration_text():
    sql = MIGRATION.read_text()
    assert "ADD COLUMN IF NOT EXISTS transition text NOT NULL DEFAULT 'cut'" in sql
    assert "(project_id, script_id, sequence_digest, transition)" in sql
    assert (
        "DROP FUNCTION IF EXISTS public.enqueue_editorial_render_sequence(uuid, text, text, text, jsonb, uuid)"
        in sql
    )
    assert "p_transition text DEFAULT 'cut'" in sql
    assert "AND transition = p_transition" in sql


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg missing"
)
def test_real_lavfi_render_validates(tmp_path, monkeypatch):
    from app.config import settings

    src = tmp_path / "src.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=s=320x180:r=30:d=6",
            "-f",
            "lavfi",
            "-i",
            "sine=f=440:d=6",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-pix_fmt",
            "yuv420p",
            "-shortest",
            str(src),
        ],
        check=True,
    )
    monkeypatch.setattr(settings, "editorial_media_crossfade_enabled", True)
    monkeypatch.setattr(settings, "editorial_media_crossfade_ms", 500)
    segs = [_seg(i, i * 2000, i * 2000 + 2000, str(src)) for i in range(3)]
    art = tmp_path / "out.mp4"
    build = tmp_path / "b"
    build.mkdir()
    _render_segments(segs, build, art, "j", "t")  # validates expected = 6000-1000 ms internally
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(art)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert abs(float(out) - 5.0) < 0.15
    _validate_render(art, 5.0, sequence=True)


def _job_segs():
    return [
        {"position": i, "evidence_id": f"e{i}", "start_time_ms": 0, "end_time_ms": 2000}
        for i in range(3)
    ]


def test_public_job_preview_follows_crossfade_timeline():
    from services.editorial.media_render import _public_job

    job = {"id": "j", "transition": "xfade", "job_kind": "sequence"}
    out = _public_job(job, _job_segs())
    assert [s["output_start_ms"] for s in out["segments"]] == [0, 1500, 3000]
    assert [s["output_end_ms"] for s in out["segments"]] == [2000, 3500, 5000]
    assert out["total_duration_ms"] == 5000


@pytest.mark.parametrize("job", [{"id": "j"}, {"id": "j", "transition": "cut"}])
def test_public_job_preview_cut_is_unchanged(job):
    from services.editorial.media_render import _public_job

    out = _public_job(job, _job_segs())
    assert [s["output_start_ms"] for s in out["segments"]] == [0, 2000, 4000]
    assert "total_duration_ms" not in out and "transition" not in out


def test_flag_off_never_sends_p_transition(monkeypatch):
    from app.config import settings
    from services.editorial.media_render import _transition_arg

    assert _transition_arg() == {}  # default off: RPC payload identical to pre-V7
    monkeypatch.setattr(settings, "editorial_media_crossfade_enabled", True)
    assert _transition_arg() == {"p_transition": "xfade"}

"""Tests for scripts/ops/ingest_gap_videos_gpu.py hardening, VAD, ECAPA, and speaker-turn splitting."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

# The GPU ingest script is host-only tooling (audio decode on the ingest host); soundfile is not
# a backend/CI requirement, so skip the module where it is absent instead of erroring collection.
sf = pytest.importorskip("soundfile")

from domain.first_person_context import ParentUnit, SourceSpan
from domain.speaker_provenance import speaker_write_violations
from scripts.ops import ingest_gap_videos_gpu as ig
from services.first_person_batch_pipeline import build_context_records
from services.first_person_context_store import _strip_record_type


def test_split_sentences_from_whisper_uses_word_level_terminal_punctuation() -> None:
    res = {
        "segments": [
            {
                "start": 0.5,
                "end": 12.0,
                "text": "Awareness frees the mind. Suffering ends here?",
                "words": [
                    {"word": " Awareness", "start": 0.5, "end": 1.2},
                    {"word": " frees", "start": 1.2, "end": 1.8},
                    {"word": " the", "start": 1.8, "end": 2.0},
                    {"word": " mind.", "start": 2.0, "end": 2.8},
                    {"word": " Suffering", "start": 3.5, "end": 4.2},
                    {"word": " ends", "start": 4.2, "end": 4.9},
                    {"word": " here?", "start": 4.9, "end": 5.6},
                ],
            }
        ]
    }
    segs = ig.split_sentences_from_whisper(res)
    assert len(segs) == 2
    assert segs[0]["text"] == "Awareness frees the mind."
    assert segs[0]["start"] == 0.5
    assert segs[0]["end"] == 2.8
    assert segs[1]["text"] == "Suffering ends here?"
    assert segs[1]["start"] == 3.5
    assert segs[1]["end"] == 5.6


def test_split_sentences_from_whisper_supports_indic_danda() -> None:
    res = {
        "language": "hi",
        "segments": [
            {
                "start": 0.0,
                "end": 8.0,
                "text": "यह चेतना है। शांति भीतर है।",
                "words": [
                    {"word": " यह", "start": 0.0, "end": 0.5},
                    {"word": " चेतना", "start": 0.5, "end": 1.2},
                    {"word": " है।", "start": 1.2, "end": 2.0},
                    {"word": " शांति", "start": 2.5, "end": 3.2},
                    {"word": " भीतर", "start": 3.2, "end": 4.0},
                    {"word": " है।", "start": 4.0, "end": 5.0},
                ],
            }
        ],
    }
    segs = ig.split_sentences_from_whisper(res)
    assert len(segs) == 2
    assert segs[0]["text"] == "यह चेतना है।"
    assert segs[1]["text"] == "शांति भीतर है।"


def test_language_auto_is_not_stamped_as_a_payload_language() -> None:
    assert ig.normalize_requested_language(" auto ") == ""
    assert ig.normalize_requested_language(None) == ""
    assert ig.normalize_requested_language("hi") == "hi"


def test_build_queue_enforces_licensed_only_and_priority_order(tmp_path: Path) -> None:
    gap_file = tmp_path / "gap_list.json"
    gap_file.write_text(
        json.dumps(
            {
                "assets": [
                    {"video_id": "other_1"},
                    {"video_id": "N0EoDEdWKA4"},
                    {"video_id": "unlicensed_1"},
                    {"video_id": "already_done"},
                ]
            }
        ),
        encoding="utf-8",
    )
    rights = {
        "other_1": "licensed",
        "N0EoDEdWKA4": "licensed",
        "unlicensed_1": "unverified",
        "already_done": "licensed",
    }
    queued, skipped = ig.build_queue(
        gap_list_path=gap_file,
        already_indexed={"already_done"},
        rights_resolver=lambda _url, vid: rights[vid],
    )
    assert queued == ["N0EoDEdWKA4", "other_1"]
    assert skipped == ["unlicensed_1"]

    reproc_queued, _ = ig.build_queue(
        gap_list_path=gap_file,
        already_indexed={"already_done"},
        reprocess_indexed=True,
        rights_resolver=lambda _url, vid: rights[vid],
    )
    assert "already_done" in reproc_queued


def test_vad_energy_gate_distinguishes_silence_from_speech(tmp_path: Path) -> None:
    sr = 16_000
    silence_wav = tmp_path / "silence.wav"
    sf.write(str(silence_wav), np.zeros(sr * 3, dtype=np.float32), sr)
    assert ig.speech_ratio_from_wav(silence_wav) < ig.MIN_SPEECH_RATIO

    # Simulated speech: quiet baseline + active 0.2 RMS bursts over >30% of frames.
    speech_audio = np.full(sr * 3, 0.001, dtype=np.float32)
    speech_audio[int(0.5 * sr) : int(2.0 * sr)] = 0.2
    speech_wav = tmp_path / "speech.wav"
    sf.write(str(speech_wav), speech_audio, sr)
    assert ig.speech_ratio_from_wav(speech_wav) >= ig.MIN_SPEECH_RATIO
    assert ig.wav_duration_ms(speech_wav) == 3000


def test_main_pre_asr_rejection_is_structured_and_skips_asr(monkeypatch, tmp_path: Path) -> None:
    wav = tmp_path / "silent_video.wav"
    wav.write_bytes(b"wav")
    persisted = []
    deleted = []

    class FakeClient:
        pass

    class FakeStore:
        def __init__(self, *_args, **_kwargs):
            pass

        def ensure_indexes(self):
            pass

    monkeypatch.setattr(ig, "QdrantClient", lambda **_kwargs: FakeClient())
    monkeypatch.setattr(ig, "existing_video_ids", lambda _client: {"silent_video"})
    monkeypatch.setattr(
        ig,
        "build_queue",
        lambda **_kwargs: (["silent_video"], []),
    )
    monkeypatch.setattr(ig, "FirstPersonContextStore", FakeStore)
    monkeypatch.setattr(ig, "EmbeddingService", lambda: object())
    monkeypatch.setattr(
        ig, "load_calibration", lambda: {"cosine_floor": 0.4, "margin_threshold": 0.05}
    )
    monkeypatch.setattr(ig, "load_references", lambda: {})
    monkeypatch.setattr(ig, "load_embedder", lambda **_kwargs: object())
    monkeypatch.setattr(ig, "ensure_wav", lambda _vid: wav)
    monkeypatch.setattr(ig, "wav_duration_ms", lambda _path: 15_000)
    monkeypatch.setattr(ig, "speech_ratio_from_wav", lambda _path: 0.0421)
    monkeypatch.setattr(
        ig,
        "_persist_rejection",
        lambda **row: persisted.append(row) or True,
    )
    monkeypatch.setattr(
        ig,
        "delete_video_points",
        lambda _client, video_id, collection: deleted.append((video_id, collection)),
    )
    monkeypatch.setattr(
        ig,
        "ensure_gpu_asr",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("ASR ran")),
    )
    status_file = tmp_path / "status.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ingest_gap_videos_gpu.py",
            "--apply",
            "--reprocess-indexed",
            "--status-file",
            str(status_file),
        ],
    )

    assert ig.main() == 0
    assert persisted[0]["reason"] == "no_speech_detected:0.0421"
    assert persisted[0]["source_coordinates"] == "total_audio_ms=15000"
    assert deleted == [("silent_video", ig.COLLECTION)]
    report = json.loads(status_file.read_text(encoding="utf-8"))
    assert report["recent"][-1]["status"] == "rejected"
    assert report["recent"][-1]["audio_duration_ms"] == 15_000


def test_transcribe_wav_omits_initial_prompt_on_low_speech(monkeypatch, tmp_path: Path) -> None:
    sr = 16_000
    wav = tmp_path / "quiet.wav"
    sf.write(str(wav), np.zeros(sr * 2, dtype=np.float32), sr)
    captured = {}

    class FakeMlx:
        @staticmethod
        def transcribe(path, **kwargs):
            captured.update(kwargs)
            return {"language": "hi", "segments": []}

    monkeypatch.setitem(__import__("sys").modules, "mlx_whisper", FakeMlx)
    engine, _, lang, segs = ig._transcribe_wav(wav, speech_ratio=0.02)
    assert engine == "mlx_whisper"
    assert lang == "hi"
    assert segs == []
    assert "initial_prompt" not in captured


def test_ensure_wav_retries_ytdlp_once_with_900s_timeouts(monkeypatch, tmp_path: Path) -> None:
    calls = []

    def fake_run(cmd, capture_output, text, timeout, check):
        calls.append((cmd[0], timeout))
        if "yt-dlp" in cmd[0]:
            if len([c for c in calls if "yt-dlp" in c[0]]) == 1:
                return SimpleNamespace(returncode=1, stderr="transient 429")
            # Write dummy media file to temp dir (-o arg)
            tpl = Path(cmd[cmd.index("-o") + 1])
            tpl.parent.joinpath("vid1.webm").write_bytes(b"media")
            return SimpleNamespace(returncode=0, stderr="")
        out_wav = Path(cmd[-1])
        out_wav.write_bytes(b"0" * 20_000)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(ig.shutil, "which", lambda name: f"/usr/bin/{name}")
    wav = ig.ensure_wav("vid1", audio_dir=tmp_path)
    assert wav.is_file()
    assert calls == [("/usr/bin/yt-dlp", 900), ("/usr/bin/yt-dlp", 900), ("/usr/bin/ffmpeg", 900)]


def test_delete_video_points_is_strictly_scoped_and_dedupe_matches_other_video() -> None:
    deleted = []

    class Client:
        def delete(self, collection_name, points_selector, wait):
            deleted.append((collection_name, points_selector, wait))

        def scroll(self, *_args, **_kwargs):
            return [SimpleNamespace(payload={"video_id": "other_vid"})], None

    c = Client()
    ig.delete_video_points(c, "vid_target", collection="first_person_v13_shadow")
    assert len(deleted) == 1
    sel = deleted[0][1]
    assert sel.filter.must[0].key == "video_id"
    assert sel.filter.must[0].match.value == "vid_target"
    assert ig.find_duplicate_transcript_video(c, "h" * 64, "vid_target") == "other_vid"
    assert ig.find_duplicate_transcript_video(c, "h" * 64, "other_vid") is None


def test_dedupe_paginates_past_first_qdrant_page() -> None:
    calls = []

    class Client:
        def scroll(self, _collection, *, offset=None, **_kwargs):
            calls.append(offset)
            if offset is None:
                return [SimpleNamespace(payload={"video_id": "target"})], 1
            return [SimpleNamespace(payload={"video_id": "duplicate_after_page_one"})], None

    assert (
        ig.find_duplicate_transcript_video(Client(), "h" * 64, "target")
        == "duplicate_after_page_one"
    )
    assert calls == [None, 1]


def test_certify_video_spans_enforces_strict_ecapa_and_patches_parent(
    monkeypatch, tmp_path: Path
) -> None:
    sr = 16_000
    wav = tmp_path / "vid_cert.wav"
    sf.write(str(wav), np.full(sr * 45, 0.05, dtype=np.float32), sr)

    parents, spans, _ = build_context_records(
        video_id="vid_cert",
        segments=[
            {"start_ms": 0, "end_ms": 14_000, "text": "First complete teaching segment."},
            {"start_ms": 14_000, "end_ms": 42_000, "text": "Second complete teaching segment."},
        ],
        rights_resolver=lambda **_: "licensed",
    )
    scoped_spans = [
        s.model_copy(
            update={"tenant_id": "oneness", "corpus_id": "askmukthiguru", "source_id": "s1"}
        )
        for s in spans
    ]

    child_points = [
        SimpleNamespace(id=f"c{i}", payload={**s.to_payload()}) for i, s in enumerate(scoped_spans)
    ]
    parent_points = [SimpleNamespace(id="p0", payload={**parents[0].to_payload()})]

    class FakeClient:
        def __init__(self):
            self.patches = {}

        def scroll(self, collection, scroll_filter, limit, offset=None, with_payload=True):
            rt = next(
                c.match.value for c in scroll_filter.must if getattr(c, "key", "") == "record_type"
            )
            if rt == "retrieval_child":
                return child_points, None
            return parent_points, None

        def set_payload(self, collection_name, payload, points, wait=True):
            for pid in points:
                self.patches.setdefault(pid, {}).update(payload)

    # Span 0: all windows pass; Span 1: mean >= 0.40 but one window drops below floor (0.20 < 0.40)!
    score_calls = []

    def fake_score(slice_audio, expected_guru, references, embedder):
        score_calls.append(len(slice_audio))
        if len(score_calls) == 1:
            return [
                {
                    "predicted": "krishnaji",
                    "cosine": 0.65,
                    "margin": 0.25,
                    "scores": {"krishnaji": 0.65, "preethaji": 0.40},
                },
                {
                    "predicted": "krishnaji",
                    "cosine": 0.62,
                    "margin": 0.22,
                    "scores": {"krishnaji": 0.62, "preethaji": 0.40},
                },
            ], 0
        return [
            {
                "predicted": "krishnaji",
                "cosine": 0.70,
                "margin": 0.30,
                "scores": {"krishnaji": 0.70, "preethaji": 0.40},
            },
            {
                "predicted": "krishnaji",
                "cosine": 0.20,
                "margin": 0.10,
                "scores": {"krishnaji": 0.20, "preethaji": 0.10},
            },
        ], 0

    monkeypatch.setattr(ig, "score_span_windows", fake_score)
    monkeypatch.setattr(ig, "get_gurus", lambda: [{"id": "krishnaji"}, {"id": "preethaji"}])
    monkeypatch.setattr(ig, "extract_tags", lambda _t: [])
    monkeypatch.setattr(ig, "extract_entities", lambda _t: [])
    monkeypatch.setattr(ig, "resolve_source_rights_status", lambda *_a, **_k: "licensed")

    client = FakeClient()
    n_spans, n_verified = ig.certify_video_spans(
        client,
        "vid_cert",
        wav,
        embedder=object(),
        references={"krishnaji": np.ones(4), "preethaji": np.zeros(4)},
        cosine_floor=0.40,
        margin_threshold=0.05,
    )
    assert n_spans == 2
    assert n_verified == 1
    assert len(score_calls) == 2  # Called once per span, not twice!

    c0 = {**child_points[0].payload, **client.patches["c0"]}
    assert c0["speaker_verified"] is True
    assert c0["speaker_role"] == "guru"
    assert c0["voice_score"] == 0.62  # span_cosine_min, not mean
    assert c0["voice_margin"] == 0.22  # span_margin_min
    assert c0["voice_window_check"] == "pass"
    assert speaker_write_violations(c0) == []
    SourceSpan.model_validate(_strip_record_type(c0))

    c1 = {**child_points[1].payload, **client.patches["c1"]}
    assert c1["speaker_verified"] is False  # Mean 0.45 >= 0.40 must NOT override failing window!
    assert c1["speaker_verification_status"] == "ecapa_failed"
    assert c1["voice_verification_method"] is None
    assert c1["voice_window_check"] == "fail"
    assert c1["voice_score"] == 0.20
    assert c1["voice_margin"] == 0.10
    SourceSpan.model_validate(_strip_record_type(c1))

    p0 = {**parent_points[0].payload, **client.patches["p0"]}
    assert p0["speaker_verified"] is False  # Not all children verified
    assert p0["domain_rights_status"] == "licensed"
    ParentUnit.model_validate(_strip_record_type(p0))


def test_parent_metadata_fails_closed_when_child_metadata_is_missing(
    monkeypatch, tmp_path: Path
) -> None:
    sr = 16_000
    wav = tmp_path / "vid_missing_metadata.wav"
    sf.write(str(wav), np.full(sr * 15, 0.05, dtype=np.float32), sr)
    parents, spans, _ = build_context_records(
        video_id="vid_missing_metadata",
        segments=[{"start_ms": 0, "end_ms": 14_000, "text": "Complete teaching segment."}],
        rights_resolver=lambda **_: "licensed",
    )
    child_payload = {**spans[0].to_payload()}
    child_payload.pop("chunker_version", None)
    child_payload.pop("domain_rights_status", None)
    child_points = [SimpleNamespace(id="c0", payload=child_payload)]
    parent_points = [SimpleNamespace(id="p0", payload={**parents[0].to_payload()})]

    class FakeClient:
        def __init__(self):
            self.patches = {}

        def scroll(self, _collection, scroll_filter, **_kwargs):
            rt = next(
                c.match.value for c in scroll_filter.must if getattr(c, "key", "") == "record_type"
            )
            return (child_points, None) if rt == "retrieval_child" else (parent_points, None)

        def set_payload(self, collection_name, payload, points, wait=True):
            for pid in points:
                self.patches.setdefault(pid, {}).update(payload)

    monkeypatch.setattr(
        ig,
        "score_span_windows",
        lambda *_a, **_k: (
            [
                {
                    "predicted": "krishnaji",
                    "cosine": 0.7,
                    "margin": 0.3,
                    "scores": {"krishnaji": 0.7, "preethaji": 0.4},
                }
            ],
            0,
        ),
    )
    monkeypatch.setattr(ig, "get_gurus", lambda: [{"id": "krishnaji"}, {"id": "preethaji"}])
    monkeypatch.setattr(ig, "extract_tags", lambda _t: [])
    monkeypatch.setattr(ig, "extract_entities", lambda _t: [])

    client = FakeClient()
    ig.certify_video_spans(
        client,
        "vid_missing_metadata",
        wav,
        embedder=object(),
        references={"krishnaji": np.ones(4), "preethaji": np.zeros(4)},
        cosine_floor=0.4,
        margin_threshold=0.05,
    )
    parent_patch = client.patches["p0"]
    assert parent_patch["chunker_version"] == "unknown_legacy"
    assert parent_patch["domain_rights_status"] == "unverified"


def test_offline_speaker_turn_split_rescues_xuvgd2fzp1g_timestamps(tmp_path: Path) -> None:
    """Offline reproduction of xuVGD2FZP1g (299.4-306.6s seeker -> 306.9-326.6s teacher)."""
    sr = 16_000
    wav = tmp_path / "xuVGD2FZP1g.wav"
    sf.write(str(wav), np.full(sr * 330, 0.05, dtype=np.float32), sr)

    segments = [
        {"start": 299.4, "end": 302.4, "text": "Can you tell us about action?"},
        {"start": 303.6, "end": 306.6, "text": "Why is doing not enough?"},
        {
            "start": 306.9,
            "end": 311.6,
            "text": "Being is the most important thing. What humanity is doing is only doing.",
        },
        {
            "start": 313.7,
            "end": 326.6,
            "text": (
                "Okay. So you have to do from a beautiful state of being so that every "
                "single action brings real peace and transformation."
            ),
        },
    ]

    def scorer(_slice_audio, seg):
        # First two segments (<306.7s) are unknown seeker (< cosine_floor); >=306.9s is teacher.
        if seg["start"] < 306.7:
            return [{"predicted": "krishnaji", "cosine": 0.18, "margin": 0.02}]
        return [{"predicted": "krishnaji", "cosine": 0.64, "margin": 0.30}]

    annotated = ig.annotate_speaker_turn_boundaries(
        segments,
        wav,
        embedder=None,
        references={"krishnaji": np.ones(4), "preethaji": np.zeros(4)},
        cosine_floor=0.40,
        segment_scorer=scorer,
    )
    assert annotated[2].get("speaker_boundary") is True
    assert not annotated[3].get("speaker_boundary")

    rejections = []
    parents, spans, rejected = build_context_records(
        video_id="xuVGD2FZP1g",
        segments=annotated,
        rights_resolver=lambda **_: "licensed",
        rejection_persistor=lambda **row: rejections.append(row) or True,
    )
    assert (
        rejected == 1
    )  # Seeker turn 299.4-306.6s (7.2s) cleanly rejected without poisoning teacher
    assert "window_duration_out_of_range:7200ms" in rejections[0]["reason"]
    assert len(spans) == 1
    assert (spans[0].start_ms, spans[0].end_ms) == (306_900, 326_600)
    assert spans[0].verbatim_text.startswith("Being is the most important thing.")
    assert len(parents) == 1


def test_certify_video_spans_handles_indeterminate_no_windows_cleanly(
    monkeypatch, tmp_path: Path
) -> None:
    sr = 16_000
    wav = tmp_path / "vid_indet.wav"
    sf.write(str(wav), np.zeros(sr * 15, dtype=np.float32), sr)

    parents, spans, _ = build_context_records(
        video_id="vid_indet",
        segments=[{"start_ms": 0, "end_ms": 14_000, "text": "Silent window test segment."}],
        rights_resolver=lambda **_: "licensed",
    )
    scoped = spans[0].model_copy(
        update={"tenant_id": "oneness", "corpus_id": "askmukthiguru", "source_id": "s1"}
    )
    child_points = [SimpleNamespace(id="c0", payload={**scoped.to_payload()})]
    parent_points = [SimpleNamespace(id="p0", payload={**parents[0].to_payload()})]

    class FakeClient:
        def __init__(self):
            self.patches = {}

        def scroll(self, collection, scroll_filter, limit, offset=None, with_payload=True):
            rt = next(
                c.match.value for c in scroll_filter.must if getattr(c, "key", "") == "record_type"
            )
            return (child_points, None) if rt == "retrieval_child" else (parent_points, None)

        def set_payload(self, collection_name, payload, points, wait=True):
            for pid in points:
                self.patches.setdefault(pid, {}).update(payload)

    monkeypatch.setattr(ig, "score_span_windows", lambda *_a, **_k: ([], 5))
    monkeypatch.setattr(ig, "get_gurus", lambda: [{"id": "krishnaji"}, {"id": "preethaji"}])
    monkeypatch.setattr(ig, "extract_tags", lambda _t: [])
    monkeypatch.setattr(ig, "extract_entities", lambda _t: [])
    monkeypatch.setattr(ig, "resolve_source_rights_status", lambda *_a, **_k: "licensed")

    client = FakeClient()
    n_spans, n_verified = ig.certify_video_spans(
        client,
        "vid_indet",
        wav,
        embedder=object(),
        references={"krishnaji": np.ones(4), "preethaji": np.zeros(4)},
        cosine_floor=0.40,
        margin_threshold=0.05,
    )
    assert (n_spans, n_verified) == (1, 0)
    c0 = {**child_points[0].payload, **client.patches["c0"]}
    assert c0["speaker_verified"] is False
    assert c0["speaker_verification_status"] == "pending_voice_check"
    assert c0["voice_verification_method"] is None
    assert c0["voice_window_check"] is None
    SourceSpan.model_validate(_strip_record_type(c0))


def test_reverify_and_enrich_v13_verifies_preethaji_and_rejects_mean_override(monkeypatch) -> None:
    from scripts.ops import reverify_and_enrich_v13 as rev

    _, spans, _ = build_context_records(
        video_id="vid_rev",
        segments=[{"start_ms": 0, "end_ms": 14_000, "text": "Peace transforms every moment."}],
        rights_resolver=lambda **_: "licensed",
    )
    scoped_pl = (
        spans[0]
        .model_copy(
            update={"tenant_id": "oneness", "corpus_id": "askmukthiguru", "source_id": "s1"}
        )
        .to_payload()
    )

    # Case 1: Preethaji speaks every window cleanly — must verify Preethaji, not fall back to krishnaji!
    monkeypatch.setattr(
        rev,
        "score_span_windows",
        lambda *_a, **_k: (
            [
                {
                    "predicted": "preethaji",
                    "cosine": 0.68,
                    "margin": 0.25,
                    "scores": {"krishnaji": 0.43, "preethaji": 0.68},
                },
                {
                    "predicted": "preethaji",
                    "cosine": 0.61,
                    "margin": 0.21,
                    "scores": {"krishnaji": 0.40, "preethaji": 0.61},
                },
            ],
            0,
        ),
    )
    patch_p, is_ver_p, is_pend_p = rev.score_and_build_span_patch(
        scoped_pl,
        np.ones(16_000, dtype=np.float32),
        embedder=object(),
        references={"krishnaji": np.ones(4), "preethaji": np.zeros(4)},
        cosine_floor=0.40,
        margin_threshold=0.05,
    )
    assert is_ver_p is True
    assert is_pend_p is False
    assert patch_p["guru_id"] == "preethaji"
    assert patch_p["speaker_id"] == "preethaji"
    assert patch_p["voice_score"] == 0.61
    assert patch_p["voice_margin"] == 0.21
    assert patch_p["voice_window_check"] == "pass"
    merged_p = {**scoped_pl, **patch_p}
    assert speaker_write_violations(merged_p) == []
    SourceSpan.model_validate(_strip_record_type(merged_p))

    # Case 2: Mean cosine >= floor, but one window drops below floor -> must fail (no mean override).
    monkeypatch.setattr(
        rev,
        "score_span_windows",
        lambda *_a, **_k: (
            [
                {
                    "predicted": "krishnaji",
                    "cosine": 0.72,
                    "margin": 0.30,
                    "scores": {"krishnaji": 0.72, "preethaji": 0.42},
                },
                {
                    "predicted": "krishnaji",
                    "cosine": 0.25,
                    "margin": 0.10,
                    "scores": {"krishnaji": 0.25, "preethaji": 0.15},
                },
            ],
            0,
        ),
    )
    patch_f, is_ver_f, is_pend_f = rev.score_and_build_span_patch(
        scoped_pl,
        np.ones(16_000, dtype=np.float32),
        embedder=object(),
        references={"krishnaji": np.ones(4), "preethaji": np.zeros(4)},
        cosine_floor=0.40,
        margin_threshold=0.05,
    )
    assert is_ver_f is False
    assert is_pend_f is False
    assert patch_f["speaker_verified"] is False
    assert patch_f["speaker_verification_status"] == "ecapa_failed"
    assert patch_f["voice_verification_method"] is None
    assert patch_f["voice_window_check"] == "fail"
    assert patch_f["voice_score"] == 0.25
    assert patch_f["guru_id"] == "preethaji_krishnaji"
    assert patch_f["speaker_id"] == "shared_unverified"
    stale_positive = {
        **scoped_pl,
        "speaker_verified": True,
        "guru_id": "krishnaji",
        "speaker_id": "krishnaji",
    }
    merged_failed = {**stale_positive, **patch_f}
    assert merged_failed["guru_id"] == "preethaji_krishnaji"
    assert merged_failed["speaker_id"] == "shared_unverified"
    SourceSpan.model_validate(_strip_record_type(merged_failed))


def test_ingest_and_certify_corpus_streams_paginates_and_uses_min_cosine(
    monkeypatch, tmp_path: Path
) -> None:
    from scripts.ops import ingest_and_certify_corpus as icc

    sr = 16_000
    wav = tmp_path / "vid_icc.wav"
    sf.write(str(wav), np.full(sr * 45, 0.05, dtype=np.float32), sr)

    _, spans, _ = build_context_records(
        video_id="vid_icc",
        segments=[
            {"start_ms": 0, "end_ms": 14_000, "text": "First complete teaching segment."},
            {"start_ms": 14_000, "end_ms": 42_000, "text": "Second complete teaching segment."},
        ],
        rights_resolver=lambda **_: "licensed",
    )
    scoped_spans = [
        s.model_copy(
            update={"tenant_id": "oneness", "corpus_id": "askmukthiguru", "source_id": "s1"}
        )
        for s in spans
    ]
    pages = [
        ([SimpleNamespace(id="c0", payload={**scoped_spans[0].to_payload()})], "page-2"),
        ([SimpleNamespace(id="c1", payload={**scoped_spans[1].to_payload()})], None),
    ]
    parent_pages = [
        (
            [
                SimpleNamespace(
                    id="p0",
                    payload={
                        "record_type": "parent_unit",
                        "video_id": "vid_icc",
                        "parent_unit_id": scoped_spans[0].parent_unit_id,
                        "ordered_source_span_ids": [s.source_span_id for s in scoped_spans],
                    },
                )
            ],
            None,
        )
    ]

    class FakeClient:
        def __init__(self):
            self.patches = {}
            self.scroll_offsets = []

        def scroll(self, collection, scroll_filter, limit, offset=None, with_payload=True):
            self.scroll_offsets.append(offset)
            is_parent = any(
                getattr(condition, "key", "") == "record_type"
                and getattr(getattr(condition, "match", None), "value", "") == "parent_unit"
                for condition in scroll_filter.must
            )
            if is_parent:
                return parent_pages[0]
            return pages[0] if offset is None else pages[1]

        def set_payload(self, collection_name, payload, points, wait=False):
            for pid in points:
                self.patches.setdefault(pid, {}).update(payload)

    calls = []

    def fake_score(slice_audio, expected_guru, references, embedder):
        calls.append(len(slice_audio))
        if len(calls) == 1:
            return [
                {
                    "predicted": "preethaji",
                    "cosine": 0.66,
                    "margin": 0.22,
                    "scores": {"krishnaji": 0.44, "preethaji": 0.66},
                },
                {
                    "predicted": "preethaji",
                    "cosine": 0.58,
                    "margin": 0.18,
                    "scores": {"krishnaji": 0.40, "preethaji": 0.58},
                },
            ], 0
        return [
            {
                "predicted": "krishnaji",
                "cosine": 0.72,
                "margin": 0.30,
                "scores": {"krishnaji": 0.72, "preethaji": 0.42},
            },
            {
                "predicted": "krishnaji",
                "cosine": 0.22,
                "margin": 0.08,
                "scores": {"krishnaji": 0.22, "preethaji": 0.14},
            },
        ], 0

    monkeypatch.setattr(icc, "score_span_windows", fake_score)
    monkeypatch.setattr(icc, "extract_tags", lambda _t: [])
    monkeypatch.setattr(icc, "extract_entities", lambda _t: [])

    client = FakeClient()
    n_pts, n_ver = icc.certify_video_points(
        client,
        "vid_icc",
        wav,
        embedder=object(),
        references={"krishnaji": np.ones(4), "preethaji": np.zeros(4)},
        cosine_floor=0.40,
        margin_threshold=0.05,
    )
    assert client.scroll_offsets == [None, "page-2", None]
    assert (n_pts, n_ver) == (2, 1)

    c0 = {**scoped_spans[0].to_payload(), **client.patches["c0"]}
    assert c0["speaker_verified"] is True
    assert c0["guru_id"] == "preethaji"
    assert c0["voice_score"] == 0.58
    assert speaker_write_violations(c0) == []
    SourceSpan.model_validate(_strip_record_type(c0))

    c1 = {**scoped_spans[1].to_payload(), **client.patches["c1"]}
    assert c1["speaker_verified"] is False
    assert c1["speaker_verification_status"] == "ecapa_failed"
    assert c1["voice_score"] == 0.22
    assert c1["voice_window_check"] == "fail"
    SourceSpan.model_validate(_strip_record_type(c1))

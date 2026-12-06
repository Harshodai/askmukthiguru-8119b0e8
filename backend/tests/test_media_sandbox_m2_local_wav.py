"""M2 unit tests for local-WAV sandbox decoding, 86-byte stub rejection (X21),
valid PCM WAV compatibility, and audio_transcriber / whisper_local_service wiring."""

from __future__ import annotations

import importlib.util
import io
import struct
import sys
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from app.config import settings
from ingest import audio_transcriber
from ingest.audio_guard import AudioStubError
from services import first_person_ingest_service, whisper_local_service
from services.egress_gateway_client import EgressDenied
from services.media_sandbox_client import ExtractResult

ROOT = Path(__file__).resolve().parents[2]


def _pcm_wav(duration_s: float = 0.25, rate: int = 16000, channels: int = 1) -> bytes:
    num_frames = max(1, int(rate * duration_s))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x01\x00" * num_frames * channels)
    return buf.getvalue()


def _wav_86_byte_stub() -> bytes:
    """Construct an 86-byte RIFF/WAVE stub with declared data size > 0 but zero PCM bytes."""
    header = (
        b"RIFF"
        + struct.pack("<I", 32000 + 78)
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
        + b"LIST"
        + struct.pack("<I", 34)
        + (b"\x00" * 34)
        + b"data"
        + struct.pack("<I", 32000)
    )
    assert len(header) == 86
    return header


# Job ids must be uuid4().hex-shaped (supervisor and client share that pattern).
_JID_STUB = "5" * 32
_JID_VALID = "a" * 32


def _load_supervisor(monkeypatch, tmp_path: Path):
    spec = importlib.util.spec_from_file_location(
        "media_sandbox_supervisor_wav_test",
        ROOT / "infrastructure" / "media-sandbox" / "supervisor.py",
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    inbox, outbox, work = tmp_path / "in", tmp_path / "out", tmp_path / "work"
    inbox.mkdir()
    outbox.mkdir()
    work.mkdir()
    monkeypatch.setattr(mod, "INBOX", inbox)
    monkeypatch.setattr(mod, "OUTBOX", outbox)
    monkeypatch.setattr(mod, "WORK", work)
    return mod, inbox, outbox, work


def test_supervisor_rejects_86_byte_wav_stub_on_probe_and_extract(monkeypatch, tmp_path):
    sup, inbox, outbox, _work = _load_supervisor(monkeypatch, tmp_path)
    stub_job = inbox / _JID_STUB
    stub_job.mkdir()
    (stub_job / "input.bin").write_bytes(_wav_86_byte_stub())

    run_spy = Mock(side_effect=AssertionError("ffprobe/ffmpeg must not run on 86-byte stub"))
    monkeypatch.setattr(sup, "run", run_spy)

    for op in ("probe", "extract_wav"):
        with pytest.raises(sup.JobError) as exc:
            sup.process(_JID_STUB, {"op": op, "max_duration_s": 60, "max_out_bytes": 1 << 20})
        assert exc.value.code == "audio_stub"
    run_spy.assert_not_called()
    assert not (outbox / _JID_STUB / "out.wav").exists()


def test_supervisor_accepts_valid_pcm_wav_input(monkeypatch, tmp_path):
    sup, inbox, _outbox, _work = _load_supervisor(monkeypatch, tmp_path)
    valid_job = inbox / _JID_VALID
    valid_job.mkdir()
    (valid_job / "input.bin").write_bytes(_pcm_wav(0.25, rate=44100, channels=2))

    monkeypatch.setattr(
        sup,
        "probe",
        lambda _inp, _demux: {
            "duration_s": 0.25,
            "format_name": "wav",
            "streams": [{"codec_type": "audio", "codec_name": "pcm_s16le"}],
        },
    )
    res = sup.process(_JID_VALID, {"op": "probe", "max_duration_s": 60, "max_out_bytes": 0})
    assert res["ok"] is True
    assert res["probe"]["duration_s"] == 0.25


def test_first_person_ingest_rejects_86_byte_archive_stub(monkeypatch, tmp_path):
    video_id = "dQw4w9WgXcQ"
    archive_dir = tmp_path / "audio_archive" / "wavs"
    archive_dir.mkdir(parents=True)
    stub_path = archive_dir / f"{video_id}.wav"
    stub_path.write_bytes(_wav_86_byte_stub())

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    monkeypatch.setattr(first_person_ingest_service, "record_fp_job_progress", MagicMock())
    dl_spy = Mock(side_effect=AssertionError("must not fall back to download on archive stub"))
    monkeypatch.setattr("ingest.audio_transcriber.download_audio_stream", dl_spy)

    with pytest.raises(RuntimeError, match="Local archive WAV validation failed"):
        first_person_ingest_service.execute_first_person_video_ingestion(
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            job_id="job-stub-86",
            rights_cleared=True,
        )
    dl_spy.assert_not_called()


def test_first_person_ingest_probes_valid_archive_wav_and_extracts_via_sandbox(
    monkeypatch, tmp_path
):
    video_id = "dQw4w9WgXcQ"
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    monkeypatch.setattr(settings, "media_sandbox_enabled", True)
    monkeypatch.setattr(first_person_ingest_service, "record_fp_job_progress", MagicMock())

    sandbox_calls: list[tuple[str, Path]] = []

    class FakeSandbox:
        def probe(self, src, *, max_duration_s):
            sandbox_calls.append(("probe", Path(src).resolve()))
            return {"duration_s": 1.0}

        def extract_wav(self, src, dest, *, max_duration_s, max_out_bytes):
            sandbox_calls.append(("extract_wav", Path(src).resolve()))
            Path(dest).write_bytes(_pcm_wav(0.5))
            return ExtractResult(Path(dest), 0.5, {"duration_s": 0.5})

    monkeypatch.setattr("services.media_sandbox_client.client_from_env", lambda: FakeSandbox())
    monkeypatch.setattr(
        "subprocess.run", Mock(side_effect=AssertionError("in-process ffmpeg must not run"))
    )

    # Case A: valid archive WAV -> probe only, never rewritten
    archive_dir = tmp_path / "audio_archive" / "wavs"
    archive_dir.mkdir(parents=True)
    arch_wav = archive_dir / f"{video_id}.wav"
    orig_bytes = _pcm_wav(0.25)
    arch_wav.write_bytes(orig_bytes)
    monkeypatch.chdir(tmp_path)

    seen_audio_paths: list[Path] = []

    class FakePipe:
        async def ingest_video(self, path, **kw):
            seen_audio_paths.append(Path(kw["audio_path"]))
            return SimpleNamespace(chunks_ingested=3, point_ids=["p1", "p2", "p3"], status="ok")

    monkeypatch.setattr("ingest.video_pipeline.VideoPipeline", lambda *a, **k: FakePipe())
    res = first_person_ingest_service.execute_first_person_video_ingestion(
        video_url=f"https://youtu.be/{video_id}",
        job_id="job-arch",
        rights_cleared=True,
    )
    assert res["clips_indexed"] == 3
    assert seen_audio_paths == [arch_wav.resolve()]
    assert sandbox_calls == [("probe", arch_wav.resolve())]
    assert arch_wav.read_bytes() == orig_bytes

    # Case B: no archive WAV -> download + sandbox extract_wav (no ffmpeg subprocess)
    arch_wav.unlink()
    sandbox_calls.clear()
    seen_audio_paths.clear()
    raw_dl = tmp_path / "raw_audio.m4a"
    raw_dl.write_bytes(b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 256)
    monkeypatch.setattr("ingest.audio_transcriber.download_audio_stream", lambda _u, _d: raw_dl)

    res2 = first_person_ingest_service.execute_first_person_video_ingestion(
        video_url=f"https://youtu.be/{video_id}",
        job_id="job-dl",
        rights_cleared=True,
    )
    assert res2["clips_indexed"] == 3
    assert seen_audio_paths and seen_audio_paths[0].name == f"{video_id}.wav"
    assert sandbox_calls == [("extract_wav", raw_dl)]


def test_audio_transcriber_sandbox_compress_and_chunk_without_ffmpeg(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "media_sandbox_enabled", True)
    monkeypatch.setattr(
        "subprocess.run", Mock(side_effect=AssertionError("in-process ffmpeg must not run"))
    )

    calls: list[str] = []

    class FakeSandbox:
        def probe(self, src, *, max_duration_s):
            calls.append("probe")
            return {"duration_s": 2.0}

        def extract_wav(self, src, dest, *, max_duration_s, max_out_bytes):
            calls.append("extract_wav")
            Path(dest).write_bytes(_pcm_wav(2.0, rate=16000, channels=1))
            return ExtractResult(Path(dest), 2.0, {"duration_s": 2.0})

    monkeypatch.setattr("services.media_sandbox_client.client_from_env", lambda: FakeSandbox())

    src = tmp_path / "input.wav"
    src.write_bytes(_pcm_wav(2.0, rate=44100, channels=2))
    out_wav = audio_transcriber.compress_audio_to_mono(src, tmp_path)
    assert out_wav.suffix == ".wav" and out_wav.exists()

    chunks = audio_transcriber.chunk_audio_keyframe_segments(out_wav, tmp_path, segment_seconds=1)
    assert len(chunks) == 2
    assert all(c.suffix == ".wav" and c.exists() for c in chunks)
    assert calls == ["extract_wav", "probe"]

    # 86-byte stub is rejected before sandbox or ffmpeg
    stub = tmp_path / "stub.wav"
    stub.write_bytes(_wav_86_byte_stub())
    with pytest.raises(AudioStubError):
        audio_transcriber.compress_audio_to_mono(stub, tmp_path)


def test_audio_transcriber_is_safe_public_url_rejects_mapped_ipv6_and_alt_ipv4():
    assert audio_transcriber.is_safe_public_url("http://[::ffff:127.0.0.1]/a.mp3") is False
    assert audio_transcriber.is_safe_public_url("http://2130706433/a.mp3") is False
    assert audio_transcriber.is_safe_public_url("http://100.64.0.1/a.mp3") is False
    assert audio_transcriber.is_safe_public_url("http://user:pass@example.com/a.mp3") is False


def test_download_audio_stream_checks_provenance_and_rejects_unverified_host(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "ingestion.web_ingest_pipeline._require_isolated_egress",
        lambda: "http://egress-gateway:3128",
    )
    monkeypatch.setattr(audio_transcriber, "is_safe_public_url", lambda _u: True)
    monkeypatch.setattr(audio_transcriber.shutil, "which", lambda name: f"/usr/bin/{name}")

    def fake_run(cmd, timeout=1800):
        assert "--proxy" in cmd
        (tmp_path / "audio_source.m4a").write_bytes(b"RIFF" + b"\x00" * 200)
        return SimpleNamespace(returncode=0, stdout="https://evil.invalid/redirected\n", stderr="")

    monkeypatch.setattr(audio_transcriber, "_run_subprocess", fake_run)
    monkeypatch.setattr(
        "services.egress_gateway_client.verify_job_final_url",
        Mock(side_effect=EgressDenied("host mismatch", "unverified_final_url")),
    )

    with pytest.raises(ValueError, match="provenance rejected"):
        audio_transcriber.download_audio_stream(
            "https://www.youtube.com/watch?v=abcdefghijk", tmp_path
        )
    assert not (tmp_path / "audio_source.m4a").exists()


def test_whisper_local_download_audio_routes_proxy_provenance_and_sandbox(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "ingestion.web_ingest_pipeline._require_isolated_egress",
        lambda: "http://egress-gateway:3128",
    )
    monkeypatch.setattr(settings, "media_sandbox_enabled", True)
    monkeypatch.setattr("services.cookie_helper.ensure_cookies_file", lambda **kw: None)

    seen_cmd: list[str] = []

    def fake_subproc(cmd, **_kw):
        seen_cmd[:] = cmd
        (tmp_path / "abcdefghijk_raw.webm").write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 200)
        return SimpleNamespace(
            returncode=0, stdout="https://www.youtube.com/watch?v=abcdefghijk\n", stderr=""
        )

    monkeypatch.setattr(whisper_local_service.subprocess, "run", fake_subproc)
    monkeypatch.setattr(
        "services.egress_gateway_client.verify_job_final_url",
        lambda _jid, u, **_k: u,
    )

    class FakeSandbox:
        def extract_wav(self, src, dest, *, max_duration_s, max_out_bytes):
            Path(dest).write_bytes(_pcm_wav(0.5))
            return ExtractResult(Path(dest), 0.5, {"duration_s": 0.5})

    monkeypatch.setattr("services.media_sandbox_client.client_from_env", lambda: FakeSandbox())

    out = whisper_local_service.download_audio("abcdefghijk", str(tmp_path))
    assert out == str(tmp_path / "abcdefghijk.wav")
    assert Path(out).exists()
    assert "--proxy" in seen_cmd
    assert not any("ffmpeg:" in arg for arg in seen_cmd)
    assert not (tmp_path / "abcdefghijk_raw.webm").exists()

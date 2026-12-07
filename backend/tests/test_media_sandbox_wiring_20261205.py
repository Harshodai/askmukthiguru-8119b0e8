"""MEDIA_SANDBOX_ENABLED wiring: both flag states at every call site, with a fake sandbox client.

The real container is exercised by tests/integration/test_media_sandbox_disposable.py; here we
prove routing and failure typing: flag off = the old refusal (no read, no subprocess), flag on =
every decode/probe goes to the client, a failure is terminal and typed (one call, no retry, no
in-process fallback).
"""

import asyncio
import io
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest
from fastapi import HTTPException

from app.api import ingest
from app.config import settings
from ingest.video_pipeline import (
    MediaProcessingRejected,
    UnsafeMediaProcessingUnavailable,
    VideoPipeline,
    require_isolated_media_processing,
    run_in_sandbox,
)
from services.media_sandbox_client import (
    ExtractResult,
    MediaOutputInvalid,
    MediaRejected,
    MediaSandboxTimeout,
    MediaSandboxUnavailable,
)


class FakeClient:
    def __init__(self, exc: Exception | None = None, duration: float = 3.0) -> None:
        self.exc, self.duration, self.calls = exc, duration, []

    def probe(self, src, *, max_duration_s):
        self.calls.append(("probe", Path(src)))
        if self.exc:
            raise self.exc
        return {"duration_s": self.duration}

    def extract_wav(self, src, dest, *, max_duration_s, max_out_bytes):
        self.calls.append(("extract_wav", Path(src)))
        if self.exc:
            raise self.exc
        Path(dest).write_bytes(b"RIFFfake-wav")
        return ExtractResult(Path(dest), self.duration, {})


@pytest.fixture(autouse=True)
def _stub_rejection_ledger():
    """X40: a rejected ingest (e.g. transcript_too_short) must persist to the rejection ledger,
    which fails closed without a Supabase client under pytest. These tests are about sandbox
    routing, not the ledger, so give it a stub client (same pattern as test_video_pipeline)."""
    with patch("app.telemetry_db._get_client", return_value=MagicMock()):
        yield


@pytest.fixture
def no_inprocess_decode(monkeypatch):
    """Any in-process ffmpeg/ffprobe, or network, fails the test."""
    boom = Mock(side_effect=AssertionError("in-process decode / network"))
    monkeypatch.setattr("subprocess.run", boom)
    monkeypatch.setattr("subprocess.Popen", boom)
    monkeypatch.setattr("socket.socket.connect", boom)


@pytest.fixture
def sandbox_on(monkeypatch, no_inprocess_decode):
    monkeypatch.setattr(settings, "media_sandbox_enabled", True)

    def install(client):
        monkeypatch.setattr("services.media_sandbox_client.client_from_env", lambda: client)
        return client

    return install


def test_flag_defaults_off():
    assert settings.model_fields["media_sandbox_enabled"].default is False


def test_flag_off_refuses_everywhere(monkeypatch, tmp_path, no_inprocess_decode):
    monkeypatch.setattr(settings, "media_sandbox_enabled", False)
    spy = Mock()
    monkeypatch.setattr("services.media_sandbox_client.client_from_env", spy)
    with pytest.raises(UnsafeMediaProcessingUnavailable):
        require_isolated_media_processing()
    with pytest.raises(UnsafeMediaProcessingUnavailable):
        asyncio.run(run_in_sandbox("probe", tmp_path / "x"))
    pipe = VideoPipeline(qdrant_service=Mock(), embedding_service=Mock())
    with pytest.raises(UnsafeMediaProcessingUnavailable):
        asyncio.run(pipe._probe_duration(str(tmp_path / "x")))
    with pytest.raises(UnsafeMediaProcessingUnavailable):
        asyncio.run(pipe._extract_audio(str(tmp_path / "x"), str(tmp_path / "o.wav")))
    spy.assert_not_called()  # flag off must not even build a client


def test_pipeline_helpers_use_sandbox_when_on(sandbox_on, tmp_path):
    client = sandbox_on(FakeClient(duration=7.5))
    pipe = VideoPipeline(qdrant_service=Mock(), embedding_service=Mock())
    assert asyncio.run(pipe._probe_duration(str(tmp_path / "v.mp4"))) == 7.5
    out = tmp_path / "a.wav"
    assert asyncio.run(pipe._extract_audio(str(tmp_path / "v.mp4"), str(out))) == 7.5
    assert [c[0] for c in client.calls] == ["probe", "extract_wav"] and out.exists()


@pytest.mark.parametrize(
    "exc, reason, status",
    [
        (MediaRejected("unsupported_format", "x"), "media_rejected:unsupported_format", 422),
        (MediaOutputInvalid("bad"), "sandbox_output_invalid", 422),
        (MediaSandboxTimeout("slow"), "sandbox_timeout", 503),
        (MediaSandboxUnavailable("down"), "sandbox_unavailable", 503),
    ],
)
def test_sandbox_failure_is_terminal_typed_single_attempt(
    sandbox_on, tmp_path, exc, reason, status
):
    client = sandbox_on(FakeClient(exc))
    pipe = VideoPipeline(qdrant_service=Mock(), embedding_service=Mock())
    with pytest.raises(MediaProcessingRejected) as e:
        asyncio.run(pipe._probe_duration(str(tmp_path / "v.mp4")))
    assert (e.value.reason, e.value.http_status) == (reason, status)
    assert len(client.calls) == 1  # no retry loop, no fallback
    # Not an OSError/TimeoutError: tasks.ingest_tasks.RETRYABLE_INGEST_ERRORS must not retry it.
    assert not isinstance(e.value, (OSError, TimeoutError, ConnectionError))


def test_unconfigured_sandbox_dirs_are_terminal(monkeypatch, tmp_path, no_inprocess_decode):
    monkeypatch.setattr(settings, "media_sandbox_enabled", True)
    monkeypatch.setattr(settings, "media_sandbox_inbox_dir", "")
    monkeypatch.setattr(settings, "media_sandbox_outbox_dir", "")
    with pytest.raises(MediaProcessingRejected) as e:
        asyncio.run(run_in_sandbox("probe", tmp_path / "x"))
    assert e.value.reason == "sandbox_unavailable"


def test_local_wav_ingest_probes_through_sandbox_when_on(sandbox_on, tmp_path):
    """First-person archive path: ingest_video(wav, audio_path=wav) must probe via the sandbox."""
    wav = tmp_path / "v.wav"
    wav.write_bytes(b"RIFF" + b"\0" * 2000)
    client = sandbox_on(FakeClient(duration=12.0))
    pipe = VideoPipeline(qdrant_service=Mock(), embedding_service=Mock())

    async def short(*_a, **_k):
        return "tiny", []

    pipe._transcribe_with_segments = short  # type: ignore[method-assign]
    res = asyncio.run(pipe.ingest_video(str(wav), audio_path=str(wav), video_id="v"))
    assert res.status == "transcript_too_short" and res.duration_seconds == 12.0
    assert client.calls == [("probe", wav)]


def test_local_wav_ingest_refuses_when_off(monkeypatch, tmp_path, no_inprocess_decode):
    monkeypatch.setattr(settings, "media_sandbox_enabled", False)
    wav = tmp_path / "v.wav"
    wav.write_bytes(b"RIFF" + b"\0" * 2000)
    pipe = VideoPipeline(qdrant_service=Mock(), embedding_service=Mock())
    with pytest.raises(UnsafeMediaProcessingUnavailable):
        asyncio.run(pipe.ingest_video(str(wav), audio_path=str(wav), video_id="v"))


# ---- upload route ----


class FakeUpload:
    def __init__(self, data: bytes, filename: str = "s.mp4") -> None:
        self.filename, self._buf = filename, io.BytesIO(data)

    async def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)


def _call_route(upload, container=None):
    return asyncio.run(
        ingest.ingest_upload_video_endpoint.__wrapped__(
            request=MagicMock(),
            file=upload,
            title="",
            speaker="Sri Preethaji & Sri Krishnaji",
            tags="general",
            max_accuracy=True,
            user={"is_superuser": True},
            container=container or MagicMock(),
            _tenant=None,
        )
    )


@pytest.fixture
def route_env(monkeypatch, tmp_path, sandbox_on):
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    monkeypatch.setattr(settings, "qdrant_collection", "scratch_upload_test")
    monkeypatch.setattr(ingest, "_video_storage_dir", lambda: str(tmp_path))
    monkeypatch.setattr(
        "services.first_person_serving_contract.is_protected_upload_target", lambda _c: False
    )
    return tmp_path


def test_route_on_extracts_wav_in_sandbox_and_streams_to_disk(route_env, sandbox_on, monkeypatch):
    client = sandbox_on(FakeClient())

    class FakePipeline:
        def __init__(self, **_k): ...

        async def ingest_video(self, path, **kw):
            assert Path(kw["audio_path"]).exists()  # the sandbox-made WAV is what gets transcribed
            return MagicMock(chunks_ingested=2, point_ids=[])

    monkeypatch.setattr("ingest.video_pipeline.VideoPipeline", FakePipeline)
    container = MagicMock(supabase_client=None)
    resp = _call_route(FakeUpload(b"\x00\x00\x00\x18ftypmp42body"), container)
    assert resp.status == "success" and resp.chunks_indexed == 2
    assert [c[0] for c in client.calls] == ["extract_wav"]
    assert list(route_env.glob("*.wav")) and not list(route_env.glob(".upload-*"))


@pytest.mark.parametrize(
    "exc, status",
    [
        (MediaRejected("unsupported_format", "m3u8"), 422),
        (MediaSandboxUnavailable("down"), 503),
        (MediaSandboxTimeout("slow"), 503),
    ],
)
def test_route_on_sandbox_failure_is_terminal_and_removes_upload(
    route_env, sandbox_on, exc, status
):
    sandbox_on(FakeClient(exc))
    container = MagicMock()
    with pytest.raises(HTTPException) as e:
        _call_route(FakeUpload(b"#EXTM3U\nhttp://127.0.0.1/secret\n"), container)
    assert e.value.status_code == status and "rejected" in e.value.detail
    assert list(route_env.iterdir()) == []  # nothing servable left behind
    row = container.supabase_client.table.return_value.insert.call_args[0][0]
    assert row["status"] == "failed" and row["error_message"].startswith(
        ("media_rejected", "sandbox_")
    )


def test_route_on_enforces_size_cap_while_streaming(route_env, sandbox_on, monkeypatch):
    client = sandbox_on(FakeClient())
    monkeypatch.setattr(ingest, "MAX_VIDEO_UPLOAD_BYTES", 1024)
    with pytest.raises(HTTPException) as e:
        _call_route(FakeUpload(b"x" * 5000))
    assert e.value.status_code == 400 and client.calls == [] and list(route_env.iterdir()) == []
    with pytest.raises(HTTPException) as e:
        _call_route(FakeUpload(b""))
    assert e.value.status_code == 400 and list(route_env.iterdir()) == []

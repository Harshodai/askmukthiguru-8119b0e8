"""Legacy media processing must fail closed until isolation is enforced."""

import asyncio
from unittest.mock import MagicMock, Mock

import pytest
from fastapi import HTTPException

from app.api import ingest
from app.config import settings
from ingest.video_pipeline import UnsafeMediaProcessingUnavailable, VideoPipeline


@pytest.mark.parametrize(
    "content",
    [
        b"#EXTM3U\n#EXTINF:10,\nhttp://127.0.0.1/secret\n",
        b"#EXTM3U\n#EXTINF:10,\nfile:///etc/passwd\n",
        b"ffconcat version 1.0\nfile /etc/passwd\n",
        b"\x00\x00\x00\x18ftypmp42valid-local-video",
    ],
)
def test_upload_refused_before_read_or_media_processing(monkeypatch, content):
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    upload = MagicMock(filename="sample.mp4")
    upload.read = Mock(side_effect=AssertionError("untrusted content must not be read"))
    subprocess_run = Mock(side_effect=AssertionError("subprocess must not start"))
    monkeypatch.setattr("subprocess.run", subprocess_run)
    monkeypatch.setattr("socket.socket.connect", Mock(side_effect=AssertionError("network access")))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            ingest.ingest_upload_video_endpoint.__wrapped__(
                request=MagicMock(),
                file=upload,
                user={"is_superuser": True},
                container=MagicMock(),
                _tenant=None,
            )
        )
    assert exc.value.status_code == 503
    assert "secure media processing" in exc.value.detail
    upload.read.assert_not_called()
    subprocess_run.assert_not_called()


@pytest.mark.parametrize(
    "content",
    [
        b"#EXTM3U\nhttp://127.0.0.1/secret\n",
        b"ffconcat version 1.0\nfile /etc/passwd\n",
        b"\x00\x00\x00\x18ftypmp42valid-local-video",
    ],
)
def test_direct_pipeline_helpers_refuse_without_subprocess_or_input_read(
    monkeypatch, tmp_path, content
):
    path = tmp_path / "input.mp4"
    path.write_bytes(content)
    spawn = Mock(side_effect=AssertionError("subprocess must not start"))
    monkeypatch.setattr("subprocess.run", spawn)
    monkeypatch.setattr("socket.socket.connect", Mock(side_effect=AssertionError("network access")))
    pipeline = VideoPipeline(qdrant_service=Mock(), embedding_service=Mock())
    with pytest.raises(UnsafeMediaProcessingUnavailable):
        asyncio.run(pipeline._probe_duration(str(path)))
    with pytest.raises(UnsafeMediaProcessingUnavailable):
        asyncio.run(pipeline._extract_audio(str(path), str(tmp_path / "audio.wav")))
    spawn.assert_not_called()
    assert not (tmp_path / "audio.wav").exists()

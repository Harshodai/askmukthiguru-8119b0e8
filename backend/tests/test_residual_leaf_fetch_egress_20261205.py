"""Direct fetch helpers must enforce egress policy at their leaf boundary."""

from unittest.mock import Mock

import pytest

from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable


@pytest.mark.asyncio
async def test_social_stream_helper_refuses_before_dns_client_or_file(tmp_path, monkeypatch):
    from ingest.social_media_loader import download_streaming_file

    dns = Mock(side_effect=AssertionError("DNS must not run"))
    client = Mock(side_effect=AssertionError("HTTP client must not start"))
    destination = tmp_path / "download.bin"
    monkeypatch.setattr("socket.getaddrinfo", dns)
    monkeypatch.setattr("httpx.AsyncClient", client)

    with pytest.raises(WebFetchEgressUnavailable):
        await download_streaming_file("https://video.example/media.mp4", str(destination))

    dns.assert_not_called()
    client.assert_not_called()
    assert not destination.exists()


def test_standalone_whisper_downloader_refuses_before_cookie_or_subprocess(tmp_path, monkeypatch):
    from services import whisper_local_service

    cookie = Mock(side_effect=AssertionError("cookie helper must not run"))
    process = Mock(side_effect=AssertionError("yt-dlp must not start"))
    monkeypatch.setattr("services.cookie_helper.ensure_cookies_file", cookie)
    monkeypatch.setattr(whisper_local_service.subprocess, "run", process)
    output_dir = tmp_path / "audio"

    with pytest.raises(WebFetchEgressUnavailable):
        whisper_local_service.download_audio("abcdefghijk", str(output_dir))

    cookie.assert_not_called()
    process.assert_not_called()
    assert not output_dir.exists()

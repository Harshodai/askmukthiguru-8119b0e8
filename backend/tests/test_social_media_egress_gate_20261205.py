"""Remote social-media ingestion stays fail-closed without enforced egress."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest


@pytest.fixture(autouse=True)
def _stub_rejection_ledger():
    """Adapter rejections now write to the X40 ledger (row 26.4.5), which fails closed
    without a client; these tests are about the adapter, so give the ledger a stub."""
    with patch("app.telemetry_db._get_client", return_value=MagicMock()):
        yield


@pytest.mark.asyncio
async def test_remote_social_url_stops_before_dns_httpx_or_ytdlp():
    from ingest.social_media_loader import ingest_social_media

    with (
        patch("ingest.social_media_loader.resolve_and_validate_hostname") as resolve,
        patch("socket.getaddrinfo") as getaddrinfo,
        patch("httpx.AsyncClient") as http_client,
        patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=Mock())}),
    ):
        result = await ingest_social_media("https://www.instagram.com/reel/public-fixture/")

    assert result["method"] == "blocked_egress"
    assert result["text"] == ""
    resolve.assert_not_called()
    getaddrinfo.assert_not_called()
    http_client.assert_not_called()


@pytest.mark.asyncio
async def test_private_literal_is_rejected_without_dns_or_download():
    from ingest.social_media_loader import ingest_social_media

    with (
        patch("socket.getaddrinfo") as getaddrinfo,
        patch("httpx.AsyncClient") as http_client,
        patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=Mock())}),
    ):
        result = await ingest_social_media("http://2130706433/video.mp4")

    assert result["method"] == "blocked_ssrf"
    assert "prohibited IP" in result["error"]
    getaddrinfo.assert_not_called()
    http_client.assert_not_called()


@pytest.mark.asyncio
async def test_unscoped_local_media_path_is_refused_without_cookie_or_ytdlp(monkeypatch, tmp_path):
    from ingest.social_media_loader import ingest_social_media

    local_media = tmp_path / "fixture.mp4"
    local_media.write_bytes(b"fixture")
    cookie_opts = Mock(side_effect=AssertionError("unscoped local paths must not load cookies"))
    ytdlp = Mock(side_effect=AssertionError("unscoped local paths must not launch yt-dlp"))
    file_probe = Mock(side_effect=AssertionError("local path must not be probed"))
    monkeypatch.setattr("ingest.social_media_loader._get_cookie_opts", cookie_opts)
    monkeypatch.setattr("ingest.social_media_loader.os.path.isfile", file_probe)
    with patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=ytdlp)}):
        result = await ingest_social_media(os.fspath(local_media))

    assert result["method"] == "blocked_ssrf"
    assert "disallowed scheme" in result["error"].lower()
    assert result["text"] == ""
    cookie_opts.assert_not_called()
    ytdlp.assert_not_called()
    file_probe.assert_not_called()


def test_eager_orchestration_does_not_index_or_retry_remote_social_url(monkeypatch):
    from celery_config import celery_app
    from ingest import youtube_loader
    from ingest.pipeline import IngestionPipeline
    from tasks import ingest_tasks

    # Exercise the downstream social guard independently of the task boundary.
    monkeypatch.setattr(youtube_loader, "_require_youtube_egress", lambda: "http://gateway")
    qdrant = MagicMock()
    pipeline = IngestionPipeline(qdrant, MagicMock(), MagicMock())
    persist_raw = Mock()
    monkeypatch.setattr(pipeline, "_persist_raw_corpus", persist_raw)
    container = SimpleNamespace(
        ingestion=pipeline,
        exact_cache=MagicMock(),
        semantic_cache=MagicMock(),
    )
    monkeypatch.setattr("app.dependencies.get_container", lambda: container)
    monkeypatch.setattr(
        ingest_tasks.orchestrate_ingestion,
        "run_async",
        lambda coroutine: asyncio.run(coroutine),
    )
    monkeypatch.setattr(ingest_tasks.orchestrate_ingestion, "update_state", Mock())
    retry = Mock(side_effect=AssertionError("remote social rejection must not retry"))
    monkeypatch.setattr(ingest_tasks.orchestrate_ingestion, "retry", retry)

    previous_eager = celery_app.conf.task_always_eager
    previous_propagates = celery_app.conf.task_eager_propagates
    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = False
    try:
        result = ingest_tasks.orchestrate_ingestion.apply(
            args=["https://www.instagram.com/reel/public-fixture/", "en", None, None, ["general"]]
        )
    finally:
        celery_app.conf.task_always_eager = previous_eager
        celery_app.conf.task_eager_propagates = previous_propagates

    assert result.failed()
    assert isinstance(result.result, RuntimeError)
    retry.assert_not_called()
    persist_raw.assert_not_called()
    qdrant.assert_not_called()

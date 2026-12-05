import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException, Request

from ingest import youtube_loader
from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable


@pytest.mark.parametrize(
    "caption_url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/captions",
        "https://user:password@youtube.com/captions",
        "https://redirect.example/next",
    ],
)
def test_watch_page_and_untrusted_caption_url_never_open_http(monkeypatch, caption_url):
    body = {
        "captions": {
            "playerCaptionsTracklistRenderer": {
                "captionTracks": [{"baseUrl": caption_url, "languageCode": "en"}]
            }
        }
    }
    fake_get = Mock(
        return_value=SimpleNamespace(
            status_code=200, text=f"ytInitialPlayerResponse = {json.dumps(body)};"
        )
    )
    monkeypatch.setattr(httpx, "get", fake_get)

    with pytest.raises(WebFetchEgressUnavailable):
        youtube_loader._fetch_watch_page_captions("abcdefghijk", ["en"])
    fake_get.assert_not_called()


@pytest.mark.parametrize(
    "target", ["https://youtube.com/playlist?list=x", "https://evil.example/?list=x", "not a url"]
)
def test_direct_playlist_loader_never_starts_ytdlp(monkeypatch, target):
    import yt_dlp

    ydl = Mock()
    monkeypatch.setattr(yt_dlp, "YoutubeDL", ydl)
    with pytest.raises(WebFetchEgressUnavailable):
        youtube_loader.get_playlist_video_urls(target)
    ydl.assert_not_called()


@pytest.mark.parametrize("task_name", ["ingest_playlist", "orchestrate_ingestion"])
@pytest.mark.parametrize(
    "url", ["https://youtube.com/watch?v=abcdefghijk", "https://evil.example/?list=x"]
)
def test_direct_youtube_tasks_reject_without_loading_or_retrying(monkeypatch, task_name, url):
    from app import dependencies
    from tasks import ingest_tasks

    task = getattr(ingest_tasks, task_name)
    container, retry, state = Mock(), Mock(), Mock()
    monkeypatch.setattr(dependencies, "get_container", container)
    monkeypatch.setattr(task, "retry", retry)
    monkeypatch.setattr(ingest_tasks.AsyncTask, "update_state", state)
    result = task.apply(args=(url,), throw=False)

    assert result.state == "SUCCESS"
    assert result.result["status"] == "rejected"
    assert result.result["classification"] == "source_egress_unavailable"
    container.assert_not_called()
    retry.assert_not_called()
    state.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url", ["https://youtube.com/watch?v=abcdefghijk", "https://youtube.com/playlist?list=x"]
)
async def test_youtube_route_refuses_before_dns_job_insert_or_enqueue(monkeypatch, url):
    from app.api import ingest
    from tasks import ingest_tasks

    dns = Mock()
    monkeypatch.setattr("ingest.pipeline.is_url_safe", dns)
    playlist, video = Mock(), Mock()
    monkeypatch.setattr(ingest_tasks.ingest_playlist, "apply_async", playlist)
    monkeypatch.setattr(ingest_tasks.orchestrate_ingestion, "apply_async", video)
    db = Mock()
    request = Request({"type": "http", "method": "POST", "path": "/api/ingest", "headers": []})

    with pytest.raises(HTTPException) as exc:
        await ingest.ingest_endpoint(
            request,
            ingest.IngestRequest(url=url),
            BackgroundTasks(),
            user={"is_superuser": True},
            container=SimpleNamespace(supabase_client=db),
            _tenant=None,
        )
    assert exc.value.status_code == 503
    dns.assert_not_called()
    db.table.assert_not_called()
    playlist.assert_not_called()
    video.assert_not_called()


def test_preextracted_transcript_remains_local_without_title_fetch(monkeypatch, tmp_path):
    video_id = "Qz012345678"
    repo_root = tmp_path / "repo"
    transcripts = repo_root / "transcripts"
    transcripts.mkdir(parents=True)
    (transcripts / "transcripts.json").write_text(
        json.dumps({video_id: {"captions": "Local text", "title": video_id}})
    )
    monkeypatch.chdir(repo_root)
    monkeypatch.setattr(
        youtube_loader,
        "__file__",
        str(repo_root / "backend" / "ingest" / "youtube_loader.py"),
    )
    monkeypatch.setattr(youtube_loader, "_apply_proxy", lambda: None)
    # The file is deliberately a fresh local fixture even when the test image's
    # clock and the host filesystem timestamp differ.
    monkeypatch.setattr(youtube_loader, "PRE_EXTRACTED_MAX_AGE_SKIP", 365 * 24 * 60 * 60)
    client = Mock()
    monkeypatch.setattr(httpx, "Client", client)

    result = youtube_loader.fetch_transcript_hybrid(video_id)

    assert result["text"] == "Local text"
    assert result["title"] == video_id
    assert result["method"] == "pre_extracted_json"
    client.assert_not_called()


def test_refused_remote_transcript_does_not_mutate_process_proxy(monkeypatch, tmp_path):
    import os

    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    monkeypatch.chdir(repo_root)
    monkeypatch.setattr(
        youtube_loader,
        "__file__",
        str(repo_root / "backend" / "ingest" / "youtube_loader.py"),
    )
    monkeypatch.setenv("WEBSHARE_PROXY_URL", "http://proxy.fixture.invalid:8080")
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    apply_proxy = Mock(side_effect=AssertionError("refused requests must not mutate proxy env"))
    monkeypatch.setattr(youtube_loader, "_apply_proxy", apply_proxy)

    with pytest.raises(WebFetchEgressUnavailable):
        youtube_loader.fetch_transcript_hybrid("ZzUniq12345")

    apply_proxy.assert_not_called()
    assert "HTTP_PROXY" not in os.environ
    assert "HTTPS_PROXY" not in os.environ


@pytest.mark.asyncio
async def test_direct_youtube_service_does_not_fallback_after_egress_refusal(monkeypatch):
    from ingest.sources.youtube_service import YouTubeIngestionService

    service = YouTubeIngestionService()
    tier1 = Mock()
    tier2 = Mock()
    monkeypatch.setattr(service, "_try_tier1", tier1)
    monkeypatch.setattr(service, "_try_tier2", tier2)

    with pytest.raises(WebFetchEgressUnavailable):
        await service.extract_transcript("abcdefghijk")

    tier1.assert_not_called()
    tier2.assert_not_called()

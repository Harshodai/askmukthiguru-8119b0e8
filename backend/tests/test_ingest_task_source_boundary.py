"""Direct broker callers must encounter the same source boundary as API callers."""

from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("task_name", ["orchestrate_ingestion", "ingest_playlist"])
@pytest.mark.parametrize(
    "url",
    [
        "http://127.1/",
        "http://2130706433/",
        "http://0x7f000001/",
        "http://[::ffff:127.0.0.1]/",
        "http://169.254.169.254/",
        "https://user:pass@example.com/",
        "file:///etc/passwd",
        "https://example.com:8443/",
    ],
)
def test_direct_task_rejects_unsafe_source_before_work(monkeypatch, task_name, url):
    from app import dependencies
    from ingest import youtube_loader
    from tasks import ingest_tasks

    monkeypatch.setattr(youtube_loader, "_require_youtube_egress", lambda: "http://gateway")
    container, state, retry = Mock(), Mock(), Mock()
    monkeypatch.setattr(dependencies, "get_container", container)
    monkeypatch.setattr(ingest_tasks.AsyncTask, "update_state", state)
    task = getattr(ingest_tasks, task_name)
    monkeypatch.setattr(task, "retry", retry)
    result = task.apply(args=(url,), throw=False)
    assert result.state == "SUCCESS"
    assert result.result["classification"] == "invalid_source_url"
    container.assert_not_called()
    state.assert_not_called()
    retry.assert_not_called()


def test_playlist_rejects_non_youtube_before_ytdlp(monkeypatch):
    from ingest import youtube_loader
    from tasks import ingest_tasks

    monkeypatch.setattr(youtube_loader, "_require_youtube_egress", lambda: "http://gateway")
    extract = Mock()
    monkeypatch.setattr(youtube_loader, "get_playlist_video_urls", extract)
    result = ingest_tasks.ingest_playlist.apply(args=("https://youtube.com.evil.example/?list=x",))
    assert result.result["classification"] == "invalid_source_url"
    extract.assert_not_called()


def test_non_youtube_task_requires_egress_before_container(monkeypatch):
    from app import dependencies
    from ingest import youtube_loader
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable
    from tasks import ingest_tasks

    def refuse():
        raise WebFetchEgressUnavailable("unavailable")

    monkeypatch.setattr(youtube_loader, "_require_youtube_egress", refuse)
    container = Mock()
    monkeypatch.setattr(dependencies, "get_container", container)
    result = ingest_tasks.orchestrate_ingestion.apply(args=("https://example.com/article",))
    assert result.result["classification"] == "source_egress_unavailable"
    container.assert_not_called()

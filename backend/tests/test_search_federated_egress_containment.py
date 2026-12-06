"""Unsafe fetch paths remain unavailable without connection-bound egress controls."""

from unittest.mock import Mock

import pytest


def test_sitemap_does_not_fetch_untrusted_locations_or_redirects(monkeypatch):
    from services import web_search_service

    network = Mock(side_effect=AssertionError("network must not be reached"))
    monkeypatch.setattr(web_search_service, "urlopen", network)
    # This prevents both sitemap-provided off-site locations and redirects/DNS
    # to private or metadata addresses, regardless of their contents.
    assert web_search_service._official_sitemap_sync_search("events", 5) == []
    network.assert_not_called()


@pytest.mark.parametrize(
    "source",
    [
        "https://youtube.com/watch?v=abcdefghijk",
        "metadata.google.internal",
        "notyoutube.example",
        "abcdefghij/",
    ],
)
def test_federated_youtube_rejects_non_ids_before_fetch(monkeypatch, source):
    from ingest import youtube_loader
    from ingest.federated_engine import YouTubeAdapter

    fetch = Mock(side_effect=AssertionError("fetch must not be reached"))
    monkeypatch.setattr(youtube_loader, "fetch_transcript_hybrid", fetch)
    with pytest.raises(ValueError, match="video ID"):
        YouTubeAdapter().fetch(source)
    fetch.assert_not_called()


def test_federated_youtube_valid_id_also_fails_closed(monkeypatch):
    from ingest import youtube_loader
    from ingest.federated_engine import YouTubeAdapter

    fetch = Mock(side_effect=AssertionError("fetch must not be reached"))
    monkeypatch.setattr(youtube_loader, "fetch_transcript_hybrid", fetch)
    with pytest.raises(RuntimeError, match="isolated egress"):
        YouTubeAdapter().fetch("abcdefghijk")
    fetch.assert_not_called()

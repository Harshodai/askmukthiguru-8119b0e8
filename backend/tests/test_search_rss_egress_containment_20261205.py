"""Network entry points remain disabled until connection-bound isolation exists."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ingest.web_scraper import parse_rss_feed
from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable
from services.web_search_service import (
    DuckDuckGoProvider,
    SearXNGProvider,
    _official_sitemap_sync_search,
)


def test_duckduckgo_entry_points_do_not_reach_provider(monkeypatch):
    provider = Mock()
    open_url = Mock()
    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=provider))
    monkeypatch.setattr("services.web_search_service.urlopen", open_url)
    with pytest.raises(WebFetchEgressUnavailable):
        DuckDuckGoProvider()._ddg_sync_search("test", 5)
    with pytest.raises(WebFetchEgressUnavailable):
        DuckDuckGoProvider._ddg_html_sync_search("test", 5)
    provider.assert_not_called()
    open_url.assert_not_called()


def test_searxng_does_not_create_session(monkeypatch):
    session = Mock()
    monkeypatch.setitem(sys.modules, "aiohttp", SimpleNamespace(ClientSession=session))
    with pytest.raises(WebFetchEgressUnavailable):
        asyncio.run(SearXNGProvider("https://search.example").search("test", 5))
    session.assert_not_called()


def test_sitemap_fallback_and_rss_never_fetch(monkeypatch):
    open_url = Mock()
    parse = Mock()
    monkeypatch.setattr("services.web_search_service.urlopen", open_url)
    monkeypatch.setitem(sys.modules, "feedparser", SimpleNamespace(parse=parse))
    assert _official_sitemap_sync_search("test", 5) == []
    with pytest.raises(WebFetchEgressUnavailable):
        parse_rss_feed("https://example.com/feed")
    open_url.assert_not_called()
    parse.assert_not_called()

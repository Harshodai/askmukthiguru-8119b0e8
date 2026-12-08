"""Hosted + missing egress config must refuse untrusted fetches (OCR URL, host yt-dlp).

The YouTube availability oEmbed check is deliberately NOT refused: it is on the serving path.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from app.config import settings
from services import cookie_helper
from services.youtube_availability import YouTubeAvailabilityService


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.setattr(settings, "is_production", True)
    monkeypatch.setattr(settings, "egress_role", "")
    monkeypatch.setattr(settings, "egress_gateway_url", "")


@pytest.fixture
def dev(monkeypatch):
    monkeypatch.setattr(settings, "is_production", False)
    monkeypatch.setattr(settings, "egress_role", "")
    monkeypatch.setattr(settings, "egress_gateway_url", "")


def _svc() -> YouTubeAvailabilityService:
    svc = YouTubeAvailabilityService()
    # Isolate from shared caches so the network branch is reached.
    svc._check_memory_cache = lambda v: None
    svc._check_redis_cache = lambda v: None
    svc._set_memory_cache = lambda *a: None
    svc._set_redis_cache = lambda *a: None
    return svc


def test_youtube_availability_never_refuses_when_hosted(hosted):
    # Why (Opus review P0, 2026-12-08): the serve-time integrity gate calls this check on
    # Railway, which sets no egress role. Refusing here turned first-person answers into
    # abstains. The URL is a fixed oEmbed template with a regex-checked id and no redirects,
    # so it stays a direct fetch; a check failure fails open as the module docstring promises.
    resp = MagicMock(status_code=200)
    with patch("services.youtube_availability.httpx.Client") as client:
        client.return_value.__enter__.return_value.get.return_value = resp
        assert _svc().is_available_sync("abc123") is True
    client.assert_called_once()


def test_youtube_sync_dev_still_uses_direct_client(dev):
    resp = MagicMock(status_code=200)
    with patch("services.youtube_availability.httpx.Client") as client:
        client.return_value.__enter__.return_value.get.return_value = resp
        assert _svc().is_available_sync("abc123") is True
    client.assert_called_once()


def test_ocr_hosted_refuses_without_network(hosted):
    from services import ocr_service

    with (
        patch("services.ocr_service.httpx.AsyncClient") as client,
        patch.object(ocr_service.OCRService, "_extract_from_file") as infer,
    ):
        result = asyncio.run(
            ocr_service.OCRService().extract_text_from_url("http://93.184.216.34/a.png")
        )
    assert "hosted environment requires" in result["error"]
    client.assert_not_called()
    infer.assert_not_called()


def test_cookie_helper_refuses_hosted(hosted):
    with (
        patch.object(cookie_helper, "platform") as plat,
        patch.object(cookie_helper.subprocess, "run") as run,
    ):
        plat.system.return_value = "Darwin"
        with pytest.raises(RuntimeError, match="dev-host only"):
            cookie_helper.ensure_cookies_file(force_refresh=True)
    run.assert_not_called()


def test_cookie_helper_refuses_isolated_role_even_in_dev(dev, monkeypatch):
    monkeypatch.setattr(settings, "egress_role", "worker")
    with (
        patch.object(cookie_helper, "platform") as plat,
        patch.object(cookie_helper.subprocess, "run") as run,
    ):
        plat.system.return_value = "Darwin"
        with pytest.raises(RuntimeError, match="dev-host only"):
            cookie_helper.ensure_cookies_file(force_refresh=True)
    run.assert_not_called()


def test_searxng_aiohttp_disables_redirects(monkeypatch):
    import aiohttp

    from services.web_search_service import SearXNGProvider

    seen: dict = {}

    class _Resp:
        def raise_for_status(self):
            pass

        async def json(self):
            return {"results": []}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Session:
        def get(self, url, **kw):
            seen.update(kw)
            return _Resp()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(aiohttp, "ClientSession", lambda *a, **k: _Session())
    monkeypatch.setattr(
        "ingestion.web_ingest_pipeline._require_isolated_egress", lambda: "http://gw"
    )
    asyncio.run(SearXNGProvider("http://localhost:8080").search("q", 3))
    assert seen["allow_redirects"] is False

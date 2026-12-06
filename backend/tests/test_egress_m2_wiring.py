"""M2 unit tests for egress attestation, remaining outbound fetchers, and ingest URL/upload gates."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from fastapi import BackgroundTasks, HTTPException, Request

from app.api import capabilities, ingest
from app.config import settings

# Why only setattr(settings): every egress reader (attestation, ocr, youtube_availability,
# first_person_pipeline, contextual_reingest) now reads the Settings singleton, not os.environ.
from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable
from services import (
    egress_attestation,
    first_person_pipeline,
    web_search_service,
    youtube_availability,
)
from services.egress_gateway_client import EgressDenied, EgressGatewayUnavailable, FetchResult
from services.youtube_transcript import downloader as yt_dl


@pytest.fixture(autouse=True)
def _reset_attestation_cache(monkeypatch):
    egress_attestation.clear_cache()
    monkeypatch.setattr(settings, "egress_role", "")
    monkeypatch.delenv("EGRESS_ROLE", raising=False)
    monkeypatch.setattr(settings, "egress_gateway_url", "")
    monkeypatch.delenv("EGRESS_GATEWAY_URL", raising=False)
    yield
    egress_attestation.clear_cache()


def test_egress_attestation_fails_closed_when_unset_or_unisolated(monkeypatch):
    res_unset = egress_attestation.check()
    assert res_unset.ok is False and res_unset.reason == "egress_role_unset"

    monkeypatch.setattr(settings, "egress_role", "ingest_worker")
    res_no_gw = egress_attestation.check()
    assert res_no_gw.ok is False and res_no_gw.reason == "gateway_url_unset"

    # Healthy gateway but direct egress succeeds -> must fail closed and never cache
    monkeypatch.setattr(settings, "egress_gateway_url", "http://egress-gateway:3128")
    exp_ver = egress_attestation.expected_policy_version()
    monkeypatch.setattr(
        egress_attestation, "probe_gateway_health", lambda *_a, **_k: (True, exp_ver, "ok")
    )
    monkeypatch.setattr(
        egress_attestation,
        "probe_direct_egress_blocked",
        lambda **_k: (False, "direct_tcp_allowed"),
    )
    res_unisolated = egress_attestation.check()
    assert res_unisolated.ok is False and res_unisolated.reason == "direct_tcp_allowed"
    with pytest.raises(egress_attestation.EgressAttestationError):
        egress_attestation.require_gateway_url()


def test_egress_attestation_succeeds_when_gateway_and_probes_pass(monkeypatch):
    monkeypatch.setattr(settings, "egress_role", "ingest_worker")
    monkeypatch.setattr(settings, "egress_gateway_url", "http://egress-gateway:3128")
    exp_ver = egress_attestation.expected_policy_version()
    health_spy = Mock(return_value=(True, exp_ver, "ok"))
    probe_spy = Mock(return_value=(True, "isolated"))
    monkeypatch.setattr(egress_attestation, "probe_gateway_health", health_spy)
    monkeypatch.setattr(egress_attestation, "probe_direct_egress_blocked", probe_spy)

    assert egress_attestation.require_gateway_url() == "http://egress-gateway:3128"
    # Second call uses TTL cache
    assert egress_attestation.require_gateway_url() == "http://egress-gateway:3128"
    assert health_spy.call_count == 1
    assert probe_spy.call_count == 1

    monkeypatch.setattr(settings, "web_search_enabled", True)
    manifest = capabilities.build_capability_manifest(SimpleNamespace(web_search=object()))
    assert manifest["egress_attestation"]["attested"] is True
    assert manifest["features"]["live_information"] == "available"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "https://[::ffff:169.254.169.254]/img.png",
        "https://user:pass@example.com/img.png",
        "https://example.com:8443/img.png",
        "https://2130706433/img.png",
    ],
)
async def test_ingest_endpoint_rejects_bad_remote_urls_even_when_egress_attested(
    monkeypatch, bad_url
):
    monkeypatch.setattr(
        "ingestion.web_ingest_pipeline._require_isolated_egress",
        lambda: "http://egress-gateway:3128",
    )
    monkeypatch.setattr("ingest.pipeline.is_url_safe", lambda _u: True)
    monkeypatch.setattr("services.web_search_guardrails.check_url_safety", lambda _u: (True, ""))
    req = Request({"type": "http", "method": "POST", "path": "/api/ingest", "headers": []})
    with pytest.raises(HTTPException) as exc:
        await ingest.ingest_endpoint(
            req,
            ingest.IngestRequest(url=bad_url),
            BackgroundTasks(),
            user={"is_superuser": True},
            container=SimpleNamespace(supabase_client=None),
            _tenant=None,
        )
    assert exc.value.status_code == 400


def test_youtube_availability_routes_through_gateway_and_fails_closed(monkeypatch):
    svc = youtube_availability.YouTubeAvailabilityService()
    svc.clear_caches()

    # When EGRESS_ROLE is set and attestation fails -> fail closed (False), no raw httpx call
    monkeypatch.setattr(settings, "egress_role", "ingest_worker")
    httpx_spy = Mock(side_effect=AssertionError("raw httpx must not be called"))
    monkeypatch.setattr("httpx.Client.get", httpx_spy)
    monkeypatch.setattr("httpx.AsyncClient.get", httpx_spy)

    assert svc.is_available_sync("vid_fail_1") is False
    assert asyncio.run(svc.is_available_async("vid_fail_2")) is False
    httpx_spy.assert_not_called()

    # When gateway is attested -> uses egress_gateway_client.fetch / afetch
    svc.clear_caches()
    monkeypatch.setattr(settings, "egress_gateway_url", "http://egress-gateway:3128")
    monkeypatch.setattr(
        "services.egress_attestation.require_gateway_url",
        lambda: "http://egress-gateway:3128",
    )
    monkeypatch.setattr(
        "services.egress_gateway_client.fetch",
        lambda url, **_k: FetchResult(url, 200, b"{}", "application/json", "a" * 64, []),
    )
    assert svc.is_available_sync("vid_ok_gw") is True

    svc.clear_caches()

    async def fake_afetch(url, **_k):
        return FetchResult(url, 404, b"{}", "application/json", "a" * 64, [])

    monkeypatch.setattr("services.egress_gateway_client.afetch", fake_afetch)
    assert asyncio.run(svc.is_available_async("vid_404_gw")) is False


def test_web_search_providers_route_through_gateway_never_urlopen(monkeypatch):
    monkeypatch.setattr(
        "ingestion.web_ingest_pipeline._require_isolated_egress",
        lambda: "http://egress-gateway:3128",
    )
    open_spy = Mock(side_effect=AssertionError("raw urlopen must not run"))
    monkeypatch.setattr(web_search_service, "urlopen", open_spy)

    html = (
        b'<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fekam.org%2Fevents">'
        b"Ekam</a><a class='result__snippet'>Info</a>"
    )
    monkeypatch.setattr(
        "services.egress_gateway_client.fetch",
        lambda url, **_k: FetchResult(url, 200, html, "text/html", "h", []),
    )
    res = web_search_service.DuckDuckGoProvider._ddg_html_sync_search("events", 5)
    assert res and res[0]["url"] == "https://ekam.org/events"
    open_spy.assert_not_called()

    # Gateway unavailable -> WebFetchEgressUnavailable (no fallback)
    monkeypatch.setattr(
        "services.egress_gateway_client.fetch",
        Mock(side_effect=EgressGatewayUnavailable("down", "unreachable")),
    )
    with pytest.raises(WebFetchEgressUnavailable):
        web_search_service.DuckDuckGoProvider._ddg_html_sync_search("events", 5)

    # SearXNG HTTPS routes through afetch
    async def fake_afetch(url, **_k):
        payload = json.dumps(
            {"results": [{"title": "T", "url": "https://ekam.org", "content": "C"}]}
        ).encode()
        return FetchResult(url, 200, payload, "application/json", "h", [])

    monkeypatch.setattr("services.egress_gateway_client.afetch", fake_afetch)
    sx = web_search_service.SearXNGProvider("https://search.example.org")
    sx_res = asyncio.run(sx.search("peace", 3))
    assert sx_res == [{"title": "T", "url": "https://ekam.org", "snippet": "C"}]


def test_jev_and_contextualizer_fail_closed_under_egress_role(monkeypatch):
    monkeypatch.setattr(settings, "egress_role", "ingest_worker")
    monkeypatch.setattr(settings, "jev_enabled", True)
    monkeypatch.setattr(settings, "first_person_relevance_jev_enabled", True)
    monkeypatch.setattr(settings, "openrouter_api_key", "sk-test")

    httpx_spy = Mock(
        side_effect=AssertionError("raw httpx must not be called when attestation fails")
    )
    monkeypatch.setattr("httpx.AsyncClient", httpx_spy)

    verdict = asyncio.run(
        first_person_pipeline._relevance_select_jev_async(
            "What is peace?", [{"verbatim_text": "Peace is inner stillness."}]
        )
    )
    assert verdict == first_person_pipeline._RELEVANCE_INDETERMINATE

    from ingest.contextual_reingest import _OpenRouterContextualizer

    ctx = _OpenRouterContextualizer(api_key="sk-test", skip_health_check=True)
    with pytest.raises(RuntimeError, match="Contextualizer|egress|Egress"):
        asyncio.run(ctx.generate("sys", "usr", max_retries=0))
    httpx_spy.assert_not_called()


def test_orchestrate_ingestion_preserves_final_source_identity(monkeypatch):
    from app import dependencies
    from tasks import ingest_tasks

    monkeypatch.setattr(
        "ingest.youtube_loader._require_youtube_egress",
        lambda: "http://egress-gateway:3128",
    )
    fake_pipeline = SimpleNamespace(
        ingest_url=AsyncMock(
            return_value={
                "status": "success",
                "chunks_indexed": 4,
                "final_url": "https://www.youtube.com/watch?v=abcdefghijk",
                "egress_provenance": {"hosts": ["www.youtube.com"]},
            }
        )
    )
    monkeypatch.setattr(
        dependencies,
        "get_container",
        lambda: SimpleNamespace(
            ingestion=fake_pipeline, exact_cache=MagicMock(), semantic_cache=MagicMock()
        ),
    )
    monkeypatch.setattr(ingest_tasks.AsyncTask, "run_async", lambda self, coro: asyncio.run(coro))
    monkeypatch.setattr(ingest_tasks.orchestrate_ingestion, "update_state", Mock())

    res = ingest_tasks.orchestrate_ingestion.apply(
        args=("https://youtu.be/abcdefghijk",), throw=True
    ).get()
    assert res["source_url"] == "https://www.youtube.com/watch?v=abcdefghijk"
    assert res["egress_provenance"] == {"hosts": ["www.youtube.com"]}


def test_youtube_transcript_downloader_verifies_gateway_provenance(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "ingestion.web_ingest_pipeline._require_isolated_egress",
        lambda: "http://egress-gateway:3128",
    )
    monkeypatch.setattr(yt_dl, "check_ytdlp_installed", lambda: True)
    monkeypatch.setattr(
        yt_dl,
        "list_subtitles",
        lambda *_a, **_k: yt_dl.SubtitleListResult(
            video_id="abcdefghijk",
            title="Test",
            manual_subtitles=[
                yt_dl.SubtitleTrack(language_code="en", name="English", is_auto=False)
            ],
        ),
    )
    monkeypatch.setattr(
        yt_dl.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    monkeypatch.setattr(
        "services.egress_gateway_client.verify_job_final_url",
        Mock(side_effect=EgressDenied("bad host", "unverified_final_url")),
    )

    req = yt_dl.TranscriptDownloadRequest(
        url="https://www.youtube.com/watch?v=abcdefghijk",
        output_dir=str(tmp_path),
        target_language="en",
    )
    with pytest.raises(yt_dl.TranscriptError, match="provenance rejected"):
        yt_dl.download_transcript(req)


@pytest.mark.parametrize(
    "rel_path",
    [
        "scripts/ingestion/bulk_ingest_async.py",
        "scripts/ingestion/bulk_ingest_whisper.py",
    ],
)
def test_bulk_playlist_lookup_routes_through_youtube_loader_and_fails_closed(monkeypatch, rel_path):
    import importlib.util
    import os
    from pathlib import Path
    from unittest.mock import patch

    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(f"m2_bulk_{Path(rel_path).stem}", root / rel_path)
    mod = importlib.util.module_from_spec(spec)
    with (
        patch.dict(os.environ, {"NEO4J_PASSWORD": "test-pass", "REDIS_PASSWORD": ""}, clear=False),
        patch("dotenv.load_dotenv", lambda *a, **k: False),
    ):
        spec.loader.exec_module(mod)

    monkeypatch.setattr(
        "ingest.youtube_loader.get_playlist_video_urls",
        Mock(side_effect=WebFetchEgressUnavailable("egress required")),
    )
    with pytest.raises(WebFetchEgressUnavailable):
        mod.get_video_ids_from_playlist("https://www.youtube.com/playlist?list=PL123")

    monkeypatch.setattr(
        "ingest.youtube_loader.get_playlist_video_urls",
        lambda _url: [{"video_id": "abc123def45"}, {"video_id": "xyz987uvw65"}],
    )
    assert mod.get_video_ids_from_playlist("https://www.youtube.com/playlist?list=PL123") == [
        "abc123def45",
        "xyz987uvw65",
    ]

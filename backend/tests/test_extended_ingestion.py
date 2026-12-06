import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ingest.pipeline import IngestionPipeline
from services.egress_gateway_client import FetchResult


def _gateway_result(url: str, body: bytes, ctype: str) -> FetchResult:
    """Canned gateway reply. UNIT-TEST STUB: proves routing/parsing only, NOT egress isolation
    (that is proven by the disposable drill, run_egress_drill_disposable.sh)."""
    return FetchResult(url, 200, body, ctype, hashlib.sha256(body).hexdigest(), [])


@pytest.mark.asyncio
async def test_pdf_ingestion_routing(monkeypatch):
    # Synthetic parser/client fixture only; production fetch remains disabled.
    monkeypatch.setattr("ingestion.web_ingest_pipeline._require_isolated_egress", lambda: None)
    mock_qdrant = MagicMock()
    mock_embed = MagicMock()
    mock_ollama = MagicMock()

    pipeline = IngestionPipeline(mock_qdrant, mock_embed, mock_ollama)
    pipeline._is_url_safe = MagicMock(return_value=True)
    pipeline.ingest_raw_text = AsyncMock(return_value={"status": "success", "chunks_indexed": 5})

    # get_client was removed in M2: PDFs now arrive as bytes from the egress gateway
    # (afetch) and are parsed by parse_pdf_isolated, so those two seams are stubbed.
    manifest = SimpleNamespace(pages=[SimpleNamespace(text="Spiritual teachings text from PDF")])
    fetched = _gateway_result("https://example.com/wisdom.pdf", b"%PDF-1.4 x", "application/pdf")

    with (
        patch("services.egress_gateway_client.afetch", new=AsyncMock(return_value=fetched)),
        patch("ingest.canonical_pdf_intake.parse_pdf_isolated", return_value=manifest),
        patch.object(
            pipeline._auditor,
            "run",
            new=AsyncMock(return_value=MagicMock(passed=True, score=85, reasons=[])),
        ),
    ):
        res = await pipeline.ingest_url("https://example.com/wisdom.pdf", max_accuracy=True)
        assert res["status"] == "success"
        pipeline.ingest_raw_text.assert_called_once()
        assert pipeline.ingest_raw_text.call_args[1]["content_type"] == "pdf"
        assert pipeline.ingest_raw_text.call_args[1]["max_accuracy"] is True


@pytest.mark.asyncio
async def test_web_page_scraping_routing(monkeypatch):
    # Synthetic parser/client fixture only; production fetch remains disabled.
    monkeypatch.setattr("ingestion.web_ingest_pipeline._require_isolated_egress", lambda: None)
    mock_qdrant = MagicMock()
    mock_embed = MagicMock()
    mock_ollama = MagicMock()

    pipeline = IngestionPipeline(mock_qdrant, mock_embed, mock_ollama)
    pipeline._is_url_safe = MagicMock(return_value=True)
    pipeline.ingest_raw_text = AsyncMock(return_value={"status": "success", "chunks_indexed": 3})

    html = b"<html><head><title>Zen</title></head><body><h1>Wisdom</h1><p>Let go.</p></body></html>"
    fetched = _gateway_result("https://example.com/zen-blog", html, "text/html")

    with (
        patch("ingest.web_scraper.fetch_web_article_jina", new=AsyncMock(return_value=None)),
        patch("services.egress_gateway_client.afetch", new=AsyncMock(return_value=fetched)),
        patch.object(
            pipeline._auditor,
            "run",
            new=AsyncMock(return_value=MagicMock(passed=True, score=85, reasons=[])),
        ),
    ):
        res = await pipeline.ingest_url("https://example.com/zen-blog", max_accuracy=True)
        assert res["status"] == "success"
        pipeline.ingest_raw_text.assert_called_once()
        assert pipeline.ingest_raw_text.call_args[1]["content_type"] == "web_article"
        assert pipeline.ingest_raw_text.call_args[1]["max_accuracy"] is True

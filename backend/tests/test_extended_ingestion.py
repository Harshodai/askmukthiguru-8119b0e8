from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ingest.pipeline import IngestionPipeline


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

    mock_doc = MagicMock()
    mock_page = MagicMock()
    mock_page.extract_text.return_value = "Spiritual teachings text from PDF"
    mock_doc.pages = [mock_page]
    mock_doc.__enter__.return_value = mock_doc

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.raise_for_status = MagicMock()

    async def mock_aiter_bytes(*args, **kwargs):
        yield b"PDF_CONTENT"

    mock_response.aiter_bytes = mock_aiter_bytes
    mock_client.stream.return_value.__aenter__.return_value = mock_response

    with (
        patch("ingest.pdf_parser.get_client", new=AsyncMock(return_value=mock_client)),
        patch("pypdf.PdfReader", return_value=mock_doc),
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

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.raise_for_status = MagicMock()
    html = b"<html><head><title>Zen</title></head><body><h1>Wisdom</h1><p>Let go.</p></body></html>"

    async def mock_aiter_bytes(*args, **kwargs):
        yield html

    mock_response.aiter_bytes = mock_aiter_bytes
    mock_client.stream.return_value.__aenter__.return_value = mock_response

    with (
        patch("ingest.web_scraper.fetch_web_article_jina", new=AsyncMock(return_value=None)),
        patch("ingest.web_scraper.get_client", new=AsyncMock(return_value=mock_client)),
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

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ingest import pdf_parser, web_scraper
from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable


@pytest.mark.asyncio
@pytest.mark.parametrize("helper", ["jina", "article", "pdf"])
async def test_legacy_source_helpers_refuse_before_client_or_dns(monkeypatch, helper):
    afetch_spy, is_safe = AsyncMock(), Mock(return_value=True)
    monkeypatch.setattr("services.egress_gateway_client.afetch", afetch_spy)

    with pytest.raises(WebFetchEgressUnavailable):
        if helper == "jina":
            await web_scraper.fetch_web_article_jina("https://example.org/article")
        elif helper == "article":
            await web_scraper.scrape_and_clean_web_article("https://example.org/article", is_safe)
        else:
            await pdf_parser.download_and_parse_pdf("https://example.org/source.pdf", is_safe)

    afetch_spy.assert_not_awaited()
    is_safe.assert_not_called()


@pytest.mark.parametrize("url", ["https://example.org/article", "https://example.org/source.pdf"])
def test_directly_queued_legacy_source_returns_terminal_rejection(monkeypatch, url):
    from app import dependencies, telemetry_db
    from ingest.pipeline import IngestionPipeline
    from tasks import ingest_tasks

    pipeline = IngestionPipeline(Mock(), Mock(), Mock())
    pipeline._is_url_safe = Mock(return_value=True)
    pipeline.ingest_raw_text = AsyncMock()
    pipeline._persist_raw_corpus = Mock()
    afetch_spy, fetch_spy = AsyncMock(), Mock()
    monkeypatch.setattr("services.egress_gateway_client.afetch", afetch_spy)
    monkeypatch.setattr("services.egress_gateway_client.fetch", fetch_spy)
    monkeypatch.setattr(telemetry_db, "log_ingestion_run", AsyncMock())
    monkeypatch.setattr(dependencies, "get_container", lambda: SimpleNamespace(ingestion=pipeline))
    monkeypatch.setattr(ingest_tasks.AsyncTask, "run_async", lambda self, coro: asyncio.run(coro))
    retry = Mock()
    monkeypatch.setattr(ingest_tasks.orchestrate_ingestion, "retry", retry)
    monkeypatch.setattr(ingest_tasks.orchestrate_ingestion, "update_state", Mock())

    result = ingest_tasks.orchestrate_ingestion.apply(args=(url,), throw=False)

    assert result.state == "SUCCESS"
    assert result.result["status"] == "rejected"
    assert result.result["classification"] == "source_egress_unavailable"
    assert result.result["chunks_indexed"] == 0
    afetch_spy.assert_not_awaited()
    fetch_spy.assert_not_called()
    pipeline._is_url_safe.assert_not_called()
    pipeline.ingest_raw_text.assert_not_awaited()
    pipeline._persist_raw_corpus.assert_not_called()
    retry.assert_not_called()

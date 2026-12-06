"""The direct legacy book entrypoint must honor governed intake mode."""

from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from ingest.book_ingest import ingest_book


@pytest.mark.asyncio
@pytest.mark.parametrize("document,timed_caption", [(True, False), (False, True), (True, True)])
async def test_governed_mode_refuses_before_file_or_telemetry(monkeypatch, document, timed_caption):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", document)
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", timed_caption)
    with (
        patch("pathlib.Path.open") as open_file,
        patch("app.telemetry_db.log_ingestion_run", new_callable=AsyncMock) as telemetry,
        pytest.raises(RuntimeError, match="Legacy book ingestion is disabled"),
    ):
        await ingest_book("unused.json", "collection")
    open_file.assert_not_called()
    telemetry.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_mode_still_reads_the_book(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", False)
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    with (
        patch("pathlib.Path.open", side_effect=FileNotFoundError("missing book")) as open_file,
        patch("app.telemetry_db.log_ingestion_run", new_callable=AsyncMock) as telemetry,
        pytest.raises(FileNotFoundError, match="missing book"),
    ):
        await ingest_book("missing.json", "collection")
    open_file.assert_called_once()
    telemetry.assert_awaited_once()

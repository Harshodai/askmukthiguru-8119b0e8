"""Keep direct batch and Celery caption intake on the same source identity."""

from unittest.mock import AsyncMock, Mock

import pytest

from app import dependencies, telemetry_db
from ingest import pipeline, youtube_loader
from tasks import ingest_tasks

_VIDEO_ID = "abcDE123456"
_PLAYLIST = "https://www.youtube.com/playlist?list=PLFixture"
_OTHER_HOST = f"https://files.example.invalid/watch?v={_VIDEO_ID}"
_WRONG_PATH = f"https://www.youtube.com/not-a-video?v={_VIDEO_ID}"
_WRONG_SUBDOMAIN = f"https://studio.youtube.com/watch?v={_VIDEO_ID}"


@pytest.mark.asyncio
async def test_direct_batch_rejects_false_video_identities_before_caption_intake(monkeypatch):
    monkeypatch.setattr(pipeline.settings, "canonical_evidence_timed_caption_intake_enabled", True)
    db = Mock()
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
    monkeypatch.setattr(telemetry_db, "log_ingestion_run", AsyncMock())
    monkeypatch.setattr(
        pipeline,
        "get_playlist_video_urls",
        lambda _url: [
            {"url": f"https://youtu.be/{_VIDEO_ID}?si=fixture"},
            {"url": _OTHER_HOST},
            {"url": _WRONG_PATH},
            {"url": _WRONG_SUBDOMAIN},
            {},
        ],
    )
    ingestion = object.__new__(pipeline.IngestionPipeline)
    register = AsyncMock(return_value={"status": "success", "release_id": "fixture-release"})
    monkeypatch.setattr(ingestion, "_ingest_timed_youtube", register)

    result = await ingestion.ingest_url(_PLAYLIST, tenant_id="tenant")

    assert result["status"] == "partial"
    assert result["processed"] == 1
    assert result["failed"] == 4
    assert register.await_count == 1
    assert register.await_args.args[:2] == (_VIDEO_ID, "tenant")
    rows = [call.args[0] for call in db.table.return_value.insert.call_args_list]
    assert [row["source_url"] for row in rows] == [
        _OTHER_HOST,
        _WRONG_PATH,
        _WRONG_SUBDOMAIN,
        _PLAYLIST,
    ]
    assert {row["reason"] for row in rows} == {"invalid_source_video_identifier"}


@pytest.mark.asyncio
async def test_invalid_governed_video_never_falls_back_to_legacy_ingest(monkeypatch):
    monkeypatch.setattr(pipeline.settings, "canonical_evidence_timed_caption_intake_enabled", True)
    db = Mock()
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
    monkeypatch.setattr(telemetry_db, "log_ingestion_run", AsyncMock())
    ingestion = object.__new__(pipeline.IngestionPipeline)
    legacy = AsyncMock()
    monkeypatch.setattr(ingestion, "_ingest_video", legacy)
    monkeypatch.setattr(ingestion, "_ingest_video_enhanced", legacy)

    result = await ingestion.ingest_url(_WRONG_PATH, tenant_id="tenant")

    assert result["status"] == "rejected"
    assert result["chunks_indexed"] == 0
    legacy.assert_not_awaited()
    assert db.table.return_value.insert.call_args.args[0]["source_url"] == _WRONG_PATH


@pytest.mark.parametrize("url", [_OTHER_HOST, _WRONG_PATH, _WRONG_SUBDOMAIN, _PLAYLIST, None])
def test_governed_child_never_dispatches_to_another_ingestion_route(monkeypatch, url):
    monkeypatch.setattr(
        ingest_tasks.settings, "canonical_evidence_timed_caption_intake_enabled", True
    )
    require_egress = Mock()
    monkeypatch.setattr(youtube_loader, "_require_youtube_egress", require_egress)
    get_container = Mock()
    monkeypatch.setattr(dependencies, "get_container", get_container)

    result = ingest_tasks.orchestrate_ingestion.run(url, tenant_id="tenant", require_governed=True)

    assert result["status"] == "rejected"
    assert result["classification"] == "invalid_source_video_identifier"
    require_egress.assert_not_called()
    get_container.assert_not_called()

"""Governed video intake must not fall through to legacy direct writers."""

import asyncio
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api import ingest as ingest_api
from app.api.first_person import _require_admin
from app.config import settings
from app.main import app
from services.first_person_ingest_service import (
    GovernedVideoUploadDisabled,
    execute_first_person_video_ingestion,
)


def test_direct_file_upload_refuses_governed_mode_before_media_or_projection(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    media_dir = MagicMock(side_effect=AssertionError("media saved before governance check"))
    monkeypatch.setattr(ingest_api, "_video_storage_dir", media_dir)
    file = MagicMock()
    container = MagicMock()

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            ingest_api.ingest_upload_video_endpoint.__wrapped__(
                request=MagicMock(),
                file=file,
                user={"id": "admin", "is_superuser": True},
                container=container,
                _tenant=None,
            )
        )

    assert error.value.status_code == 503
    file.read.assert_not_called()
    media_dir.assert_not_called()
    container.qdrant.set_payload.assert_not_called()
    container.supabase_client.table.assert_not_called()


def test_first_person_worker_refuses_governed_mode_before_progress_or_projection(
    monkeypatch,
):
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    redis_client = MagicMock()
    progress = MagicMock()

    with pytest.raises(GovernedVideoUploadDisabled, match="governed video intake"):
        execute_first_person_video_ingestion(
            video_url="https://youtu.be/Z9Y8X7W6V5U",
            job_id="queued-before-switch",
            rights_cleared=True,
            redis_client=redis_client,
            on_progress=progress,
        )

    redis_client.hset.assert_not_called()
    progress.assert_not_called()
    # Celery's transient retry tuple includes OSError/PermissionError. This
    # policy refusal must be terminal for jobs queued before the feature switch.
    assert not isinstance(GovernedVideoUploadDisabled(), OSError)


def test_first_person_api_refuses_governed_mode_before_enqueue(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    enqueue = MagicMock()
    monkeypatch.setattr("tasks.ingest_tasks.ingest_first_person_video_task.apply_async", enqueue)
    app.dependency_overrides[_require_admin] = lambda: {"id": "admin", "is_superuser": True}
    try:
        response = TestClient(app).post(
            "/api/first-person/ingest/video",
            json={
                "video_url": "https://youtu.be/Z9Y8X7W6V5U",
                "rights_cleared": True,
            },
        )
    finally:
        app.dependency_overrides.pop(_require_admin, None)

    assert response.status_code == 503
    assert "governed video intake" in response.json()["detail"]
    enqueue.assert_not_called()


def test_queued_first_person_task_fails_once_when_governed_mode_is_enabled(monkeypatch):
    import redis

    from tasks.ingest_tasks import ingest_first_person_video_task

    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    monkeypatch.setattr(settings, "redis_url", "redis://fixture/15")
    redis_client = MagicMock()
    monkeypatch.setattr(redis, "from_url", lambda *_args, **_kwargs: redis_client)

    result = ingest_first_person_video_task.apply(
        kwargs={
            "video_url": "https://youtu.be/Z9Y8X7W6V5U",
            "job_id": "queued-before-governance-switch",
            "teacher_id": "preethaji",
            "rights_cleared": True,
        },
        throw=False,
    )

    assert result.state == "FAILURE"
    assert isinstance(result.result, GovernedVideoUploadDisabled)
    assert redis_client.hset.call_count == 2
    last_progress = redis_client.hset.call_args.kwargs["mapping"]
    assert last_progress["status"] == "failed"

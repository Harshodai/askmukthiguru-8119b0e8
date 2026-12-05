"""Behavioral checks for the temporary external acquisition boundary."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.api.capabilities import build_capability_manifest
from app.api.first_person import _require_admin
from app.config import settings
from app.main import app


def test_capabilities_do_not_advertise_gated_search(monkeypatch):
    monkeypatch.setattr(settings, "web_search_enabled", True)
    monkeypatch.setattr(settings, "live_logistics_enabled", True)
    features = build_capability_manifest(SimpleNamespace(web_search=object()))["features"]
    assert features["live_information"] == "unavailable"
    assert features["live_logistics"] == "unavailable"


def test_remote_ingest_does_not_enqueue_or_create_progress(monkeypatch):
    from tasks.ingest_tasks import ingest_first_person_video_task

    enqueue = Mock()
    redis = Mock()
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    monkeypatch.setattr(ingest_first_person_video_task, "apply_async", enqueue)
    monkeypatch.setattr("app.api.first_person._build_redis_client", redis)
    app.dependency_overrides[_require_admin] = lambda: {"id": "admin", "is_superuser": True}
    try:
        response = TestClient(app).post(
            "/api/first-person/ingest/video",
            json={"video_url": "https://youtu.be/dQw4w9WgXcQ", "rights_cleared": True},
        )
    finally:
        app.dependency_overrides.pop(_require_admin, None)
    assert response.status_code == 503
    enqueue.assert_not_called()
    redis.assert_not_called()


def test_direct_worker_refusal_does_not_spawn_or_retry(monkeypatch, tmp_path):
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable
    from tasks.ingest_tasks import ingest_first_person_video_task

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    monkeypatch.setattr(settings, "redis_url", "")
    spawn = Mock(side_effect=AssertionError("subprocess must not run"))
    retry = Mock(side_effect=AssertionError("retry must not run"))
    monkeypatch.setattr("subprocess.run", spawn)
    monkeypatch.setattr(ingest_first_person_video_task, "retry", retry)
    monkeypatch.setattr("services.first_person_ingest_service.record_fp_job_progress", Mock())
    with pytest.raises(RuntimeError) as exc:
        ingest_first_person_video_task.apply(
            kwargs={
                "video_url": "https://youtu.be/dQw4w9WgXcQ",
                "job_id": "test-egress",
                "rights_cleared": True,
            },
            throw=True,
        )
    assert isinstance(exc.value.__cause__, WebFetchEgressUnavailable)
    spawn.assert_not_called()
    retry.assert_not_called()

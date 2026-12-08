"""HTTP dispatch contract for opt-in governed YouTube ingestion."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException, Request

from app.api import ingest as ingest_api
from app.config import settings


@pytest.fixture(autouse=True)
def synthetic_dispatch_without_network(monkeypatch):
    # These dispatch-contract tests use fake tasks and do not establish egress safety.
    monkeypatch.setattr("ingest.youtube_loader._require_youtube_egress", lambda: None)
    monkeypatch.setattr("ingest.youtube_loader._require_untrusted_ingest_worker", lambda: None)


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/api/ingest", "headers": []})


@pytest.mark.asyncio
async def test_governed_flag_and_trusted_tenant_reach_playlist_and_video_tasks(monkeypatch):
    from tasks.ingest_tasks import ingest_playlist, orchestrate_ingestion

    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    monkeypatch.setattr(ingest_api, "is_valid_youtube_url", lambda url: "youtube.com" in url)
    monkeypatch.setattr(ingest_api, "is_image_url", lambda _url: False)
    monkeypatch.setattr("ingest.pipeline.is_url_safe", lambda _url: True)
    monkeypatch.setattr("services.web_search_guardrails.check_url_safety", lambda _url: (True, ""))
    monkeypatch.setattr("ingest.youtube_loader.is_playlist_url", lambda url: "playlist" in url)

    playlist_call = {}
    video_call = {}
    monkeypatch.setattr(
        ingest_playlist,
        "apply_async",
        lambda *, args, kwargs=None, **options: playlist_call.update(
            args=args, kwargs=kwargs or {}, options=options
        ),
    )
    monkeypatch.setattr(
        orchestrate_ingestion,
        "apply_async",
        lambda *, args, kwargs=None, **options: video_call.update(
            args=args, kwargs=kwargs or {}, options=options
        ),
    )
    container = SimpleNamespace(supabase_client=None)
    trusted_user = {"is_superuser": True, "app_metadata": {"tenant_id": "tenant-from-auth"}}

    playlist_response = await ingest_api.ingest_endpoint(
        _request(),
        ingest_api.IngestRequest(url="https://www.youtube.com/playlist?list=PLfixture"),
        BackgroundTasks(),
        user=trusted_user,
        container=container,
        _tenant="request-tenant-is-not-authority",
    )
    video_response = await ingest_api.ingest_endpoint(
        _request(),
        ingest_api.IngestRequest(url="https://www.youtube.com/watch?v=abcdefghijk"),
        BackgroundTasks(),
        user=trusted_user,
        container=container,
        _tenant="request-tenant-is-not-authority",
    )

    assert playlist_response.status == video_response.status == "processing"
    assert playlist_call["kwargs"] == {
        "tenant_id": "tenant-from-auth",
        "require_governed": True,
    }
    assert video_call["kwargs"] == {
        "max_accuracy": False,
        "tenant_id": "tenant-from-auth",
        "require_governed": True,
    }


@pytest.mark.asyncio
async def test_governed_youtube_refuses_missing_explicit_auth_tenant(monkeypatch):
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    monkeypatch.setattr(ingest_api, "is_valid_youtube_url", lambda _url: True)
    monkeypatch.setattr(ingest_api, "is_image_url", lambda _url: False)
    monkeypatch.setattr("ingest.pipeline.is_url_safe", lambda _url: True)
    monkeypatch.setattr("services.web_search_guardrails.check_url_safety", lambda _url: (True, ""))

    with pytest.raises(HTTPException) as exc:
        await ingest_api.ingest_endpoint(
            _request(),
            ingest_api.IngestRequest(url="https://www.youtube.com/watch?v=abcdefghijk"),
            BackgroundTasks(),
            user={"is_superuser": True, "id": "admin-without-tenant"},
            container=SimpleNamespace(supabase_client=None),
            _tenant="implicit-default",
        )
    assert exc.value.status_code == 400
    assert "explicit tenant" in exc.value.detail


@pytest.mark.asyncio
async def test_image_url_ingest_refuses_503_without_isolated_egress(monkeypatch):
    """Fail closed: with no EGRESS_ROLE / attested gateway an image URL is never dispatched."""
    from tasks.ingest_tasks import orchestrate_ingestion

    monkeypatch.setattr(settings, "egress_role", "")
    monkeypatch.setattr(settings, "egress_gateway_url", "")
    monkeypatch.setattr(ingest_api, "is_valid_youtube_url", lambda url: False)
    monkeypatch.setattr(ingest_api, "is_image_url", lambda url: url.endswith(".png"))
    monkeypatch.setattr("ingest.pipeline.is_url_safe", lambda _url: True)
    monkeypatch.setattr("services.web_search_guardrails.check_url_safety", lambda _url: (True, ""))
    dispatched = []
    monkeypatch.setattr(orchestrate_ingestion, "apply_async", lambda **kw: dispatched.append(kw))

    with pytest.raises(HTTPException) as exc:
        await ingest_api.ingest_endpoint(
            _request(),
            ingest_api.IngestRequest(url="https://example.org/image.png"),
            BackgroundTasks(),
            user={"is_superuser": True, "tenant_id": "tenant-a"},
            container=SimpleNamespace(supabase_client=None),
            _tenant="tenant-a",
        )
    assert exc.value.status_code == 503
    assert dispatched == []


@pytest.mark.asyncio
async def test_disabled_governed_intake_keeps_legacy_and_image_dispatch(monkeypatch):
    from tasks.ingest_tasks import ingest_playlist, orchestrate_ingestion

    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", False)
    monkeypatch.setattr(ingest_api, "is_valid_youtube_url", lambda url: "youtube.com" in url)
    monkeypatch.setattr(ingest_api, "is_image_url", lambda url: url.endswith(".png"))
    monkeypatch.setattr("ingest.pipeline.is_url_safe", lambda _url: True)
    monkeypatch.setattr("services.web_search_guardrails.check_url_safety", lambda _url: (True, ""))
    monkeypatch.setattr("ingest.youtube_loader.is_playlist_url", lambda url: "playlist" in url)
    # Image-URL ingestion now refuses unless the egress boundary is attested (M2, correct
    # fail-closed behaviour; see the 503 test below). UNIT-TEST STUB of the attestation gate
    # only so this test can keep covering dispatch; it is not egress proof.
    monkeypatch.setattr(
        "ingestion.web_ingest_pipeline._require_isolated_egress",
        lambda: "http://egress-gateway:3128",
    )

    playlist_call, video_calls = {}, []
    monkeypatch.setattr(
        ingest_playlist,
        "apply_async",
        lambda *, args, kwargs=None, **options: playlist_call.update(
            kwargs=kwargs, options=options
        ),
    )
    monkeypatch.setattr(
        orchestrate_ingestion,
        "apply_async",
        lambda *, args, kwargs=None, **options: video_calls.append(
            {"args": args, "kwargs": kwargs, "options": options}
        ),
    )
    container = SimpleNamespace(supabase_client=None)

    for url, user in (
        ("https://www.youtube.com/playlist?list=PLfixture", {"is_superuser": True}),
        ("https://www.youtube.com/watch?v=abcdefghijk", {"is_superuser": True}),
        ("https://example.org/image.png", {"is_superuser": True, "tenant_id": "tenant-a"}),
    ):
        await ingest_api.ingest_endpoint(
            _request(),
            ingest_api.IngestRequest(url=url),
            BackgroundTasks(),
            user=user,
            container=container,
            _tenant="tenant-a",
        )

    assert playlist_call["kwargs"] is None
    assert video_calls[0]["kwargs"] == {"max_accuracy": False}
    assert video_calls[1]["kwargs"] == {"max_accuracy": False}
    assert ".png" in video_calls[1]["args"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "job_status", "expected"),
    [
        ("rejected", None, "FAILURE"),
        ("partial", None, "FAILURE"),
        ("queued", None, "STARTED"),
        ("queued", "pending", "STARTED"),
        ("queued", "running", "STARTED"),
        ("queued", "failed", "FAILURE"),
        ("queued", "completed", "SUCCESS"),
        ("success", "pending", "SUCCESS"),
    ],
)
async def test_ingest_status_reports_application_outcome(
    monkeypatch, outcome, job_status, expected
):
    from unittest.mock import Mock

    from celery_config import celery_app

    task_result = SimpleNamespace(state="SUCCESS", result={"status": outcome})
    monkeypatch.setattr(celery_app, "AsyncResult", lambda _task_id: task_result)
    db = None
    if job_status:
        db = Mock()
        db.table.return_value.select.return_value.eq.return_value.execute.return_value.data = [
            {"id": "job", "status": job_status}
        ]
    response = await ingest_api.ingest_task_status_endpoint(
        "job",
        user={"is_superuser": True},
        container=SimpleNamespace(supabase_client=db),
    )
    assert response.status == expected

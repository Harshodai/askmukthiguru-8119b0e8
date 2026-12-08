"""PR #133 lane 8a: untrusted-queue routing census and bulk-dispatch fan-out guard.

Synthetic: Celery tasks are never executed and dispatch is faked; the routing table,
task registry and URL classifier are the real ones.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException, Request

from app.api import ingest as ingest_api
from ingest.youtube_loader import is_playlist_url
from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable

# Every registered task must be listed in exactly one set, so a NEW task fails this test until
# someone decides whether it fetches untrusted network content (OPEN-ENG-37).
FETCHING = {  # yt-dlp / httpx / yt captions / media download -> must be ingest_untrusted
    "tasks.ingest_tasks.orchestrate_ingestion",
    "tasks.ingest_tasks.ingest_playlist",
    "tasks.ingest_tasks.ingest_first_person_video_task",
    "tasks.web_ingest_tasks.ingest_url_task",
    "tasks.contextual_reingest_task.contextual_reingest",
    "tasks.contextual_reingest_task.contextual_reingest_dry_run",
}
# No remote fetch: text/local-JSON/DB/callback/maintenance work. ingest_book_task reads a
# server-side PageIndex JSON path (no remote URL), so it stays on the general queue.
NON_FETCHING = {
    "celery_config.health_check",
    "tasks.cache_maintenance_tasks.prune_semantic_cache",
    "tasks.cancel_flow_tasks.dispatch_due_win_back_emails",
    "tasks.cancel_flow_tasks.send_win_back_email",
    "tasks.celery_metrics.beat_heartbeat",
    "tasks.editorial_media_tasks.cleanup_editorial_media_artifacts",
    "tasks.editorial_media_tasks.drain_editorial_render",
    "tasks.event_media_tasks.purge_ended_event_media",
    "tasks.evidence_outbox_tasks.drain_evidence_outbox",
    "tasks.ingest_tasks.ingest_book_task",
    "tasks.ingest_tasks.ingest_document_task",
    "tasks.ingest_tasks.playlist_complete",
    "tasks.ingest_tasks.post_ingestion_maintenance",
    "tasks.ingest_tasks.sweep_stale_ingest_jobs",
    "tasks.layered_memory_tasks.process_batched_memories",
    "tasks.memory_outbox_tasks.drain_memory_outbox",
    "tasks.okf_compile_tasks.compile_okf_index",
    "tasks.okf_extract_tasks.extract_okf_entries",
    "tasks.retention_tasks.cleanup_retention_data",
    "tasks.whatsapp_tasks.process_whatsapp_turn_task",
}


def _registered_tasks() -> dict:
    import celery_config as cc

    for mod in cc.celery_app.conf.include:
        importlib.import_module(mod)
    return {n: t for n, t in cc.celery_app.tasks.items() if not n.startswith("celery.")}


def test_every_task_is_classified_and_fetching_tasks_are_untrusted_routed() -> None:
    import celery_config as cc

    tasks = _registered_tasks()
    unclassified = set(tasks) - FETCHING - NON_FETCHING
    assert not unclassified, (
        f"classify new task(s) as fetching/non-fetching: {sorted(unclassified)}"
    )
    assert not (FETCHING & NON_FETCHING)
    routes = cc.celery_app.conf.task_routes
    for name in FETCHING:
        assert name in tasks, f"stale FETCHING entry {name}"
        effective = routes.get(name, {}).get("queue") or getattr(tasks[name], "queue", None)
        assert effective == "ingest_untrusted", f"{name} routes to {effective!r}"
    for name in NON_FETCHING:
        queue = routes.get(name, {}).get("queue") or getattr(tasks.get(name), "queue", None)
        assert queue != "ingest_untrusted" or name in FETCHING


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.youtube.com/playlist?list=PLabc123", True),
        ("https://www.youtube.com/watch?v=abcdefghijk&list=PLabc123", False),
        ("https://www.youtube.com/watch?list=PLabc123&v=abcdefghijk", False),
        ("https://youtu.be/abcdefghijk?list=PLabc123", False),
        ("https://www.youtube.com/watch?v=abcdefghijk", False),
    ],
)
def test_only_explicit_playlist_requests_fan_out(url: str, expected: bool) -> None:
    assert is_playlist_url(url) is expected


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/api/ingest", "headers": []})


def _patch_validators(monkeypatch, image: bool = False) -> None:
    monkeypatch.setattr(ingest_api, "is_valid_youtube_url", lambda _u: True)
    monkeypatch.setattr(ingest_api, "is_image_url", lambda _u: image)
    monkeypatch.setattr("ingest.pipeline.is_url_safe", lambda _u: True)
    monkeypatch.setattr("services.web_search_guardrails.check_url_safety", lambda _u: (True, ""))
    monkeypatch.setattr("ingest.youtube_loader._require_untrusted_ingest_worker", lambda: None)


@pytest.mark.asyncio
async def test_watch_url_with_list_param_dispatches_one_video_not_a_playlist(monkeypatch) -> None:
    from tasks.ingest_tasks import ingest_playlist, orchestrate_ingestion

    _patch_validators(monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(ingest_playlist, "apply_async", lambda **_k: calls.append("playlist"))
    monkeypatch.setattr(orchestrate_ingestion, "apply_async", lambda **_k: calls.append("video"))
    await ingest_api.ingest_endpoint(
        _request(),
        ingest_api.IngestRequest(url="https://www.youtube.com/watch?v=abcdefghijk&list=PLabc123"),
        BackgroundTasks(),
        user={"is_superuser": True},
        container=SimpleNamespace(supabase_client=None),
        _tenant=None,
    )
    assert calls == ["video"]


@pytest.mark.asyncio
async def test_image_url_dispatch_refuses_without_untrusted_worker(monkeypatch) -> None:
    from tasks.ingest_tasks import orchestrate_ingestion

    _patch_validators(monkeypatch, image=True)

    def _no_worker() -> None:
        raise WebFetchEgressUnavailable("no ingest_untrusted consumer")

    monkeypatch.setattr("ingest.youtube_loader._require_untrusted_ingest_worker", _no_worker)
    monkeypatch.setattr("ingestion.web_ingest_pipeline._require_isolated_egress", lambda: None)
    queued: list[str] = []
    monkeypatch.setattr(orchestrate_ingestion, "apply_async", lambda **_k: queued.append("x"))
    with pytest.raises(HTTPException) as exc:
        await ingest_api.ingest_endpoint(
            _request(),
            ingest_api.IngestRequest(url="https://example.org/pic.png"),
            BackgroundTasks(),
            user={"is_superuser": True},
            container=SimpleNamespace(supabase_client=None),
            _tenant=None,
        )
    assert exc.value.status_code == 503
    assert queued == []

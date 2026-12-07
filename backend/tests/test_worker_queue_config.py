from __future__ import annotations

import pytest

from start_railway import _parse_celery_concurrency, _parse_celery_queues


def test_default_worker_queue_profile_is_stable() -> None:
    assert _parse_celery_queues("ingestion,embedding,indexing,okf,memory") == [
        "ingestion",
        "embedding",
        "indexing",
        "okf",
        "memory",
    ]
    assert _parse_celery_concurrency("2") == 2


def test_worker_queue_profile_rejects_unknown_queue() -> None:
    with pytest.raises(ValueError, match="invalid"):
        _parse_celery_queues("ingestion,private_user_queue")


def test_worker_concurrency_is_bounded() -> None:
    assert _parse_celery_concurrency("1") == 1
    assert _parse_celery_concurrency("32") == 32
    with pytest.raises(ValueError):
        _parse_celery_concurrency("0")
    with pytest.raises(ValueError):
        _parse_celery_concurrency("33")
    with pytest.raises(ValueError):
        _parse_celery_concurrency("not-a-number")


def test_untrusted_fetch_tasks_route_only_to_the_isolated_queue() -> None:
    # OPEN-ENG-37: anything that can reach yt-dlp/caption/page fetches must be consumable only
    # by the role-isolated worker; the general worker's queues must never carry them.
    import celery_config as cc

    routes = cc.celery_app.conf.task_routes
    for name in ("orchestrate_ingestion", "ingest_playlist"):
        assert routes[f"tasks.ingest_tasks.{name}"]["queue"] == "ingest_untrusted"
    # Pure-compute/callback tasks stay on the general queue (no fetch, no egress needed).
    for name in ("ingest_document_task", "playlist_complete", "sweep_stale_ingest_jobs"):
        assert routes[f"tasks.ingest_tasks.{name}"]["queue"] == "ingestion"
    assert "ingest_untrusted" in {q.name for q in cc.celery_app.conf.task_queues}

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
    # OPEN-ENG-37: anything that can reach yt-dlp/caption/page fetches or contextual
    # re-ingestion must be consumable only by the role-isolated worker; the general
    # worker's queues must never carry them.
    import celery_config as cc
    from tasks.contextual_reingest_task import contextual_reingest, contextual_reingest_dry_run

    routes = cc.celery_app.conf.task_routes
    for name in ("orchestrate_ingestion", "ingest_playlist", "ingest_first_person_video_task"):
        assert routes[f"tasks.ingest_tasks.{name}"]["queue"] == "ingest_untrusted"
    # Page fetch + HTML parse of an admin-supplied URL is untrusted input too.
    assert routes["tasks.web_ingest_tasks.ingest_url_task"]["queue"] == "ingest_untrusted"
    assert (
        routes["tasks.contextual_reingest_task.contextual_reingest"]["queue"] == "ingest_untrusted"
    )
    assert (
        routes["tasks.contextual_reingest_task.contextual_reingest_dry_run"]["queue"]
        == "ingest_untrusted"
    )
    assert contextual_reingest.queue == "ingest_untrusted"
    assert contextual_reingest_dry_run.queue == "ingest_untrusted"
    # Pure-compute/callback/local-JSON tasks stay on the general queue (no fetch, no egress needed).
    for name in (
        "ingest_document_task",
        "ingest_book_task",
        "playlist_complete",
        "sweep_stale_ingest_jobs",
    ):
        assert routes[f"tasks.ingest_tasks.{name}"]["queue"] == "ingestion"
    assert "ingest_untrusted" in {q.name for q in cc.celery_app.conf.task_queues}


def test_railway_worker_consumes_every_allowed_queue_but_never_untrusted() -> None:
    # Every queue a Railway worker may take must actually be listed for the IaC worker, or tasks
    # routed there (e.g. editorial renders) are never drained; ingest_untrusted must stay off
    # Railway because it cannot deny direct egress (OPEN-ENG-37).
    import re
    from pathlib import Path

    import start_railway

    iac = (Path(__file__).resolve().parents[2] / ".railway/railway.ts").read_text()
    listed = set(re.search(r'CELERY_QUEUES: "([^"]+)"', iac).group(1).split(","))
    assert listed == set(start_railway._CELERY_ALLOWED_QUEUES)
    assert "ingest_untrusted" not in iac.split("CELERY_QUEUES")[1].split("\n")[0]


def test_untrusted_service_type_pins_the_queue(monkeypatch) -> None:
    # SERVICE_TYPE=celery-ingest-untrusted consumes ingest_untrusted whatever CELERY_QUEUES says.
    import subprocess
    import sys

    import start_railway

    captured: dict = {}

    def fake_supervise(cmd, **_kw):
        captured["cmd"] = cmd
        return 0

    class _Srv:
        def __init__(self, *_a, **_k):
            self.daemon_threads = False

        def shutdown(self):
            pass

        def server_close(self):
            pass

    monkeypatch.setenv("SERVICE_TYPE", "celery-ingest-untrusted")
    monkeypatch.setenv("CELERY_QUEUES", "ingestion,memory")
    monkeypatch.setenv("PORT", "8081")
    monkeypatch.setattr(start_railway, "run_preflight_startup_hygiene", lambda: None)
    monkeypatch.setattr(start_railway, "_supervise_celery_child", fake_supervise)
    monkeypatch.setattr("http.server.ThreadingHTTPServer", _Srv)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: None)
    try:
        start_railway.main()
    except SystemExit as exc:
        assert exc.code == 0
    cmd = captured["cmd"]
    assert cmd[cmd.index("-Q") + 1] == "ingest_untrusted"

"""OPEN-ENG-37: the ingest_untrusted role is routed, gated at dispatch, and compose-isolated."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from ingest import youtube_loader
from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.yml"


@pytest.fixture(autouse=True)
def _reset_cache(monkeypatch):
    monkeypatch.setattr(youtube_loader, "_worker_check_ok_until", 0.0)


def _inspect(replies=None, exc=None):
    def active_queues():
        if exc:
            raise exc
        return replies

    return SimpleNamespace(
        control=SimpleNamespace(
            inspect=lambda timeout: SimpleNamespace(active_queues=active_queues)
        )
    )


@pytest.mark.parametrize(
    "replies,exc",
    [
        (None, None),  # nobody answered
        ({"w@h": [{"name": "ingestion"}]}, None),  # general worker only: not isolated
        (None, ConnectionError("broker down")),
    ],
)
def test_dispatch_refuses_without_an_untrusted_consumer(monkeypatch, replies, exc):
    import celery_config

    monkeypatch.setattr(celery_config, "celery_app", _inspect(replies, exc))
    with pytest.raises(WebFetchEgressUnavailable):
        youtube_loader._require_untrusted_ingest_worker()


def test_dispatch_allows_and_caches_when_a_consumer_exists(monkeypatch):
    import celery_config

    monkeypatch.setattr(
        celery_config, "celery_app", _inspect({"u@h": [{"name": "ingest_untrusted"}]})
    )
    youtube_loader._require_untrusted_ingest_worker()
    # Cached: a broker outage inside the TTL does not flap dispatch.
    monkeypatch.setattr(celery_config, "celery_app", _inspect(exc=ConnectionError("x")))
    youtube_loader._require_untrusted_ingest_worker()


def _services() -> dict:
    return yaml.safe_load(COMPOSE.read_text())


def test_compose_untrusted_worker_has_no_direct_route():
    doc = _services()
    worker = doc["services"]["celery-ingest-untrusted"]
    internal = {n for n, cfg in doc["networks"].items() if (cfg or {}).get("internal")}
    attached = set(worker["networks"])
    assert attached and attached <= internal, "worker may sit only on internal networks"
    assert "default" not in attached and "edge" not in attached
    assert "extra_hosts" not in worker, "host-gateway is a direct path to host services"
    assert "ports" not in worker
    assert "--queues=ingest_untrusted" in " ".join(worker["command"].split())
    assert "ingestion-untrusted" in worker["profiles"]
    assert worker["env_file"][-1] == "../infrastructure/egress-gateway/ingest-untrusted-role.conf"
    assert not any(
        entry.split("=", 1)[0] in {"EGRESS_ROLE", "EGRESS_GATEWAY_URL"}
        for entry in worker["environment"]
    ), "environment overrides env_file, including the role marker"
    assert "ingest-untrusted@$$HOSTNAME" in worker["healthcheck"]["test"][1]
    assert worker["depends_on"]["egress-gateway"]["condition"] == "service_healthy"


def test_compose_only_the_gateway_reaches_the_edge_and_general_worker_skips_untrusted():
    doc = _services()
    on_edge = {n for n, s in doc["services"].items() if "edge" in (s.get("networks") or {})}
    assert on_edge == {"egress-gateway"}
    general = doc["services"]["celery-worker"]["command"]
    assert "ingest_untrusted" not in general
    gw = doc["services"]["egress-gateway"]
    assert gw["read_only"] is True and gw["cap_drop"] == ["ALL"]
    # the shared state the worker needs is reachable on the internal `core` net
    for name in ("redis", "qdrant", "memgraph"):
        assert "core" in doc["services"][name]["networks"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_admin_web_ingest_dispatch_503_when_no_untrusted_worker(monkeypatch):
    """The admin route refuses (503) when the worker check raises, with local egress OK.

    Guards the OPEN-ENG-37 gate itself: the success-path tests stub it, so without this a
    deleted gate would go unnoticed.
    """
    from fastapi import HTTPException

    from app.api import admin
    from ingestion import web_ingest_pipeline

    monkeypatch.setattr(web_ingest_pipeline, "_require_isolated_egress", lambda: None)

    def _no_worker() -> None:
        raise WebFetchEgressUnavailable("no ingest_untrusted consumer")

    monkeypatch.setattr(youtube_loader, "_require_untrusted_ingest_worker", _no_worker)
    with pytest.raises(HTTPException) as exc:
        admin._require_web_ingest_egress()
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_admin_contextual_reingest_routes_503_when_no_untrusted_worker(monkeypatch):
    """OPEN-ENG-37: contextual re-ingest routes refuse (503) before locking or queueing."""
    from unittest.mock import MagicMock

    from fastapi import HTTPException

    from app.api import admin
    from tasks import contextual_reingest_task

    def _no_worker() -> None:
        raise WebFetchEgressUnavailable("no ingest_untrusted consumer")

    delay_reingest = MagicMock()
    delay_dry = MagicMock()
    monkeypatch.setattr(youtube_loader, "_require_untrusted_ingest_worker", _no_worker)
    monkeypatch.setattr(
        contextual_reingest_task, "contextual_reingest", SimpleNamespace(delay=delay_reingest)
    )
    monkeypatch.setattr(
        contextual_reingest_task,
        "contextual_reingest_dry_run",
        SimpleNamespace(delay=delay_dry),
    )

    user = {"id": "admin-1", "is_superuser": True, "aal": "aal2"}
    container = SimpleNamespace(redis_client=None)

    with pytest.raises(HTTPException) as dry_exc:
        await admin.admin_contextual_reingest_dry_run(
            body=admin.ContextualReingestDryRunRequest(source_url=None, limit=1),
            user=user,
        )
    assert dry_exc.value.status_code == 503

    with pytest.raises(HTTPException) as ctx_exc:
        await admin.admin_contextual_reingest(
            body=admin.ContextualReingestRequest(source_url=None, limit=1),
            user=user,
            container=container,
        )
    assert ctx_exc.value.status_code == 503

    with pytest.raises(HTTPException) as reingest_exc:
        await admin.admin_reingest(
            body=admin.ReingestRequest(source="https://youtube.com/watch?v=abc", mode="contextual"),
            user=user,
            container=container,
        )
    assert reingest_exc.value.status_code == 503
    delay_reingest.assert_not_called()
    delay_dry.assert_not_called()

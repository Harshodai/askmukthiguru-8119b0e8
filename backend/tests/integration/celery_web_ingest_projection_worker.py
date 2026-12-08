"""Synthetic-vector wrapper for the real canonical outbox worker task.

REAL: the Celery worker, drain_evidence_outbox task, PostgREST outbox claims, and the
Qdrant/Memgraph/OKF adapters it writes through.
FIXTURE: only the embedding service, replaced by a constant unit vector so no model is loaded;
the guard below refuses anything but the disposable compose destinations.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from urllib.parse import urlsplit


def _check_fixture() -> None:
    if os.environ.get("WEB_INGEST_PROJECTION_FIXTURE") != "1":
        raise RuntimeError("projection worker requires the disposable fixture guard")
    if os.environ.get("IS_PRODUCTION", "").lower() != "false":
        raise RuntimeError("projection worker requires IS_PRODUCTION=false")
    for name, db in (("CELERY_BROKER_URL", "5"), ("REDIS_URL", "15")):
        parsed = urlsplit(os.environ.get(name, ""))
        if (
            parsed.scheme != "redis"
            or parsed.hostname != "redis-test"
            or parsed.port != 6379
            or parsed.path != f"/{db}"
            or parsed.username
            or parsed.password
            or parsed.query
        ):
            raise RuntimeError(f"projection worker refused unexpected {name}")
    if os.environ.get("SUPABASE_URL") != "http://web-ingest-gateway:8000":
        raise RuntimeError("projection worker refused unexpected PostgREST destination")
    if os.environ.get("QDRANT_URL") != "http://qdrant:6333":
        raise RuntimeError("projection worker refused unexpected Qdrant destination")
    if os.environ.get("MEMGRAPH_URI") != "bolt://memgraph:7687":
        raise RuntimeError("projection worker refused unexpected graph destination")
    if os.environ.get("CANONICAL_EVIDENCE_OKF_PROJECTION_ENABLED", "").lower() != "true":
        raise RuntimeError("projection worker requires the isolated OKF projection")
    if os.environ.get("CANONICAL_EVIDENCE_MEMGRAPH_PROJECTION_ENABLED", "").lower() != "true":
        raise RuntimeError("projection worker requires the isolated Memgraph projection")


def _install_deterministic_test_embedding() -> None:
    from app.config import settings
    from services import embedding_service

    dimension = settings.embedding_dimension
    vector = [1.0] + [0.0] * (dimension - 1)
    embedding_service.get_embedding_service = lambda: SimpleNamespace(
        encode_single=lambda _text: vector
    )


def main() -> None:
    _check_fixture()
    _install_deterministic_test_embedding()
    import tasks.evidence_outbox_tasks  # noqa: F401
    from celery_config import celery_app

    celery_app.worker_main(
        [
            "worker",
            "--pool=solo",
            "--queues=web-projection-fixture",
            "--loglevel=info",
            "--hostname=web-projection-fixture@%h",
        ]
    )


if __name__ == "__main__":
    main()

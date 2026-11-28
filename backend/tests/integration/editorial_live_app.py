"""Disposable FastAPI server for live browser-to-worker editorial E2E verification.

Runs ONLY the real editorial HTTP routes (``app.api.editorial.router``) on
disposable PostgREST, Qdrant, Memgraph, Redis, Celery, and FFmpeg services
while authenticating synthetic local Supabase AAL2 users against the configured
local Supabase Auth instance.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app import telemetry_db  # noqa: E402
from app.api import editorial  # noqa: E402
from app.config import settings  # noqa: E402
from app.dependencies import get_container_async  # noqa: E402

logger = logging.getLogger(__name__)


class _DeterministicLiveEmbedder:
    """Disclosed deterministic 3-d embedder replacing paid/model inference in E2E."""

    def encode(self, texts: list[str]) -> list[list[float]]:
        return [[0.9, 0.1, 0.0] for _ in texts]


def create_live_app() -> FastAPI:
    postgrest_url = os.environ.get(
        "EDITORIAL_LIVE_POSTGREST_URL", "http://editorial-integration-rest:3000"
    ).rstrip("/")
    qdrant_url = os.environ.get("EDITORIAL_LIVE_QDRANT_URL", "http://qdrant:6333").rstrip("/")
    memgraph_uri = os.environ.get("EDITORIAL_LIVE_MEMGRAPH_URI", "bolt://memgraph:7687").strip()

    postgrest_client = SyncPostgrestClient(postgrest_url)
    telemetry_db._get_client = lambda: postgrest_client
    editorial._EDITORIAL_SINGLETON = None

    qdrant_client = QdrantClient(url=qdrant_url)
    memgraph_driver = (
        GraphDatabase.driver(memgraph_uri, auth=("", "")) if memgraph_uri else None
    )

    live_container = SimpleNamespace(
        embedding=_DeterministicLiveEmbedder(),
        qdrant_client=qdrant_client,
        memgraph_driver=memgraph_driver,
        telemetry_sink=SimpleNamespace(client=postgrest_client),
    )

    app = FastAPI(title="AskMukthiGuru Live Editorial E2E API")
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=["Content-Disposition"],
    )
    app.dependency_overrides[get_container_async] = lambda: live_container
    app.include_router(editorial.router)

    @app.get("/health")
    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {
            "status": "ok",
            "collection": settings.canonical_evidence_collection or "",
            "corpus": settings.default_corpus_id,
            "tenant": settings.default_tenant_id,
        }

    logger.info(
        "Editorial live E2E API ready: postgrest=%s qdrant=%s memgraph=%s collection=%s",
        postgrest_url,
        qdrant_url,
        memgraph_uri or "disabled",
        settings.canonical_evidence_collection,
    )
    return app


app = create_live_app()

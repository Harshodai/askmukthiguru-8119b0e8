"""Disposable FastAPI server for non-mocked seeker browser E2E against real ONNX BGE-M3 & 4 stores."""

from __future__ import annotations

import logging
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient
from redis import Redis

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app import dependencies, orchestrator, telemetry_db  # noqa: E402
from app.api import (  # noqa: E402
    canonical_memory,
    capabilities,
    chat,
    first_person,
    job_routes,
    kg,
    memory,
    profile,
    teachings,
)
from app.coalescer import _InMemoryCoalescer  # noqa: E402
from app.config import settings  # noqa: E402
from app.pipeline.stages import first_person_bridge  # noqa: E402
from guardrails.lightweight_handler import LightweightGuardrailHandler  # noqa: E402
from rag.graph_strategies import build_cached  # noqa: E402
from services.anon_quota_service import AnonQuotaService  # noqa: E402
from services.cache.memory_adapter import InMemoryCacheAdapter  # noqa: E402
from services.canonical_memory.vector_index import CanonicalMemoryVectorIndex  # noqa: E402
from services.compliance_logger import ComplianceLogger  # noqa: E402
from services.embedding_service import EmbeddingService  # noqa: E402
from services.first_person_pipeline import FirstPersonPipeline  # noqa: E402
from services.first_person_store import FirstPersonStore  # noqa: E402
from services.language_router import LanguageRouter  # noqa: E402
from services.memory_outbox import MemoryOutbox  # noqa: E402
from services.memory_service_v2 import MemoryServiceV2  # noqa: E402
from services.qdrant import indexer as qdrant_indexer  # noqa: E402
from services.second_brain.second_brain_service import SecondBrainService  # noqa: E402
from services.second_brain.vault_index import VaultIndex  # noqa: E402
from services.youtube_availability import _default_service as yt_service  # noqa: E402

logger = logging.getLogger(__name__)


def _seed_aware_rights_status(db: SyncPostgrestClient, url: str, video_id: str) -> str:
    clean = (url or "").split("&t=")[0]
    rows = (
        db.table("source_releases")
        .select("rights_status,status,withdrawn_at")
        .eq("source_identity", video_id)
        .execute()
        .data
        or []
    )
    for row in rows:
        if (
            row.get("rights_status") == "licensed"
            and row.get("status") == "active"
            and row.get("withdrawn_at") is None
        ):
            return "licensed"
    # Allow pre-registration or fallback exact check by source_url if needed
    rows_url = (
        db.table("source_releases")
        .select("rights_status,status,withdrawn_at")
        .eq("source_url", clean)
        .execute()
        .data
        or []
    )
    for row in rows_url:
        if (
            row.get("rights_status") == "licensed"
            and row.get("status") == "active"
            and row.get("withdrawn_at") is None
        ):
            return "licensed"
    return "unverified"


def create_live_app() -> FastAPI:
    if settings.log_turn_trace_enabled:
        logging.basicConfig(level=logging.INFO)
    postgrest_url = os.environ.get(
        "SEEKER_LIVE_POSTGREST_URL", "http://editorial-integration-rest:3000"
    ).rstrip("/")
    qdrant_url = os.environ.get("SEEKER_LIVE_QDRANT_URL", "http://qdrant:6333").rstrip("/")
    redis_url = os.environ.get("REDIS_URL", "redis://seeker-redis:6379/8")
    collection = settings.first_person_collection or "first_person_v1"

    db = SyncPostgrestClient(postgrest_url)
    telemetry_db._get_client = lambda: db
    qdrant = QdrantClient(url=qdrant_url, timeout=10)
    redis = Redis.from_url(redis_url)

    # Pre-warm fixture YouTube IDs in memory cache so offline E2E runs never depend on outbound HTTP.
    for vid in ("dQw4w9WgXcQ", "jNQXAC9IVRw"):
        yt_service._set_memory_cache(vid, True)

    # Why memoize: production's resolve_source_rights_status reads a static curated register
    # file, so serving never depends on PostgREST for this check. This fixture stands in for
    # that register with a PostgREST lookup; left live, a PostgREST outage would zero out every
    # clip here (source_is_authoritatively_licensed swallows the error -> fail closed -> "no
    # evidence") and the outage would be mislabelled before the real canonical-evidence gate
    # ever runs. Only "licensed" is cached (a miss is re-queried), so this never widens rights.
    _licensed: set[tuple[str, str]] = set()

    def _resolve_rights(url: str, video_id: str) -> str:
        key = (url or "", video_id or "")
        if key in _licensed:
            return "licensed"
        status = _seed_aware_rights_status(db, url, video_id)
        if status == "licensed":
            _licensed.add(key)
        return status

    qdrant_indexer.resolve_source_rights_status = _resolve_rights

    embedder = EmbeddingService()
    if os.environ.get("SEEKER_LIVE_WARM_EMBEDDINGS", "true") == "true":
        embedder.warm_up()

    pipeline = FirstPersonPipeline(
        store=FirstPersonStore(collection=collection, client=qdrant, dimension=1024),
        redis_client=redis,
        calibration_profile={
            "threshold": 0.35,
            "score_kind": "dense_cosine",
            "n": 100,
            "ucb_risk": 0.01,
            "target_risk": 0.01,
            "collection": collection,
            "fitted_at": "2026-11-29",
        },
    )
    first_person_bridge._fp_pipeline = lambda _container: pipeline
    orchestrator._coalescer = _InMemoryCoalescer()

    graph = build_cached("fast")
    graph_driver = GraphDatabase.driver("bolt://memgraph:7687", auth=("", ""))
    memory_service = MemoryServiceV2(
        supabase_client=db, embedding_service=embedder, neo4j_driver=graph_driver
    )
    canonical_index = CanonicalMemoryVectorIndex(qdrant_client=qdrant, supabase_client=db)
    canonical_index.ensure_collection()
    vault_index = VaultIndex(qdrant_service=SimpleNamespace(_client=qdrant))
    vault_index.ensure_collection()
    container = SimpleNamespace(
        job_queue=None,
        anon_quota_service=AnonQuotaService(redis_url),
        embedding=embedder,
        guardrails=LightweightGuardrailHandler(),
        language_router=LanguageRouter(),
        serene_mind=None,
        translation=None,
        user_profile=None,
        supabase_client=db,
        redis_client=redis,
        qdrant=None,
        qdrant_client=qdrant,
        memory_outbox=MemoryOutbox(supabase_client=db),
        memory_service=memory_service,
        memory_service_v2=memory_service,
        canonical_memory_integration=SimpleNamespace(
            memory_retriever=SimpleNamespace(_vector_index=canonical_index)
        ),
        second_brain=SecondBrainService(supabase_client=db, qdrant_client=vault_index),
        exact_cache=InMemoryCacheAdapter(),
        # Why: cache_stage reads container.semantic_cache on every exact-cache miss; the real
        # ServiceContainer always defines it. None is the real "unavailable" value the stage
        # guards for, and keeps this live harness from serving a shared semantic hit that could
        # mask an outage (a cached answer would skip Qdrant/PostgREST entirely).
        semantic_cache=None,
        coalescer=_InMemoryCoalescer(),
        fast_graph=graph,
        standard_graph=graph,
        deep_graph=graph,
        telemetry_sink=SimpleNamespace(client=db, log_query_trace=AsyncMock()),
        # Why (fixture): the real ServiceContainer always owns a compliance_logger and the
        # erasure route refuses "completed" without its pseudonymize_user scrub (fail closed).
        # Use the real logger, pointed at a throwaway directory inside this disposable container.
        compliance_logger=ComplianceLogger(
            audit_dir=Path(tempfile.mkdtemp(prefix="seeker-audit-"))
        ),
    )
    # Routes may import get_container before this fixture is configured.
    # Populate the singleton so those imports also use the disposable services.
    dependencies._container = container
    dependencies.startup_complete = True

    app = FastAPI(title="AskMukthiGuru Seeker Live Governed Chat E2E API")
    app.state.limiter = chat.limiter
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Session-Id", "Last-Event-ID"],
    )
    app.dependency_overrides[dependencies.get_container_async] = lambda: container
    for router in (
        capabilities.router,
        chat.router,
        memory.router,
        kg.router,
        canonical_memory.router,
        first_person.router,
        profile.router,
        teachings.router,
    ):
        app.include_router(router, prefix="/api")
    app.include_router(job_routes.router)

    @app.get("/health")
    @app.get("/api/health")
    def health() -> dict[str, object]:
        return {
            "status": "ok",
            "collection": collection,
            "embedding_backend": "onnx_int8",
            "ready": dependencies.startup_complete,
        }

    logger.info(
        "Seeker live governed chat API ready: collection=%s postgrest=%s qdrant=%s",
        collection,
        postgrest_url,
        qdrant_url,
    )
    return app


app = create_live_app()

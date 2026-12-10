"""Spec 26: answers cached under release/ontology version N never serve under N+1.

Fakes only (no Redis/Qdrant). Covers the response exact+hot key, the shared
vector (TurboQuant) tier and the semantic tier; tenant/language partitioning
must still hold.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.pipeline.pipeline_coordinator import PipelineCoordinator
from app.pipeline.stages.cache_stage import CacheCheckStage
from app.pipeline.stages.context import PipelineContext
from app.release_manifest import ReleaseManifest, set_release_manifest
from services.cache.version_scope import release_version_scope
from services.tenant_context import TenantContext


def _manifest(release_id="rel-A", policy="policy-v1"):
    return ReleaseManifest(
        release_id=release_id,
        git_sha="0123456789abcdef0123456789abcdef01234567",
        build_timestamp="2026-12-10T00:00:00Z",
        corpus_version="v13",
        embedding_model="BAAI/bge-m3",
        embedding_dim=1024,
        reranker_model="BAAI/bge-reranker-v2-m3",
        policy_version=policy,
        schema_version="1.0.0",
    )


@pytest.fixture(autouse=True)
def _restore():
    saved = (
        settings.ontology_version,
        settings.first_person_collection,
        settings.prompt_version,
        settings.cache_key_version,
    )
    set_release_manifest(_manifest())
    yield
    (
        settings.ontology_version,
        settings.first_person_collection,
        settings.prompt_version,
        settings.cache_key_version,
    ) = saved


def _key(msg="What is peace?", lang="en"):
    return PipelineCoordinator(MagicMock())._build_context_aware_cache_key(msg, lang)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda: setattr(settings, "ontology_version", "v2-ont"),
        lambda: setattr(settings, "first_person_collection", "first_person_v14"),
        lambda: set_release_manifest(_manifest(release_id="rel-B")),
        lambda: set_release_manifest(_manifest(policy="policy-v2")),
    ],
)
def test_response_exact_and_hot_key_partitions_on_every_version_input(mutate):
    before = _key()
    mutate()
    assert _key() != before


def test_tenant_and_language_partition_still_hold():
    base = _key()
    assert _key(lang="hi") != base
    TenantContext.set("tenant-b")
    try:
        assert _key() != base
    finally:
        TenantContext.reset()


def test_release_key_scope_is_the_shared_scope():
    assert release_version_scope() in _key()
    settings.ontology_version = "v9"
    assert release_version_scope() in _key()


@pytest.mark.asyncio
async def test_vector_cache_hit_not_served_after_ontology_version_change():
    coordinator = PipelineCoordinator(MagicMock())
    meta = {
        "response": "cached answer",
        "citations": [],
        "intent": "QUERY",
        "version_scope": release_version_scope(),
    }
    coordinator._vector_cache = SimpleNamespace(
        size=1, search=lambda **_: [{"metadata": meta, "score": 0.99}]
    )
    coordinator._embed_query = AsyncMock(return_value=[0.1] * 4)

    assert await coordinator._check_vector_cache("k", "q", threshold=0.8) is not None
    settings.ontology_version = "v2-ont"
    assert await coordinator._check_vector_cache("k", "q", threshold=0.8) is None


@pytest.mark.asyncio
async def test_vector_cache_unstamped_legacy_entry_is_a_miss():
    coordinator = PipelineCoordinator(MagicMock())
    meta = {"response": "old", "citations": [], "intent": "QUERY"}
    coordinator._vector_cache = SimpleNamespace(
        size=1, search=lambda **_: [{"metadata": meta, "score": 0.99}]
    )
    coordinator._embed_query = AsyncMock(return_value=[0.1] * 4)
    assert await coordinator._check_vector_cache("k", "q", threshold=0.8) is None


def _semantic_ctx(payload):
    container = MagicMock()
    container.guardrails.check_output = AsyncMock(
        return_value={"blocked": False, "reason": "", "moderated_response": ""}
    )
    container.hot_cache = None
    container.exact_cache.get = MagicMock(return_value=None)
    container.semantic_cache.is_available = True
    container.semantic_cache.get = MagicMock(return_value=payload)
    coordinator = MagicMock()
    coordinator._check_vector_cache = AsyncMock(return_value=None)
    return PipelineContext(
        container=container,
        coordinator=coordinator,
        request=SimpleNamespace(),
        user_msg="What is peace?",
        preferred_lang="en",
        is_indic=False,
        trace_id="t",
        start_time=0.0,
        state={"user_msg_en": "What is peace?"},
    )


@pytest.mark.asyncio
async def test_semantic_hit_served_only_under_matching_version():
    payload = {
        "response": "peace answer",
        "intent": "QUERY",
        "citations": [],
        "version_scope": release_version_scope(),
    }
    res = await CacheCheckStage().run(_semantic_ctx(dict(payload)))
    assert res is not None and res.cache_hit

    settings.ontology_version = "v2-ont"
    assert await CacheCheckStage().run(_semantic_ctx(dict(payload))) is None


def test_semantic_adapter_put_stamps_version_scope():
    from services.cache.semantic_adapter import SemanticCacheAdapter

    adapter = SemanticCacheAdapter.__new__(SemanticCacheAdapter)
    adapter._embedder = MagicMock()
    adapter._embedder.encode_single_full.return_value = {"dense": [0.1]}
    adapter._qdrant = MagicMock()
    adapter._redis = MagicMock()
    adapter._ttl = 60
    adapter._collection = "c"
    adapter.put("en:q", "r", "QUERY", [], version_scope="scope-1")
    import json

    stored = json.loads(adapter._redis.setex.call_args[0][2])
    assert stored["version_scope"] == "scope-1"

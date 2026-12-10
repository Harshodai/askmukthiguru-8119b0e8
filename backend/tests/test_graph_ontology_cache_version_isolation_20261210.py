"""INT-09 remainder: graph/ontology/expansion/doctrine caches never serve across versions.

Fakes only (no Redis/Qdrant/Memgraph). A cached entry written under release /
ontology / collection N must be a miss under N+1; tenant partition must hold.
"""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.release_manifest import ReleaseManifest, set_release_manifest


def _manifest(release_id="rel-A"):
    return ReleaseManifest(
        release_id=release_id,
        git_sha="0123456789abcdef0123456789abcdef01234567",
        build_timestamp="2026-12-10T00:00:00Z",
        corpus_version="v13",
        embedding_model="BAAI/bge-m3",
        embedding_dim=1024,
        reranker_model="BAAI/bge-reranker-v2-m3",
        policy_version="policy-v1",
        schema_version="1.0.0",
    )


@pytest.fixture(autouse=True)
def _restore():
    saved = settings.ontology_version
    set_release_manifest(_manifest())
    yield
    settings.ontology_version = saved


class _FakeRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, _ttl, value):
        self.store[key] = value


@pytest.mark.asyncio
async def test_ontology_resolver_cache_misses_after_release_or_ontology_change(monkeypatch):
    from services import ontology_resolver as mod

    mod._RESOLVER_CACHE.clear()
    redis = _FakeRedis()
    monkeypatch.setattr(mod, "_get_redis_client", lambda: redis)
    llm = MagicMock()
    llm.generate = AsyncMock(return_value=json.dumps({"concepts": ["Peace"]}))

    await mod.resolve_query_concepts_llm_async("how to find peace", llm)
    await mod.resolve_query_concepts_llm_async("how to find peace", llm)
    assert llm.generate.await_count == 1  # same version: cache hit

    settings.ontology_version = "v2-ont"
    await mod.resolve_query_concepts_llm_async("how to find peace", llm)
    assert llm.generate.await_count == 2  # ontology bump: miss

    set_release_manifest(_manifest("rel-B"))
    await mod.resolve_query_concepts_llm_async("how to find peace", llm)
    assert llm.generate.await_count == 3  # release bump: miss


@pytest.mark.asyncio
async def test_spiritual_expansion_cache_misses_after_version_change():
    from services.spiritual_expansion import SpiritualConceptExpansion

    llm = MagicMock()
    llm.generate_fast = AsyncMock(return_value="inner stillness practice\nletting go of hurt")
    svc = SpiritualConceptExpansion(llm_gateway=llm, redis_client=_FakeRedis())

    await svc.expand_query("how do I stop worrying")
    await svc.expand_query("how do I stop worrying")
    assert llm.generate_fast.await_count == 1

    settings.ontology_version = "v2-ont"
    await svc.expand_query("how do I stop worrying")
    assert llm.generate_fast.await_count == 2


def test_cross_teacher_cache_key_partitions_on_version_and_tenant():
    from rag.nodes.cross_teacher_reasoning import _graph_cache_key

    base = _graph_cache_key("t1", "c1", ["a", "b"])
    assert _graph_cache_key("t1", "c1", ["b", "a"]) == base  # order-insensitive
    assert _graph_cache_key("t2", "c1", ["a", "b"]) != base  # tenant
    assert _graph_cache_key("t1", "c2", ["a", "b"]) != base  # corpus
    settings.ontology_version = "v2-ont"
    assert _graph_cache_key("t1", "c1", ["a", "b"]) != base  # ontology


def test_lightrag_query_cache_key_partitions_on_version_and_tenant():
    from services.lightrag_service import _query_cache_key
    from services.tenant_context import TenantContext

    base = _query_cache_key("q", "hybrid", False)
    assert _query_cache_key("q", "local", False) != base
    settings.ontology_version = "v2-ont"
    assert _query_cache_key("q", "hybrid", False) != base
    settings.ontology_version = "v1"
    set_release_manifest(_manifest("rel-B"))
    assert _query_cache_key("q", "hybrid", False) != base
    set_release_manifest(_manifest())
    assert _query_cache_key("q", "hybrid", False) == base
    with TenantContext.scope("other-tenant"):
        assert _query_cache_key("q", "hybrid", False) != base


@pytest.mark.asyncio
async def test_doctrine_stage_validates_citations_with_request_tenant_scope(monkeypatch):
    from app.pipeline.stages.doctrine_cache_stage import DoctrineCacheStage

    monkeypatch.setattr(settings, "doctrine_cache_enabled", True)
    seen = {}

    async def fake_current(citations, **kw):
        seen.update(kw)
        return False

    monkeypatch.setattr("services.chat_evidence.citations_current", fake_current)
    monkeypatch.setattr(
        "app.pipeline.stages.off_topic_stage.is_spiritual_domain_query", lambda *_: True
    )
    monkeypatch.setattr("services.seeker.consent.requires_current_learning_state", lambda *_: False)
    monkeypatch.setattr("app.pipeline.stages.distress_stage.has_crisis_keywords", lambda *_: False)
    ctx = MagicMock()
    ctx.cache_bypass = False
    ctx.incognito = False
    ctx.user_msg = "what is deeksha"
    ctx.state = {}
    ctx.chat_body_messages = []
    ctx.user = {"tenant_id": "Tenant-X"}
    ctx.container.doctrine_cache.lookup.return_value = MagicMock(answer="a", citations=[{"x": 1}])
    assert await DoctrineCacheStage().run(ctx) is None
    assert seen.get("tenant_id") == "tenant-x"

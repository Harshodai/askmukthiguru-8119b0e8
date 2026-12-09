"""Adversarial unit tests for graph discovery, admin, export, and RAG Cypher scope.

Covers every graph path required by Astra #8:
- /kg/subgraph, /ontology/export, /ontology/version in app/api/kg.py
- OntologyExporter (services/ontology_exporter.py)
- kg_expansion (rag/kg_expansion.py)
- OntologyAwareRetriever (services/ontology_rag.py)
- GraphRAGFusion.wire_example (services/graphrag_fusion.py)
- MemgraphCommunityService (services/memgraph_community_service.py)
- atomic_graphrag (rag/nodes/atomic_graphrag.py)
- retrieval (rag/nodes/retrieval.py)
- tools (rag/nodes/tools.py)
- cross_teacher_reasoning (rag/nodes/cross_teacher_reasoning.py)
- FederatedRetrievalEngine (rag/retrieval/federated_engine.py)
- semantic_router_fallback (services/semantic_router_fallback.py)
- kg_algorithms (services/kg_algorithms.py)
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.api import kg
from app.config import settings
from app.main import app
from rag.corpus_scope import CorpusScope
from services.auth_service import get_current_user_from_supabase, get_optional_user, require_aal2
from services.ontology_exporter import OntologyExporter
from services.tenant_context import TenantContext, TenantScopeError


class _RecordingSession:
    def __init__(self, rows: list[dict] | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._rows = rows or []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def run(self, cypher: str, parameters: dict | None = None, **params):
        merged = {**(parameters or {}), **params}
        self.calls.append((cypher, merged))
        res = MagicMock()
        res.__iter__ = lambda _s: iter(self._rows)
        res.single.return_value = self._rows[0] if self._rows else None
        res.data.return_value = list(self._rows)
        res.consume.return_value = None
        return res

    def execute_read(self, fn):
        return fn(self)

    def execute_write(self, fn, **kwargs):
        return fn(self, **kwargs)


class _RecordingDriver:
    def __init__(self, rows: list[dict] | None = None) -> None:
        self.session_obj = _RecordingSession(rows)

    def session(self):
        return self.session_obj


@pytest.fixture(autouse=True)
def _cleanup_app_and_tenant():
    TenantContext.reset()
    yield
    TenantContext.reset()
    app.dependency_overrides.clear()
    kg._KG_SUBGRAPH_RATE_LIMITER = kg.TTLRateLimiter(ttl=60.0, max_requests=30)


def _setup_kg_client(monkeypatch, driver, user: dict) -> TestClient:
    monkeypatch.setattr(
        kg, "get_container", lambda: SimpleNamespace(neo4j_driver=driver, guardrails=None)
    )
    for dep in (get_current_user_from_supabase, get_optional_user, require_aal2):
        app.dependency_overrides[dep] = lambda u=user: u
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. app/api/kg.py routes
# ---------------------------------------------------------------------------


def test_kg_subgraph_blocks_unauthenticated_and_non_admin_tenant_param(monkeypatch):
    driver = _RecordingDriver()
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "log")

    anon_client = _setup_kg_client(monkeypatch, driver, {})
    assert anon_client.get("/api/kg/subgraph?query=karma&tenant_id=other").status_code == 403
    assert driver.session_obj.calls == []

    anon_flagged = _setup_kg_client(monkeypatch, driver, {"id": "anon-1", "is_anonymous": True})
    assert anon_flagged.get("/api/kg/subgraph?query=karma&tenant_id=other").status_code == 403

    regular_user = _setup_kg_client(monkeypatch, driver, {"id": "user-1", "is_superuser": False})
    assert regular_user.get("/api/kg/subgraph?query=karma&tenant_id=other").status_code == 403

    claimed_user = _setup_kg_client(
        monkeypatch,
        driver,
        {"id": "user-2", "is_superuser": True, "app_metadata": {"tenant_id": "tenant_a"}},
    )
    assert (
        claimed_user.get("/api/kg/subgraph?query=karma&tenant_id=tenant_b&corpus_id=c1").status_code
        == 403
    )
    assert driver.session_obj.calls == []


def test_kg_subgraph_cypher_enforces_edge_tenant_rights_review_and_quarantine(monkeypatch):
    driver = _RecordingDriver()
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    c = _setup_kg_client(
        monkeypatch,
        driver,
        {"id": "admin-1", "is_superuser": True, "app_metadata": {"tenant_id": "tenant_a"}},
    )
    resp = c.get("/api/kg/subgraph?query=karma&corpus_id=corpus_a")
    assert resp.status_code == 200
    cypher, params = driver.session_obj.calls[0]
    assert params["tenant_id"] == "tenant_a"
    assert params["corpus_id"] == "corpus_a"
    assert params["allow_legacy_null"] is False
    assert "r.tenant_id = $tenant_id" in cypher
    assert "n.rights_status = 'licensed'" in cypher
    assert "m.rights_status = 'licensed'" in cypher
    assert "r.rights_status = 'licensed'" in cypher
    assert "n.review_status = 'approved'" in cypher
    assert "m.review_status = 'approved'" in cypher
    assert "r.review_status = 'approved'" in cypher
    assert "NOT n:Quarantined" in cypher
    assert "NOT m:Quarantined" in cypher


def test_ontology_export_scoped_vs_unscoped_platform_operator(monkeypatch):
    driver = _RecordingDriver(
        rows=[
            {
                "entity_id": "karma",
                "name": "Karma",
                "description": "Cause and effect",
                "labels": ["Concept"],
                "entity_type": "concept",
                "teacher_id": None,
            }
        ]
    )
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    tenant_admin = _setup_kg_client(
        monkeypatch,
        driver,
        {"id": "admin-1", "is_superuser": True, "app_metadata": {"tenant_id": "tenant_a"}},
    )

    # Unscoped export without platform_operator is refused in enforce mode
    assert tenant_admin.get("/api/ontology/export").status_code == 403

    # Scoped export with corpus_id runs scoped OntologyExporter without platform_operator
    resp = tenant_admin.get("/api/ontology/export?corpus_id=corpus_a")
    assert resp.status_code == 200
    concept_cypher, concept_params = driver.session_obj.calls[0]
    assert concept_params == {"tenant_id": "tenant_a", "corpus_id": "corpus_a"}
    assert "n.tenant_id = $tenant_id" in concept_cypher
    assert "n.corpus_id = $corpus_id" in concept_cypher
    assert "n.rights_status = 'licensed'" in concept_cypher
    assert "n.review_status = 'approved'" in concept_cypher

    rel_cypher, rel_params = driver.session_obj.calls[1]
    assert rel_params == {"tenant_id": "tenant_a", "corpus_id": "corpus_a"}
    assert "r.tenant_id = $tenant_id" in rel_cypher
    assert "r.corpus_id = $corpus_id" in rel_cypher
    assert "r.rights_status = 'licensed'" in rel_cypher
    assert "r.review_status = 'approved'" in rel_cypher


def test_ontology_version_scopes_queries_and_rejects_tenant_mismatch(monkeypatch):
    driver = _RecordingDriver(rows=[{"v": "2.0.0", "c": 3}])
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    c = _setup_kg_client(
        monkeypatch,
        driver,
        {"id": "admin-1", "is_superuser": True, "app_metadata": {"tenant_id": "tenant_a"}},
    )
    assert c.get("/api/ontology/version?tenant_id=tenant_b").status_code == 403
    resp = c.get("/api/ontology/version?corpus_id=corpus_a")
    assert resp.status_code == 200
    assert len(driver.session_obj.calls) == 3
    for cypher, params in driver.session_obj.calls:
        assert params["tenant_id"] == "tenant_a"
        assert params["corpus_id"] == "corpus_a"
        assert params["allow_legacy_null"] is False
        assert "rights_status = 'licensed'" in cypher
        assert "review_status = 'approved'" in cypher
        assert "Quarantined" in cypher


def test_default_graph_read_mode_rejects_legacy_null(monkeypatch):
    from services.ontology_exporter import _resolve_graph_scope

    monkeypatch.setattr(settings, "multitenancy_guard_mode", "log")
    monkeypatch.setattr(settings, "canonical_evidence_collection", "")
    monkeypatch.setattr(settings, "is_production", False)
    if hasattr(settings, "graph_allow_legacy_null"):
        monkeypatch.setattr(settings, "graph_allow_legacy_null", False)

    resolved = _resolve_graph_scope()
    assert resolved is not None
    assert resolved[2] is False

    driver = _RecordingDriver()
    c = _setup_kg_client(
        monkeypatch,
        driver,
        {"id": "admin-1", "is_superuser": True},
    )
    resp = c.get("/api/kg/subgraph?query=karma")
    assert resp.status_code == 200
    cypher, params = driver.session_obj.calls[0]
    assert params["allow_legacy_null"] is False
    assert "($allow_legacy_null AND r.tenant_id IS NULL)" in cypher
    assert "($allow_legacy_null AND n.rights_status IS NULL)" in cypher
    assert "($allow_legacy_null AND r.rights_status IS NULL)" in cypher
    assert "($allow_legacy_null AND n.review_status IS NULL)" in cypher
    assert "($allow_legacy_null AND r.review_status IS NULL)" in cypher


# ---------------------------------------------------------------------------
# 2. OntologyExporter direct fail-closed tests
# ---------------------------------------------------------------------------


def test_ontology_exporter_fails_closed_when_governed_without_scope(monkeypatch):
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    driver = _RecordingDriver()
    exporter = OntologyExporter(neo4j_driver=driver)
    with pytest.raises(TenantScopeError):
        exporter.materialize_from_graph()
    assert driver.session_obj.calls == []


# ---------------------------------------------------------------------------
# 3. kg_expansion fail-closed & predicate checks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_kg_expansion_fails_closed_in_governed_mode_and_scopes_doctrine_subgraph(monkeypatch):
    from rag import kg_expansion

    driver = _RecordingDriver()
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    TenantContext.clear()

    # Missing scope -> fail closed without touching Neo4j
    assert (
        await kg_expansion.expand_query_via_kg(
            "What is karma?", driver, allow_dynamic_concepts=False
        )
        == []
    )
    assert await kg_expansion.expand_query_with_ontology("What is karma?", driver) == []
    assert kg_expansion.fetch_doctrine_subgraph(["Karma"], driver) == ""
    assert driver.session_obj.calls == []

    # Explicit scope -> passes strict predicates on seed, path nodes, and edges
    await kg_expansion.expand_query_via_kg(
        "What is karma?",
        driver,
        max_hops=2,
        allow_dynamic_concepts=False,
        tenant_id="t1",
        corpus_id="c1",
    )
    cypher, params = driver.session_obj.calls[0]
    assert params["tenant_id"] == "t1" and params["corpus_id"] == "c1"
    assert "ALL(node IN nodes(path)" in cypher
    assert "ALL(rel IN relationships(path)" in cypher
    assert "rights_status = 'licensed'" in cypher
    assert "review_status = 'approved'" in cypher
    assert "IS NULL" not in cypher

    driver.session_obj.calls.clear()
    kg_expansion.fetch_doctrine_subgraph(["Karma"], driver, tenant_id="t1", corpus_id="c1")
    doc_cypher, doc_params = driver.session_obj.calls[0]
    assert doc_params["tenant_id"] == "t1" and doc_params["corpus_id"] == "c1"
    for alias in ("c", "r", "m"):
        assert f"{alias}.tenant_id = $tenant_id" in doc_cypher
        assert f"{alias}.corpus_id = $corpus_id" in doc_cypher
        assert f"{alias}.rights_status = 'licensed'" in doc_cypher
        assert f"{alias}.review_status = 'approved'" in doc_cypher


# ---------------------------------------------------------------------------
# 4. OntologyAwareRetriever, GraphRAGFusion, MemgraphCommunityService
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ontology_rag_fails_closed_and_scopes_queries(monkeypatch):
    from services.ontology_rag import OntologyAwareRetriever

    driver = _RecordingDriver()
    embeddings = SimpleNamespace(encode_single_async=lambda _q: asyncio.sleep(0, result=[0.1] * 4))
    qdrant = SimpleNamespace(search=lambda *_a, **_kw: [])
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    TenantContext.clear()

    retriever = OntologyAwareRetriever(driver, embeddings, qdrant)
    res = await retriever.retrieve_with_ontology_expansion("breath awareness")
    assert res["concepts_used"] == []
    assert driver.session_obj.calls == []

    scoped = OntologyAwareRetriever(driver, embeddings, qdrant, tenant_id="t1", corpus_id="c1")
    await scoped._find_concepts_by_text("breath awareness")
    await scoped._get_related_concepts("neo4j://entity/breath")
    assert len(driver.session_obj.calls) == 2
    for cypher, params in driver.session_obj.calls:
        assert params["tenant_id"] == "t1" and params["corpus_id"] == "c1"
        assert "rights_status = 'licensed'" in cypher
        assert "review_status = 'approved'" in cypher


@pytest.mark.asyncio
async def test_graphrag_fusion_wire_example_fails_closed_and_scopes(monkeypatch):
    from services import graphrag_fusion

    driver = _RecordingDriver()
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    monkeypatch.setattr(
        "app.dependencies.get_container", lambda: SimpleNamespace(neo4j_driver=driver)
    )
    TenantContext.clear()

    unscoped = await graphrag_fusion.wire_example()
    assert await unscoped._graph(["https://askmukthiguru.org/ontology/karma"], 2) == []
    assert driver.session_obj.calls == []

    scoped = await graphrag_fusion.wire_example(tenant_id="t1", corpus_id="c1")
    await scoped._graph(["https://askmukthiguru.org/ontology/karma"], 2)
    cypher, params = driver.session_obj.calls[0]
    assert params["tenant_id"] == "t1" and params["corpus_id"] == "c1"
    assert "ALL(node IN nodes(path)" in cypher
    assert "ALL(rel IN relationships(path)" in cypher
    assert "rights_status = 'licensed'" in cypher
    assert "review_status = 'approved'" in cypher


def test_memgraph_community_service_fails_closed_and_scopes(monkeypatch):
    from services.memgraph_community_service import MemgraphCommunityService

    driver = _RecordingDriver()
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    TenantContext.clear()

    svc = MemgraphCommunityService(driver)
    assert svc.compute_and_store_communities() == []
    assert svc.retrieve_community_summaries(["Karma"]) == []
    assert driver.session_obj.calls == []

    svc.retrieve_community_summaries(["Karma"], tenant_id="t1", corpus_id="c1")
    cypher, params = driver.session_obj.calls[0]
    assert params["tenant_id"] == "t1" and params["corpus_id"] == "c1"
    assert "n.tenant_id = $tenant_id" in cypher
    assert "c.tenant_id = $tenant_id" in cypher
    assert "n.rights_status = 'licensed'" in cypher
    assert "c.rights_status = 'licensed'" in cypher


# ---------------------------------------------------------------------------
# 5. atomic_graphrag, retrieval, tools, cross_teacher_reasoning, federated, fts, kg_algorithms
# ---------------------------------------------------------------------------


def test_atomic_graphrag_fails_closed_and_carries_corpus_rights_review(monkeypatch):
    from rag.nodes.atomic_graphrag import (
        ATOMIC_GRAPHRAG_CYPHER,
        ATOMIC_VECTOR_GRAPHRAG_CYPHER,
        execute_atomic_graphrag,
    )

    driver = _RecordingDriver()
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    TenantContext.clear()

    res = execute_atomic_graphrag(driver, ["Karma"])
    assert res["retrieved_seeds_count"] == 0
    assert "Missing explicit" in res["error"]
    assert driver.session_obj.calls == []

    for cypher in (ATOMIC_GRAPHRAG_CYPHER, ATOMIC_VECTOR_GRAPHRAG_CYPHER):
        for alias in ("seed", "r1", "n1", "r2", "n2"):
            assert f"{alias}.corpus_id = $corpus_id" in cypher
            assert f"{alias}.rights_status = 'licensed'" in cypher
            assert f"{alias}.review_status = 'approved'" in cypher


@pytest.mark.asyncio
async def test_retrieval_cypher_paths_and_guided_tour_fail_closed(monkeypatch):
    from rag.nodes import retrieval

    c2 = retrieval.build_tenant_isolated_2hop_cypher()
    for alias in ("c1", "r1", "c2", "r2", "c3"):
        assert f"{alias}.corpus_id = $corpus_id" in c2
        assert f"{alias}.rights_status = 'licensed'" in c2
        assert f"{alias}.review_status = 'approved'" in c2

    driver = _RecordingDriver()
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    monkeypatch.setattr(settings, "neo4j_uri", "bolt://mock:7687", raising=False)
    monkeypatch.setattr(
        "app.dependencies.get_container", lambda: SimpleNamespace(neo4j_driver=driver)
    )
    TenantContext.clear()

    assert await retrieval.query_neo4j_guided_tour("meditation") == []
    assert driver.session_obj.calls == []

    await retrieval.query_neo4j_guided_tour(
        "meditation", scope=CorpusScope(tenant_id="t1", corpus_id="c1")
    )
    cypher, params = driver.session_obj.calls[0]
    assert params["tenant_id"] == "t1" and params["corpus_id"] == "c1"
    for alias in ("t", "r", "s"):
        assert f"{alias}.tenant_id = $tenant_id" in cypher
        assert f"{alias}.corpus_id = $corpus_id" in cypher
        assert f"{alias}.rights_status = 'licensed'" in cypher
        assert f"{alias}.review_status = 'approved'" in cypher


@pytest.mark.asyncio
async def test_tools_fail_closed_and_scope_nodes_and_edges(monkeypatch):
    from rag.nodes.tools import get_adjacent_concepts, get_concept_details

    driver = _RecordingDriver()
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    monkeypatch.setattr(
        "app.dependencies.get_container", lambda: SimpleNamespace(neo4j_driver=driver)
    )
    TenantContext.clear()

    res_details = await get_concept_details("Karma", {"question": "Karma"})
    res_adj = await get_adjacent_concepts("Karma", {"question": "Karma"})
    assert res_details["node_data"] is None
    assert res_adj["adjacent_concepts"] == []
    assert driver.session_obj.calls == []

    await get_concept_details("Karma", {"tenant_id": "t1", "corpus_id": "c1"})
    await get_adjacent_concepts("Karma", {"tenant_id": "t1", "corpus_id": "c1"})
    assert len(driver.session_obj.calls) == 2
    d_cypher, d_params = driver.session_obj.calls[0]
    assert d_params["tenant_id"] == "t1" and d_params["corpus_id"] == "c1"
    for alias in ("n", "r", "child", "p", "parent"):
        assert f"{alias}.tenant_id = $tenant_id" in d_cypher
        assert f"{alias}.rights_status = 'licensed'" in d_cypher
        assert f"{alias}.review_status = 'approved'" in d_cypher


@pytest.mark.asyncio
async def test_cross_teacher_reasoning_fails_closed_and_scopes_cache(monkeypatch):
    import sys

    from rag.nodes.cross_teacher_reasoning import cross_teacher_reasoning

    mod = sys.modules["rag.nodes.cross_teacher_reasoning"]
    mod._neo4j_query_cache.clear()
    driver = _RecordingDriver(
        rows=[
            {
                "teacher1": "Sri Preethaji",
                "teacher2": "Sri Krishnaji",
                "concept": "Karma",
                "description": "Cause and effect.",
            }
        ]
    )
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    monkeypatch.setattr(settings, "neo4j_uri", "bolt://mock:7687", raising=False)
    monkeypatch.setattr(mod, "_get_driver", lambda: driver)
    TenantContext.clear()

    unscoped = await cross_teacher_reasoning(
        {"question": "How do Sri Preethaji and Sri Krishnaji view Karma?"}
    )
    assert "relevant_docs" not in unscoped
    assert driver.session_obj.calls == []

    await cross_teacher_reasoning(
        {
            "question": "How do Sri Preethaji and Sri Krishnaji view Karma?",
            "tenant_id": "tenant_a",
            "corpus_id": "corpus_a",
        }
    )
    await cross_teacher_reasoning(
        {
            "question": "How do Sri Preethaji and Sri Krishnaji view Karma?",
            "tenant_id": "tenant_b",
            "corpus_id": "corpus_b",
        }
    )
    # Different tenants must NOT hit each other's cache
    assert len(driver.session_obj.calls) == 2
    cypher_a, params_a = driver.session_obj.calls[0]
    assert params_a["tenant_id"] == "tenant_a" and params_a["corpus_id"] == "corpus_a"
    for alias in ("t1", "r1", "c", "r2", "t2"):
        assert f"{alias}.tenant_id = $tenant_id" in cypher_a
        assert f"{alias}.corpus_id = $corpus_id" in cypher_a
        assert f"{alias}.rights_status = 'licensed'" in cypher_a


@pytest.mark.asyncio
async def test_federated_engine_semantic_router_and_kg_algorithms_fail_closed_and_scope(
    monkeypatch,
):
    from rag.retrieval.federated_engine import FederatedRetrievalEngine
    from services.kg_algorithms import run_louvain, run_pagerank
    from services.semantic_router_fallback import neo4j_fulltext_search

    driver = _RecordingDriver()
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    monkeypatch.setattr(settings, "neo4j_uri", "bolt://mock:7687", raising=False)
    monkeypatch.setattr(
        "app.dependencies.get_container", lambda: SimpleNamespace(neo4j_driver=driver)
    )
    monkeypatch.setattr("services.kg_algorithms._ALGO_BACKEND", "mage")
    TenantContext.clear()

    engine = FederatedRetrievalEngine(memgraph_driver=driver)
    assert await engine.query_memgraph_graph("karma") == []
    assert await neo4j_fulltext_search("karma") == []
    assert await run_louvain(driver) == []
    assert await run_pagerank(driver) == []
    assert driver.session_obj.calls == []

    await engine.query_memgraph_graph("karma", tenant_id="t1", corpus_id="c1")
    fed_cypher, fed_params = driver.session_obj.calls[0]
    assert fed_params["tenant_id"] == "t1" and fed_params["corpus_id"] == "c1"
    for alias in ("c", "r", "t"):
        assert f"{alias}.tenant_id = $tenant_id" in fed_cypher
        assert f"{alias}.rights_status = 'licensed'" in fed_cypher
        assert f"{alias}.review_status = 'approved'" in fed_cypher

    driver.session_obj.calls.clear()
    await neo4j_fulltext_search("karma", tenant_id="t1", corpus_id="c1")
    fts_cypher, fts_params = driver.session_obj.calls[0]
    assert fts_params["tenant_id"] == "t1" and fts_params["corpus_id"] == "c1"
    assert "node.tenant_id = $tenant_id" in fts_cypher
    assert "node.rights_status = 'licensed'" in fts_cypher
    assert "node.review_status = 'approved'" in fts_cypher

    driver.session_obj.calls.clear()
    await run_louvain(driver, tenant_id="t1", corpus_id="c1")
    await run_pagerank(driver, tenant_id="t1", corpus_id="c1")
    assert len(driver.session_obj.calls) == 2
    for alg_cypher, alg_params in driver.session_obj.calls:
        assert alg_params["tenant_id"] == "t1" and alg_params["corpus_id"] == "c1"
        assert "node.tenant_id = $tenant_id" in alg_cypher
        assert "node.rights_status = 'licensed'" in alg_cypher
        assert "node.review_status = 'approved'" in alg_cypher

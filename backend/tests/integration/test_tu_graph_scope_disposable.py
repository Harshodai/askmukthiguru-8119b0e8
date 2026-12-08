"""Adversarial TeachingUnit query isolation on a private disposable Memgraph."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from neo4j import GraphDatabase

pytestmark = pytest.mark.skipif(
    os.environ.get("TU_GRAPH_DISPOSABLE") != "1", reason="Requires private disposable Memgraph"
)


@pytest.fixture(scope="module")
def graph():
    with GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=5) as driver:
        with driver.session() as session:
            session.run("""
                CREATE (s:TUTeachingUnit {span_id:'seed', tenant_id:'a', corpus_id:'one', rights_status:'licensed'}),
                       (good:TUTeachingUnit {span_id:'good', tenant_id:'a', corpus_id:'one', rights_status:'licensed'}),
                       (foreign:TUTeachingUnit {span_id:'foreign', tenant_id:'b', corpus_id:'one', rights_status:'licensed'}),
                       (other:TUTeachingUnit {span_id:'other', tenant_id:'a', corpus_id:'two', rights_status:'licensed'}),
                       (missing:TUTeachingUnit {span_id:'missing', rights_status:'licensed'}),
                       (unlicensed:TUTeachingUnit {span_id:'unlicensed', tenant_id:'a', corpus_id:'one', rights_status:'revoked'}),
                       (through:TUTeachingUnit {span_id:'through', tenant_id:'a', corpus_id:'one', rights_status:'licensed'}),
                       (edge_bad:TUTeachingUnit {span_id:'edge_bad', tenant_id:'a', corpus_id:'one', rights_status:'licensed'}),
                       (edge_missing:TUTeachingUnit {span_id:'edge_missing', tenant_id:'a', corpus_id:'one', rights_status:'licensed'}),
                       (edge_revoked:TUTeachingUnit {span_id:'edge_revoked', tenant_id:'a', corpus_id:'one', rights_status:'licensed'}),
                       (seed_revoked:TUTeachingUnit {span_id:'seed_revoked', tenant_id:'a', corpus_id:'one', rights_status:'revoked'}),
                       (seed_foreign:TUTeachingUnit {span_id:'seed_foreign', tenant_id:'b', corpus_id:'one', rights_status:'licensed'}),
                       (seed_other:TUTeachingUnit {span_id:'seed_other', tenant_id:'a', corpus_id:'two', rights_status:'licensed'}),
                       (seed_missing:TUTeachingUnit {span_id:'seed_missing', rights_status:'licensed'}),
                       (target:TUTeachingUnit {span_id:'target', tenant_id:'a', corpus_id:'one', rights_status:'licensed'}),
                       (bad:TUConcept {tenant_id:'b', corpus_id:'one', rights_status:'licensed'}),
                       (s)-[:TU_CONTINUES {tenant_id:'a', corpus_id:'one', rights_status:'licensed'}]->(good),
                       (s)-[:TU_CONTINUES {tenant_id:'a', corpus_id:'one', rights_status:'licensed'}]->(foreign),
                       (s)-[:TU_CONTINUES {tenant_id:'a', corpus_id:'one', rights_status:'licensed'}]->(other),
                       (s)-[:TU_CONTINUES {tenant_id:'a', corpus_id:'one', rights_status:'licensed'}]->(missing),
                       (s)-[:TU_CONTINUES {tenant_id:'a', corpus_id:'one', rights_status:'licensed'}]->(unlicensed),
                       (s)-[:TU_CONTINUES {tenant_id:'b', corpus_id:'one', rights_status:'licensed'}]->(edge_bad),
                       (s)-[:TU_CONTINUES]->(edge_missing),
                       (s)-[:TU_CONTINUES {tenant_id:'a', corpus_id:'one', rights_status:'revoked'}]->(edge_revoked),
                       (seed_revoked)-[:TU_CONTINUES {tenant_id:'a', corpus_id:'one', rights_status:'licensed'}]->(target),
                       (seed_foreign)-[:TU_CONTINUES {tenant_id:'a', corpus_id:'one', rights_status:'licensed'}]->(target),
                       (seed_other)-[:TU_CONTINUES {tenant_id:'a', corpus_id:'one', rights_status:'licensed'}]->(target),
                       (seed_missing)-[:TU_CONTINUES {tenant_id:'a', corpus_id:'one', rights_status:'licensed'}]->(target),
                       (s)-[:TU_HAS_CONCEPT {tenant_id:'a', corpus_id:'one', rights_status:'licensed'}]->(bad),
                       (bad)-[:TU_HAS_CONCEPT {tenant_id:'a', corpus_id:'one', rights_status:'licensed'}]->(through)
            """).consume()
        yield driver


@pytest.mark.parametrize("key", ["one_hop_expansion", "two_hop_expansion", "multi_seed_one_hop"])
def test_discovery_rejects_foreign_missing_and_ineligible_paths(graph, key):
    queries = json.loads(
        (
            Path(__file__).resolve().parents[2] / "config/teaching_unit_graph_queries.json"
        ).read_text()
    )["queries"]
    with graph.session() as session:
        rows = session.run(
            queries[key],
            span_id="seed",
            span_ids=["seed", "no-such-seed"],
            tenant_id="a",
            corpus_id="one",
            limit=100,
        )
        assert {row["span_id"] for row in rows} == {"good"}


@pytest.mark.parametrize("key", ["one_hop_expansion", "two_hop_expansion", "multi_seed_one_hop"])
@pytest.mark.parametrize("seed", ["seed_revoked", "seed_foreign", "seed_other", "seed_missing"])
def test_ineligible_seed_cannot_discover_licensed_target(graph, key, seed):
    queries = json.loads(
        (
            Path(__file__).resolve().parents[2] / "config/teaching_unit_graph_queries.json"
        ).read_text()
    )["queries"]
    with graph.session() as session:
        rows = session.run(
            queries[key],
            span_id=seed,
            span_ids=[seed, "no-such-seed"],
            tenant_id="a",
            corpus_id="one",
            limit=100,
        )
        assert list(rows) == []


def test_expansion_requires_scope_and_uses_scoped_policy(graph):
    from services.first_person_graph_expansion import expand_teaching_units

    with patch("app.dependencies.get_container", return_value=SimpleNamespace(neo4j_driver=graph)):
        assert expand_teaching_units(["seed"], timeout_s=10) == []
        assert expand_teaching_units(["seed"], tenant_id="a", corpus_id="one", timeout_s=10) == [
            "good"
        ]
        assert expand_teaching_units(
            ["seed"], tenant_id="a", corpus_id="one", max_hops=2, timeout_s=10
        ) == ["good"]
        assert expand_teaching_units(
            ["seed", "seed_foreign"], tenant_id="a", corpus_id="one", timeout_s=10
        ) == ["good"]
        with patch("pathlib.Path.exists", return_value=False):
            assert (
                expand_teaching_units(["seed"], tenant_id="a", corpus_id="one", timeout_s=10) == []
            )


@pytest.mark.asyncio
async def test_ontology_walk_excludes_unscoped_and_foreign_paths(graph, monkeypatch):
    from rag import kg_expansion

    with graph.session() as session:
        session.run("""
            CREATE (s:Entity {entity_id:'audit-root', tenant_id:'a', corpus_id:'one', rights_status:'licensed', review_status:'approved'}),
                   (good:Entity {entity_id:'audit-good', tenant_id:'a', corpus_id:'one', rights_status:'licensed', review_status:'approved'}),
                   (missing:Entity {entity_id:'audit-missing'}),
                   (bad:Entity {entity_id:'audit-bad', tenant_id:'b', corpus_id:'one', rights_status:'licensed', review_status:'approved'}),
                   (through:Entity {entity_id:'audit-through', tenant_id:'a', corpus_id:'one', rights_status:'licensed', review_status:'approved'}),
                   (s)-[:RELATES {tenant_id:'a', corpus_id:'one', rights_status:'licensed', review_status:'approved'}]->(good),
                   (s)-[:RELATES]->(missing),
                   (s)-[:RELATES {tenant_id:'a', corpus_id:'one', rights_status:'licensed', review_status:'approved'}]->(bad),
                   (bad)-[:RELATES {tenant_id:'a', corpus_id:'one', rights_status:'licensed', review_status:'approved'}]->(through)
        """).consume()

    async def resolve(*args, **kwargs):
        return ["audit-root"]

    monkeypatch.setattr(kg_expansion, "resolve_concepts_in_query_async", resolve)
    result = await kg_expansion.expand_query_via_kg(
        "audit", graph, tenant_id="a", corpus_id="one", max_hops=2, timeout=10
    )
    assert set(result) == {"audit-good"}


@pytest.mark.asyncio
async def test_all_graph_paths_enforce_scope_rights_review_on_real_memgraph(graph, monkeypatch):
    """Adversarial real-Memgraph isolation across every graph discovery/RAG path."""
    from app.config import settings
    from rag import kg_expansion
    from rag.corpus_scope import CorpusScope
    from rag.nodes import retrieval
    from rag.nodes.atomic_graphrag import execute_atomic_graphrag
    from rag.nodes.cross_teacher_reasoning import cross_teacher_reasoning
    from rag.nodes.tools import get_adjacent_concepts, get_concept_details
    from rag.retrieval.federated_engine import FederatedRetrievalEngine
    from services.memgraph_community_service import MemgraphCommunityService
    from services.ontology_exporter import OntologyExporter
    from services.ontology_rag import OntologyAwareRetriever

    with graph.session() as session:
        session.run("""
            CREATE
              (s:Concept:base {entity_id:'gp-seed', name:'gp-seed', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', description:'Seed'}),
              (good:Concept:base {entity_id:'gp-good', name:'gp-good', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', description:'Good'}),
              (revoked:Concept:base {entity_id:'gp-revoked', name:'gp-revoked', tenant_id:'ta', corpus_id:'c1', rights_status:'revoked', review_status:'approved', description:'Revoked'}),
              (pending:Concept:base {entity_id:'gp-pending', name:'gp-pending', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'pending', description:'Pending'}),
              (quar:Concept:base:Quarantined {entity_id:'gp-quar', name:'gp-quar', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', description:'Quarantined'}),
              (foreign:Concept:base {entity_id:'gp-foreign', name:'gp-foreign', tenant_id:'tb', corpus_id:'c1', rights_status:'licensed', review_status:'approved', description:'Foreign'}),
              (otherc:Concept:base {entity_id:'gp-otherc', name:'gp-otherc', tenant_id:'ta', corpus_id:'c2', rights_status:'licensed', review_status:'approved', description:'Other corpus'}),
              (missing:Concept:base {entity_id:'gp-missing', name:'gp-missing', description:'Missing'}),
              (edgebad_tgt:Concept:base {entity_id:'gp-edgebad', name:'gp-edgebad', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', description:'Edge bad'}),
              (edgeunrev_tgt:Concept:base {entity_id:'gp-edgeunrev', name:'gp-edgeunrev', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', description:'Edge pending'}),
              (through:Concept:base {entity_id:'gp-through', name:'gp-through', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', description:'Through'}),
              (s)-[:RELATES_TO {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', confidence:0.9, weight:1.0}]->(good),
              (s)-[:RELATES_TO {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', confidence:0.9, weight:1.0}]->(revoked),
              (s)-[:RELATES_TO {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', confidence:0.9, weight:1.0}]->(pending),
              (s)-[:RELATES_TO {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', confidence:0.9, weight:1.0}]->(quar),
              (s)-[:RELATES_TO {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', confidence:0.9, weight:1.0}]->(foreign),
              (s)-[:RELATES_TO {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', confidence:0.9, weight:1.0}]->(otherc),
              (s)-[:RELATES_TO {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', confidence:0.9, weight:1.0}]->(missing),
              (s)-[:RELATES_TO {tenant_id:'tb', corpus_id:'c1', rights_status:'licensed', review_status:'approved', confidence:0.9, weight:1.0}]->(edgebad_tgt),
              (s)-[:RELATES_TO {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'pending', confidence:0.9, weight:1.0}]->(edgeunrev_tgt),
              (foreign)-[:RELATES_TO {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved', confidence:0.9, weight:1.0}]->(through),
              (t1:Teacher {name:'Sri Preethaji', entity_id:'Sri Preethaji', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}),
              (t2:Teacher {name:'Sri Krishnaji', entity_id:'Sri Krishnaji', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}),
              (t2_bad:Teacher {name:'Sri Krishnaji', entity_id:'Sri Krishnaji-bad', tenant_id:'tb', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}),
              (c_good:Concept {name:'gp-shared', entity_id:'gp-shared', description:'Shared good', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}),
              (c_revoked:Concept {name:'gp-shared-rev', entity_id:'gp-shared-rev', description:'Shared revoked', tenant_id:'ta', corpus_id:'c1', rights_status:'revoked', review_status:'approved'}),
              (t1)-[:EXPOUNDS {reviewed:true, review_status:'approved', confidence:0.9, tenant_id:'ta', corpus_id:'c1', rights_status:'licensed'}]->(c_good),
              (t2)-[:EXPOUNDS {reviewed:true, review_status:'approved', confidence:0.9, tenant_id:'ta', corpus_id:'c1', rights_status:'licensed'}]->(c_good),
              (t1)-[:EXPOUNDS {reviewed:true, review_status:'approved', confidence:0.9, tenant_id:'ta', corpus_id:'c1', rights_status:'licensed'}]->(c_revoked),
              (t2)-[:EXPOUNDS {reviewed:true, review_status:'approved', confidence:0.9, tenant_id:'ta', corpus_id:'c1', rights_status:'licensed'}]->(c_revoked),
              (t1)-[:EXPOUNDS {reviewed:true, review_status:'approved', confidence:0.9, tenant_id:'ta', corpus_id:'c1', rights_status:'licensed'}]->(c_good),
              (t2_bad)-[:EXPOUNDS {reviewed:true, review_status:'approved', confidence:0.9, tenant_id:'tb', corpus_id:'c1', rights_status:'licensed'}]->(c_good),
              (teach_good:Teaching {id:'t-good', content:'gp-seed good teaching', source:'s1', domain_rights_status:'licensed', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}),
              (teach_rev:Teaching {id:'t-rev', content:'gp-seed revoked teaching', source:'s2', domain_rights_status:'revoked', tenant_id:'ta', corpus_id:'c1', rights_status:'revoked', review_status:'approved'}),
              (s)-[:RELATES_TO {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}]->(teach_good),
              (s)-[:RELATES_TO {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}]->(teach_rev),
              (comm_a:Community {community_id:901, title:'A Comm', summary:'S', keywords:['gp-seed'], central_entities:['gp-seed'], member_count:2, tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}),
              (comm_b:Community {community_id:901, title:'B Comm', summary:'S', keywords:['gp-seed'], central_entities:['gp-seed'], member_count:2, tenant_id:'tb', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}),
              (tour_a:Tour {name:'meditation journey', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved'})-[:HAS_STEP {tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}]->(step_a:Step {step_number:1, title:'Step A', description:'A', tenant_id:'ta', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}),
              (tour_b:Tour {name:'meditation journey', tenant_id:'tb', corpus_id:'c1', rights_status:'licensed', review_status:'approved'})-[:HAS_STEP {tenant_id:'tb', corpus_id:'c1', rights_status:'licensed', review_status:'approved'}]->(step_b:Step {step_number:2, title:'Step B', description:'B', tenant_id:'tb', corpus_id:'c1', rights_status:'licensed', review_status:'approved'})
        """).consume()
        session.run("MATCH (n:Concept {entity_id:'gp-seed'}) SET n.community_id = 901").consume()

    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    monkeypatch.setattr(settings, "neo4j_uri", "bolt://memgraph:7687", raising=False)
    monkeypatch.setattr(
        "app.dependencies.get_container", lambda: SimpleNamespace(neo4j_driver=graph)
    )
    monkeypatch.setattr("app.dependencies._container", SimpleNamespace(neo4j_driver=graph))

    # 1. kg_expansion (1-hop & 2-hop & fetch_doctrine_subgraph)
    async def resolve_gp(*_a, **_kw):
        return ["gp-seed"]

    monkeypatch.setattr(kg_expansion, "resolve_concepts_in_query_async", resolve_gp)
    assert set(
        await kg_expansion.expand_query_via_kg(
            "gp-seed", graph, tenant_id="ta", corpus_id="c1", max_hops=1, timeout=10
        )
    ) == {"gp-good"}
    assert set(
        await kg_expansion.expand_query_via_kg(
            "gp-seed", graph, tenant_id="ta", corpus_id="c1", max_hops=2, timeout=10
        )
    ) == {"gp-good"}
    doc_text = kg_expansion.fetch_doctrine_subgraph(
        ["gp-seed"], graph, tenant_id="ta", corpus_id="c1"
    )
    assert "gp-good" in doc_text
    for leaked in (
        "gp-revoked",
        "gp-pending",
        "gp-quar",
        "gp-foreign",
        "gp-otherc",
        "gp-missing",
        "gp-edgebad",
        "gp-edgeunrev",
        "gp-through",
    ):
        assert leaked not in doc_text

    # 2. OntologyExporter
    concepts, rels = OntologyExporter(
        graph, tenant_id="ta", corpus_id="c1"
    ).materialize_from_graph()
    concept_labels = {c.label for c in concepts}
    assert "gp-good" in concept_labels and "gp-seed" in concept_labels
    for leaked in ("gp-revoked", "gp-pending", "gp-quar", "gp-foreign", "gp-otherc", "gp-missing"):
        assert leaked not in concept_labels
    for rel in rels:
        assert "gp-edgebad" not in rel.object_uri and "gp-edgeunrev" not in rel.object_uri

    # 3. OntologyAwareRetriever
    retriever = OntologyAwareRetriever(
        graph,
        SimpleNamespace(encode_single_async=lambda _q: None),
        SimpleNamespace(search=lambda *_a, **_kw: []),
        tenant_id="ta",
        corpus_id="c1",
    )
    related = await retriever._get_related_concepts("neo4j://entity/gp-seed")
    assert {c.label for c, _rel, _conf in related} == {"gp-good"}

    # 4. MemgraphCommunityService
    comms = MemgraphCommunityService(graph).retrieve_community_summaries(
        ["gp-seed"], tenant_id="ta", corpus_id="c1"
    )
    assert [c["title"] for c in comms] == ["A Comm"]

    # 5. atomic_graphrag
    atomic = execute_atomic_graphrag(graph, ["gp-seed"], tenant_id="ta", corpus_id="c1")
    assert atomic["retrieved_seeds_count"] == 1
    assert [e["target_name"] for e in atomic["subgraphs"][0]["hop1_edges"]] == ["gp-good"]

    # 6. tools
    details = await get_concept_details("gp-seed", {"tenant_id": "ta", "corpus_id": "c1"})
    # The only in-scope children are gp-good and the licensed Teaching t-good (no entity_id);
    # every revoked, pending, quarantined, foreign or unscoped neighbour is absent.
    assert sorted((a["entity_id"] or "") for a in details["adjacent_concepts"]) == ["", "gp-good"]
    adj = await get_adjacent_concepts("gp-seed", {"tenant_id": "ta", "corpus_id": "c1"})
    assert {a["entity_id"] for a in adj["adjacent_concepts"]} == {"gp-good"}

    # 7. retrieval.query_neo4j_subgraph & query_neo4j_guided_tour
    monkeypatch.setattr("ingest.pipeline.extract_doctrine_tags", lambda _q: ["gp-seed"])
    sub_ctx = await retrieval.query_neo4j_subgraph(
        "gp-seed", scope=CorpusScope(tenant_id="ta", corpus_id="c1")
    )
    assert "gp-good" in sub_ctx
    for leaked in ("gp-revoked", "gp-pending", "gp-foreign", "gp-otherc", "gp-edgebad"):
        assert leaked not in sub_ctx
    tour = await retrieval.query_neo4j_guided_tour(
        "meditation", scope=CorpusScope(tenant_id="ta", corpus_id="c1")
    )
    assert [s["title"] for s in tour] == ["Step 1: Step A"]

    # 8. cross_teacher_reasoning
    import sys

    sys.modules["rag.nodes.cross_teacher_reasoning"]._driver = None
    sys.modules["rag.nodes.cross_teacher_reasoning"]._neo4j_query_cache.clear()
    ct_res = await cross_teacher_reasoning(
        {
            "question": "Compare Sri Preethaji and Sri Krishnaji",
            "tenant_id": "ta",
            "corpus_id": "c1",
        }
    )
    assert "gp-shared" in ct_res["relevant_docs"][0]["content"]
    assert "gp-shared-rev" not in ct_res["relevant_docs"][0]["content"]

    # 9. FederatedRetrievalEngine
    fed = await FederatedRetrievalEngine(memgraph_driver=graph).query_memgraph_graph(
        "gp-seed", tenant_id="ta", corpus_id="c1"
    )
    assert [row["id"] for row in fed] == ["t-good"]

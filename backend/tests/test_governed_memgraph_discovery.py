"""Integration checks for the Memgraph evidence adapter on an isolated fixture."""

import os

import pytest
from neo4j import GraphDatabase

from services.evidence_adapters.memgraph_adapter import MemgraphEvidenceAdapter


def test_explicit_tenant_required():
    with pytest.raises(ValueError, match="explicit tenant"):
        MemgraphEvidenceAdapter(None, tenant_id=" ")


@pytest.fixture
def graph():
    port = os.environ.get("GOVERNED_MEMGRAPH_TEST_PORT")
    if not port:
        pytest.skip("Set GOVERNED_MEMGRAPH_TEST_PORT to a disposable Memgraph port")

    with GraphDatabase.driver(f"bolt://127.0.0.1:{int(port)}", connection_timeout=3) as driver:
        with driver.session() as session:
            assert session.run("MATCH (n) RETURN count(n)").single()[0] == 0
            node = {
                "tenant_id": "alpha",
                "source_id": "registered-source",
                "source_version": "3",
                "source_hash": "a" * 64,
                "rights_status": "licensed",
                "review_status": "approved",
                "release_status": "active",
            }
            edge = {**node, "provenance_kind": "owner_review"}
            session.run(
                """
                CREATE (s:Concept {name: 'Reflection'}), (n:Concept {name: 'Attention'}),
                       (a:TUTeachingUnit {evidence_id: 'a', guru_id: 'teacher-a', text: 'Private'}),
                       (b:TUTeachingUnit {evidence_id: 'b', guru_id: 'teacher-b'}),
                       (s)-[r1:TU_HAS_CONCEPT]->(a)-[r2:TU_CONTINUES]->(b),
                       (s)-[r3:RELATED_TO]->(n)
                SET s += $node, n += $node, a += $node, b += $node,
                    r1 += $edge, r2 += $edge, r3 += $edge
                """,
                node=node,
                edge=edge,
            ).consume()

            invalid = {
                "tenant_id": [None, "beta"],
                "source_id": [" "],
                "source_version": [None],
                "source_hash": [None],
                "review_status": ["draft"],
                "rights_status": ["withdrawn"],
                "release_status": ["superseded", "withdrawn"],
            }
            for index, (property_name, values) in enumerate(invalid.items()):
                for variant, value in enumerate(values):
                    case = f"{index}-{variant}"
                    bad_node = {**node, property_name: value}
                    bad_edge = {**edge, property_name: value}
                    session.run(
                        """
                        MATCH (s:Concept {name: 'Reflection'}), (a:TUTeachingUnit {evidence_id: 'a'})
                        CREATE (s)-[r1:TU_HAS_CONCEPT]->(x:TUTeachingUnit {evidence_id: $node_case}),
                               (s)-[r2:TU_HAS_CONCEPT]->(y:TUTeachingUnit {evidence_id: $edge_case}),
                               (s)-[r3:RELATED_TO]->(z:Concept {name: $neighborhood_case}),
                               (a)-[r4:TU_HAS_CONCEPT]->(mid:Concept {name: $intermediate_case})
                                  -[r5:TU_HAS_CONCEPT]->(w:TUTeachingUnit {evidence_id: $path_case})
                        SET x += $bad_node, y += $node, z += $node, mid += $bad_node, w += $node,
                            r1 += $edge, r2 += $bad_edge, r3 += $bad_edge,
                            r4 += $edge, r5 += $edge
                        """,
                        node=node,
                        edge=edge,
                        bad_node=bad_node,
                        bad_edge=bad_edge,
                        node_case=f"node-{case}",
                        edge_case=f"edge-{case}",
                        neighborhood_case=f"neighborhood-{case}",
                        intermediate_case=f"intermediate-{case}",
                        path_case=f"path-{case}",
                    ).consume()
        yield driver


def test_governed_paths_and_concept_relationships(graph):
    adapter = MemgraphEvidenceAdapter(graph, tenant_id="alpha")
    first, second = adapter.discover_by_concepts(["Reflection"], raise_on_error=True)
    assert [first.evidence_id, second.evidence_id] == ["a", "b"]
    assert first.text == ""
    assert first.retrieval_score is None
    (path,) = second.provenance["paths"]
    assert [rel["type"] for rel in path["relationships"]] == ["TU_HAS_CONCEPT", "TU_CONTINUES"]
    assert path["relationships"][1] == {
        "type": "TU_CONTINUES",
        "source_id": "registered-source",
        "source_version": "3",
        "source_hash": "a" * 64,
        "provenance_kind": "owner_review",
        "review_ref": None,
    }
    assert [
        p.evidence_id for p in adapter.discover_by_concepts(["Reflection"], teacher_id="teacher-b")
    ] == ["b"]
    assert [
        p.evidence_id for p in adapter.expand_from_evidence_ids(["a"], raise_on_error=True)
    ] == ["b"]

    (edge,) = adapter.get_concept_neighborhood(["Reflection"], raise_on_error=True)
    assert edge["target_concept"] == "Attention"
    assert edge["relationship"] == "RELATED_TO"
    assert edge["confidence"] is None
    assert edge["source_id"] == "registered-source"

    other_tenant = MemgraphEvidenceAdapter(graph, tenant_id="beta")
    assert not other_tenant.discover_by_concepts(["Reflection"], raise_on_error=True)
    assert not other_tenant.expand_from_evidence_ids(["a"], raise_on_error=True)
    assert not other_tenant.get_concept_neighborhood(["Reflection"], raise_on_error=True)

    with graph.session() as session:
        session.run(
            """
            MATCH (a:TUTeachingUnit {evidence_id: 'a'})-[r:TU_CONTINUES]->()
            SET r.release_status = 'withdrawn'
            """
        ).consume()
    assert [
        pointer.evidence_id
        for pointer in adapter.discover_by_concepts(["Reflection"], raise_on_error=True)
    ] == ["a"]
    assert not adapter.expand_from_evidence_ids(["a"], raise_on_error=True)

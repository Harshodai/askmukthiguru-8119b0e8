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

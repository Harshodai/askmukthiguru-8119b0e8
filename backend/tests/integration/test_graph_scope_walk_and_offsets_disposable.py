"""Lane 8c: generic-graph multi-hop scope walk + TU offset parity on disposable Memgraph.

Synthetic: a tiny hand-built graph (not real corpus data). Proves, against a real
Memgraph, that (1) kg_expansion's 2-hop walk stops at a cross-tenant, cross-corpus,
withdrawn, unreviewed or edge-bad INTERMEDIATE node (the endpoint alone is clean),
and fails closed with no scope; (2) the TeachingUnit merge query writes offsets
that equal the canonical span's start_ms/end_ms/start_char/end_char.
"""

import asyncio
import json
import os
from pathlib import Path

import pytest
from neo4j import GraphDatabase

from app.config import settings
from rag import kg_expansion
from services.tenant_context import TenantContext

pytestmark = pytest.mark.skipif(
    os.environ.get("TU_GRAPH_DISPOSABLE") != "1", reason="Requires private disposable Memgraph"
)

_OK = "tenant_id:'a', corpus_id:'one', rights_status:'licensed', review_status:'approved'"


@pytest.fixture(scope="module")
def graph():
    with GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=5) as driver:
        with driver.session() as s:
            s.run("MATCH (n) DETACH DELETE n").consume()
            # seed -> {good, x_tenant, x_corpus, withdrawn, unreviewed, quarantined} -> end_*;
            # every end_* node is itself fully in scope, so only the intermediate can stop it.
            mids = {
                "good": _OK,
                "x_tenant": "tenant_id:'b', corpus_id:'one', rights_status:'licensed', review_status:'approved'",
                "x_corpus": "tenant_id:'a', corpus_id:'two', rights_status:'licensed', review_status:'approved'",
                "withdrawn": "tenant_id:'a', corpus_id:'one', rights_status:'withdrawn', review_status:'approved'",
                "unreviewed": "tenant_id:'a', corpus_id:'one', rights_status:'licensed', review_status:'pending'",
            }
            s.run(f"CREATE (:Concept {{entity_id:'seed', {_OK}}})").consume()
            for name, props in mids.items():
                s.run(
                    f"MATCH (s:Concept {{entity_id:'seed'}}) "
                    f"CREATE (s)-[:R {{{_OK}}}]->(m:Concept {{entity_id:'mid_{name}', {props}}})"
                    f"-[:R {{{_OK}}}]->(:Concept {{entity_id:'end_{name}', {_OK}}})"
                ).consume()
            # in-scope intermediate, but the second EDGE is cross-tenant.
            s.run(
                f"MATCH (s:Concept {{entity_id:'seed'}}) CREATE (s)-[:R {{{_OK}}}]->"
                f"(m:Concept {{entity_id:'mid_edge', {_OK}}})-[:R {{tenant_id:'b', corpus_id:'one', "
                f"rights_status:'licensed', review_status:'approved'}}]->(:Concept {{entity_id:'end_edge', {_OK}}})"
            ).consume()
        yield driver


def _expand(graph, monkeypatch, **scope):
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    monkeypatch.setattr(kg_expansion, "_find_concepts_in_query", lambda q: ["seed"])

    async def _resolve(*_a, **_k):
        return ["seed"]

    monkeypatch.setattr(kg_expansion, "resolve_concepts_in_query_async", _resolve, raising=False)
    TenantContext.clear()
    return asyncio.run(
        kg_expansion.expand_query_via_kg(
            "seed", graph, max_hops=2, max_entities=20, timeout=5.0, **scope
        )
    )


def test_two_hop_walk_stops_at_bad_intermediate_nodes_and_edges(graph, monkeypatch):
    got = set(_expand(graph, monkeypatch, tenant_id="a", corpus_id="one"))
    assert {"mid_good", "end_good"} <= got
    for bad in ("x_tenant", "x_corpus", "withdrawn", "unreviewed", "edge"):
        assert f"end_{bad}" not in got, f"walk crossed bad intermediate/edge: {bad}"
    assert {
        "mid_x_tenant",
        "mid_x_corpus",
        "mid_withdrawn",
        "mid_unreviewed",
        "end_edge",
    }.isdisjoint(got)
    assert "mid_edge" in got  # in-scope node reached over an in-scope edge


def test_missing_scope_fails_closed(graph, monkeypatch):
    assert _expand(graph, monkeypatch) == []
    assert _expand(graph, monkeypatch, tenant_id="a") == []  # corpus required when governed


def test_teaching_unit_offsets_equal_canonical_span(graph):
    from scripts.ops import build_teaching_unit_graph as builder

    q = json.loads(
        (
            Path(__file__).resolve().parents[2] / "config/teaching_unit_graph_queries.json"
        ).read_text()
    )["queries"]["merge_teaching_unit"]
    canonical = {
        "start_ms": 1200,
        "end_ms": 9800,
        "start_char": 40,
        "end_char": 220,
        "word_start": 7,
        "word_end": 38,
    }
    # Qdrant payload names char range via the canonical provenance names.
    params = builder._offset_params(canonical)
    with graph.session() as s:
        s.run(
            q,
            span_id="tu1",
            parent_id="p",
            video_id="v",
            guru_id="g",
            corpus_version="c",
            rights_status="licensed",
            schema_version="tu_graph_v1",
            tenant_id="a",
            corpus_id="one",
            **params,
        ).consume()
        n = s.run("MATCH (n:TUTeachingUnit {span_id:'tu1'}) RETURN n").single()["n"]
    for k, v in canonical.items():
        assert n[k if k in n else k] == v, k
    assert (n["char_start"], n["char_end"]) == (40, 220)

"""OPEN-ENG-07 real proof: global-admin graph endpoints fail closed without a tenant claim, and
with an explicit tenant see only that tenant's subgraph, against a REAL Memgraph.

REAL: the FastAPI app and the kg.py handlers (unmodified), the Bolt driver, Memgraph and its
Cypher engine, the tenant/corpus predicates in the subgraph query.
FIXTURE-BACKED: only the authenticated identity (dependency override that returns a canned
admin dict, with or without a tenant claim) and `get_container` (returns the real Memgraph
driver; no other service is needed by these routes).
Run via run_kg_admin_tenant_memgraph_disposable.sh (private, throwaway Compose project).
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from neo4j import GraphDatabase

from app.api import kg
from app.config import settings
from app.main import app
from services.auth_service import get_current_user_from_supabase, get_optional_user, require_aal2

pytestmark = pytest.mark.skipif(
    os.environ.get("KG_ADMIN_TENANT_DISPOSABLE") != "1",
    reason="Requires the disposable Memgraph stack (run_kg_admin_tenant_memgraph_disposable.sh)",
)

CORPUS = f"kg-corpus-{uuid4().hex[:8]}"
TENANT_A, TENANT_B = f"kg-tenant-a-{uuid4().hex[:8]}", f"kg-tenant-b-{uuid4().hex[:8]}"
# entity_id contains the shared search term "awareness" so the SAME query matches both tenants.
A1, A2 = "awareness-alpha-one", "awareness-alpha-two"
B1, B2 = "awareness-beta-one", "awareness-beta-two"


@pytest.fixture()
def graph():
    with GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=5) as driver:
        with driver.session() as s:
            s.run(
                """
                CREATE (a1:Entity {entity_id:$a1, tenant_id:$ta, corpus_id:$c}),
                       (a2:Entity {entity_id:$a2, tenant_id:$ta, corpus_id:$c}),
                       (b1:Entity {entity_id:$b1, tenant_id:$tb, corpus_id:$c}),
                       (b2:Entity {entity_id:$b2, tenant_id:$tb, corpus_id:$c}),
                       (a1)-[:RELATES {corpus_id:$c}]->(a2),
                       (b1)-[:RELATES {corpus_id:$c}]->(b2),
                       (a1)-[:RELATES {corpus_id:$c}]->(b1)
                """,
                a1=A1,
                a2=A2,
                b1=B1,
                b2=B2,
                ta=TENANT_A,
                tb=TENANT_B,
                c=CORPUS,
            ).consume()
        yield driver
        with driver.session() as s:  # the Memgraph is private to this project; clean anyway
            s.run("MATCH (n) WHERE n.corpus_id = $c DETACH DELETE n", c=CORPUS).consume()


def _client(monkeypatch, driver, user: dict) -> TestClient:
    monkeypatch.setattr(settings, "multitenancy_guard_mode", "enforce")
    monkeypatch.setattr(
        kg, "get_container", lambda: SimpleNamespace(neo4j_driver=driver, guardrails=None)
    )
    for dep in (get_current_user_from_supabase, get_optional_user, require_aal2):
        app.dependency_overrides[dep] = lambda u=user: u
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_overrides():
    yield
    app.dependency_overrides.clear()
    kg._KG_SUBGRAPH_RATE_LIMITER = kg.TTLRateLimiter(ttl=60.0, max_requests=30)


def _admin(**extra) -> dict:
    return {
        "id": f"admin-{uuid4().hex[:6]}",
        "email": "admin@example.com",
        "is_superuser": True,
        "aal": "aal2",
        **extra,
    }


def _ids(resp) -> tuple[set[str], set[tuple[str, str]]]:
    body = resp.json()
    return {n["id"] for n in body["nodes"]}, {(e["source"], e["target"]) for e in body["edges"]}


def test_admin_without_tenant_claim_is_refused_everywhere(monkeypatch, graph):
    c = _client(monkeypatch, graph, _admin())
    assert c.post("/api/kg/sparql", json={"query": "MATCH (n) RETURN n LIMIT 1"}).status_code == 403
    assert c.get("/api/ontology/export").status_code == 403
    assert c.get("/api/ontology/version").status_code == 403
    # subgraph: no tenant at all, and tenant without corpus, are both refused in enforce mode
    assert c.get("/api/kg/subgraph?query=awareness").status_code == 403
    assert c.get(f"/api/kg/subgraph?query=awareness&tenant_id={TENANT_A}").status_code == 403


def test_explicit_tenant_sees_only_that_tenants_subgraph(monkeypatch, graph):
    # Global admin, no claim, tenant passed explicitly (+ corpus): scoped to that tenant.
    c = _client(monkeypatch, graph, _admin())
    nodes, edges = _ids(
        c.get(f"/api/kg/subgraph?query=awareness&tenant_id={TENANT_A}&corpus_id={CORPUS}")
    )
    assert nodes == {A1, A2} and edges == {(A1, A2)}  # no B node, no A->B cross-tenant edge
    nodes, edges = _ids(
        c.get(f"/api/kg/subgraph?query=awareness&tenant_id={TENANT_B}&corpus_id={CORPUS}")
    )
    assert nodes == {B1, B2} and edges == {(B1, B2)}


def test_tenant_claim_scopes_and_mismatched_request_is_refused(monkeypatch, graph):
    c = _client(monkeypatch, graph, _admin(app_metadata={"tenant_id": TENANT_B}))
    nodes, edges = _ids(c.get(f"/api/kg/subgraph?query=awareness&corpus_id={CORPUS}"))
    assert nodes == {B1, B2} and edges == {(B1, B2)}
    # a claim for B cannot be widened to A by the request
    assert (
        c.get(
            f"/api/kg/subgraph?query=awareness&tenant_id={TENANT_A}&corpus_id={CORPUS}"
        ).status_code
        == 403
    )
    # other corpus => nothing, even for the right tenant
    nodes, _ = _ids(c.get(f"/api/kg/subgraph?query=awareness&corpus_id=other-{CORPUS}"))
    assert nodes == set()


def test_admin_with_tenant_claim_passes_the_gate_against_real_memgraph(monkeypatch, graph):
    c = _client(monkeypatch, graph, _admin(app_metadata={"tenant_id": TENANT_A}))
    resp = c.get("/api/ontology/version")
    assert resp.status_code == 200, resp.text
    assert resp.json()["source"] == "neo4j"  # real driver answered, not the seed fallback


_ALL_B = "MATCH (n) WHERE n.entity_id STARTS WITH 'awareness-' RETURN n.entity_id AS id"


def test_tenant_claim_cannot_read_other_tenant_via_raw_cypher(monkeypatch, graph):
    # Raw Cypher cannot be tenant-scoped, so a tenant-A claim (even a global admin's) is refused.
    c = _client(monkeypatch, graph, _admin(app_metadata={"tenant_id": TENANT_A}))
    r = c.post("/api/kg/sparql", json={"query": _ALL_B})
    assert r.status_code == 403, r.text
    assert B1 not in r.text and B2 not in r.text
    # the ontology export is unscoped too, so it is operator-only in governed scope
    assert c.get("/api/ontology/export").status_code == 403


def test_platform_operator_is_allowed_and_audited(monkeypatch, graph, caplog):
    c = _client(
        monkeypatch,
        graph,
        _admin(app_metadata={"tenant_id": TENANT_A}, roles=["admin", "platform_operator"]),
    )
    with caplog.at_level("WARNING"):
        r = c.post("/api/kg/sparql", json={"query": _ALL_B})
    assert r.status_code == 200, r.text
    ids = {row["id"] for row in r.json()["rows"]}
    assert {A1, B1} <= ids  # the operator really is cross-tenant: that is why it is a separate role
    assert "kg_platform_operator_access surface=kg_sparql" in caplog.text

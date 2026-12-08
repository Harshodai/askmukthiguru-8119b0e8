"""Real builder writes on a private disposable Memgraph: per-tenant TU topics (decision 2026-12-08).

Why: the v1 builder wrote TUTopic/TUConcept nodes keyed by name only, with no tenant_id,
corpus_id or rights_status, and unscoped edges. The scoped expansion queries require all three on
every hop, so a real build expanded to nothing, and a shared name joined two tenants' units.
This test runs ``build_graph`` itself (Qdrant scroll stubbed, Memgraph real) for two tenants that
share a topic name and proves each tenant's expansion reaches only its own units.
"""

import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from neo4j import GraphDatabase

pytestmark = pytest.mark.skipif(
    os.environ.get("TU_GRAPH_DISPOSABLE") != "1", reason="Requires private disposable Memgraph"
)

_URI = "bolt://memgraph:7687"
_QUERIES = json.loads(
    (Path(__file__).resolve().parents[2] / "config/teaching_unit_graph_queries.json").read_text()
)["queries"]


def _unit(span_id: str, video_id: str, topic: str) -> dict:
    return {
        "source_span_id": span_id,
        "video_id": video_id,
        "guru_id": "preethaji",
        "topics": [topic],
        "concepts": [],
        "rights_status": "licensed",
        "start_ms": 0,
        "end_ms": 1000,
    }


def _build(builder, tenant: str, corpus: str, payloads: list[dict], tmp_path) -> None:
    client = MagicMock()
    client.get_collection.return_value = MagicMock(points_count=len(payloads))
    with (
        patch.object(builder, "_scroll_qdrant", lambda *a, **k: payloads),
        patch.object(builder, "_MANIFEST_PATH", tmp_path / f"{tenant}.json"),
        patch("qdrant_client.QdrantClient", return_value=client),
    ):
        builder.build_graph(
            tenant_id=tenant, corpus_id=corpus, memgraph_uri=_URI, qdrant_url="http://q"
        )


def _expand(driver, seed: str, tenant: str, corpus: str) -> set[str]:
    with driver.session() as session:
        rows = session.run(
            _QUERIES["two_hop_expansion"],
            span_id=seed,
            tenant_id=tenant,
            corpus_id=corpus,
            limit=50,
        )
        return {row["span_id"] for row in rows}


def test_real_build_is_per_tenant_and_expands_within_scope(tmp_path):
    from tests.test_teaching_unit_graph_builder import _import_builder

    builder = _import_builder()
    # Same span ids, video id and topic name in both tenants: only the scope tells them apart.
    shared = [_unit("s1", "vid", "stillness"), _unit("s2", "vid", "stillness")]
    _build(builder, "tenant-x", "corpus-1", shared, tmp_path)
    _build(builder, "tenant-y", "corpus-1", shared + [_unit("s3", "vid", "stillness")], tmp_path)

    with GraphDatabase.driver(_URI, connection_timeout=5) as driver:
        with driver.session() as session:
            topics = session.run(
                "MATCH (t:TUTopic {name: 'stillness'}) WHERE t.tenant_id IN ['tenant-x','tenant-y'] "
                "RETURN t.tenant_id AS tenant, t.rights_status AS rights ORDER BY tenant"
            ).data()
            unscoped_edges = session.run(
                "MATCH (a)-[r]->(b) WHERE a.tenant_id IN ['tenant-x','tenant-y'] "
                "AND (r.tenant_id IS NULL OR r.corpus_id IS NULL OR r.rights_status IS NULL "
                "OR r.tenant_id <> a.tenant_id OR b.tenant_id <> a.tenant_id) RETURN count(r) AS n"
            ).single()["n"]
        # One topic node per tenant, never one shared node joining both tenants.
        assert topics == [
            {"tenant": "tenant-x", "rights": "licensed"},
            {"tenant": "tenant-y", "rights": "licensed"},
        ]
        assert unscoped_edges == 0
        # Expansion now reaches neighbours through the topic (v1 returned nothing here).
        assert _expand(driver, "s1", "tenant-x", "corpus-1") == {"s2"}
        assert _expand(driver, "s1", "tenant-y", "corpus-1") == {"s2", "s3"}
        # Wrong corpus or tenant: nothing, not the other tenant's units.
        assert _expand(driver, "s1", "tenant-x", "corpus-2") == set()
        assert _expand(driver, "s1", "tenant-z", "corpus-1") == set()

"""Disposable real 3-store checks for /api/admin/concept-graph and scripts/ops/reconcile_stores.py."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models

from app.api import chat
from app.config import settings
from app.dependencies import get_container_async
from services.auth_service import get_current_user_from_supabase
from services.evidence_adapters.memgraph_projection import (
    PROJECTION_CONSTRAINT,
    GovernedMemgraphProjection,
)
from services.evidence_adapters.qdrant_projection import GovernedQdrantProjection
from services.evidence_governance import EvidenceGovernanceStore

RECONCILE_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "ops" / "reconcile_stores.py"


def _load_reconcile_module():
    spec = importlib.util.spec_from_file_location("reconcile_stores_disposable", RECONCILE_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.skipif(
    os.getenv("CORPUS_DISPOSABLE_EVIDENCE") != "1",
    reason="Requires the private evidence Compose project",
)
def test_admin_concept_graph_against_real_memgraph(monkeypatch):
    monkeypatch.setattr(settings, "neo4j_uri", "bolt://memgraph:7687")
    monkeypatch.setattr(settings, "admin_user_ids", "")

    with GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=5) as driver:
        with driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()
            # 1. Active oneness graph edge (must appear)
            session.run(
                """
                CREATE (c:Concept {
                    entity_id: 'oneness-c-active',
                    name: 'Oneness',
                    tenant_id: 'oneness',
                    rights_status: 'licensed',
                    review_status: 'approved',
                    release_status: 'active'
                })
                CREATE (u:TUTeachingUnit {
                    evidence_id: 'oneness-tu-active',
                    tenant_id: 'oneness',
                    rights_status: 'licensed',
                    review_status: 'approved',
                    release_status: 'active'
                })
                CREATE (c)-[:TU_HAS_CONCEPT {
                    tenant_id: 'oneness',
                    rights_status: 'licensed',
                    review_status: 'approved',
                    release_status: 'active'
                }]->(u)
                """
            ).consume()
            # 2. Foreign-tenant active edge (must NOT leak)
            session.run(
                """
                CREATE (c:Concept {
                    entity_id: 'foreign-c',
                    name: 'ForeignSecretConcept',
                    tenant_id: 'foreign-tenant',
                    rights_status: 'licensed',
                    review_status: 'approved',
                    release_status: 'active'
                })
                CREATE (u:TUTeachingUnit {
                    evidence_id: 'foreign-tu',
                    tenant_id: 'foreign-tenant',
                    rights_status: 'licensed',
                    review_status: 'approved',
                    release_status: 'active'
                })
                CREATE (c)-[:TU_HAS_CONCEPT {
                    tenant_id: 'foreign-tenant',
                    rights_status: 'licensed',
                    review_status: 'approved',
                    release_status: 'active'
                }]->(u)
                """
            ).consume()
            # 3. Withdrawn release_status node in oneness tenant (must NOT leak)
            session.run(
                """
                CREATE (c:Concept {
                    entity_id: 'withdrawn-c',
                    name: 'WithdrawnConcept',
                    tenant_id: 'oneness',
                    rights_status: 'licensed',
                    review_status: 'approved',
                    release_status: 'withdrawn'
                })
                CREATE (u:TUTeachingUnit {
                    evidence_id: 'withdrawn-tu',
                    tenant_id: 'oneness',
                    rights_status: 'licensed',
                    review_status: 'approved',
                    release_status: 'withdrawn'
                })
                CREATE (c)-[:TU_HAS_CONCEPT {
                    tenant_id: 'oneness',
                    rights_status: 'licensed',
                    review_status: 'approved',
                    release_status: 'active'
                }]->(u)
                """
            ).consume()
            # 4. Personal seeker nodes (:User, :GlobalMemory, :SeekerTurn) in oneness tenant (must NOT leak)
            session.run(
                """
                CREATE (usr:User {
                    entity_id: 'user-private',
                    name: 'PrivateUserNode',
                    tenant_id: 'oneness'
                })
                CREATE (gm:GlobalMemory {
                    entity_id: 'gm-private',
                    name: 'PrivateGlobalMemoryNode',
                    tenant_id: 'oneness'
                })
                CREATE (st:SeekerTurn {
                    entity_id: 'turn-private',
                    name: 'PrivateSeekerTurnNode',
                    tenant_id: 'oneness'
                })
                CREATE (usr)-[:HAS_MEMORY {tenant_id: 'oneness'}]->(gm)
                CREATE (st)-[:HAS_MEMORY {tenant_id: 'oneness'}]->(gm)
                WITH st
                MATCH (c:Concept {entity_id: 'oneness-c-active'})
                CREATE (st)-[:MENTIONS {tenant_id: 'oneness'}]->(c)
                """
            ).consume()

        try:
            app = FastAPI()
            app.include_router(chat.router, prefix="/api")
            app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(
                neo4j_driver=driver
            )
            app.dependency_overrides[get_current_user_from_supabase] = lambda: {
                "id": "admin-1",
                "is_superuser": True,
                "aal": "aal2",
                "tenant_id": "oneness",
            }
            client = TestClient(app)
            resp = client.get("/api/admin/concept-graph")
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["available"] is True
            assert body["tenant_id"] == "oneness"
            node_ids = {n["id"] for n in body["nodes"]}
            assert node_ids == {"oneness-c-active", "oneness-tu-active"}
            assert [
                {k: link[k] for k in ("source", "target", "type")} for link in body["links"]
            ] == [
                {
                    "source": "oneness-c-active",
                    "target": "oneness-tu-active",
                    "type": "TU_HAS_CONCEPT",
                }
            ]
            assert body["links"][0]["provenance"]["evidence_id"] == "oneness-tu-active"
            serialized = json.dumps(body)
            for forbidden in (
                "ForeignSecretConcept",
                "foreign-tu",
                "WithdrawnConcept",
                "withdrawn-tu",
                "PrivateUserNode",
                "PrivateGlobalMemoryNode",
                "PrivateSeekerTurnNode",
                "user-private",
                "gm-private",
                "turn-private",
            ):
                assert forbidden not in serialized
        finally:
            with driver.session() as session:
                session.run("MATCH (n) DETACH DELETE n").consume()


@pytest.mark.skipif(
    os.getenv("CORPUS_DISPOSABLE_EVIDENCE") != "1",
    reason="Requires the private evidence Compose project",
)
def test_reconcile_stores_real_three_stores_clean_and_drift(monkeypatch, capsys):
    mod = _load_reconcile_module()
    collection = f"governed_evidence_reconcile_{uuid4().hex[:8]}"
    tenant = f"rec-tenant-{uuid4().hex[:6]}"
    corpus = f"rec-corpus-{uuid4().hex[:6]}"
    reviewer = str(uuid4())

    def _seed_and_drain(
        db: SyncPostgrestClient,
        qdrant: QdrantClient,
        graph,
        *,
        text: str,
        suffix: str,
    ) -> tuple[str, str, str]:
        source_id = str(uuid4())
        evidence_id = str(uuid4())
        uri = f"https://example.invalid/reconcile/{suffix}/{source_id}"
        checksum = hashlib.sha256(text.encode()).hexdigest()
        release = (
            db.rpc(
                "register_evidence_source",
                {
                    "p_corpus_id": corpus,
                    "p_tenant_id": tenant,
                    "p_source_url": uri,
                    "p_source_identity": source_id,
                    "p_checksum": checksum,
                    "p_spans": [
                        {
                            "evidence_id": evidence_id,
                            "source_id": source_id,
                            "source_type": "document",
                            "canonical_uri": uri,
                            "source_version": "1",
                            "original_text": text,
                            "source_title": f"Reconcile {suffix}",
                            "content_hash": checksum,
                        }
                    ],
                },
            )
            .execute()
            .data
        )
        db.table("teacher_registry").upsert(
            {
                "tenant_id": tenant,
                "teacher_id": "preethaji",
                "display_name": "Sri Preethaji",
                "confirming_review_choice": "sri_preethaji",
                "aliases": ["preethaji"],
            },
            on_conflict="tenant_id,teacher_id",
        ).execute()
        db.table("evidence_speaker_reviews").insert(
            {
                "evidence_id": evidence_id,
                "teacher_id": "preethaji",
                "reviewer_id": reviewer,
                "evidence_ref": "fixture/speaker",
            }
        ).execute()
        db.table("evidence_graph_reviews").insert(
            {
                "evidence_id": evidence_id,
                "tenant_id": tenant,
                "reviewer_id": reviewer,
                "review_ref": "fixture/graph",
                "concept_id": "oneness",
                "concept_name": "Oneness",
                "review_status": "approved",
            }
        ).execute()
        db.rpc(
            "approve_source_release", {"p_release_id": release, "p_approved_by": reviewer}
        ).execute()
        db.table("source_releases").update(
            {"rights_status": "licensed", "rights_basis_ref": "fixture/rights"}
        ).eq("id", release).execute()
        db.rpc("activate_source_release", {"p_release_id": release}).execute()

        store = EvidenceGovernanceStore(db)
        q_writer = GovernedQdrantProjection(db, qdrant, collection, lambda _t: [1.0, 0.0, 0.0])
        m_writer = GovernedMemgraphProjection(db, graph)
        while store.dispatch_one("qdrant", q_writer.apply):
            pass
        while store.dispatch_one("memgraph", m_writer.apply):
            pass
        return str(release), source_id, evidence_id

    with (
        SyncPostgrestClient("http://editorial-integration-rest:3000") as db,
        closing(QdrantClient(url="http://qdrant:6333", timeout=5)) as qdrant,
        GraphDatabase.driver("bolt://memgraph:7687", connection_timeout=5) as graph,
    ):
        with graph.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()
            session.run(PROJECTION_CONSTRAINT).consume()
        qdrant.create_collection(
            collection,
            vectors_config={
                "passage_dense": models.VectorParams(size=3, distance=models.Distance.COSINE)
            },
        )
        try:
            _rel1, _src1, _ev1 = _seed_and_drain(
                db,
                qdrant,
                graph,
                text="Quiet attention dissolves inner division.",
                suffix="clean",
            )
            _rel2, src2, ev2 = _seed_and_drain(
                db,
                qdrant,
                graph,
                text="Stillness reveals our connection with all life.",
                suffix="withdraw-target",
            )

            argv_base = [
                "reconcile_stores.py",
                "--qdrant-url",
                "http://qdrant:6333",
                "--collection",
                collection,
                "--postgrest-url",
                "http://editorial-integration-rest:3000",
                "--memgraph-uri",
                "bolt://memgraph:7687",
                "--tenant-id",
                tenant,
                "--json",
            ]
            monkeypatch.setattr(sys, "argv", argv_base)
            capsys.readouterr()
            assert mod.main() == 0
            clean_report = json.loads(capsys.readouterr().out)
            assert clean_report["not_checked"] == []
            assert clean_report["errors"] == []
            assert clean_report["drift"] == []

            # Withdraw release 2 in Postgres WITHOUT draining outbox, plus inject stale Memgraph/Qdrant drift
            db.rpc(
                "withdraw_evidence_release",
                {"p_release_id": _rel2, "p_reason": "Disposable drift fixture withdrawal"},
            ).execute()
            stale_ev = f"stale-{uuid4().hex[:8]}"
            qdrant.upsert(
                collection_name=collection,
                points=[
                    models.PointStruct(
                        id=str(uuid4()),
                        vector={"passage_dense": [0.0, 1.0, 0.0]},
                        payload={
                            "evidence_id": stale_ev,
                            "release_id": _rel2,
                            "source_id": src2,
                            "tenant_id": tenant,
                            "domain_rights_status": "licensed",
                        },
                    )
                ],
                wait=True,
            )
            with graph.session() as session:
                session.run(
                    """
                    CREATE (u:TUTeachingUnit {
                        evidence_id: $eid,
                        release_id: $rid,
                        source_id: $sid,
                        tenant_id: $tid,
                        release_status: 'withdrawn',
                        rights_status: 'revoked'
                    })
                    """,
                    eid=f"{ev2}-stale",
                    rid=_rel2,
                    sid=src2,
                    tid=tenant,
                ).consume()

            monkeypatch.setattr(sys, "argv", argv_base)
            capsys.readouterr()
            assert mod.main() == 1
            drift_report = json.loads(capsys.readouterr().out)
            drift_text = "\n".join(drift_report["drift"])
            assert "withdrawn_release_in_qdrant:" in drift_text
            assert "withdrawn_node_in_memgraph:" in drift_text
        finally:
            with graph.session() as session:
                session.run("MATCH (n) DETACH DELETE n").consume()
            qdrant.delete_collection(collection)

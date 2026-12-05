"""Disposable tenant-scoped editorial export and withdrawal verification."""

import hashlib
import os
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from postgrest import SyncPostgrestClient

from app.api import editorial
from services.editorial.editorial_service import EditorialIntelligenceService
from services.editorial.editorial_store import SupabaseEditorialStore
from services.evidence_governance import EvidenceGovernanceStore
from services.tenant_context import TenantContext


@pytest.mark.skipif(
    os.environ.get("EDITORIAL_DISPOSABLE_POSTGREST") != "1", reason="Disposable PostgREST only"
)
def test_research_export_tenant_and_withdrawal(monkeypatch):
    client = SyncPostgrestClient("http://editorial-integration-rest:3000")
    tenant, corpus = "research-a", "research-fixture"
    actor, reviewer, eid, sid = (str(uuid4()) for _ in range(4))
    text, url = "Fixture teaching.", f"https://example.invalid/{sid}"
    release = (
        client.rpc(
            "register_evidence_source",
            {
                "p_corpus_id": corpus,
                "p_tenant_id": tenant,
                "p_source_url": url,
                "p_source_identity": sid,
                "p_checksum": "fixture-checksum",
                "p_spans": [
                    {
                        "evidence_id": eid,
                        "source_id": sid,
                        "source_type": "video",
                        "canonical_uri": url,
                        "source_version": "1",
                        "original_text": text,
                        "start_time_ms": 0,
                        "end_time_ms": 1000,
                        "content_hash": hashlib.sha256(text.encode()).hexdigest(),
                    }
                ],
            },
        )
        .execute()
        .data
    )
    client.table("evidence_speaker_reviews").insert(
        {
            "evidence_id": eid,
            "teacher_id": "preethaji",
            "reviewer_id": reviewer,
            "evidence_ref": "fixture review",
        }
    ).execute()
    client.rpc(
        "approve_source_release", {"p_release_id": release, "p_approved_by": reviewer}
    ).execute()
    client.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "fixture rights"}
    ).eq("id", release).execute()
    client.rpc("activate_source_release", {"p_release_id": release}).execute()
    governance = EvidenceGovernanceStore(client)

    def resolver(ids):
        return governance.resolve(ids, tenant_id=TenantContext.get(), corpus_id=corpus)

    service = EditorialIntelligenceService(
        search_fn=lambda *args: list(resolver([eid]).values()),
        evidence_resolver=resolver,
        store=SupabaseEditorialStore(client),
    )
    monkeypatch.setattr(editorial, "get_editorial_service", lambda _: service)
    with TenantContext.scope(tenant):
        project = service.create_project(title="Fixture", topic="Attention", author_id=actor)
        service.attach_dossier(
            project.project_id, service.generate_dossier(topic="Attention"), actor_id=actor
        )

    def http(scope):
        app = FastAPI()
        app.include_router(editorial.router)
        app.dependency_overrides[editorial._require_admin] = lambda: {
            "id": actor,
            "tenant_id": scope,
        }
        app.dependency_overrides[editorial.get_container_async] = lambda: object()
        return TestClient(app)

    endpoint = f"/api/editorial/projects/{project.project_id}/dossier/export"
    with http("research-b") as foreign:
        denied = foreign.get(endpoint)
        assert denied.status_code == 404
        assert denied.headers["cache-control"] == "private, no-store"
    with http(tenant) as authorized:
        exported = authorized.get(endpoint)
        assert exported.status_code == 200, exported.text
        assert exported.headers["cache-control"] == "private, no-store"
        assert exported.json()["evidence"][0]["evidence_id"] == eid
        assert "text" not in exported.json()["evidence"][0]
        governance.withdraw(release, "fixture withdrawal")
        denied = authorized.get(endpoint)
        assert denied.status_code == 409
        assert denied.headers["cache-control"] == "private, no-store"

"""Opt-in HTTP journey on the project's isolated internal PostgREST fixture."""

import asyncio
import os
import time
import uuid
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from postgrest import SyncPostgrestClient
from postgrest.exceptions import APIError
from qdrant_client import QdrantClient

from app import telemetry_db
from app.api import canonical_memory, memory
from app.config import settings
from app.dependencies import get_container_async
from domain.evidence_contract import CanonicalEvidenceRecord
from services.auth_service import SupabaseAuthStrategy
from services.cache.memory_adapter import InMemoryCacheAdapter
from services.canonical_memory.vector_index import CanonicalMemoryVectorIndex
from services.evidence_governance import EvidenceGovernanceStore
from services.memory_outbox import MemoryOutbox
from services.seeker.consent import comprehension_diversity_signals
from services.tenant_context import TenantContext

pytestmark = pytest.mark.skipif(
    os.getenv("SEEKER_POSTGREST_FIXTURE") != "editorial-integration",
    reason="requires the isolated synthetic consent fixture",
)


@pytest.mark.asyncio
async def test_canonical_memory_erasure_preserves_other_user_in_real_qdrant():
    collection = f"seeker_erasure_fixture_{uuid.uuid4().hex}"
    user, unrelated_user = str(uuid.uuid4()), str(uuid.uuid4())
    ids = [str(uuid.uuid4()) for _ in range(3)]
    client = QdrantClient(url="http://qdrant:6333")
    try:
        index = CanonicalMemoryVectorIndex(collection=collection, qdrant_client=client)
        index.ensure_collection()
        vector = [1.0] + [0.0] * 1023
        await index.upsert(user, ids[0], vector, "belief", tenant_id="fixture-a")
        await index.upsert(user, ids[1], vector, "belief", tenant_id="fixture-b")
        await index.upsert(unrelated_user, ids[2], vector, "belief", tenant_id="fixture-a")

        assert await index.delete_all_user(user, all_tenants=True) == 2
        assert [str(point.id) for point in client.retrieve(collection, ids)] == [ids[2]]
        assert await index.delete_all_user(user, all_tenants=True) == 0
    finally:
        client.close()


def test_feedback_http_lifecycle(monkeypatch):
    db = SyncPostgrestClient("http://editorial-integration-rest:3000")
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
    monkeypatch.setattr(settings, "seeker_comprehension_recovery_enabled", True)
    case = uuid.uuid4().hex
    tenant = "feedback-" + case
    user = {"id": "81818181-1111-4111-8111-111111111111", "tenant_id": tenant}
    other = "81818181-2222-4222-8222-222222222222"
    container = SimpleNamespace(
        supabase_client=db,
        memory_outbox=MemoryOutbox(supabase_client=db),
        redis_client=None,
        exact_cache=InMemoryCacheAdapter(),
    )
    span = CanonicalEvidenceRecord(
        evidence_id=case,
        source_id=case,
        source_type="video",
        canonical_uri=f"https://fixture.invalid/{case}",
        original_text="Fixture teaching.",
    )
    register = EvidenceGovernanceStore(db)
    release = register.register_source(
        corpus_id=settings.default_corpus_id,
        source_identity=case,
        tenant_id=tenant,
        source_checksum=case,
        spans=[span],
    )
    db.rpc(
        "approve_source_release", {"p_release_id": release, "p_approved_by": "fixture"}
    ).execute()
    db.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "fixture"}
    ).eq("id", release).execute()
    db.rpc("activate_source_release", {"p_release_id": release}).execute()

    signing_key = uuid.uuid4().hex + uuid.uuid4().hex
    monkeypatch.setattr(settings, "jwt_secret", signing_key)

    async def ordinary_user(*_args):
        return False

    monkeypatch.setattr(SupabaseAuthStrategy, "_check_admin_role", ordinary_user)

    def authorization(user_id, tenant_id):
        token = jwt.encode(
            {
                "sub": user_id,
                "email": "seeker-fixture@gmail.com",
                "aud": settings.supabase_jwt_audience,
                "iss": "http://localhost:54321/auth/v1",
                "exp": int(time.time()) + 120,
                "tenant_id": tenant_id,
            },
            signing_key,
            algorithm="HS256",
        )
        return {"Authorization": f"Bearer {token}"}

    app = FastAPI()
    app.include_router(memory.router, prefix="/api")
    app.include_router(canonical_memory.router, prefix="/api")
    app.dependency_overrides[get_container_async] = lambda: container
    http = TestClient(app)
    http.headers.update(authorization(user["id"], tenant))
    body = {"evidence_id": case, "signal": "needs_example", "incognito": False}
    endpoint = "/api/memory/comprehension-feedback"
    assert http.post(endpoint, json=body).status_code == 403
    grant = http.post("/api/memory/consent", json={"granted": True})
    assert grant.status_code == 200, grant.text
    assert http.get("/api/memory/consent").json()["granted"] is True
    assert (
        http.get(
            "/api/memory/consent", headers=authorization(user["id"], "different-tenant")
        ).json()["granted"]
        is False
    )
    receipt = grant.json()["receipt_id"]
    assert http.post(endpoint, json={**body, "incognito": True}).status_code == 403
    saved = http.post(endpoint, json=body)
    assert saved.status_code == 200, saved.text
    with TenantContext.scope(tenant):
        ctx = SimpleNamespace(user_id=user["id"])
        assert asyncio.run(comprehension_diversity_signals(ctx, container)) == [case]
        assert (
            asyncio.run(comprehension_diversity_signals(SimpleNamespace(user_id=other), container))
            == []
        )
    export = http.get("/api/memory/export")
    assert export.status_code == 200, export.text
    assert [r["evidence_id"] for r in export.json()["comprehension_signals"]] == [case]
    different_user = http.get("/api/memory/export", headers=authorization(other, tenant))
    assert different_user.status_code == 200
    assert different_user.json()["comprehension_signals"] == []
    assert http.post(endpoint, json={**body, "signal": "understood"}).status_code == 200
    with TenantContext.scope(tenant):
        assert asyncio.run(comprehension_diversity_signals(ctx, container)) == []
    revoke = http.post("/api/memory/consent", json={"granted": False})
    assert revoke.status_code == 200, revoke.text
    assert http.get("/api/memory/export").json()["comprehension_signals"] == []
    assert http.post(endpoint, json=body).status_code == 403
    with pytest.raises(APIError) as stale:
        db.table("seeker_comprehension_signals").insert(
            {
                "user_id": user["id"],
                "tenant_id": tenant,
                "consent_receipt_id": receipt,
                "concept_name": "fixture",
                "evidence_id": case,
                "signal_type": "needs_example",
                "strategy_used": "explicit_feedback",
            }
        ).execute()
    assert stale.value.code == "42501"

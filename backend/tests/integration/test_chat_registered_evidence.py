"""Real chat retrieval node, canonical citation and revocation against disposable stores."""

from __future__ import annotations

import hashlib
import json
import os
import time
from contextlib import closing
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models
from redis.asyncio import Redis

from app import dependencies, orchestrator, telemetry_db
from app.api import chat, job_routes
from app.config import settings
from app.orchestrator import _coerce_citations
from app.schemas import Citation
from app.services.job_queue import JobQueueService
from rag.nodes.citation_extractor import extract_citations
from rag.nodes.retrieval import retrieve_documents
from services.anon_quota_service import AnonQuotaService
from services.auth_service import SupabaseAuthStrategy
from services.chat_evidence import citations_current
from services.evidence_adapters.qdrant_projection import GovernedQdrantProjection
from services.evidence_governance import EvidenceGovernanceStore
from services.tenant_context import TenantContext


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("CHAT_DISPOSABLE_EVIDENCE") != "1",
    reason="Run in the private evidence Compose project",
)
async def test_chat_citation_replay_after_withdrawal(monkeypatch):
    class FixtureEmbedding:
        async def encode_single_full_async(self, query):
            return {"dense": [1, 0, 0], "sparse": {}}

    collection = "governed_evidence_chat_fixture"
    tenant, corpus = "chat-fixture", "chat-fixture"
    text = "This synthetic passage invites attention to the experience of quiet reflection."
    source_id, evidence_id = str(uuid4()), str(uuid4())
    reviewer = str(uuid4())
    uri = f"https://example.invalid/synthetic/{source_id}"
    checksum = hashlib.sha256(text.encode()).hexdigest()
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    monkeypatch.setattr(settings, "canonical_evidence_collection", collection)
    monkeypatch.setattr(settings, "default_corpus_id", corpus)

    with (
        SyncPostgrestClient("http://editorial-integration-rest:3000") as db,
        closing(QdrantClient(url="http://qdrant:6333", timeout=5)) as qdrant,
        TenantContext.scope(tenant),
    ):
        monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
        monkeypatch.setattr(
            dependencies,
            "get_container",
            lambda: SimpleNamespace(
                embedding=FixtureEmbedding(),
                qdrant_client=qdrant,
                memgraph_driver=None,
            ),
        )
        qdrant.create_collection(
            collection,
            vectors_config={
                "passage_dense": models.VectorParams(size=3, distance=models.Distance.COSINE)
            },
        )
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
                            "source_title": "Synthetic reflection",
                            "content_hash": checksum,
                            "tags": [],
                            # M4 (G13) refuses unattributed evidence at retrieval, so the fixture
                            # carries a teacher and a speaker review like real registered evidence.
                            "teacher_id": "chat_fixture_guru",
                        }
                    ],
                },
            )
            .execute()
            .data
        )
        db.rpc(
            "approve_source_release", {"p_release_id": release, "p_approved_by": reviewer}
        ).execute()
        db.table("source_releases").update(
            {
                "rights_status": "licensed",
                "rights_basis_ref": "synthetic test fixture",
            }
        ).eq("id", release).execute()
        db.rpc("activate_source_release", {"p_release_id": release}).execute()
        db.table("evidence_speaker_reviews").insert(
            {
                "evidence_id": evidence_id,
                "tenant_id": tenant,
                "teacher_id": "chat_fixture_guru",
                "reviewer_id": reviewer,
                "evidence_ref": "synthetic speaker attribution",
            }
        ).execute()
        store = EvidenceGovernanceStore(db)
        writer = GovernedQdrantProjection(db, qdrant, collection, lambda _: [1, 0, 0])
        while store.dispatch_one("qdrant", writer.apply):
            pass

        state = {"question": "What is quiet reflection?", "tenant_id": tenant, "corpus_id": corpus}
        found = await retrieve_documents(state)
        assert [doc["evidence_id"] for doc in found["documents"]] == [evidence_id]
        doc = found["documents"][0]
        assert doc["text"] == text and doc["content_hash"] == checksum
        citations = extract_citations({"answer": text, "selected_docs": [doc]})["citations"]
        assert [c["evidence_id"] for c in citations] == [evidence_id]
        assert citations[0]["source_url"] == uri
        public_citation = Citation.model_validate(citations[0])
        assert public_citation.evidence_id == evidence_id
        assert public_citation.source_version == "1"
        assert await citations_current(citations)

        redis_url = "redis://chat-redis:6379/15"
        monkeypatch.setattr(settings, "redis_url", redis_url)
        monkeypatch.setattr(settings, "queue_enabled", True)
        monkeypatch.setattr(dependencies, "startup_complete", True)
        queue = JobQueueService(redis_url)
        app = FastAPI()
        app.state.limiter = chat.limiter
        app.include_router(chat.router, prefix="/api")
        app.include_router(job_routes.router)
        owner = {"id": str(uuid4()), "tenant_id": tenant}
        signing_key = uuid4().hex + uuid4().hex
        monkeypatch.setattr(settings, "jwt_secret", signing_key)

        async def ordinary_user(*_args):
            return False

        monkeypatch.setattr(SupabaseAuthStrategy, "_check_admin_role", ordinary_user)

        def authorization(user_id, token_tenant=tenant):
            token = jwt.encode(
                {
                    "sub": user_id,
                    "email": "seeker-fixture@gmail.com",
                    "aud": settings.supabase_jwt_audience,
                    "iss": "http://localhost:54321/auth/v1",
                    "exp": int(time.time()) + 120,
                    "tenant_id": token_tenant,
                },
                signing_key,
                algorithm="HS256",
            )
            return {"Authorization": f"Bearer {token}"}

        app.dependency_overrides[dependencies.get_container_async] = lambda: SimpleNamespace(
            job_queue=queue, anon_quota_service=AnonQuotaService(redis_url)
        )
        processed_stream_modes = []

        async def retrieve_in_worker(request_data, is_stream, _job_id, user):
            assert user["id"] == owner["id"]
            chat_body = orchestrator.chat_request_from_job(request_data)
            result = await retrieve_documents(
                {"question": chat_body.user_message, "corpus_id": corpus}
            )
            assert TenantContext.get() == tenant
            assert [entry["evidence_id"] for entry in result["documents"]] == [evidence_id]
            processed_stream_modes.append(is_stream)
            return {"response": text, "citations": _coerce_citations(citations)}

        monkeypatch.setattr(orchestrator, "_execute_queued_chat_job", retrieve_in_worker)
        job_id = str(uuid4())
        wire = _coerce_citations(citations)
        stream_path = f"/api/chat/stream/{job_id}"
        job_path = f"/api/jobs/{job_id}"
        try:
            async with (
                Redis.from_url(redis_url, decode_responses=True) as redis,
                AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                    headers=authorization(owner["id"]),
                ) as client,
            ):
                for route in ("/api/chat", "/api/chat/stream"):
                    accepted = await client.post(
                        route, json={"user_message": state["question"], "messages": []}
                    )
                    assert accepted.status_code == 202, accepted.text
                    accepted_id = accepted.json()["job_id"]
                    other_scope = authorization(owner["id"], "other-signed-tenant")
                    pending_path = f"/api/jobs/{accepted_id}"
                    assert (await client.get(pending_path, headers=other_scope)).status_code == 404
                    assert (
                        await client.delete(pending_path, headers=other_scope)
                    ).status_code == 404
                    stream_poll = f"/api/chat/stream/{accepted_id}"
                    assert (await client.get(stream_poll, headers=other_scope)).status_code == 404
                    with TenantContext.scope("unrelated-worker-context"):
                        await queue._process_job(accepted_id, orchestrator.queue_worker_factory, 1)
                        assert TenantContext.get() == "unrelated-worker-context"
                    meta = await redis.hgetall(f"job:{accepted_id}:meta")
                    assert meta["status"] == "completed"
                    assert json.loads(meta["request_data"])["user"]["tenant_id"] == tenant
                assert processed_stream_modes == [False, True]
                await redis.hset(
                    f"job:{job_id}:meta",
                    mapping={
                        "status": "completed",
                        "user_id": owner["id"],
                        "request_data": json.dumps({"user": owner}),
                    },
                )
                await redis.set(
                    f"job:{job_id}:result", json.dumps({"response": text, "citations": wire})
                )
                key = f"job:stream:{job_id}:events"
                cursor = await redis.xadd(
                    key,
                    {
                        "data": json.dumps(
                            {"event": "done", "data": json.dumps({"citations": wire})}
                        )
                    },
                )
                await redis.xadd(
                    key, {"data": json.dumps({"event": "final", "data": json.dumps(text)})}
                )
                visible = await client.get(job_path)
                assert "tenant_id" not in visible.json()
                assert visible.json()["result"]["citations"][0]["evidence_id"] == evidence_id
                different_user = authorization(str(uuid4()))
                assert (await client.get(job_path, headers=different_user)).status_code == 404
                assert (await client.get(stream_path, headers=different_user)).status_code == 404
                assert (
                    text in (await client.get(stream_path, headers={"Last-Event-ID": cursor})).text
                )
                db.rpc(
                    "withdraw_evidence_release",
                    {"p_release_id": release, "p_reason": "Synthetic source withdrawn"},
                ).execute()
                assert (await client.get(job_path)).status_code == 409
                for headers in ({}, {"Last-Event-ID": cursor}):
                    replay = await client.get(stream_path, headers=headers)
                    assert "event: error" in replay.text
                    assert text not in replay.text
        finally:
            await queue.stop()
        # Deliberately leave the vector index stale. Both serving paths must recheck authority.
        assert not await citations_current(citations)
        assert not (await retrieve_documents(state))["documents"]

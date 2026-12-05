"""Signed-in chat and explicit learning through LangGraph and disposable stores."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from postgrest import SyncPostgrestClient
from postgrest.exceptions import APIError
from qdrant_client import QdrantClient, models
from redis import Redis

from app import dependencies, orchestrator, telemetry_db
from app.api import canonical_memory, chat, memory
from app.coalescer import _InMemoryCoalescer
from app.config import settings
from app.pipeline.stages import first_person_bridge
from app.services.job_queue import JobQueueService
from guardrails.lightweight_handler import LightweightGuardrailHandler
from rag.graph_strategies import build_cached
from services.anon_quota_service import AnonQuotaService
from services.auth_service import SupabaseAuthStrategy
from services.cache.memory_adapter import InMemoryCacheAdapter
from services.canonical_memory.dreamer import MemoryDreamer
from services.first_person_pipeline import FirstPersonPipeline
from services.first_person_store import FirstPersonStore
from services.language_router import LanguageRouter
from services.memory_outbox import MemoryOutbox
from services.tenant_context import TenantContext

pytestmark = pytest.mark.skipif(
    os.getenv("CHAT_DISPOSABLE_EVIDENCE") != "1",
    reason="Requires the isolated evidence Compose project",
)

OWNER = "81818181-1111-4111-8111-111111111111"
OTHER_SEEKER = "81818181-2222-4222-8222-222222222222"
RACE_SEEKER = "81818181-4444-4444-8444-444444444444"
LEGACY_CONVERSATION = "82828282-1111-4111-8111-111111111111"
QUESTION = "What do the teachings say about stillness during daily meditation?"
PASSAGES = (
    "Stillness in daily meditation begins when you notice the breath and allow each thought "
    "to pass without following where it leads.",
    "During daily meditation you can notice the space between two breaths and return to "
    "that quiet moment whenever attention wanders.",
)


class FixtureEmbedding:
    def __init__(self) -> None:
        self.queries: list[str] = []

    async def encode_single_full_async(self, query):
        self.queries.append(query)
        return {"dense": [1.0, 0.0], "sparse": {}}


def register_clip(db, tenant, corpus, text):
    evidence_id, source_id = str(uuid4()), uuid4().hex[:11]
    url = f"https://www.youtube.com/watch?v={source_id}"
    checksum = hashlib.sha256(text.encode()).hexdigest()
    release = (
        db.rpc(
            "register_evidence_source",
            {
                "p_corpus_id": corpus,
                "p_tenant_id": tenant,
                "p_source_url": url,
                "p_source_identity": source_id,
                "p_checksum": checksum,
                "p_spans": [
                    {
                        "evidence_id": evidence_id,
                        "source_id": source_id,
                        "source_type": "video",
                        "canonical_uri": url,
                        "source_version": "1",
                        "original_text": text,
                        "source_title": "Disposable meditation example",
                        "content_hash": checksum,
                        "start_time_ms": 12000,
                        "end_time_ms": 28000,
                    }
                ],
            },
        )
        .execute()
        .data
    )
    db.table("evidence_speaker_reviews").insert(
        {
            "evidence_id": evidence_id,
            "teacher_id": "preethaji",
            "reviewer_id": OTHER_SEEKER,
            "evidence_ref": "synthetic speaker fixture",
        }
    ).execute()
    db.rpc(
        "approve_source_release", {"p_release_id": release, "p_approved_by": OTHER_SEEKER}
    ).execute()
    db.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "synthetic fixture grant"}
    ).eq("id", release).execute()
    db.rpc("activate_source_release", {"p_release_id": release}).execute()
    return dict(
        evidence_id=evidence_id,
        release_id=release,
        source_version="1",
        video_id=source_id,
        source_url=url,
        start_ms=12000,
        end_ms=28000,
        speaker="Sri Preethaji",
        teacher_id="preethaji",
        speaker_verified=True,
        voice_verification_method="human_listen_v1",
        is_verbatim=True,
        first_person_eligible=True,
        rights_cleared=True,
        domain_rights_status="licensed",
        verbatim_text=text,
        transcript_hash=checksum,
        caption_status="auto_transcript",
    )


@pytest.mark.asyncio
async def test_chat_feedback_reorders_an_authenticated_followup(monkeypatch):
    tenant, corpus = "joined-learning-tenant", "joined-learning-corpus"
    signing_key = uuid4().hex + uuid4().hex
    redis_url = "redis://chat-redis:6379/12"
    collection = "first_person_v1"
    flags = {
        "jwt_secret": signing_key,
        "redis_url": redis_url,
        "queue_enabled": False,
        "default_corpus_id": corpus,
        "canonical_chat_local_enabled": True,
        "embedding_dimension": 2,
        "seeker_comprehension_recovery_enabled": True,
        "first_person_collection": collection,
        "first_person_context_harness_enabled": False,
        "first_person_chat_bridge_enabled": True,
        "first_person_route_enabled": True,
        "first_person_mode": "retrieval_only",
        "first_person_hyde_enabled": False,
        "first_person_llm_rerank_enabled": False,
        "first_person_llm_fallback_enabled": False,
    }
    for name, value in flags.items():
        monkeypatch.setattr(settings, name, value)

    def authorization(uid, scope=tenant):
        token = jwt.encode(
            {
                "sub": uid,
                "email": "seeker-fixture@gmail.com",
                "aud": settings.supabase_jwt_audience,
                "iss": "http://localhost:54321/auth/v1",
                "exp": int(time.time()) + 120,
                "tenant_id": scope,
            },
            signing_key,
            algorithm="HS256",
        )
        return {"Authorization": f"Bearer {token}"}

    monkeypatch.setattr(SupabaseAuthStrategy, "_check_admin_role", AsyncMock(return_value=False))
    monkeypatch.setattr(orchestrator, "_coalescer", _InMemoryCoalescer())

    with (
        SyncPostgrestClient("http://editorial-integration-rest:3000") as db,
        closing(QdrantClient(url="http://qdrant:6333", timeout=5)) as qdrant,
        Redis.from_url(redis_url) as redis,
        TenantContext.scope("unexpected-ambient-tenant"),
    ):
        monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
        clips = [register_clip(db, tenant, corpus, text) for text in PASSAGES]
        rights = {(clip["source_url"], clip["video_id"]) for clip in clips}

        def fixture_rights(url, video):
            return "licensed" if (url.split("&t=")[0], video) in rights else "unverified"

        monkeypatch.setattr("services.qdrant.indexer.resolve_source_rights_status", fixture_rights)
        qdrant.create_collection(
            collection,
            vectors_config={
                "passage_dense": models.VectorParams(size=2, distance=models.Distance.COSINE)
            },
        )
        qdrant.upsert(
            collection,
            [
                models.PointStruct(
                    id=clip["evidence_id"], payload=clip, vector={"passage_dense": vector}
                )
                for clip, vector in zip(clips, ([1.0, 0.0], [0.96, 0.28]), strict=True)
            ],
        )
        pipeline = FirstPersonPipeline(
            store=FirstPersonStore(collection=collection, client=qdrant, dimension=2),
            redis_client=redis,
            calibration_profile={
                "threshold": 0.5,
                "score_kind": "dense_cosine",
                "n": 100,
                "ucb_risk": 0.01,
                "target_risk": 0.01,
                "collection": collection,
                "fitted_at": "2026-09-24",
            },
        )
        monkeypatch.setattr(first_person_bridge, "_fp_pipeline", lambda _container: pipeline)
        graph = build_cached("fast")
        embedding = FixtureEmbedding()
        container = SimpleNamespace(
            job_queue=None,
            anon_quota_service=AnonQuotaService(redis_url),
            embedding=embedding,
            guardrails=LightweightGuardrailHandler(),
            language_router=LanguageRouter(),
            serene_mind=None,
            translation=None,
            user_profile=None,
            supabase_client=db,
            redis_client=redis,
            memory_outbox=MemoryOutbox(supabase_client=db),
            exact_cache=InMemoryCacheAdapter(),
            coalescer=_InMemoryCoalescer(),
            fast_graph=graph,
            standard_graph=graph,
            deep_graph=graph,
            telemetry_sink=SimpleNamespace(log_query_trace=AsyncMock()),
        )
        db.table("user_profiles").upsert(
            [
                {
                    "user_id": OWNER,
                    "tenant_id": tenant,
                    "preferred_language": "en",
                    "spiritual_level": "seeker",
                    "topics_of_interest": ["stillness"],
                },
                {
                    "user_id": OTHER_SEEKER,
                    "tenant_id": "foreign-profile-tenant",
                    "preferred_language": "te",
                },
                {
                    "user_id": RACE_SEEKER,
                    "tenant_id": tenant,
                    "preferred_language": "en",
                },
            ],
            on_conflict="user_id",
        ).execute()
        # Seed receipt history without granting the owner before the journey's
        # explicit consent action; the foreign account has an independent grant.
        await container.memory_outbox.record_consent(user_id=OWNER, tenant_id=tenant, granted=False)
        await container.memory_outbox.record_consent(
            user_id=OTHER_SEEKER, tenant_id=tenant, granted=True
        )
        monkeypatch.setattr(dependencies, "get_container", lambda: container)
        app = FastAPI()
        app.state.limiter = chat.limiter
        for router in (chat.router, memory.router, canonical_memory.router):
            app.include_router(router, prefix="/api")
        app.dependency_overrides[dependencies.get_container_async] = lambda: container

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=authorization(OWNER)
        ) as http:
            session = str(uuid4())
            request = {"user_message": QUESTION, "messages": [], "session_id": session}
            first = await http.post("/api/chat", json=request)
            assert first.status_code == 200, first.text
            first_answer = first.json()
            assert first_answer["citations"], first_answer
            citation = first_answer["citations"][0]
            assert citation["evidence_id"] == clips[0]["evidence_id"]
            assert citation["teacher_id"] == "preethaji"
            assert PASSAGES[0] in first_answer["response"]
            assert citation["start_ms"] == 12000
            assert "youtube.com/watch?v=" in citation["url"]
            v2 = await http.post("/api/chat/v2", json=request)
            assert v2.status_code == 200, v2.text
            assert v2.json()["citations"][0]["evidence_id"] == citation["evidence_id"]

            feedback = {
                "evidence_id": citation["evidence_id"],
                "signal": "needs_example",
                "incognito": False,
            }
            feedback_url = "/api/memory/comprehension-feedback"
            assert (await http.post(feedback_url, json=feedback)).status_code == 403
            grant = await http.post("/api/memory/consent", json={"granted": True})
            assert grant.status_code == 200, grant.text
            saved = await http.post(feedback_url, json=feedback)
            assert saved.status_code == 200, saved.text

            retry = await http.post("/api/chat", json=request)
            assert retry.status_code == 200, retry.text
            assert retry.json()["citations"][0]["evidence_id"] == clips[1]["evidence_id"]
            assert PASSAGES[1] in retry.json()["response"]
            alternate = await http.post("/api/chat/v2", json=request)
            assert alternate.status_code == 200, alternate.text
            assert alternate.json()["citations"][0]["evidence_id"] == clips[1]["evidence_id"]
            temporary = await http.post("/api/chat", json={**request, "incognito": True})
            assert temporary.status_code == 200, temporary.text
            assert temporary.json()["citations"][0]["evidence_id"] == clips[0]["evidence_id"]

            db.table("conversations").insert(
                {"id": session, "user_id": OWNER, "tenant_id": tenant, "title": "Fixture"}
            ).execute()
            db.table("chat_messages").insert(
                [
                    {"conversation_id": session, "role": "user", "content": QUESTION},
                    {
                        "conversation_id": session,
                        "role": "guru",
                        "content": first_answer["response"],
                    },
                ]
            ).execute()
            followup = {
                "user_message": "Can you explain that in simpler words?",
                "messages": [],
                "session_id": session,
            }
            foreign = await http.post(
                "/api/chat", json=followup, headers=authorization(OTHER_SEEKER)
            )
            assert foreign.status_code == 403
            foreign_tenant = await http.post(
                "/api/chat", json=followup, headers=authorization(OWNER, "different-signed-tenant")
            )
            assert foreign_tenant.status_code == 403
            legacy = await http.post(
                "/api/chat",
                json={**followup, "session_id": LEGACY_CONVERSATION},
                headers=authorization(OWNER, settings.default_tenant_id),
            )
            assert legacy.status_code == 403
            embedding.queries.clear()
            next_turn = await http.post("/api/chat", json=followup)
            assert next_turn.status_code == 200, next_turn.text
            assert next_turn.json()["citations"][0]["evidence_id"] == clips[1]["evidence_id"]
            assert any("meditation" in query.lower() for query in embedding.queries)

            def assert_stream(response):
                assert response.status_code == 200, response.text
                done_blocks = [
                    block
                    for block in response.text.split("\n\n")
                    if "event: done" in block.splitlines()
                ]
                assert len(done_blocks) == 1, response.text
                metadata = json.loads(done_blocks[0].partition("\ndata: ")[2])
                assert metadata["citations"][0]["evidence_id"] == clips[1]["evidence_id"]
                assert PASSAGES[1] in response.text

            assert_stream(await asyncio.wait_for(http.post("/api/chat/stream", json=followup), 10))
            monkeypatch.setattr(settings, "queue_enabled", True)
            monkeypatch.setattr(dependencies, "startup_complete", True)
            queue = JobQueueService(redis_url)
            container.job_queue = queue
            try:
                queued = await http.post("/api/chat/stream", json=followup)
                assert queued.status_code == 202, queued.text
                job_id = queued.json()["job_id"]
                with TenantContext.scope("unrelated-worker-tenant"):
                    await queue._process_job(job_id, orchestrator.queue_worker_factory, 1)
                stream_path = f"/api/chat/stream/{job_id}"
                assert_stream(await asyncio.wait_for(http.get(stream_path), 10))
                exported = await http.get("/api/memory/export")
                assert exported.status_code == 200, exported.text
                assert exported.json()["user_profile"]["user_id"] == OWNER
                assert exported.json()["user_profile"]["tenant_id"] == tenant
                assert any(
                    row["evidence_id"] == citation["evidence_id"]
                    for row in exported.json()["comprehension_signals"]
                )
                revoked = await http.post("/api/memory/consent", json={"granted": False})
                assert revoked.status_code == 200, revoked.text
                assert (await http.get("/api/memory/export")).json()["comprehension_signals"] == []
                assert (await http.post(feedback_url, json=feedback)).status_code == 403
                monkeypatch.setattr(settings, "queue_enabled", False)

                unpersonalized = await http.post("/api/chat", json=request)
                assert unpersonalized.status_code == 200, unpersonalized.text
                assert (
                    unpersonalized.json()["citations"][0]["evidence_id"] == clips[0]["evidence_id"]
                )
                db.rpc(
                    "withdraw_evidence_release",
                    {"p_release_id": clips[1]["release_id"], "p_reason": "Synthetic withdrawal"},
                ).execute()
                stale = await asyncio.wait_for(http.get(stream_path), 10)
                assert "event: error" in stale.text and PASSAGES[1] not in stale.text

                # Pause a signed export after it has read this user's rows,
                # complete real account erasure across the disposable stores,
                # then prove the delivery-boundary receipt check withholds the
                # stale in-flight snapshot.
                progress_read = threading.Event()
                release_export = threading.Event()
                from services.learning_path_store import LearningPathStore

                original_export_progress = LearningPathStore.export_progress_result

                def pause_after_owned_rows(store, export_tenant, export_user):
                    progress_read.set()
                    if not release_export.wait(timeout=15):
                        raise TimeoutError("test did not release paused export")
                    return original_export_progress(store, export_tenant, export_user)

                monkeypatch.setattr(
                    LearningPathStore,
                    "export_progress_result",
                    pause_after_owned_rows,
                )
                raced_export_task = asyncio.create_task(
                    http.get("/api/memory/export", headers=authorization(RACE_SEEKER))
                )
                try:
                    assert await asyncio.to_thread(progress_read.wait, 10)
                    erasure = await memory.erase_all_memory(
                        user_id=RACE_SEEKER, container=container
                    )
                    # This disposable graph does not provision every hosted
                    # erasure adapter, so it may record partial_failure; the
                    # persisted receipt still proves rows were deleted during
                    # the paused export and must invalidate its stale payload.
                    assert erasure["status"] in {"completed", "partial_failure"}, erasure
                    assert erasure["receipt_id"]
                    assert erasure["deleted"].get("user_profiles", 0) >= 1, erasure
                    assert (
                        db.table("user_profiles")
                        .select("user_id")
                        .eq("user_id", RACE_SEEKER)
                        .execute()
                        .data
                        == []
                    )
                    # Match the account-cleanup tail in the signed Edge path:
                    # it removes the receipt ledger and account profile before
                    # deleting the Auth user, so receipt comparison alone is
                    # insufficient when no prior receipt existed.
                    db.table("memory_deletion_receipts").delete().eq("user_id", RACE_SEEKER).eq(
                        "tenant_id", "*"
                    ).execute()
                    db.table("profiles").delete().eq("id", RACE_SEEKER).execute()
                finally:
                    release_export.set()
                raced_export = await raced_export_task
                assert raced_export.status_code == 503, raced_export.text
            finally:
                await queue.stop()
                container.job_queue = None
                monkeypatch.setattr(settings, "queue_enabled", False)


@pytest.mark.asyncio
async def test_conversation_rls_and_memory_transcripts_share_verified_tenant():
    url = "http://editorial-integration-rest:3000"
    secret = os.environ["CONVERSATION_HISTORY_FIXTURE_SECRET"]
    tenant = "conversation-test-tenant"
    legacy_id = LEGACY_CONVERSATION

    def client(token_tenant=None):
        claims = {"sub": OWNER, "role": "authenticated", "exp": int(time.time()) + 120}
        if token_tenant is not None:
            claims["tenant_id"] = token_tenant
        return SyncPostgrestClient(
            url,
            headers={"Authorization": f"Bearer {jwt.encode(claims, secret, algorithm='HS256')}"},
        )

    with (
        client(tenant) as main,
        client("conversation-other-tenant") as other,
        client() as default,
        SyncPostgrestClient(url) as privileged,
    ):
        conversation = (
            main.table("conversations")
            .insert({"user_id": OWNER, "title": "Scoped fixture"})
            .execute()
            .data[0]
        )
        cid = conversation["id"]
        assert conversation["tenant_id"] == tenant
        assert (
            default.table("conversations")
            .insert({"user_id": OWNER, "title": "No-claim fixture"})
            .execute()
            .data[0]["tenant_id"]
            == "oneness"
        )
        msg = (
            main.table("chat_messages")
            .insert({"conversation_id": cid, "role": "user", "content": "Scoped transcript"})
            .execute()
            .data[0]
        )
        mid = msg["id"]
        citation = {
            "message_id": mid,
            "video_id": "synthetic-fixture",
            "guru_id": "preethaji",
            "verbatim_text": "Synthetic source",
            "source_text_hash": "synthetic",
            "rights_status": "unverified",
            "speaker_verified": False,
        }
        main.table("message_citations").insert(citation).execute()

        for isolated in (other, default):
            assert isolated.table("conversations").select("id").eq("id", cid).execute().data == []
            assert isolated.table("chat_messages").select("id").eq("id", mid).execute().data == []
            assert (
                isolated.table("message_citations")
                .select("id")
                .eq("message_id", mid)
                .execute()
                .data
                == []
            )
            assert (
                isolated.table("conversations")
                .update({"title": "changed"})
                .eq("id", cid)
                .execute()
                .data
                == []
            )
            assert isolated.table("chat_messages").delete().eq("id", mid).execute().data == []
            with pytest.raises(APIError):
                isolated.table("chat_messages").insert(
                    {"conversation_id": cid, "role": "user", "content": "Wrong scope"}
                ).execute()
        with pytest.raises(APIError):
            main.table("conversations").update({"tenant_id": "another-tenant"}).eq(
                "id", cid
            ).execute()
        with pytest.raises(APIError):
            main.table("conversations").insert(
                {"user_id": OWNER, "tenant_id": "another-tenant"}
            ).execute()
        assert default.table("conversations").select("id").eq("id", legacy_id).execute().data == []
        assert privileged.table("conversations").select("tenant_id").eq(
            "id", legacy_id
        ).execute().data == [{"tenant_id": None}]
        assert (
            privileged.table("chat_messages")
            .select("id")
            .eq("conversation_id", legacy_id)
            .execute()
            .data
        )

        sources = [{"source_conversation_id": cid}, {"source_message_id": mid}]
        own_dreamer = MemoryDreamer(privileged, tenant_id=tenant)
        other_dreamer = MemoryDreamer(privileged, tenant_id="conversation-other-tenant")
        own_transcripts = await own_dreamer._load_transcripts_for_memories(sources, OWNER)
        assert own_transcripts[cid][0]["id"] == own_transcripts[mid][0]["id"] == mid
        assert await other_dreamer._load_transcripts_for_memories(sources, OWNER) == {}
        assert await own_dreamer._load_transcripts_for_memories(sources, OTHER_SEEKER) == {}
        assert (
            await own_dreamer._load_transcripts_for_memories(
                [{"source_conversation_id": legacy_id}], OWNER
            )
            == {}
        )

        other_dreamer._fetch_active_memories = AsyncMock(
            return_value=[{"id": "fixture-memory", "source_conversation_id": cid}]
        )
        other_dreamer._create_snapshot = AsyncMock()
        other_dreamer._update_memory_status = AsyncMock()
        report = await other_dreamer.dream(OWNER)
        assert report.error == "transcript_scope_unavailable"
        assert report.active_remaining == 1 and report.evicted_count == 0
        other_dreamer._create_snapshot.assert_not_awaited()
        other_dreamer._update_memory_status.assert_not_awaited()

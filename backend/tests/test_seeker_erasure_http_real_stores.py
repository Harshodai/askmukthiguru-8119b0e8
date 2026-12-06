"""Disposable HTTP account-erasure journey across the real local stores."""

import os
import time
import uuid
from base64 import urlsafe_b64encode
from contextlib import closing
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from qdrant_client import QdrantClient, models
from redis import Redis

from app import telemetry_db
from app.api import memory
from app.config import settings
from app.dependencies import get_container_async
from services.auth_service import SupabaseAuthStrategy
from services.cache.memory_adapter import InMemoryCacheAdapter
from services.canonical_memory.vector_index import CanonicalMemoryVectorIndex
from services.compliance_logger import ComplianceLogger
from services.memory_outbox import MemoryOutbox
from services.memory_service_v2 import MemoryServiceV2
from services.second_brain.second_brain_service import SecondBrainService
from services.second_brain.vault_index import VaultIndex

pytestmark = pytest.mark.skipif(
    os.getenv("SEEKER_POSTGREST_FIXTURE") != "editorial-integration",
    reason="requires the isolated synthetic consent fixture",
)


@pytest.mark.asyncio
async def test_http_account_erasure_removes_owned_rows_and_store_residuals(monkeypatch, tmp_path):
    """Run DELETE /memory/all with disposable Postgres, Redis, Qdrant and Memgraph.

    The second synthetic account is seeded in each supported store to prove the
    whole-account purge does not cross user boundaries. The HTTP receipt itself
    is checked against direct residual queries, rather than trusted as proof.
    """
    # Dedicated synthetic auth users provisioned by evidence_fixture_bootstrap.sql.
    user_id, other_id = (
        "81818181-3333-4333-8333-333333333333",
        "81818181-4444-4444-8444-444444444444",
    )
    tenant_a, tenant_b, other_tenant = "erase-a", "erase-b", "erase-other"
    suffix = uuid.uuid4().hex
    qdrant_collection = f"fixture_{suffix}_memory"
    canonical_collection = f"canonical_memory_{suffix}"
    brain_collection = f"second_brain_{suffix}"
    signing_key = uuid.uuid4().hex + uuid.uuid4().hex
    redis_url = "redis://chat-redis:6379/12"
    monkeypatch.setattr(settings, "jwt_secret", signing_key)
    monkeypatch.setattr(settings, "qdrant_url", "http://qdrant:6333")
    monkeypatch.setattr(settings, "embedding_dimension", 1024)
    monkeypatch.setattr("services.memory_service_v2.REDIS_URL", redis_url)
    monkeypatch.setattr(SupabaseAuthStrategy, "_check_admin_role", _ordinary_user)
    monkeypatch.chdir(tmp_path)

    def authorization(uid, tenant):
        token = jwt.encode(
            {
                "sub": uid,
                "email": "synthetic-seeker@example.invalid",
                "aud": settings.supabase_jwt_audience,
                "iss": "http://localhost:54321/auth/v1",
                "exp": int(time.time()) + 120,
                "tenant_id": tenant,
            },
            signing_key,
            algorithm="HS256",
        )
        return {"Authorization": f"Bearer {token}"}

    with (
        SyncPostgrestClient("http://editorial-integration-rest:3000") as db,
        closing(QdrantClient(url="http://qdrant:6333", timeout=10)) as qdrant,
        Redis.from_url(redis_url, decode_responses=True) as redis,
        closing(GraphDatabase.driver("bolt://memgraph:7687", auth=("", ""))) as graph,
    ):
        monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
        memory_outbox = MemoryOutbox(supabase_client=db)
        consent_receipts = {}
        for uid, tenant in (
            (user_id, tenant_a),
            (user_id, tenant_b),
            (other_id, other_tenant),
        ):
            consent_receipts[(uid, tenant)] = await memory_outbox.record_consent(
                user_id=uid, tenant_id=tenant, granted=True
            )
        memory_service = MemoryServiceV2(supabase_client=db)
        memory_service._get_qdrant_v2 = lambda: qdrant
        memory_service._get_neo4j = lambda: graph

        canonical_index = CanonicalMemoryVectorIndex(
            collection=canonical_collection, qdrant_client=qdrant, supabase_client=db
        )
        canonical_index.ensure_collection()
        brain_index = VaultIndex(
            collection=brain_collection, qdrant_service=SimpleNamespace(_client=qdrant)
        )
        brain_index.ensure_collection()

        qdrant.create_collection(
            qdrant_collection,
            vectors_config=models.VectorParams(size=1024, distance=models.Distance.COSINE),
        )
        vector = [1.0] + [0.0] * 1023
        point_rows = [
            (qdrant_collection, str(uuid.uuid4()), user_id, tenant_a),
            (qdrant_collection, str(uuid.uuid4()), user_id, tenant_b),
            (qdrant_collection, str(uuid.uuid4()), other_id, other_tenant),
        ]
        qdrant.upsert(
            qdrant_collection,
            [
                models.PointStruct(
                    id=point_id,
                    vector=vector,
                    payload={"user_id": uid, "tenant_id": tenant},
                )
                for _, point_id, uid, tenant in point_rows
            ],
            wait=True,
        )
        canonical_ids = [str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())]
        for uid, tenant, point_id in (
            (user_id, tenant_a, canonical_ids[0]),
            (user_id, tenant_b, canonical_ids[1]),
            (other_id, other_tenant, canonical_ids[2]),
        ):
            await canonical_index.upsert(uid, point_id, vector, "reflection", tenant_id=tenant)
        brain_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
        await brain_index.upsert(user_id, brain_ids[0], vector, "reflection")
        await brain_index.upsert(other_id, brain_ids[1], vector, "reflection")

        db.table("user_profiles").insert(
            [
                {
                    "user_id": user_id,
                    "tenant_id": tenant_a,
                    "preferred_language": "en",
                    "spiritual_level": "seeker",
                },
                {
                    "user_id": other_id,
                    "tenant_id": other_tenant,
                    "preferred_language": "te",
                    "spiritual_level": "beginner",
                },
            ]
        ).execute()
        db.table("memory_outbox").insert(
            [
                {
                    "user_id": user_id,
                    "tenant_id": tenant_b,
                    "session_id": "s-a",
                    "consent_receipt_id": consent_receipts[(user_id, tenant_b)]["id"],
                    "payload": {"synthetic": True},
                },
                {
                    "user_id": other_id,
                    "tenant_id": other_tenant,
                    "session_id": "s-b",
                    "consent_receipt_id": consent_receipts[(other_id, other_tenant)]["id"],
                    "payload": {"synthetic": True},
                },
            ]
        ).execute()
        notebook_rows = (
            db.table("study_notebooks")
            .insert(
                [
                    {"user_id": user_id, "title": "synthetic private notebook"},
                    {"user_id": other_id, "title": "other notebook"},
                ]
            )
            .execute()
            .data
        )
        notebooks = {row["user_id"]: row["id"] for row in notebook_rows}
        db.table("study_notebook_items").insert(
            [
                {
                    "notebook_id": notebooks[user_id],
                    "query": "synthetic private question",
                    "answer": "synthetic private answer",
                },
                {
                    "notebook_id": notebooks[other_id],
                    "query": "other question",
                    "answer": "other answer",
                },
            ]
        ).execute()
        monkeypatch.setattr(settings, "brain_kek", urlsafe_b64encode(os.urandom(32)).decode())
        second_brain = SecondBrainService(supabase_client=db, qdrant_client=brain_index)
        for uid in (user_id, other_id):
            assert (await second_brain.provision_vault(uid))["created"]
        for uid, item_id in ((user_id, "erase-node"), (other_id, "other-node")):
            db.table("user_brain_nodes").insert(
                {
                    "id": item_id,
                    "user_id": uid,
                    "kind": "reflection",
                    "ciphertext": "synthetic-ciphertext",
                }
            ).execute()

        redis.set(f"ephemeral:{tenant_a}:{user_id}:secret", "synthetic")
        redis.set(f"ephemeral:{tenant_b}:{user_id}:secret", "synthetic")
        redis.set(f"ephemeral:{other_tenant}:{other_id}:secret", "preserve")
        with graph.session() as session:
            session.run(
                "CREATE (:User {id: $uid}), (:GlobalMemory {id: $mid, user_id: $uid}), "
                "(:User {id: $other}), (:GlobalMemory {id: $omid, user_id: $other})",
                uid=user_id,
                mid=str(uuid.uuid4()),
                other=other_id,
                omid=str(uuid.uuid4()),
            ).consume()

        container = SimpleNamespace(
            supabase_client=db,
            memory_outbox=memory_outbox,
            memory_service=memory_service,
            canonical_memory_integration=SimpleNamespace(
                memory_retriever=SimpleNamespace(_vector_index=canonical_index)
            ),
            second_brain=second_brain,
            compliance_logger=ComplianceLogger(audit_dir=tmp_path),
            exact_cache=InMemoryCacheAdapter(),
            redis_client=None,
        )
        app = FastAPI()
        app.include_router(memory.router, prefix="/api")
        app.dependency_overrides[get_container_async] = lambda: container
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            response = await http.delete(
                "/api/memory/all", headers=authorization(user_id, tenant_a)
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "completed", body
        assert body["failures"] == []
        assert body["deleted"]["user_profiles"] == 1
        assert body["deleted"]["qdrant_global_memory"] == 2
        assert body["deleted"]["qdrant_canonical_memory"] == 2
        assert body["deleted"]["second_brain"] == 1

        # Verify the receipt and each representative relational residual from
        # PostgREST, and preserve the unrelated account's rows.
        receipt = (
            db.table("memory_deletion_receipts")
            .select("*")
            .eq("id", body["receipt_id"])
            .single()
            .execute()
            .data
        )
        assert receipt["status"] == "completed"
        assert receipt["store_counts"] == body["deleted"]
        for table in (
            "user_profiles",
            "memory_outbox",
            "study_notebooks",
            "user_brain_nodes",
            "user_brain_keys",
        ):
            assert db.table(table).select("user_id").eq("user_id", user_id).execute().data == []
            assert db.table(table).select("user_id").eq("user_id", other_id).execute().data

        for collection in (qdrant_collection, canonical_collection, brain_collection):
            assert _count_user(qdrant, collection, user_id) == 0
            assert _count_user(qdrant, collection, other_id) > 0
        assert redis.exists(f"ephemeral:{tenant_a}:{user_id}:secret") == 0
        assert redis.exists(f"ephemeral:{tenant_b}:{user_id}:secret") == 0
        assert redis.get(f"ephemeral:{other_tenant}:{other_id}:secret") == "preserve"
        with graph.session() as session:
            assert (
                session.run(
                    "MATCH (n) WHERE n.id = $uid OR n.user_id = $uid RETURN count(n) AS n",
                    uid=user_id,
                ).single()["n"]
                == 0
            )
            assert (
                session.run(
                    "MATCH (n) WHERE n.id = $uid OR n.user_id = $uid RETURN count(n) AS n",
                    uid=other_id,
                ).single()["n"]
                == 2
            )

        app.dependency_overrides.clear()
        await memory_service._redis.aclose()


async def _ordinary_user(*_args):
    return False


def _count_user(qdrant, collection, user_id):
    result = qdrant.count(
        collection_name=collection,
        count_filter=models.Filter(
            must=[models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id))]
        ),
        exact=True,
    )
    return int(result.count)

"""Reapply a real, persisted account-erasure receipt after a disposable PG restore.

Real: Postgres restore (pg_dump/pg_restore), PostgREST, the account-erasure route
and core, the production serving-fence module and migration 20261204100000 with
its DB trigger.
Fixture: synthetic users, one receipt copied by the controller (the hosted
receipt ledger and its authenticity are NOT proven here), Qdrant/Redis/Memgraph
restored from a synthetic snapshot rather than real backups.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import uuid
from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from neo4j import GraphDatabase
from postgrest import SyncPostgrestClient
from postgrest.exceptions import APIError
from qdrant_client import QdrantClient, models
from redis import Redis
from starlette.requests import Request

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
from services.personalization import restore_fence as fence
from services.second_brain.second_brain_service import SecondBrainService
from services.second_brain.vault_index import VaultIndex
from tests.integration.erasure_recovery_harness import replay_receipt_and_clear_fence

pytestmark = pytest.mark.skipif(
    os.getenv("ERASURE_RESTORE_REPLAY_FIXTURE") != "1",
    reason="requires the disposable receipt-backed restore Compose fixture",
)

SCRATCH = Path("/scratch")
USER_ID = "81818181-3333-4333-8333-333333333333"
OTHER_ID = "81818181-4444-4444-8444-444444444444"
TENANT = "erase-recovery-a"
OTHER_TENANT = "erase-recovery-other"


@pytest.fixture(autouse=True)
def _restore_fence_open_for_route_tests():
    """Opt OUT of tests/conftest.py's autouse patch of is_serving_allowed.

    Why: that patch forces the fence open for mocked-container route tests; here
    it would make the fence assertions vacuous. A same-named fixture in the test
    module overrides the conftest one. The test below also asserts the real
    function is in place.
    """
    yield


@pytest.mark.asyncio
async def test_real_receipt_drives_offline_erasure_core_after_restore(monkeypatch):
    """Restore pre-erasure rows, then consume the copied receipt in the shared core."""
    _assert_fixture_environment()
    source_url = os.environ["ERASURE_RESTORE_SOURCE_URL"]
    target_url = os.environ["ERASURE_RESTORE_TARGET_URL"]
    suffix = uuid.uuid4().hex
    global_collection = f"fixture_{suffix}_memory"
    canonical_collection = f"canonical_memory_{suffix}"
    vault_collection = f"second_brain_{suffix}"
    signing_key = uuid.uuid4().hex + uuid.uuid4().hex
    redis_url = os.environ["ERASURE_RESTORE_REDIS_URL"]
    target_redis_url = os.environ["ERASURE_RESTORE_TARGET_REDIS_URL"]

    monkeypatch.setattr(settings, "jwt_secret", signing_key)
    monkeypatch.setattr(settings, "qdrant_url", os.environ["ERASURE_RESTORE_QDRANT_URL"])
    monkeypatch.setattr(settings, "embedding_dimension", 1024)
    monkeypatch.setattr(settings, "brain_kek", urlsafe_b64encode(os.urandom(32)).decode())
    monkeypatch.setattr("services.memory_service_v2.REDIS_URL", redis_url)
    monkeypatch.setattr(SupabaseAuthStrategy, "_check_admin_role", _ordinary_user)

    def authorization(user_id: str, tenant: str) -> dict[str, str]:
        token = jwt.encode(
            {
                "sub": user_id,
                "email": "synthetic-erasure@example.invalid",
                "aud": settings.supabase_jwt_audience,
                "iss": "http://localhost:54321/auth/v1",
                "exp": int(time.time()) + 600,
                "tenant_id": tenant,
            },
            signing_key,
            algorithm="HS256",
        )
        return {"Authorization": f"Bearer {token}"}

    qdrant = QdrantClient(url=os.environ["ERASURE_RESTORE_QDRANT_URL"], timeout=20)
    redis = Redis.from_url(redis_url, decode_responses=True)
    graph = GraphDatabase.driver(os.environ["ERASURE_RESTORE_GRAPH_URI"], auth=("", ""))
    target_qdrant = QdrantClient(url=os.environ["ERASURE_RESTORE_TARGET_QDRANT_URL"], timeout=20)
    target_redis = Redis.from_url(target_redis_url, decode_responses=True)
    target_graph = GraphDatabase.driver(
        os.environ["ERASURE_RESTORE_TARGET_GRAPH_URI"], auth=("", "")
    )
    try:
        with SyncPostgrestClient(source_url) as source_db:
            # The account route now must mirror the persisted deletion receipt
            # before it reports completion. Keep this pointed at the isolated
            # source Redis in the same disposable Compose project.
            monkeypatch.setattr(settings, "redis_url", redis_url)
            monkeypatch.setattr(telemetry_db, "_get_client", lambda: source_db)
            source_container, source_helpers = await _build_container(
                source_db,
                qdrant,
                redis,
                graph,
                global_collection,
                canonical_collection,
                vault_collection,
            )
            await _seed_private_state(
                source_db,
                source_helpers,
                qdrant,
                redis,
                graph,
                global_collection,
                USER_ID,
                OTHER_ID,
            )
            _capture_projection_snapshot(
                qdrant,
                redis,
                graph,
                (global_collection, canonical_collection, vault_collection),
            )
            _write_marker("seeded")
            _wait_for_marker("snapshot_ready")
            # Backup time as far as the fence is concerned; receipts dated at or
            # after it must be replayed. The margin only widens the window.
            snapshot_watermark = datetime.now(UTC) - timedelta(seconds=5)

            source_receipt_id, source_deleted = await _delete_through_route(
                source_container, USER_ID, TENANT, authorization
            )
            source_receipt = _read_one(
                source_db,
                "memory_deletion_receipts",
                "id,user_id,tenant_id,status,store_counts",
                "id",
                source_receipt_id,
            )
            _require_receipt(source_receipt, source_receipt_id, source_deleted)
            _assert_erased(
                source_db,
                qdrant,
                redis,
                graph,
                global_collection,
                canonical_collection,
                vault_collection,
            )
            _write_marker("receipt_id", source_receipt_id)
            _write_marker("source_erasure_done")

        _wait_for_marker("restored_receipt_ready")
        await _wait_for_restored_receipt_table(target_url)
        await _wait_for_restored_receipt_table(target_url, "restore_serving_fence")
        with SyncPostgrestClient(target_url) as restored_db:
            monkeypatch.setattr(telemetry_db, "_get_client", lambda: restored_db)
            restored_receipt = _read_one(
                restored_db,
                "memory_deletion_receipts",
                "id,user_id,tenant_id,status,store_counts",
                "id",
                source_receipt_id,
            )
            _require_receipt(restored_receipt, source_receipt_id, source_deleted)
            _assert_snapshot_pre_replay(restored_db, source_receipt_id)
            _restore_projection_snapshot(
                target_qdrant,
                target_redis,
                target_graph,
                (global_collection, canonical_collection, vault_collection),
            )
            _assert_snapshot_pre_replay(
                restored_db,
                source_receipt_id,
                qdrant=target_qdrant,
                redis=target_redis,
                graph=target_graph,
                collections=(global_collection, canonical_collection, vault_collection),
            )
            # Prove a source endpoint cannot accidentally be accepted as its
            # own recovery target; restore clients must resolve to isolated URLs.
            monkeypatch.setenv("ERASURE_RESTORE_TARGET_QDRANT_URL", "http://qdrant:6333")
            with pytest.raises(RuntimeError, match="exact isolated Compose service URLs"):
                _assert_fixture_environment()
            monkeypatch.setenv("ERASURE_RESTORE_TARGET_QDRANT_URL", "http://restore-qdrant:6333")
            monkeypatch.setattr("services.memory_service_v2.REDIS_URL", target_redis_url)
            # The isolated recovery helper reads the imported receipt and passes
            # its user identity into the established erasure core. It is not a
            # production endpoint; no target app is exposed by this fixture.
            restored_container, _ = await _build_container(
                restored_db,
                target_qdrant,
                target_redis,
                target_graph,
                global_collection,
                canonical_collection,
                vault_collection,
            )
            _fence_restored_db_and_prove_it_refuses(
                restored_db, source_receipt_id, snapshot_watermark
            )
            await _assert_pending_route_refuses(restored_db)
            ledger_before = restored_db.table(fence.RECEIPT_TABLE).select("id,deleted_at").execute()
            mark_before = fence.read_fence(restored_db)["ledger_last_receipt_at"]
            replay_result = await replay_receipt_and_clear_fence(
                restored_db, source_receipt_id, restored_container
            )
            _assert_fence_cleared_after_replay(restored_db, source_receipt_id)
            assert replay_result["receipt_id"] is None
            assert mark_before is not None
            assert fence.read_fence(restored_db)["ledger_last_receipt_at"] == mark_before
            ledger_after = restored_db.table(fence.RECEIPT_TABLE).select("id,deleted_at").execute()
            assert ledger_after.data == ledger_before.data
            replay_deleted = replay_result["deleted"]
            if replay_deleted.get("user_profiles") != 1:
                raise AssertionError("Receipt replay did not purge the restored synthetic profile")
            _assert_erased(
                restored_db,
                target_qdrant,
                target_redis,
                target_graph,
                global_collection,
                canonical_collection,
                vault_collection,
            )
            # A second restore must not inherit the first restore's marker.
            first_fenced_at = fence.read_fence(restored_db)["fenced_at"]
            fence.set_fence(
                restored_db, snapshot_watermark=snapshot_watermark, reason="second restore"
            )
            assert fence.pending_receipts(restored_db) == [source_receipt_id]
            with pytest.raises(APIError) as stale:
                fence.record_verified_replay(
                    restored_db,
                    source_receipt_id,
                    {"status": "completed", "failures": []},
                    fenced_at=first_fenced_at,
                )
            assert stale.value.code == "55000"
            for invalid in ({"failures": []}, {"status": "completed"}):
                with pytest.raises(APIError) as rejected:
                    restored_db.table(fence.MARKER_TABLE).insert(
                        {
                            "receipt_id": source_receipt_id,
                            "verification": {
                                **invalid,
                                "fenced_at": fence.read_fence(restored_db)["fenced_at"],
                            },
                        }
                    ).execute()
                assert rejected.value.code == "23514"
            await replay_receipt_and_clear_fence(restored_db, source_receipt_id, restored_container)
            _assert_fence_cleared_after_replay(restored_db, source_receipt_id)
            _write_marker("replay_done")
    finally:
        qdrant.close()
        redis.close()
        graph.close()
        target_qdrant.close()
        target_redis.close()
        target_graph.close()


def _fence_restored_db_and_prove_it_refuses(db, receipt_id, snapshot_watermark):
    """Fence the restored DB, then prove the DB itself blocks an early clear."""
    # Not a lambda: proves conftest's autouse patch is not in effect here.
    if fence.is_serving_allowed.__module__ != fence.__name__:
        raise AssertionError("is_serving_allowed is patched; the fence proof would be vacuous")
    # The controller applied the real migration; a fresh DB starts clear.
    if not fence.is_serving_allowed(db):
        raise AssertionError("Fence should start clear right after the migration")
    fence.set_fence(db, snapshot_watermark=snapshot_watermark, reason="restore drill")
    if fence.is_serving_allowed(db):
        raise AssertionError("Fence did not close after set_fence")
    if receipt_id not in fence.pending_receipts(db):
        raise AssertionError("The post-snapshot receipt must be pending before replay")
    # Direct UPDATE bypasses the Python pre-check, so only the DB trigger can refuse.
    try:
        db.table(fence.FENCE_TABLE).update(
            {"state": "clear", "ledger_high_water": datetime.now(UTC).isoformat()}
        ).eq("singleton", True).execute()
    except APIError as exc:
        if "not replayed" not in str(exc):
            raise AssertionError("Trigger refused for an unexpected reason") from exc
    else:
        raise AssertionError("DB trigger let the fence clear without a replay marker")
    if fence.is_serving_allowed(db):
        raise AssertionError("Fence opened despite the refused clear")


async def _assert_pending_route_refuses(db):
    """The FastAPI dependency must answer 503 while the restored DB is fenced."""
    request = Request({"type": "http", "method": "GET", "path": "/api/memory/x", "headers": []})
    try:
        await fence.require_restore_replay_complete(request, SimpleNamespace(supabase_client=db))
    except HTTPException as exc:
        if exc.status_code != 503:
            raise AssertionError("Fenced dependency must raise 503") from exc
    else:
        raise AssertionError("Fenced dependency let a personal-data request through")


def _assert_fence_cleared_after_replay(db, receipt_id):
    if not fence.is_serving_allowed(db) or fence.pending_receipts(db) != []:
        raise AssertionError("Fence is not clear after the verified replay")
    markers = db.table(fence.MARKER_TABLE).select("receipt_id").execute().data or []
    if receipt_id not in {m["receipt_id"] for m in markers}:
        raise AssertionError("No replay marker for the restored receipt")


async def _build_container(
    db, qdrant, redis, graph, global_collection, canonical_collection, vault_collection
):
    outbox = MemoryOutbox(supabase_client=db)
    memory_service = MemoryServiceV2(supabase_client=db)
    memory_service._get_qdrant_v2 = lambda: qdrant
    memory_service._get_neo4j = lambda: graph
    canonical_index = CanonicalMemoryVectorIndex(
        collection=canonical_collection, qdrant_client=qdrant, supabase_client=db
    )
    canonical_index.ensure_collection()
    vault_index = VaultIndex(
        collection=vault_collection, qdrant_service=SimpleNamespace(_client=qdrant)
    )
    vault_index.ensure_collection()
    second_brain = SecondBrainService(supabase_client=db, qdrant_client=vault_index)
    cache = InMemoryCacheAdapter()
    container = SimpleNamespace(
        supabase_client=db,
        memory_outbox=outbox,
        memory_service=memory_service,
        canonical_memory_integration=SimpleNamespace(
            memory_retriever=SimpleNamespace(_vector_index=canonical_index)
        ),
        second_brain=second_brain,
        # The live app container always owns this scrubber; keep its integration
        # proof inside the disposable recovery scratch volume.
        compliance_logger=ComplianceLogger(audit_dir=SCRATCH / "compliance-audit"),
        exact_cache=cache,
        redis_client=None,
    )
    return container, (outbox, memory_service, canonical_index, vault_index, second_brain)


async def _seed_private_state(
    db, helpers, qdrant, redis, graph, global_collection, user_id, other_id
):
    outbox, _memory_service, canonical_index, vault_index, second_brain = helpers
    user_receipt = await outbox.record_consent(user_id=user_id, tenant_id=TENANT, granted=True)
    other_receipt = await outbox.record_consent(
        user_id=other_id, tenant_id=OTHER_TENANT, granted=True
    )
    db.table("user_profiles").insert(
        [
            {
                "user_id": user_id,
                "tenant_id": TENANT,
                "preferred_language": "en",
                "spiritual_level": "seeker",
            },
            {
                "user_id": other_id,
                "tenant_id": OTHER_TENANT,
                "preferred_language": "te",
                "spiritual_level": "beginner",
            },
        ]
    ).execute()
    db.table("memory_outbox").insert(
        [
            {
                "user_id": user_id,
                "tenant_id": TENANT,
                "session_id": "synthetic-recovery-user",
                "consent_receipt_id": user_receipt["id"],
                "payload": {"synthetic": True},
            },
            {
                "user_id": other_id,
                "tenant_id": OTHER_TENANT,
                "session_id": "synthetic-recovery-other",
                "consent_receipt_id": other_receipt["id"],
                "payload": {"synthetic": True},
            },
        ]
    ).execute()
    db.table("user_episodes").insert(
        [
            {"user_id": user_id, "tenant_id": TENANT, "content": "synthetic episode"},
            {"user_id": other_id, "tenant_id": OTHER_TENANT, "content": "preserved episode"},
        ]
    ).execute()
    vector = [1.0] + [0.0] * 1023
    qdrant.create_collection(
        global_collection,
        vectors_config=models.VectorParams(size=1024, distance=models.Distance.COSINE),
    )
    qdrant.upsert(
        global_collection,
        [
            models.PointStruct(id=str(uuid.uuid4()), vector=vector, payload={"user_id": uid})
            for uid in (user_id, other_id)
        ],
        wait=True,
    )
    for uid, tenant in ((user_id, TENANT), (other_id, OTHER_TENANT)):
        await canonical_index.upsert(uid, str(uuid.uuid4()), vector, "reflection", tenant_id=tenant)
        await vault_index.upsert(uid, str(uuid.uuid4()), vector, "reflection")
        if not (await second_brain.provision_vault(uid))["created"]:
            raise AssertionError("Expected a newly provisioned disposable vault")
    redis.set(f"ephemeral:{TENANT}:{user_id}:private", "synthetic")
    redis.set(f"ephemeral:{OTHER_TENANT}:{other_id}:private", "preserve")
    with graph.session() as session:
        session.run(
            "CREATE (:User {id: $uid}), (:GlobalMemory {id: $mid, user_id: $uid}), "
            "(:User {id: $other}), (:GlobalMemory {id: $omid, user_id: $other})",
            uid=user_id,
            mid=str(uuid.uuid4()),
            other=other_id,
            omid=str(uuid.uuid4()),
        ).consume()


async def _delete_through_route(container, user_id, tenant, authorization):
    app = FastAPI()
    app.include_router(memory.router, prefix="/api")
    app.dependency_overrides[get_container_async] = lambda: container
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        response = await http.delete("/api/memory/all", headers=authorization(user_id, tenant))
    app.dependency_overrides.clear()
    if response.status_code != 200:
        raise AssertionError(
            f"Actual account-erasure route did not complete: {response.status_code} {response.text}"
        )
    body = response.json()
    if body.get("status") != "completed" or body.get("failures") != []:
        raise AssertionError(f"Actual account-erasure route returned an incomplete result: {body}")
    return str(body["receipt_id"]), body["deleted"]


def _read_one(db, table, columns, key, value):
    result = db.table(table).select(columns).eq(key, value).single().execute().data
    if not result:
        raise AssertionError("Expected the persisted synthetic receipt row")
    return result


def _require_receipt(receipt, receipt_id, counts):
    if (
        receipt.get("id") != receipt_id
        or receipt.get("user_id") != USER_ID
        or receipt.get("tenant_id") != "*"
        or receipt.get("status") != "completed"
        or receipt.get("store_counts") != counts
    ):
        raise AssertionError("Persisted synthetic receipt did not match the completed erasure")


def _assert_snapshot_pre_replay(
    db, receipt_id, *, qdrant=None, redis=None, graph=None, collections=()
):
    if _count(db, "user_profiles", USER_ID) != 1 or _count(db, "user_profiles", OTHER_ID) != 1:
        raise AssertionError("Restored pre-erasure state does not contain both synthetic controls")
    if _count(db, "memory_outbox", USER_ID) != 1 or _count(db, "user_episodes", USER_ID) != 1:
        raise AssertionError("Restored snapshot omitted the erased user's synthetic state")
    if _count(db, "memory_deletion_receipts", USER_ID) != 1:
        raise AssertionError("Actual post-snapshot receipt was not imported before replay")
    if (
        _read_one(
            db,
            "memory_deletion_receipts",
            "id,user_id,tenant_id,status,store_counts",
            "id",
            receipt_id,
        ).get("status")
        != "completed"
    ):
        raise AssertionError("Imported post-snapshot receipt is not complete")
    if qdrant is not None:
        global_collection, canonical_collection, vault_collection = collections
        for collection in collections:
            if (
                _count_user(qdrant, collection, USER_ID) != 1
                or _count_user(qdrant, collection, OTHER_ID) != 1
            ):
                raise AssertionError("Restored vector snapshot omitted a synthetic control")
        if redis.get(f"ephemeral:{TENANT}:{USER_ID}:private") != "synthetic":
            raise AssertionError("Restored Redis snapshot omitted the private synthetic key")
        if redis.get(f"ephemeral:{OTHER_TENANT}:{OTHER_ID}:private") != "preserve":
            raise AssertionError("Restored Redis snapshot omitted the unrelated control key")
        with graph.session() as session:
            counts = session.run(
                "MATCH (n) WHERE n.id = $uid OR n.user_id = $uid RETURN count(n) AS n",
                uid=USER_ID,
            ).single()["n"]
            preserved = session.run(
                "MATCH (n) WHERE n.id = $uid OR n.user_id = $uid RETURN count(n) AS n",
                uid=OTHER_ID,
            ).single()["n"]
        if counts != 2 or preserved != 2:
            raise AssertionError("Restored Memgraph snapshot omitted a synthetic control")


def _capture_projection_snapshot(qdrant, redis, graph, collections):
    """Capture only known synthetic fixtures before the source erasure runs."""
    vector_state = {}
    for collection in collections:
        records, _next = qdrant.scroll(
            collection_name=collection,
            scroll_filter=models.Filter(
                should=[
                    models.FieldCondition(key="user_id", match=models.MatchValue(value=USER_ID)),
                    models.FieldCondition(key="user_id", match=models.MatchValue(value=OTHER_ID)),
                ]
            ),
            with_payload=True,
            with_vectors=True,
            limit=20,
        )
        vector_state[collection] = [
            {
                "id": str(record.id),
                "vector": record.vector,
                "payload": record.payload,
            }
            for record in records
        ]
        if len(vector_state[collection]) != 2:
            raise AssertionError("Fixture Qdrant snapshot did not capture both controls")

    redis_state = {}
    for key in (
        f"ephemeral:{TENANT}:{USER_ID}:private",
        f"ephemeral:{OTHER_TENANT}:{OTHER_ID}:private",
    ):
        payload = redis.dump(key)
        ttl = redis.pttl(key)
        if payload is None or ttl == -2:
            raise AssertionError("Fixture Redis snapshot missed a seeded control key")
        redis_state[key] = {"dump": base64.b64encode(payload).decode("ascii"), "pttl": ttl}

    with graph.session() as session:
        result = session.run(
            "MATCH (n) WHERE n.id IN $ids OR n.user_id IN $ids "
            "RETURN labels(n) AS labels, properties(n) AS properties",
            ids=[USER_ID, OTHER_ID],
        )
        graph_state = [dict(row) for row in result]
    if len(graph_state) != 4:
        raise AssertionError("Fixture Memgraph snapshot did not capture both user controls")

    snapshot_path = SCRATCH / "projection_snapshot.json"
    snapshot_path.write_text(
        json.dumps(
            {"qdrant": vector_state, "redis": redis_state, "memgraph": graph_state},
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    snapshot_path.chmod(0o600)


def _restore_projection_snapshot(qdrant, redis, graph, collections):
    """Restore synthetic pre-erasure projection rows into separate target stores."""
    state = json.loads((SCRATCH / "projection_snapshot.json").read_text(encoding="utf-8"))
    if set(state) != {"qdrant", "redis", "memgraph"}:
        raise AssertionError("Projection snapshot manifest has an unexpected shape")
    if set(state["qdrant"]) != set(collections):
        raise AssertionError("Projection snapshot collection set does not match this fixture")

    for collection, records in state["qdrant"].items():
        if collection == collections[0]:
            vectors_config = models.VectorParams(size=1024, distance=models.Distance.COSINE)
        else:
            vectors_config = models.VectorParams(
                size=1024, distance=models.Distance.COSINE, on_disk=True
            )
        qdrant.create_collection(collection, vectors_config=vectors_config)
        qdrant.upsert(
            collection,
            [
                models.PointStruct(
                    id=record["id"], vector=record["vector"], payload=record["payload"]
                )
                for record in records
            ],
            wait=True,
        )
    for key, record in state["redis"].items():
        redis.restore(
            key,
            max(0, int(record["pttl"])),
            base64.b64decode(record["dump"], validate=True),
            replace=True,
        )
    with graph.session() as session:
        for record in state["memgraph"]:
            labels = set(record.get("labels", []))
            props = record.get("properties", {})
            if labels == {"User"}:
                session.run("CREATE (:User {id: $id})", id=props["id"]).consume()
            elif labels == {"GlobalMemory"}:
                session.run(
                    "CREATE (:GlobalMemory {id: $id, user_id: $user_id})",
                    id=props["id"],
                    user_id=props["user_id"],
                ).consume()
            else:
                raise AssertionError("Projection snapshot contains an unexpected graph label")


def _assert_erased(
    db, qdrant, redis, graph, global_collection, canonical_collection, vault_collection
):
    for table in ("user_profiles", "memory_outbox", "user_episodes", "user_brain_keys"):
        if _count(db, table, USER_ID) != 0 or _count(db, table, OTHER_ID) == 0:
            raise AssertionError("Account-erasure replay failed isolation verification")
    for collection in (global_collection, canonical_collection, vault_collection):
        if (
            _count_user(qdrant, collection, USER_ID) != 0
            or _count_user(qdrant, collection, OTHER_ID) == 0
        ):
            raise AssertionError("Account-erasure replay failed vector isolation verification")
    if redis.exists(f"ephemeral:{TENANT}:{USER_ID}:private") != 0:
        raise AssertionError("Account-erasure replay left a synthetic Redis key")
    if redis.get(f"ephemeral:{OTHER_TENANT}:{OTHER_ID}:private") != "preserve":
        raise AssertionError("Account-erasure replay changed the unrelated synthetic Redis key")
    with graph.session() as session:
        erased = session.run(
            "MATCH (n) WHERE n.id = $uid OR n.user_id = $uid RETURN count(n) AS n",
            uid=USER_ID,
        ).single()["n"]
        preserved = session.run(
            "MATCH (n) WHERE n.id = $uid OR n.user_id = $uid RETURN count(n) AS n",
            uid=OTHER_ID,
        ).single()["n"]
    if erased != 0 or preserved != 2:
        raise AssertionError("Account-erasure replay failed Memgraph isolation verification")


def _count(db, table, user_id):
    return len(db.table(table).select("user_id").eq("user_id", user_id).execute().data or [])


def _count_user(qdrant, collection, user_id):
    result = qdrant.count(
        collection_name=collection,
        count_filter=models.Filter(
            must=[models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id))]
        ),
        exact=True,
    )
    return int(result.count)


async def _ordinary_user(*_args):
    return False


def _assert_fixture_environment() -> None:
    if os.environ.get("ERASURE_RESTORE_REPLAY_FIXTURE") != "1":
        raise RuntimeError("Receipt replay requires the explicit disposable fixture sentinel")
    expected = {
        "ERASURE_RESTORE_SOURCE_URL": "http://source-rest:3000",
        "ERASURE_RESTORE_TARGET_URL": "http://restore-rest:3000",
        "ERASURE_RESTORE_REDIS_URL": "redis://chat-redis:6379/12",
        "ERASURE_RESTORE_QDRANT_URL": "http://qdrant:6333",
        "ERASURE_RESTORE_GRAPH_URI": "bolt://memgraph:7687",
        "ERASURE_RESTORE_TARGET_REDIS_URL": "redis://restore-redis:6379/12",
        "ERASURE_RESTORE_TARGET_QDRANT_URL": "http://restore-qdrant:6333",
        "ERASURE_RESTORE_TARGET_GRAPH_URI": "bolt://restore-memgraph:7687",
    }
    if any(os.environ.get(key) != value for key, value in expected.items()):
        raise RuntimeError(
            "Refusing receipt replay outside the exact isolated Compose service URLs"
        )


def _write_marker(name: str, value: str = "ready") -> None:
    (SCRATCH / name).write_text(value, encoding="utf-8")


def _wait_for_marker(name: str) -> None:
    deadline = time.monotonic() + 300
    marker = SCRATCH / name
    while not marker.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for disposable restore marker {name}")
        time.sleep(0.25)


async def _wait_for_restored_receipt_table(
    base_url: str, table: str = "memory_deletion_receipts"
) -> None:
    deadline = time.monotonic() + 30
    async with AsyncClient(timeout=2) as client:
        while time.monotonic() < deadline:
            try:
                response = await client.get(
                    f"{base_url}/{table}",
                    # select=* (not id): restore_serving_fence keys on `singleton`,
                    # so select=id answered 400 and the wait never succeeded.
                    params={"select": "*", "limit": "0"},
                )
                if response.status_code == 200:
                    return
            except Exception:
                pass
            await asyncio.sleep(0.25)
    raise TimeoutError(f"Restored PostgREST table {table} never entered its schema cache")

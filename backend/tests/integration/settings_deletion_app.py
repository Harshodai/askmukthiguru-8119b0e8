"""Seeker-live harness app plus the production account cancel-flow router.

Why: the Settings "Delete Account" dialog walks the real retention flow
(/api/account/cancel-intent, exit-survey, save-offer) before it reaches the Edge
delete. The seeker-live harness mounts only memory/chat routers, so those calls would
404 and the dialog could never reach "Permanently Delete". The router is production
code; it persists through Supabase with the caller's own JWT (RLS), like production.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID

from fastapi import Header, HTTPException

from app import dependencies
from app.api import cancel_flow
from app.config import settings
from services.compliance_logger import _audit_directories
from tests.integration.seeker_live_app import app

app.include_router(cancel_flow.router, prefix="/api")

_FIXTURE_KEY = "settings-deletion-fixture-only"


@app.post("/__test/mirror-auth-user/{user_id}")
def mirror_auth_user(user_id: UUID, x_fixture_key: str = Header("")) -> dict[str, str]:
    """Fixture only (keyed, disposable loopback DB): mirror a real Auth user id into the
    backend's disposable auth.users shell so receipt/consent FKs resolve."""
    if x_fixture_key != _FIXTURE_KEY:
        raise HTTPException(404, "Not found")
    dependencies._container.supabase_client.rpc(
        "fixture_mirror_auth_user", {"p_id": str(user_id)}
    ).execute()
    return {"mirrored": str(user_id)}


def _check_key(key: str) -> None:
    if key != _FIXTURE_KEY:
        raise HTTPException(404, "Not found")


@app.post("/__test/seed-backend-stores/{user_id}")
async def seed_backend_stores(user_id: UUID, x_fixture_key: str = Header("")) -> dict[str, bool]:
    """Fixture only: put personal data for one user into every disposable backend store the
    real purge covers, written through the production services (not raw store pokes), so
    the journey can prove the purge empties them. Postgres rows go through a SECURITY
    DEFINER helper because service_role cannot INSERT into the legacy memory tables."""
    _check_key(x_fixture_key)
    c = dependencies._container
    uid, mark = str(user_id), f"private reflection of {user_id}"
    ms = c.memory_service
    await asyncio.to_thread(ms.ensure_global_memory_collection)
    await ms.set_ephemeral(uid, "session:s1:note", {"text": mark})
    # One call writes the Qdrant point and the Memgraph (:User)-[:HAS_MEMORY]->(:GlobalMemory).
    vector_and_graph = await ms.set_global_memory(
        uid, mark, [0.01] * settings.embedding_dimension, use_global_memory=True
    )
    c.supabase_client.rpc("fixture_seed_backend_memory", {"p_id": uid}).execute()
    # JSONL compliance log: a legacy record carrying the raw user id, which erasure must scrub.
    c.compliance_logger.log_interaction(
        tenant_id="oneness",
        user_id=uid,
        session_id="fixture-session",
        action="chat",
        model="fixture",
        system_prompt="s",
        user_prompt="p",
        response="r",
    )
    return {"vector_and_graph_written": bool(vector_and_graph)}


@app.get("/__test/backend-residue/{user_id}")
async def backend_residue(user_id: UUID, x_fixture_key: str = Header("")) -> dict[str, object]:
    """Fixture only: read-only count of what each real backend store still holds for a user,
    plus the erasure receipt, read straight from the stores (not from the purge response)."""
    _check_key(x_fixture_key)
    from qdrant_client.http import models

    c = dependencies._container
    uid = str(user_id)

    def _scan() -> dict[str, object]:
        qdrant = c.qdrant_client.count(
            collection_name="global_memory",
            exact=True,
            count_filter=models.Filter(
                must=[models.FieldCondition(key="user_id", match=models.MatchValue(value=uid))]
            ),
        ).count
        with c.memory_service._get_neo4j().session() as session:
            graph = session.run(
                "OPTIONAL MATCH (u:User {id: $u}) OPTIONAL MATCH (m:GlobalMemory {user_id: $u}) "
                "RETURN count(DISTINCT u) + count(DISTINCT m) AS n",
                u=uid,
            ).single()["n"]
        redis = len(list(c.redis_client.scan_iter(match=f"ephemeral:*:{uid}:*")))
        pg = {
            t: len(c.supabase_client.table(t).select("user_id").eq("user_id", uid).execute().data)
            for t in ("guru_memories", "guru_core_memory")
        }
        # Raw user id left in any JSONL audit file (primary + fallback dirs).
        jsonl = sum(
            uid in f.read_text(encoding="utf-8")
            for d in _audit_directories(c.compliance_logger._audit_dir)
            for f in Path(d).glob("*.jsonl")
        )
        receipts = (
            c.supabase_client.table("memory_deletion_receipts")
            .select("status,store_counts")
            .eq("user_id", uid)
            .execute()
            .data
        )
        return {
            "qdrant": qdrant,
            "memgraph": graph,
            "redis": redis,
            "postgres": pg,
            "jsonl_files_with_user_id": jsonl,
            "receipts": receipts,
        }

    return await asyncio.to_thread(_scan)

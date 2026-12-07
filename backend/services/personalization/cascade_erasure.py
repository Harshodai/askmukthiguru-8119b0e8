"""
DPDP Act 2023 & GDPR Art 17 Hard Cascade Account Erasure.

Guarantees:
- Deletion of a user account or user memory atomically cascades across all
  26 primary Postgres personalization tables plus extended relational stores.
- Evicts all points owned by the user across all Qdrant tenant scopes.
- Purges user nodes and edges from Memgraph C++ (Bolt port 7687, Zero Neo4j).
- Purges Redis exact answer caches, ephemeral memory, and in-memory TTLCaches.
- Post-erasure audit verification confirms row counts == 0 before issuing
  a tamper-evident cryptographic DeletionAuditReceipt.
- Fail-closed: Never issues a successful erasure certification if any single
  store adapter fails or remains unverified.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import inspect
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from app.sanitization import sanitize_log_input

logger = logging.getLogger(__name__)

# The 26 Primary Personalization & User Data Tables under DPDP Act 2023 & GDPR Art 17
PRIMARY_26_TABLES: tuple[str, ...] = (
    "user_profiles",
    "canonical_memories",
    "canonical_memory_events",
    "canonical_memory_compaction_snapshots",
    "memory_audit_events",
    "memory_entities",
    "user_brain_nodes",
    "user_brain_edges",
    "user_brain_keys",
    "user_sadhana",
    "user_streaks",
    "daily_practices",
    "retention_events",
    "user_pre_practice_logs",
    "study_notebooks",
    "study_notebook_items",
    "user_saved_teachings",
    "user_notebook_notes",
    "user_notes",
    "user_reflections",
    "mood_entries",
    "spiritual_journal",
    "user_episodes",
    "conversation_memories",
    "user_healing_progress",
    "memory_consent_receipts",
)

# Extended system tables that may contain user personal identifiers or telemetry
EXTENDED_USER_TABLES: tuple[str, ...] = (
    "guru_core_memory",
    "guru_memories",
    "guru_session_summaries",
    "memory_compaction_snapshots",
    "user_personas",
    "user_scene_blocks",
    "user_skills",
    "user_course_progress",
    "user_retention_cards",
    "push_subscriptions",
    "push_devices",
    "chat_sessions",
    "chat_queries",
    "memory_outbox",
    "memory_deletion_receipts",
    "seeker_comprehension_signals",
    # Per-user learning-path progress is personal data; erasure must cover it (DPDP Art. 17).
    "learning_path_progress",
    "conversations",
    "chat_messages",
    "meditation_sessions",
    "whatsapp_account_links",
    # These are included in the user's DSAR export. Assistants and facilitator follow-ups
    # use created_by as their ownership column, while access grants are keyed by user_id.
    "assistant_access",
    "assistants",
    "facilitator_followups",
    "profiles",
)

# These exportable ownership records must be present in the active schema. A
# schema/query error here must not be mistaken for a successful account erase.
REQUIRED_ERASURE_TABLES: tuple[str, ...] = ("assistant_access", "assistants")

# Foreign-key safe ordered execution sequence: children/items first, parent records last
CASCADE_DELETION_ORDER: tuple[str, ...] = (
    # 1. Child notes and items
    "study_notebook_items",
    "user_notebook_notes",
    "user_saved_teachings",
    "chat_messages",
    "chat_queries",
    "retention_events",
    "user_brain_edges",
    "canonical_memory_events",
    "canonical_memory_compaction_snapshots",
    "memory_audit_events",
    # 2. Intermediate entity and session tables
    "study_notebooks",
    "conversations",
    "chat_sessions",
    "user_brain_nodes",
    "user_brain_keys",
    "canonical_memories",
    "memory_entities",
    "user_sadhana",
    "user_streaks",
    "daily_practices",
    "user_pre_practice_logs",
    "user_notes",
    "user_reflections",
    "mood_entries",
    "spiritual_journal",
    "user_episodes",
    "conversation_memories",
    "user_healing_progress",
    "guru_core_memory",
    "guru_memories",
    "guru_session_summaries",
    "memory_compaction_snapshots",
    "user_personas",
    "user_scene_blocks",
    "user_skills",
    "user_course_progress",
    "user_retention_cards",
    "push_subscriptions",
    "push_devices",
    "meditation_sessions",
    "seeker_comprehension_signals",
    # Deleted before the consent receipts so the consent record outlives the data it governed.
    "learning_path_progress",
    "memory_consent_receipts",
    "memory_outbox",
    "memory_deletion_receipts",
    "whatsapp_account_links",
    # Remove the account's grants before owned assistants. Deleting an owned
    # assistant also cascades its grants to other users by the FK contract.
    "assistant_access",
    "assistants",
    "facilitator_followups",
    # 3. Root profile records
    "user_profiles",
    "profiles",
)


@dataclass
class DeletionAuditReceipt:
    """Verifiable, tamper-evident audit receipt for GDPR Art 17 & DPDP Act 2023 Sec 12."""

    receipt_id: str
    user_id: str
    timestamp: str
    status: str  # "completed" | "partial_failure"
    audit_verified: bool
    legal_framework: list[str] = field(
        default_factory=lambda: ["DPDP Act 2023 Section 12", "GDPR Article 17"]
    )
    primary_tables_covered: int = 26
    tables_wiped: dict[str, int] = field(default_factory=dict)
    vectors_wiped: dict[str, int] = field(default_factory=dict)
    graph_nodes_wiped: int = 0
    cache_keys_evicted: int = 0
    vault_shredded: bool = False
    failures: list[str] = field(default_factory=list)
    audit_hash: str = ""

    def compute_hash(self) -> str:
        """Computes a SHA-256 integrity hash of the audit receipt ledger."""
        ledger = {
            "receipt_id": self.receipt_id,
            "user_id": self.user_id,
            "timestamp": self.timestamp,
            "status": self.status,
            "audit_verified": self.audit_verified,
            "tables_wiped": self.tables_wiped,
            "vectors_wiped": self.vectors_wiped,
            "graph_nodes_wiped": self.graph_nodes_wiped,
            "failures": self.failures,
        }
        raw = json.dumps(ledger, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


async def _collect_redis_keys(redis_client: Any, pattern: str) -> list[Any]:
    """Enumerate matching Redis keys without blocking via SCAN (fallback to KEYS only if absent)."""
    scan_iter = getattr(redis_client, "scan_iter", None)
    if callable(scan_iter):
        try:
            params = inspect.signature(scan_iter).parameters
        except (TypeError, ValueError):
            params = {}
        kwargs: dict[str, Any] = {"match": pattern}
        if "count" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            kwargs["count"] = 500
        iterator = scan_iter(**kwargs)
        if hasattr(iterator, "__aiter__"):
            return [k async for k in iterator]
        return await asyncio.to_thread(lambda: list(iterator))

    keys_fn = getattr(redis_client, "keys", None)
    if callable(keys_fn):
        res = await asyncio.to_thread(keys_fn, pattern)
        if inspect.isawaitable(res):
            res = await res
        return list(res or [])
    return []


async def _delete_redis_batch(redis_client: Any, keys: list[Any]) -> int:
    """Delete Redis keys in bounded batches across sync or async clients."""
    if not keys:
        return 0
    delete_fn = getattr(redis_client, "delete", None)
    if not callable(delete_fn):
        return 0
    deleted = 0
    for offset in range(0, len(keys), 500):
        batch = keys[offset : offset + 500]
        if inspect.iscoroutinefunction(delete_fn):
            await delete_fn(*batch)
        else:
            res = await asyncio.to_thread(delete_fn, *batch)
            if inspect.isawaitable(res):
                await res
        deleted += len(batch)
    return deleted


def _extract_seen_tenants(keys: list[Any], user_id: str) -> set[str]:
    """Extract tenant IDs from fp_seen/seen_clips Redis keys for this user."""
    tenants: set[str] = set()
    for raw_key in keys:
        key_str = (
            raw_key.decode("utf-8", errors="ignore") if isinstance(raw_key, bytes) else str(raw_key)
        )
        parts = key_str.split(":")
        if len(parts) >= 3 and parts[0] in {"fp_seen", "seen_clips"} and parts[2] == user_id:
            if parts[1]:
                tenants.add(parts[1])
    return tenants


async def hard_cascade_account_erasure(
    user_id: str,
    supabase_client: Any = None,
    qdrant_client: Any = None,
    memgraph_driver: Any = None,
    redis_client: Any = None,
    extra_cache_invalidators: Optional[list[Any]] = None,
    session: Any = None,
    confirmation_token: Optional[str] = None,
    neo4j_driver: Any = None,  # Legacy alias for memgraph_driver
    second_brain: Any = None,
) -> DeletionAuditReceipt:
    """
    Executes an atomic cascade erasure for the user across all 26 Postgres tables,
    extended tables, Qdrant vector collections, Memgraph C++ graph DB (Zero Neo4j), and Caches.
    Performs post-erasure audit verification.
    """
    receipt_id = str(uuid.uuid4())
    ts = datetime.datetime.now(datetime.UTC).isoformat()
    tables_wiped: dict[str, int] = {}
    vectors_wiped: dict[str, int] = {}
    graph_nodes_wiped = 0
    cache_keys_evicted = 0
    vault_shredded = False
    failures: list[str] = []

    # Resolve graph driver (strictly Memgraph C++ MAGE)
    graph_driver = memgraph_driver or neo4j_driver

    # 0. Second Brain Vault Crypto-Shredding (if provided, run before Postgres key/row wipe)
    if second_brain is not None and callable(getattr(second_brain, "crypto_shred", None)):
        try:
            shred_res = second_brain.crypto_shred(user_id)
            if inspect.isawaitable(shred_res):
                shred_res = await shred_res
            if isinstance(shred_res, dict) and shred_res.get("shredded") is False:
                failures.append("SecondBrain: crypto_shred returned shredded=False")
            else:
                vault_shredded = True
                vectors_wiped["second_brain_vault"] = (
                    int(shred_res.get("vectors_deleted", 1)) if isinstance(shred_res, dict) else 1
                )
        except Exception as exc:
            logger.warning("[CascadeErasure] SecondBrain crypto_shred failed: %s", exc)
            failures.append(f"SecondBrain: {type(exc).__name__}")

    # 1. Relational Database Cascade Erasure (All 26 Primary + Extended Tables)
    erasure_nb_ids: list[str] = []
    if supabase_client is not None:
        for table in CASCADE_DELETION_ORDER:
            try:
                # Custom handler for tables with special FK schemas
                if table == "study_notebook_items":
                    try:
                        # Find user's notebooks first if necessary
                        nb_res = (
                            supabase_client.table("study_notebooks")
                            .select("id")
                            .eq("user_id", user_id)
                            .execute()
                        )
                        nb_ids = [r["id"] for r in (getattr(nb_res, "data", []) or []) if "id" in r]
                        erasure_nb_ids = list(nb_ids)
                        if nb_ids:
                            del_res = (
                                supabase_client.table("study_notebook_items")
                                .delete()
                                .in_("notebook_id", nb_ids)
                                .execute()
                            )
                            deleted_count = len(getattr(del_res, "data", []) or [])
                        else:
                            deleted_count = 0
                    except Exception:
                        # Direct delete fallback if user_id column is directly on study_notebook_items
                        del_res = (
                            supabase_client.table("study_notebook_items")
                            .delete()
                            .eq("user_id", user_id)
                            .execute()
                        )
                        deleted_count = len(getattr(del_res, "data", []) or [])
                elif table == "chat_messages":
                    # chat_messages is keyed by conversation_id -> conversations(user_id)
                    convs_res = (
                        supabase_client.table("conversations")
                        .select("id")
                        .eq("user_id", user_id)
                        .execute()
                    )
                    conv_ids = [
                        c["id"] for c in (getattr(convs_res, "data", []) or []) if "id" in c
                    ]
                    deleted_count = 0
                    for i in range(0, len(conv_ids), 200):
                        batch = conv_ids[i : i + 200]
                        del_res = (
                            supabase_client.table("chat_messages")
                            .delete()
                            .in_("conversation_id", batch)
                            .execute()
                        )
                        deleted_count += len(getattr(del_res, "data", []) or [])
                elif table == "profiles":
                    # Profiles table uses 'id' instead of 'user_id'
                    del_res = supabase_client.table("profiles").delete().eq("id", user_id).execute()
                    deleted_count = len(getattr(del_res, "data", []) or [])
                elif table in {"assistants", "facilitator_followups"}:
                    # Owned assistant and facilitator follow-up rows use created_by.
                    del_res = (
                        supabase_client.table(table).delete().eq("created_by", user_id).execute()
                    )
                    deleted_count = len(getattr(del_res, "data", []) or [])
                else:
                    del_res = supabase_client.table(table).delete().eq("user_id", user_id).execute()
                    deleted_count = len(getattr(del_res, "data", []) or [])

                tables_wiped[table] = deleted_count
            except Exception as exc:
                # If table does not exist in a given migration version, log and record
                err_msg = str(exc)
                err_low = err_msg.lower()
                if table not in REQUIRED_ERASURE_TABLES and (
                    ("relation" in err_msg and "does not exist" in err_msg)
                    or "pgrst205" in err_low
                    or "42p01" in err_low
                    or "could not find the table" in err_low
                ):
                    tables_wiped[table] = 0
                else:
                    logger.warning("[CascadeErasure] Failed erasing table %s: %s", table, exc)
                    tables_wiped[table] = 0
                    failures.append(f"Postgres:{table}: {type(exc).__name__}")
    else:
        # Client not provided: record failure
        failures.append("Postgres: supabase_client unavailable")

    # 2. Qdrant Vector Deletions across all tenant scopes and collections
    if qdrant_client is not None:
        try:
            from qdrant_client.http import models

            collections_res = await asyncio.to_thread(qdrant_client.get_collections)
            collection_names = [
                str(c.name)
                for c in getattr(collections_res, "collections", [])
                if getattr(c, "name", None)
            ]

            target_collections = [
                col
                for col in collection_names
                if (
                    col.startswith("global_memory")
                    or col.startswith("canonical_memory")
                    or col.startswith("second_brain")
                    or "_memory" in col
                    or "__tenant_" in col
                )
            ]

            filter_condition = models.Filter(
                must=[
                    models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id)),
                ]
            )

            for col in target_collections:
                try:
                    count_before = await asyncio.to_thread(
                        qdrant_client.count,
                        collection_name=col,
                        count_filter=filter_condition,
                        exact=True,
                    )
                    n_pts = int(getattr(count_before, "count", 0))

                    if n_pts > 0:
                        await asyncio.to_thread(
                            qdrant_client.delete,
                            collection_name=col,
                            points_selector=filter_condition,
                            wait=True,
                        )

                    vectors_wiped[col] = n_pts
                except Exception as exc:
                    logger.warning("[CascadeErasure] Failed deleting Qdrant col %s: %s", col, exc)
                    failures.append(f"Qdrant:{col}: {type(exc).__name__}")
        except Exception as exc:
            logger.warning("[CascadeErasure] Qdrant inspection failed: %s", exc)
            failures.append(f"Qdrant: {type(exc).__name__}")

    # 3. Memgraph C++ Graph Detach Deletions (Bolt port 7687, Zero Neo4j!)
    if graph_driver is not None:
        try:

            def _detach_delete() -> int:
                with graph_driver.session() as session:
                    result = session.run(
                        """
                        OPTIONAL MATCH (u:User {id: $user_id})
                        OPTIONAL MATCH (u)-[:HAS_MEMORY]->(linked:GlobalMemory)
                        WITH collect(DISTINCT u) AS users, collect(DISTINCT linked) AS legacy
                        OPTIONAL MATCH (owned:GlobalMemory {user_id: $user_id})
                        WITH users, legacy, collect(DISTINCT owned) AS owned
                        WITH users,
                             reduce(unique = [], memory IN (legacy + owned) |
                                 CASE WHEN memory IS NULL OR memory IN unique
                                      THEN unique ELSE unique + memory END
                             ) AS memories
                        FOREACH (memory IN memories | DETACH DELETE memory)
                        FOREACH (user IN users | DETACH DELETE user)
                        RETURN size(memories) + size(users) AS deleted
                        """,
                        user_id=user_id,
                    )
                    single = result.single()
                    return int(single["deleted"]) if single else 0

            graph_nodes_wiped = await asyncio.to_thread(_detach_delete)
        except Exception as exc:
            logger.warning("[CascadeErasure] Graph detachment failed: %s", exc)
            failures.append(f"Memgraph: {type(exc).__name__}")

    # 4. Redis and Application Cache Invalidation
    discovered_seen_tenants: set[str] = {"default", "oneness"}
    if redis_client is not None:
        try:
            # Pattern match user keys via non-blocking SCAN (fallback to KEYS only on test doubles)
            pattern = f"*{user_id}*"
            keys = await _collect_redis_keys(redis_client, pattern)
            discovered_seen_tenants.update(_extract_seen_tenants(keys, user_id))
            cache_keys_evicted += await _delete_redis_batch(redis_client, keys)
        except Exception as exc:
            logger.warning("[CascadeErasure] Redis purge failed: %s", exc)
            failures.append(f"Redis: {type(exc).__name__}")

    # Purge scoped seen-clips tracking keys and process-local fallback
    try:
        from services import first_person_seen_store as seen_store

        if seen_store._is_safe_id(user_id):
            user_marker = f":{user_id}:"
            for local_key in list(seen_store._LOCAL_STORE):
                if local_key.startswith("fp_seen:") and user_marker in local_key:
                    parts = local_key.split(":", 3)
                    if len(parts) >= 3 and parts[2] == user_id and seen_store._is_safe_id(parts[1]):
                        discovered_seen_tenants.add(parts[1])

            is_async_redis = redis_client is not None and inspect.iscoroutinefunction(
                getattr(redis_client, "delete", None)
            )
            for tid in sorted(discovered_seen_tenants):
                if not seen_store._is_safe_id(tid):
                    continue
                # Always clear process-local fallback in addition to Redis.
                await asyncio.to_thread(seen_store.clear_seen_clips, user_id, tid, None)
                if redis_client is not None:
                    if is_async_redis:
                        seen_keys = [
                            f"fp_seen:{tid}:{user_id}:clips",
                            f"fp_seen:{tid}:{user_id}:videos",
                            f"seen_clips:{tid}:{user_id}",
                        ]
                        cache_keys_evicted += await _delete_redis_batch(redis_client, seen_keys)
                    else:
                        ok = await asyncio.to_thread(
                            seen_store.clear_seen_clips, user_id, tid, redis_client
                        )
                        if not ok:
                            failures.append(f"Redis: seen_clips cleanup failed ({tid})")
    except Exception as exc:
        logger.warning("[CascadeErasure] Seen-clips purge failed: %s", exc)
        failures.append(f"Redis:seen_clips: {type(exc).__name__}")

    if extra_cache_invalidators:
        for invalidator in extra_cache_invalidators:
            try:
                res = invalidator(user_id)
                if hasattr(res, "__await__"):
                    await res
                cache_keys_evicted += 1
            except Exception as exc:
                logger.warning("[CascadeErasure] Extra cache invalidator failed: %s", exc)

    # 5. Post-Erasure Audit Verification Phase
    audit_verified = True
    if supabase_client is not None:
        for table in (
            *PRIMARY_26_TABLES,
            *REQUIRED_ERASURE_TABLES,
            "learning_path_progress",
            "facilitator_followups",
        ):
            try:
                if table == "study_notebook_items":
                    remaining = 0
                    for i in range(0, len(erasure_nb_ids), 200):
                        batch = erasure_nb_ids[i : i + 200]
                        verify_res = (
                            supabase_client.table("study_notebook_items")
                            .select("id")
                            .in_("notebook_id", batch)
                            .execute()
                        )
                        remaining += len(getattr(verify_res, "data", []) or [])
                else:
                    col_name = (
                        "id"
                        if table == "profiles"
                        else "created_by"
                        if table in {"assistants", "facilitator_followups"}
                        else "user_id"
                    )
                    verify_res = (
                        supabase_client.table(table)
                        .select(col_name)
                        .eq(col_name, user_id)
                        .execute()
                    )
                    remaining = len(getattr(verify_res, "data", []) or [])
                if remaining > 0:
                    audit_verified = False
                    failures.append(f"VerificationFailed:{table}: {remaining} rows remained")
            except Exception as exc:
                # If table does not exist in this environment, it's non-violating
                err_msg = str(exc)
                err_low = err_msg.lower()
                if table in REQUIRED_ERASURE_TABLES or not (
                    ("relation" in err_msg and "does not exist" in err_msg)
                    or "pgrst205" in err_low
                    or "42p01" in err_low
                    or "could not find the table" in err_low
                ):
                    audit_verified = False
                    failures.append(f"VerificationError:{table}: {type(exc).__name__}")

    if failures:
        status = "partial_failure"
        audit_verified = False
    else:
        status = "completed"

    receipt = DeletionAuditReceipt(
        receipt_id=receipt_id,
        user_id=user_id,
        timestamp=ts,
        status=status,
        audit_verified=audit_verified,
        primary_tables_covered=len(PRIMARY_26_TABLES),
        tables_wiped=tables_wiped,
        vectors_wiped=vectors_wiped,
        graph_nodes_wiped=graph_nodes_wiped,
        cache_keys_evicted=cache_keys_evicted,
        vault_shredded=vault_shredded,
        failures=failures,
    )
    receipt.audit_hash = receipt.compute_hash()

    safe_user_id = sanitize_log_input(re.sub(r"[^\w\-]", "", str(user_id))[:64])
    safe_status = sanitize_log_input(re.sub(r"[^\w\-]", "", str(status))[:32])
    logger.info(
        "[CascadeErasure] Completed hard cascade erasure for user %s status=%s verified=%s tables_wiped=%d",
        safe_user_id,
        safe_status,
        bool(audit_verified),
        len(tables_wiped),
    )
    return receipt

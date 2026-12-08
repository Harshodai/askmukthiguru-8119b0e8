"""Canonical Memory REST API — Phase 12 of the Adaptive Memory System.

Provides authenticated CRUD for the canonical_memories table plus consent
management and GDPR export. Every endpoint enforces Supabase JWT auth and
user_id ownership via RLS + server-side filter (defense-in-depth).

Endpoints:
    GET    /memory/canonical          — list user's memories (paginated, filterable)
    POST   /memory/canonical          — add explicit memory
    PUT    /memory/canonical/{id}     — edit memory text
    DELETE /memory/canonical/{id}     — forget specific memory (soft-delete)
    DELETE /memory/canonical          — forget all memories (hard-delete for user)
    GET    /memory/canonical/reasons  — why was this remembered?
    POST   /memory/consent            — manage consent
    GET    /memory/export             — GDPR export
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.dependencies import (  # noqa: F401 (tests import get_container from here)
    ServiceContainer,
    get_container,
    get_container_async,
)
from app.memory_consent import require_active_memory_consent
from app.sanitization import sanitize_log_input
from services.auth_service import get_current_user_from_supabase
from services.cache.invalidation import invalidate_user_exact_cache
from services.personalization.restore_fence import require_restore_replay_complete
from services.tenant_context import TenantContext, get_tenant_id_from_user, set_tenant_from_request

logger = logging.getLogger(__name__)

# Restore fence: refuse (503) personal-data serving until post-restore erasure replay is verified.
router = APIRouter(
    tags=["CanonicalMemory"], dependencies=[Depends(require_restore_replay_complete)]
)


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class CanonicalMemoryCreate(BaseModel):
    """Payload for POST /memory/canonical."""

    statement: str = Field(
        ...,
        min_length=2,
        max_length=1000,
        description="Natural-language fact about the user.",
    )
    memory_type: str = Field(
        default="USER_EXPLICIT",
        description="Memory type (PROFILE, PREFERENCE, USER_EXPLICIT, etc.).",
    )
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    importance: float = Field(default=0.8, ge=0.0, le=1.0)
    sensitivity: str = Field(default="normal")
    fact_key: Optional[str] = Field(default=None)


class CanonicalMemoryUpdate(BaseModel):
    """Payload for PUT /memory/canonical/{id}."""

    statement: str = Field(
        ...,
        min_length=2,
        max_length=1000,
        description="Updated natural-language fact.",
    )
    version: Optional[int] = Field(
        default=None,
        description="Expected version for optimistic concurrency. If omitted, "
        "version check is skipped (user-initiated edit).",
    )
    # update_canonical_memory reads body.fact_key and writes it into
    # update_fields. Without the field declared here every successful PUT
    # raised AttributeError on the pydantic model and returned 500 — the
    # endpoint could not complete an update at all. Mirrors
    # CanonicalMemoryCreate.fact_key.
    fact_key: Optional[str] = Field(default=None)


class CanonicalMemoryResponse(BaseModel):
    """Single memory returned by list/detail endpoints."""

    id: str
    statement: str
    memory_type: str
    confidence: float
    importance: float
    sensitivity: str
    status: str
    fact_key: Optional[str] = None
    evidence_count: int = 1
    extraction_method: str = "user_explicit"
    source_conversation_id: Optional[str] = None
    created_at: str
    updated_at: str
    last_used_at: Optional[str] = None
    version: int = 1


class CanonicalMemoryListResponse(BaseModel):
    """Paginated list of memories."""

    memories: list[CanonicalMemoryResponse]
    total: int
    page: int
    page_size: int


class CanonicalMemoryReasonResponse(BaseModel):
    """Why was a specific memory remembered."""

    memory_id: str
    statement: str
    memory_type: str
    confidence: float
    extraction_method: str
    evidence: Optional[str] = None
    source_conversation_id: Optional[str] = None
    source_turn_index: Optional[int] = None
    created_at: str
    last_confirmed_at: Optional[str] = None
    evidence_count: int = 1


class ConsentRequest(BaseModel):
    """Payload for POST /memory/consent."""

    granted: bool
    consent_version: str = "memory-v1"


class GDPRExportResponse(BaseModel):
    """GDPR data export."""

    user_id: str
    exported_at: str
    memories: list[dict[str, Any]]
    consent_receipts: list[dict[str, Any]]
    audit_events: list[dict[str, Any]]
    total_memories: int = Field(description="Number of memory rows returned in this response.")
    snapshot_consistent: bool = Field(
        default=False,
        description=(
            "False: export sections are read independently and are not one database snapshot. "
            "A complete transactionally consistent export is not currently provided."
        ),
    )
    user_profile: Optional[dict[str, Any]] = None
    # None means the database did not provide a trustworthy exact count.
    memories_total_count: Optional[int] = None
    memories_truncated: Optional[bool] = None
    consent_receipts_total_count: Optional[int] = None
    consent_receipts_truncated: Optional[bool] = None
    audit_events_total_count: Optional[int] = None
    audit_events_truncated: Optional[bool] = None
    comprehension_signals: list[dict[str, Any]] = Field(default_factory=list)
    comprehension_signals_total_count: Optional[int] = None
    comprehension_signals_complete: Optional[bool] = None
    # Part of the user's portable data export (progress rows, tenant+user scoped).
    learning_path_progress: list[dict[str, Any]] = Field(default_factory=list)
    learning_path_progress_total_count: Optional[int] = None
    learning_path_progress_complete: Optional[bool] = None
    # Count agreement is limited to the queried sections and does not prove a snapshot.
    section_counts_match: bool = False
    # Other personal-data planes are not included or fully reconciled.
    export_complete: bool = False
    completeness_limitation: str = (
        "Queried section counts are not a snapshot; other personal-data stores "
        "are not included or fully reconciled."
    )
    page_size: int = 1000


class SeekerDashboardResponse(BaseModel):
    """Structured response for GET /memory/dashboard (Layer 4 SeekerCoreDashboard)."""

    user_id: str
    fingerprint: str
    spiritual_urgency: str
    seeker_journey_phase: str
    preferred_language: str
    name: Optional[str] = None
    pronouns: Optional[str] = None
    primary_tradition: Optional[str] = None
    core_values: list[str] = Field(default_factory=list)
    key_life_context: list[str] = Field(default_factory=list)
    growth_goals: list[str] = Field(default_factory=list)
    active_challenges: list[str] = Field(default_factory=list)
    last_session_topic: Optional[str] = None
    last_discussed_at: Optional[str] = None
    session_count: int = 0
    xml_prompt_block: str
    char_length: int
    estimated_tokens: int


class SeekerCoreResponse(BaseModel):
    """Response model for GET /memory/core compatibility endpoint."""

    id: str
    content: str
    fingerprint: str
    updated_at: str


class MemoryDreamRequest(BaseModel):
    """Payload for POST /memory/dream."""

    # The dreamer has no per-conversation limit (a cap on loaded transcripts would make
    # the grounding audit evict the uncapped memories), so unknown fields are rejected
    # rather than silently ignored.
    model_config = ConfigDict(extra="forbid")

    dry_run: bool = Field(
        default=False, description="Simulate dreaming without persisting changes."
    )


class MemoryDreamResponse(BaseModel):
    """Response model for POST /memory/dream."""

    user_id: str
    dry_run: bool
    status: str
    snapshot_id: str
    evicted_count: int
    superseded_count: int
    decayed_count: int
    active_remaining: int
    dashboard_updated: bool
    error: Optional[str] = None
    audit_event_ids: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _get_supabase(container: ServiceContainer):
    """Get the Supabase client or raise 501."""
    client = getattr(container, "supabase_client", None)
    if client is None:
        raise HTTPException(status_code=501, detail="Database not available")
    return client


def _row_to_response(row: dict) -> CanonicalMemoryResponse:
    """Convert a Supabase row dict to the API response model."""

    def _iso(val: Any) -> str:
        if val is None:
            return ""
        if isinstance(val, str):
            return val
        try:
            return val.isoformat()
        except Exception:
            return str(val)

    return CanonicalMemoryResponse(
        id=str(row.get("id", "")),
        statement=row.get("statement", ""),
        memory_type=row.get("memory_type", "USER_EXPLICIT"),
        confidence=float(row.get("confidence", 0.75)),
        importance=float(row.get("importance", 0.5)),
        sensitivity=row.get("sensitivity", "normal"),
        status=row.get("status", "active"),
        fact_key=row.get("fact_key"),
        evidence_count=int(row.get("evidence_count", 1)),
        extraction_method=row.get("extraction_method", "user_explicit"),
        source_conversation_id=row.get("source_conversation_id"),
        created_at=_iso(row.get("created_at")),
        updated_at=_iso(row.get("updated_at")),
        last_used_at=_iso(row.get("last_used_at")) if row.get("last_used_at") else None,
        version=int(row.get("version", 1)),
    )


def _validate_uuid(value: str, field_name: str = "id") -> str:
    """Validate and return a UUID string, raising 400 if invalid."""
    try:
        UUID(value)
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}")
    return value


# ---------------------------------------------------------------------------
# GET /memory/canonical — list user's memories
# ---------------------------------------------------------------------------


async def _index_memory_vector(container, memory_row: dict) -> None:
    """Embed a memory and upsert it into the canonical vector index.

    Without this the row exists in Postgres but is invisible to retrieval:
    `CanonicalMemoryRetriever` searches Qdrant for semantic candidates and falls
    back to an ILIKE over the statement, which only matches when the seeker
    happens to repeat the memory's own words. Verified 2026-09-12 — two stored
    memories, a directly relevant question, zero retrieved.

    Never raises: the memory is already saved, and a failed index must not turn
    a successful write into an error the way the missing audit table did.
    """
    try:
        integration = getattr(container, "canonical_memory_integration", None)
        if integration is None:
            return
        index = getattr(getattr(integration, "memory_retriever", None), "_vector_index", None)
        embedder = getattr(getattr(integration, "memory_retriever", None), "_embedder", None)
        statement = (memory_row.get("statement") or "").strip()
        if index is None or embedder is None or not statement:
            return
        # `CanonicalMemoryRetriever` stores an ASYNC CALLABLE here
        # (`async (text) -> list[float]`, wired as `_cm_embed` in container.py),
        # not the EmbeddingService object. Calling `.encode_batch` on it raised
        # AttributeError, the blanket handler below swallowed it, and no memory
        # was ever vector-indexed — retrieval silently fell back to ILIKE.
        if not callable(embedder):
            raise TypeError("canonical memory embedder is not callable")
        vector = await embedder(statement)
        await index.upsert(
            user_id=str(memory_row["user_id"]),
            memory_id=str(memory_row["id"]),
            vector=list(vector),
            memory_type=memory_row.get("memory_type") or "",
            status=memory_row.get("status") or "active",
            tenant_id=str(memory_row.get("tenant_id") or TenantContext.get()),
        )
        logger.info(
            "Indexed canonical memory %s for retrieval",
            sanitize_log_input(str(memory_row["id"])),
        )
    except Exception as exc:
        logger.warning(
            "Canonical memory vector index failed (non-fatal): %s",
            sanitize_log_input(str(exc)),
        )


async def _invalidate_after_commit(container, user_id: str, *, action: str) -> None:
    """Clear cached answers AFTER a canonical-memory write has committed.

    The write is already durable here, so a cache failure must not be reported
    as "failed to save/forget" — that invited a client retry that duplicated a
    create (and was reported as a 500 by the surrounding write handler). It is
    still surfaced, explicitly, because a stale cached answer may replay text
    derived from the previous memory state.
    """
    try:
        await invalidate_user_exact_cache(container, user_id)
    except Exception as exc:
        logger.error(
            "Cache invalidation failed after canonical memory was %s for user %s (%s)",
            action,
            sanitize_log_input(str(user_id)),
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "status": "committed_cache_invalidation_failed",
                "message": (
                    f"The memory was {action}, but cached answers could not be "
                    "invalidated. The change is stored; retry to clear cached answers "
                    "instead of repeating the write."
                ),
            },
        ) from exc


async def _deindex_memory_vector(
    container, user_id: str, memory_id: str, tenant_id: str | None = None
) -> None:
    """Drop a memory from the retrieval index; fail visibly if this cannot be verified."""
    integration = getattr(container, "canonical_memory_integration", None)
    index = getattr(getattr(integration, "memory_retriever", None), "_vector_index", None)
    if index is None:
        raise RuntimeError("Canonical memory vector index is unavailable")
    await index.delete(
        user_id=str(user_id),
        memory_id=str(memory_id),
        tenant_id=tenant_id or TenantContext.get(),
    )


@router.get("/memory/canonical", response_model=CanonicalMemoryListResponse)
async def list_canonical_memories(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    memory_type: Optional[str] = Query(None),
    status: str = Query("active"),
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> CanonicalMemoryListResponse:
    """List the authenticated user's canonical memories with pagination and filters.

    Enforces user_id ownership via RLS + server-side filter.
    """
    db = await _get_supabase(container)
    user_id = user["id"]

    try:
        query = (
            db.table("canonical_memories")
            .select("*", count="exact")
            .eq("user_id", user_id)
            .eq("tenant_id", TenantContext.get())
            .eq("status", status)
        )

        if memory_type:
            valid_types = {
                "PROFILE",
                "PREFERENCE",
                "COMMUNICATION_STYLE",
                "GOAL",
                "PROJECT",
                "INTEREST",
                "RELATIONSHIP",
                "USER_EXPLICIT",
                "TEMPORARY_CONTEXT",
                "REFLECTION",
            }
            if memory_type.upper() not in valid_types:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid memory_type: {memory_type}. "
                    f"Valid: {', '.join(sorted(valid_types))}",
                )
            query = query.eq("memory_type", memory_type.upper())

        offset = (page - 1) * page_size
        result = await asyncio.to_thread(
            lambda: (
                query.order("updated_at", desc=True).range(offset, offset + page_size - 1).execute()
            )
        )

        rows = getattr(result, "data", None) or []
        # count may be None when Supabase returns no rows
        total = getattr(result, "count", None) or len(rows)

        return CanonicalMemoryListResponse(
            memories=[_row_to_response(r) for r in rows],
            total=total,
            page=page,
            page_size=page_size,
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "Failed to list canonical memories for user %s", sanitize_log_input(user_id)
        )
        raise HTTPException(status_code=500, detail="Failed to retrieve memories")


# ---------------------------------------------------------------------------
# POST /memory/canonical — add explicit memory
# ---------------------------------------------------------------------------


@router.post("/memory/canonical", response_model=CanonicalMemoryResponse, status_code=201)
async def create_canonical_memory(
    body: CanonicalMemoryCreate,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> CanonicalMemoryResponse:
    """Add a new explicit memory for the authenticated user.

    Validates memory_type, enforces user_id ownership, and writes an
    audit event via the resolver.
    """
    db = await _get_supabase(container)
    user_id = user["id"]
    tenant_id = TenantContext.get()

    valid_types = {
        "PROFILE",
        "PREFERENCE",
        "COMMUNICATION_STYLE",
        "GOAL",
        "PROJECT",
        "INTEREST",
        "RELATIONSHIP",
        "USER_EXPLICIT",
        "TEMPORARY_CONTEXT",
        "REFLECTION",
    }
    mt = body.memory_type.upper()
    if mt not in valid_types:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid memory_type: {body.memory_type}. "
            f"Valid: {', '.join(sorted(valid_types))}",
        )

    valid_sensitivities = {"normal", "sensitive", "highly_sensitive"}
    if body.sensitivity not in valid_sensitivities:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid sensitivity: {body.sensitivity}. "
            f"Valid: {', '.join(sorted(valid_sensitivities))}",
        )

    await require_active_memory_consent(container, user_id)
    now = datetime.now(UTC).isoformat()
    statement = body.statement.strip()
    normalized = statement.lower()

    row = {
        "user_id": user_id,
        "tenant_id": tenant_id,
        "memory_type": mt,
        "statement": statement,
        "normalized_statement": normalized,
        "fact_key": body.fact_key,
        "confidence": body.confidence,
        "importance": body.importance,
        "sensitivity": body.sensitivity,
        "status": "active",
        "extraction_method": "user_explicit",
        "evidence_count": 1,
        "created_at": now,
        "updated_at": now,
        "valid_from": now,
        "version": 1,
        "metadata": '{"source": "api"}',
    }

    try:
        result = await asyncio.to_thread(
            lambda: db.table("canonical_memories").insert(row).execute()
        )
        inserted = getattr(result, "data", None) or []
        if not inserted:
            raise HTTPException(status_code=500, detail="Failed to create memory")
        created_row = inserted[0]

        # Audit event
        audit_row = {
            "user_id": user_id,
            "tenant_id": tenant_id,
            "memory_id": created_row["id"],
            "event_type": "CREATED",
            "actor": "user",
            "new_version": 1,
            "reason": f"User explicitly asked to remember: {statement[:200]}",
            "created_at": now,
        }
        await asyncio.to_thread(
            lambda: db.table("canonical_memory_events").insert(audit_row).execute()
        )
        await _index_memory_vector(container, created_row)
        await _invalidate_after_commit(container, user_id, action="saved")

        return _row_to_response(created_row)
    except HTTPException:
        raise
    except Exception:
        logger.exception(
            "Failed to create canonical memory for user %s", sanitize_log_input(user_id)
        )
        raise HTTPException(status_code=500, detail="Failed to save memory")


# ---------------------------------------------------------------------------
# PUT /memory/canonical/{id} — edit memory
# ---------------------------------------------------------------------------


@router.put("/memory/canonical/{memory_id}", response_model=CanonicalMemoryResponse)
async def update_canonical_memory(
    memory_id: str,
    body: CanonicalMemoryUpdate,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> CanonicalMemoryResponse:
    """Edit an existing memory's statement.

    Enforces ownership. If version is provided, uses optimistic concurrency.
    """
    db = await _get_supabase(container)
    user_id = user["id"]
    tenant_id = TenantContext.get()
    memory_id = _validate_uuid(memory_id, "memory_id")

    await require_active_memory_consent(container, user_id)
    statement = body.statement.strip()
    normalized = statement.lower()
    now = datetime.now(UTC).isoformat()

    try:
        # Fetch existing to verify ownership and optionally check version
        existing = await asyncio.to_thread(
            lambda: (
                db.table("canonical_memories")
                .select("*")
                .eq("id", memory_id)
                .eq("user_id", user_id)
                .eq("tenant_id", tenant_id)
                .single()
                .execute()
            )
        )
        row = getattr(existing, "data", None)
        if not row:
            raise HTTPException(status_code=404, detail="Memory not found or not owned by you")

        if body.version is not None and row.get("version") != body.version:
            raise HTTPException(
                status_code=409,
                detail="Memory was modified by another process. Please refresh and try again.",
            )

        new_version = row.get("version", 1) + 1
        update_fields = {
            "statement": statement,
            "normalized_statement": normalized,
            "updated_at": now,
            "version": new_version,
        }
        if body.fact_key is not None:
            update_fields["fact_key"] = body.fact_key

        # Apply update
        # Compare-and-swap prevents a stale edit from silently overwriting a
        # concurrent update/delete, even when the caller omitted body.version.
        _result = await asyncio.to_thread(
            lambda: (
                db.table("canonical_memories")
                .update(update_fields)
                .eq("id", memory_id)
                .eq("user_id", user_id)
                .eq("tenant_id", tenant_id)
                .eq("version", row.get("version", 1))
                .select("id")
                .execute()
            )
        )
        if not (getattr(_result, "data", None) or []):
            raise HTTPException(
                status_code=409,
                detail="Memory changed while this edit was being saved. Refresh and retry.",
            )

        # Audit event
        audit_row = {
            "user_id": user_id,
            "tenant_id": tenant_id,
            "memory_id": memory_id,
            "event_type": "UPDATED",
            "actor": "user",
            "old_version": row.get("version", 1),
            "new_version": new_version,
            "reason": "User edited memory via API",
            "created_at": now,
        }
        await asyncio.to_thread(
            lambda: db.table("canonical_memory_events").insert(audit_row).execute()
        )

        # Re-fetch updated row. Ownership is already proven above (the initial
        # select filters on user_id and 404s otherwise), so this filter is
        # defence in depth: it keeps the invariant local, so removing the
        # ownership check upstream can never silently turn this into an IDOR.
        updated = await asyncio.to_thread(
            lambda: (
                db.table("canonical_memories")
                .select("*")
                .eq("id", memory_id)
                .eq("user_id", user_id)
                .eq("tenant_id", tenant_id)
                .single()
                .execute()
            )
        )
        updated_row = getattr(updated, "data", None) or row
        if isinstance(updated_row, list):
            updated_row = updated_row[0] if updated_row else row
        # Re-embed: the statement may have changed, and a stale vector would
        # keep retrieving the memory by its OLD wording.
        await _index_memory_vector(container, updated_row)
        await _invalidate_after_commit(container, user_id, action="saved")
        return _row_to_response(updated_row)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to update canonical memory %s", sanitize_log_input(memory_id))
        raise HTTPException(status_code=500, detail="Failed to update memory")


# ---------------------------------------------------------------------------
# DELETE /memory/canonical/{id} — forget specific memory
# ---------------------------------------------------------------------------


@router.delete("/memory/canonical/{memory_id}")
async def delete_canonical_memory(
    memory_id: str,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Soft-delete a specific memory by setting status='deleted'.

    Enforces ownership. Writes an audit event.
    """
    db = await _get_supabase(container)
    user_id = user["id"]
    tenant_id = TenantContext.get()
    memory_id = _validate_uuid(memory_id, "memory_id")

    now = datetime.now(UTC).isoformat()

    try:
        # Verify ownership
        existing = await asyncio.to_thread(
            lambda: (
                db.table("canonical_memories")
                .select("id, version")
                .eq("id", memory_id)
                .eq("user_id", user_id)
                .eq("tenant_id", tenant_id)
                .single()
                .execute()
            )
        )
        row = getattr(existing, "data", None)
        if not row:
            raise HTTPException(status_code=404, detail="Memory not found or not owned by you")

        # Soft-delete
        new_version = row.get("version", 1) + 1
        delete_result = await asyncio.to_thread(
            lambda: (
                db.table("canonical_memories")
                .update(
                    {
                        "status": "deleted",
                        "updated_at": now,
                        "version": new_version,
                    }
                )
                .eq("id", memory_id)
                .eq("user_id", user_id)
                .eq("tenant_id", tenant_id)
                .eq("version", row.get("version", 1))
                .select("id")
                .execute()
            )
        )
        if not (getattr(delete_result, "data", None) or []):
            raise HTTPException(
                status_code=409,
                detail="Memory changed while it was being forgotten. Refresh and retry.",
            )

        # Audit event
        audit_row = {
            "user_id": user_id,
            "tenant_id": tenant_id,
            "memory_id": memory_id,
            "event_type": "DELETED",
            "actor": "user",
            "old_version": row.get("version", 1),
            "new_version": new_version,
            "reason": "User explicitly asked to forget",
            "created_at": now,
        }
        await asyncio.to_thread(
            lambda: db.table("canonical_memory_events").insert(audit_row).execute()
        )
        # A forgotten memory must also leave the vector index, or it keeps being
        # retrieved into the prompt after the seeker asked for it to be gone.
        # Both post-commit steps are reported as post-commit: the row is already
        # deleted, so "Failed to forget memory" would be false and would invite a
        # retry against a memory that no longer exists.
        try:
            await _deindex_memory_vector(container, user_id, memory_id, tenant_id)
        except HTTPException:
            raise
        except Exception as exc:
            logger.error(
                "Vector de-index failed after canonical memory %s was forgotten (%s)",
                sanitize_log_input(memory_id),
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "status": "committed_index_delete_failed",
                    "message": (
                        "The memory was forgotten, but it could not be removed from "
                        "the retrieval index and may still be retrieved. Retry to "
                        "complete the deletion."
                    ),
                },
            ) from exc
        await _invalidate_after_commit(container, user_id, action="forgotten")

        return {"status": "ok", "message": "Memory forgotten", "memory_id": memory_id}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to delete canonical memory %s", sanitize_log_input(memory_id))
        raise HTTPException(status_code=500, detail="Failed to forget memory")


# ---------------------------------------------------------------------------
# DELETE /memory/canonical — forget all memories
# ---------------------------------------------------------------------------


@router.delete("/memory/canonical")
async def delete_all_canonical_memories(
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Delete canonical memory rows and vectors for this user.

    This is not account-wide erasure: use DELETE /api/memory/all to purge every
    memory plane, audit snapshot, outbox, graph, cache, and vault store.
    This endpoint fails visibly when canonical vector deletion cannot be confirmed.
    """
    db = await _get_supabase(container)
    user_id = user["id"]
    tenant_id = TenantContext.get()
    now = datetime.now(UTC).isoformat()

    deleted_count = 0
    failures: list[str] = []

    # 1. Delete from canonical_memories
    try:
        result = await asyncio.to_thread(
            lambda: (
                db.table("canonical_memories")
                .delete()
                .eq("user_id", user_id)
                .eq("tenant_id", tenant_id)
                .select("id")
                .execute()
            )
        )
        rows = getattr(result, "data", None) or []
        deleted_count = len(rows)
    except Exception as exc:
        logger.warning(
            "Failed to delete canonical_memories for user %s: %s",
            sanitize_log_input(user_id),
            sanitize_log_input(str(exc)),
        )
        failures.append("canonical_memories")

    # 2. Delete vectors through the canonical index adapter and wait for Qdrant.
    try:
        integration = getattr(container, "canonical_memory_integration", None)
        index = getattr(getattr(integration, "memory_retriever", None), "_vector_index", None)
        if index is None:
            raise RuntimeError("Canonical memory vector index is unavailable")
        await index.delete_all_user(user_id=user_id, tenant_id=tenant_id)
    except Exception as exc:
        logger.warning("Canonical bulk vector deletion failed (%s)", type(exc).__name__)
        failures.append("qdrant_vectors")

    # 3. Write a consolidated audit event (not per-memory — too many)
    try:
        audit_row = {
            "user_id": user_id,
            "tenant_id": tenant_id,
            "memory_id": "00000000-0000-0000-0000-000000000000",
            "event_type": "DELETED",
            "actor": "user",
            "reason": f"User deleted all canonical memories ({deleted_count} total)",
            "created_at": now,
        }
        await asyncio.to_thread(
            lambda: db.table("canonical_memory_events").insert(audit_row).execute()
        )
    except Exception as exc:
        logger.warning("Audit event write for bulk delete failed: %s", type(exc).__name__)
        failures.append("canonical_memory_events")

    try:
        await invalidate_user_exact_cache(container, user_id)
    except Exception as exc:
        logger.warning("Canonical bulk cache invalidation failed (%s)", type(exc).__name__)
        failures.append("exact_answer_cache")

    status = "completed" if not failures else "partial_failure"
    return {
        "status": status,
        "deleted": deleted_count,
        "failures": failures,
    }


# ---------------------------------------------------------------------------
# GET /memory/canonical/reasons — why was this remembered?
# ---------------------------------------------------------------------------


@router.get("/memory/canonical/reasons", response_model=list[CanonicalMemoryReasonResponse])
async def get_memory_reasons(
    limit: int = Query(20, ge=1, le=100),
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> list[CanonicalMemoryReasonResponse]:
    """Return provenance metadata for the user's memories.

    Shows why each memory was created: extraction method, confidence,
    evidence, source conversation, and confirmation count.
    """
    db = await _get_supabase(container)
    user_id = user["id"]
    tenant_id = TenantContext.get()

    try:
        result = await asyncio.to_thread(
            lambda: (
                db.table("canonical_memories")
                .select(
                    "id, statement, memory_type, confidence, extraction_method, "
                    "source_conversation_id, source_turn_index, created_at, "
                    "last_confirmed_at, evidence_count, metadata"
                )
                .eq("user_id", user_id)
                .eq("tenant_id", tenant_id)
                .eq("status", "active")
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
        )
        rows = getattr(result, "data", None) or []

        reasons = []
        for row in rows:
            meta = row.get("metadata") or {}
            if isinstance(meta, str):
                try:
                    import json as _json

                    meta = _json.loads(meta)
                except Exception:
                    meta = {}

            reasons.append(
                CanonicalMemoryReasonResponse(
                    memory_id=str(row.get("id", "")),
                    statement=row.get("statement", ""),
                    memory_type=row.get("memory_type", ""),
                    confidence=float(row.get("confidence", 0.75)),
                    extraction_method=row.get("extraction_method", "llm"),
                    evidence=meta.get("evidence"),
                    source_conversation_id=row.get("source_conversation_id"),
                    source_turn_index=row.get("source_turn_index"),
                    created_at=(
                        row.get("created_at").isoformat()
                        if hasattr(row.get("created_at", ""), "isoformat")
                        else str(row.get("created_at", ""))
                    ),
                    last_confirmed_at=(
                        row.get("last_confirmed_at").isoformat()
                        if row.get("last_confirmed_at")
                        and hasattr(row.get("last_confirmed_at"), "isoformat")
                        else None
                    ),
                    evidence_count=int(row.get("evidence_count", 1)),
                )
            )

        return reasons
    except Exception:
        logger.exception(
            "Failed to retrieve memory reasons for user %s", sanitize_log_input(user_id)
        )
        raise HTTPException(status_code=500, detail="Failed to retrieve memory reasons")


# ---------------------------------------------------------------------------
# GET /memory/consent — read the authoritative consent receipt
# ---------------------------------------------------------------------------


@router.get("/memory/consent")
async def get_canonical_consent(
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Read the current user's server-side memory consent; never trust browser state."""
    outbox = getattr(container, "memory_outbox", None)
    if outbox is None:
        raise HTTPException(status_code=503, detail="Memory consent service unavailable")
    try:
        receipt = await outbox.active_consent(
            user_id=user["id"],
            tenant_id=get_tenant_id_from_user(user),
        )
    except Exception:
        logger.exception(
            "Failed to read memory consent for user %s", sanitize_log_input(user["id"])
        )
        raise HTTPException(status_code=503, detail="Memory consent status unavailable")
    return {
        "granted": bool(receipt),
        "consent_version": "memory-v1",
    }


# ---------------------------------------------------------------------------
# POST /memory/consent is implemented by app.api.memory. Keep only one
# registered POST route so revocation and cache invalidation cannot diverge.


# Hard upper bound per paged section so one account cannot make the export hold unbounded rows in
# memory. If it is hit the section is reported incomplete (never silently truncated as complete).
_EXPORT_SECTION_ROW_CAP = 10_000
_EXPORT_PAGE_SIZE = 500


def _read_export_section(
    db: Any, table: str, columns: str, user_id: str, tenant_id: str
) -> tuple[list[dict], Optional[int], Optional[bool]]:
    """Page one user+tenant scoped table by primary-key keyset (sync; run off the event loop).

    `id` is the primary key (unique, indexed) so `id > cursor` is stable and cheap, unlike offset
    paging, which skips or repeats rows under concurrent writes. Completeness is exact-count based
    like learning progress: count before, read all pages, count after; rows must equal both.
    Returns (rows, total_count, complete); (None, None) when the DB gives no trustworthy count.
    """

    def scoped(select_cols: str, **kwargs: Any):
        return (
            db.table(table)
            .select(select_cols, **kwargs)
            .eq("user_id", user_id)
            .eq("tenant_id", tenant_id)
        )

    def count() -> Optional[int]:
        value = getattr(scoped("id", count="exact").limit(1).execute(), "count", None)
        return value if type(value) is int and value >= 0 else None

    expected = count()
    rows: list[dict] = []
    cursor = None
    while True:
        query = scoped(columns)
        if cursor is not None:
            query = query.gt("id", cursor)
        page = list(query.order("id").limit(_EXPORT_PAGE_SIZE).execute().data or [])
        if not page:
            break
        rows.extend(page)
        if len(rows) >= _EXPORT_SECTION_ROW_CAP:
            # Cap hit: stop reading. rows != expected below then reports the section incomplete.
            rows = rows[:_EXPORT_SECTION_ROW_CAP]
            break
        if expected is not None and len(rows) >= expected:
            break
        if expected is None and len(page) < _EXPORT_PAGE_SIZE:
            break
        cursor = page[-1].get("id")
        if cursor is None:
            raise ValueError(f"{table} export page is missing its id cursor")
    if expected is None or len(rows) > expected:
        # More rows than the count claims means the count is not trustworthy.
        return rows, None, None
    return rows, expected, len(rows) == expected and count() == expected


@router.get("/memory/export", response_model=GDPRExportResponse)
async def export_canonical_memories(
    request: Request,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> GDPRExportResponse:
    """Return a scoped export with completeness metadata for bounded sections.

    Sections are fetched independently and may reflect different moments, not one transaction.
    A final restore-fence check prevents returning already-read data if erasure replay
    closes the global serving fence while this request is in flight.
    """
    db = await _get_supabase(container)
    user_id = user["id"]
    tenant_id = get_tenant_id_from_user(user)
    now = datetime.now(UTC).isoformat()
    from services.personalization.restore_fence import read_fence, require_restore_replay_complete

    try:
        fence_at_start = await asyncio.to_thread(read_fence, db)

        # Existence guard, deliberately a 503 and not "profile: null". Every signup creates a
        # `profiles` row via the handle_new_user trigger (and a failing trigger aborts the signup),
        # and the row cascades away with auth.users, so a missing row means the account is gone
        # (erasure raced this export), not an account that legitimately has no profile.
        def _account_profile_exists() -> bool:
            result = db.table("profiles").select("id").eq("id", user_id).limit(1).execute()
            return bool(getattr(result, "data", None))

        if not await asyncio.to_thread(_account_profile_exists):
            raise HTTPException(status_code=503, detail="Account state changed; retry the export.")

        # Whole-account erasure is recorded last with tenant_id='*'; a tenant-scoped forget
        # records this tenant's id. Snapshot the newest receipt for EITHER scope (same user only)
        # before reading content and compare at delivery, so an erasure that completes during
        # this non-transactional export aborts it. Other users'/tenants' receipts are not matched.
        def _latest_account_erasure() -> Optional[str]:
            result = (
                db.table("memory_deletion_receipts")
                .select("id,status,deleted_at")
                .eq("user_id", user_id)
                .in_("tenant_id", ["*", tenant_id])
                .order("deleted_at", desc=True)
                .order("id", desc=True)
                .limit(1)
                .execute()
            )
            rows = getattr(result, "data", None) or []
            return str(rows[0]["id"]) if rows else None

        erasure_receipt_at_start = await asyncio.to_thread(_latest_account_erasure)

        # Profiles are account-owned (user_id is the table primary key and the
        # profile service reads/upserts by user_id). Keep the tenant marker in
        # the export, but do not hide an account profile when a named-tenant
        # session reads the account's default-tenant profile.
        profile_result = await asyncio.to_thread(
            lambda: (
                db.table("user_profiles")
                .select(
                    "user_id,tenant_id,preferred_language,spiritual_level,"
                    "topics_of_interest,"
                    "total_conversations,total_meditations_completed,"
                    "favorite_teachings,codemix_preference,created_at,updated_at"
                )
                .eq("user_id", user_id)
                .limit(1)
                .execute()
            )
        )
        profile_rows = getattr(profile_result, "data", None) or []
        user_profile = profile_rows[0] if profile_rows else None

        # 1-3. Memories (any status), audit events and consent receipts: fully paged by keyset
        # (see _read_export_section) with exact-count completeness and a hard row cap.
        memories, memory_count, memories_complete = await asyncio.to_thread(
            _read_export_section, db, "canonical_memories", "*", user_id, tenant_id
        )
        events, event_count, events_complete = await asyncio.to_thread(
            _read_export_section, db, "canonical_memory_events", "*", user_id, tenant_id
        )
        try:
            consent_receipts, consent_count, consent_complete = await asyncio.to_thread(
                _read_export_section,
                db,
                "memory_consent_receipts",
                "id,user_id,tenant_id,consent_version,granted,created_at,revoked_at,event_sequence",
                user_id,
                tenant_id,
            )
        except Exception as exc:
            logger.warning("GDPR consent-history export failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail="Consent history is unavailable") from exc

        def _truncated(complete: Optional[bool]) -> Optional[bool]:
            return None if complete is None else not complete

        # Paging is by id; present newest first as before (audit/consent order is meaningful).
        memories.sort(
            key=lambda m: (str(m.get("created_at") or ""), str(m.get("id"))), reverse=True
        )
        events.sort(key=lambda e: (str(e.get("created_at") or ""), str(e.get("id"))), reverse=True)
        consent_receipts.sort(
            key=lambda r: (r.get("event_sequence") or 0, str(r.get("id"))), reverse=True
        )

        # Sanitize: remove internal fields, convert datetimes to ISO strings
        def _sanitize_mem(m: dict) -> dict:
            return {
                "id": m.get("id"),
                "statement": m.get("statement"),
                "memory_type": m.get("memory_type"),
                "confidence": m.get("confidence"),
                "importance": m.get("importance"),
                "sensitivity": m.get("sensitivity"),
                "status": m.get("status"),
                "extraction_method": m.get("extraction_method"),
                "created_at": str(m.get("created_at", "")),
                "updated_at": str(m.get("updated_at", "")),
            }

        def _sanitize_event(e: dict) -> dict:
            return {
                "id": e.get("id"),
                "memory_id": e.get("memory_id"),
                "tenant_id": e.get("tenant_id"),
                "event_type": e.get("event_type"),
                "actor": e.get("actor"),
                "reason": e.get("reason"),
                "created_at": str(e.get("created_at", "")),
            }

        from services.learning_path_store import LearningPathStore
        from services.seeker.consent import export_comprehension_signals_result

        # GDPR/DPDP export must include learning-path progress now that it is stored per user.
        # Scoped by (tenant_id, user_id); store call is sync, so run it off the event loop.
        learning_path_result = await asyncio.to_thread(
            LearningPathStore(db).export_progress_result, tenant_id, user_id
        )
        comprehension_result = await export_comprehension_signals_result(db, user_id, tenant_id)

        response = GDPRExportResponse(
            comprehension_signals=comprehension_result.rows,
            comprehension_signals_total_count=comprehension_result.total_count,
            comprehension_signals_complete=comprehension_result.complete,
            learning_path_progress=learning_path_result.rows,
            learning_path_progress_total_count=learning_path_result.total_count,
            learning_path_progress_complete=learning_path_result.complete,
            user_id=user_id,
            exported_at=now,
            memories=[_sanitize_mem(m) for m in memories],
            consent_receipts=consent_receipts,
            audit_events=[_sanitize_event(e) for e in events],
            total_memories=len(memories),
            user_profile=user_profile,
            memories_total_count=memory_count,
            memories_truncated=_truncated(memories_complete),
            consent_receipts_total_count=consent_count,
            consent_receipts_truncated=_truncated(consent_complete),
            audit_events_total_count=event_count,
            audit_events_truncated=_truncated(events_complete),
            # Count agreement covers only these sections, not the whole account.
            section_counts_match=all(
                flag is True
                for flag in (
                    memories_complete,
                    events_complete,
                    consent_complete,
                    comprehension_result.complete,
                    learning_path_result.complete,
                )
            ),
        )
        # The route-level dependency runs before any reads. Repeat it at the
        # delivery boundary so a restore/erasure replay that closes the fence
        # mid-export cannot leak rows already fetched.
        erasure_receipt_at_delivery = await asyncio.to_thread(_latest_account_erasure)
        if erasure_receipt_at_delivery != erasure_receipt_at_start:
            raise HTTPException(
                status_code=503,
                detail="An account erasure completed during export; retry to receive current data.",
            )
        if not await asyncio.to_thread(_account_profile_exists):
            raise HTTPException(status_code=503, detail="Account state changed during export.")
        fence_at_delivery = await asyncio.to_thread(read_fence, db)
        # `updated_at` changes for ordinary erasure-ledger receipt inserts too;
        # compare only actual fence transitions, so another user's erasure
        # does not cancel this export.
        fence_generation = ("state", "fenced_at", "cleared_at", "snapshot_watermark", "reason")
        if any(fence_at_delivery.get(key) != fence_at_start.get(key) for key in fence_generation):
            raise HTTPException(
                status_code=503,
                detail="Restore state changed during export; retry after replay completes.",
            )
        await require_restore_replay_complete(request, container)
        return response
    except HTTPException:
        raise
    except Exception:
        logger.exception("GDPR export failed for user %s", sanitize_log_input(user_id))
        raise HTTPException(status_code=500, detail="Export failed")


# ---------------------------------------------------------------------------
# GET /memory/dashboard — SeekerCoreDashboard (Layer 4)
# ---------------------------------------------------------------------------


@router.get("/memory/dashboard", response_model=SeekerDashboardResponse)
async def get_seeker_dashboard(
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> SeekerDashboardResponse:
    """Return the compact SeekerCoreDashboard (Layer 4) for the authenticated seeker.

    Synthesizes core identity, spiritual urgency, values, and journey context into
    a strictly bounded XML block (<=120 tokens) preventing context poisoning.
    """
    user_id = user["id"]
    db = await _get_supabase(container)

    try:
        result = await asyncio.to_thread(
            lambda: (
                db.table("canonical_memories")
                .select("*")
                .eq("user_id", user_id)
                .eq("tenant_id", TenantContext.get())
                .eq("status", "active")
                .order("importance", desc=True)
                .execute()
            )
        )
        rows = getattr(result, "data", None) or []
    except (RuntimeError, ValueError, KeyError, OSError, AttributeError) as exc:
        logger.warning("Failed to fetch memories for dashboard (%s)", exc)
        rows = []

    from services.canonical_memory.models import SeekerCoreDashboard

    dashboard = SeekerCoreDashboard.from_core_facts(
        user_id=user_id,
        facts=rows,
    )
    xml_block = dashboard.to_system_prompt_block()
    fingerprint = dashboard.compute_fingerprint()

    return SeekerDashboardResponse(
        user_id=user_id,
        fingerprint=fingerprint,
        spiritual_urgency=dashboard.spiritual_urgency,
        seeker_journey_phase=dashboard.seeker_journey_phase,
        preferred_language=dashboard.preferred_language,
        name=dashboard.name,
        pronouns=dashboard.pronouns,
        primary_tradition=dashboard.primary_tradition,
        core_values=dashboard.core_values,
        key_life_context=dashboard.key_life_context,
        growth_goals=dashboard.growth_goals,
        active_challenges=dashboard.active_challenges,
        last_session_topic=dashboard.last_session_topic,
        last_discussed_at=dashboard.last_discussed_at.isoformat()
        if dashboard.last_discussed_at
        else None,
        session_count=dashboard.session_count,
        xml_prompt_block=xml_block,
        char_length=len(xml_block),
        estimated_tokens=dashboard.estimate_tokens(),
    )


# ---------------------------------------------------------------------------
# GET /memory/core — compatibility context endpoint
# ---------------------------------------------------------------------------


@router.get("/memory/core", response_model=SeekerCoreResponse)
@router.get("/memory/dashboard/core", response_model=SeekerCoreResponse)
async def get_seeker_core_memory(
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> SeekerCoreResponse:
    """Compatibility endpoint returning seeker core context string and fingerprint."""
    user_id = user["id"]
    db = await _get_supabase(container)

    try:
        result = await asyncio.to_thread(
            lambda: (
                db.table("canonical_memories")
                .select("*")
                .eq("user_id", user_id)
                .eq("tenant_id", TenantContext.get())
                .eq("status", "active")
                .order("importance", desc=True)
                .execute()
            )
        )
        rows = getattr(result, "data", None) or []
    except (RuntimeError, ValueError, KeyError, OSError, AttributeError) as exc:
        logger.warning("Failed to fetch memories for core memory (%s)", exc)
        rows = []

    from services.canonical_memory.models import SeekerCoreDashboard

    dashboard = SeekerCoreDashboard.from_core_facts(user_id=user_id, facts=rows)
    fingerprint = dashboard.compute_fingerprint()
    now_iso = datetime.now(UTC).isoformat()

    return SeekerCoreResponse(
        id=user_id,
        content=dashboard.to_core_content(),
        fingerprint=fingerprint,
        updated_at=now_iso,
    )


# ---------------------------------------------------------------------------
# POST /memory/dream — 5-stage consolidation pipeline
# ---------------------------------------------------------------------------


@router.post("/memory/dream", response_model=MemoryDreamResponse)
async def dream_user_memories(
    payload: Optional[MemoryDreamRequest] = None,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> MemoryDreamResponse:
    """Execute autonomous 5-stage memory dreaming consolidation for the current user.

    1. Snapshot rollback contract.
    2. Transcript grounding audit (anti-hallucination quarantine).
    3. Temporal contradiction resolution.
    4. Mathematical recency/importance decay and pruning.
    5. SeekerCoreDashboard re-synthesis.
    """
    user_id = user["id"]
    dry_run = payload.dry_run if payload else False
    tenant_id = TenantContext.get()

    db = await _get_supabase(container)

    from services.canonical_memory.dreamer import MemoryDreamer

    dreamer = MemoryDreamer(supabase_client=db, tenant_id=tenant_id)
    report = await dreamer.dream(user_id=user_id, dry_run=dry_run)

    # Invalidate cache if modifications were persisted
    if not dry_run and (
        report.evicted_count > 0
        or report.superseded_count > 0
        or report.decayed_count > 0
        or report.dashboard_updated
    ):
        await _invalidate_after_commit(container, user_id, action="dreamed and consolidated")

    return MemoryDreamResponse(
        user_id=user_id,
        dry_run=report.dry_run,
        status="error" if report.error else "success",
        snapshot_id=report.snapshot_id or "",
        evicted_count=report.evicted_count,
        superseded_count=report.superseded_count,
        decayed_count=report.decayed_count,
        active_remaining=report.active_remaining,
        dashboard_updated=report.dashboard_updated,
        error=report.error,
        audit_event_ids=report.audit_event_ids,
    )


# ---------------------------------------------------------------------------
# Self-check
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("canonical_memory API module loaded OK")
    print("Endpoints:")
    print("  GET    /memory/canonical          — list")
    print("  POST   /memory/canonical          — create")
    print("  PUT    /memory/canonical/{id}     — update")
    print("  DELETE /memory/canonical/{id}     — forget one")
    print("  DELETE /memory/canonical          — forget all")
    print("  GET    /memory/canonical/reasons  — provenance")
    print("  POST   /memory/consent            — consent")
    print("  GET    /memory/export             — GDPR export")

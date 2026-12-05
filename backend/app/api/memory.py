"""User memory management routes."""

from __future__ import annotations

import asyncio
import datetime as _dt
import html
import logging
import re
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from app.config import settings
from app.core.limiter import limiter
from app.dependencies import ServiceContainer, get_container_async
from app.memory_consent import require_active_memory_consent
from services import kg_analytics
from services.auth_service import auth_bridge, get_current_user_from_supabase
from services.memory_source import memory_source_ref
from services.personalization.restore_fence import require_restore_replay_complete
from services.tenant_context import TenantContext, get_tenant_id_from_user, set_tenant_from_request
from services.user_profile_service import SpiritualLevel

# Restore fence: refuse (503) personal-data serving until post-restore erasure replay is verified.
router = APIRouter(tags=["Memory"], dependencies=[Depends(require_restore_replay_complete)])

logger = logging.getLogger(__name__)


_SANITIZE_TITLE_RE = re.compile(r"[^A-Za-z0-9 _-]")
_MAX_EXPORT_TITLE_LEN = 120


async def _invalidate_personalized_answer_cache(container: Any, user_id: str) -> None:
    """Invalidate personal projections after a memory/privacy mutation.

    Private graph results contain memory text and are cached independently of
    exact answers. Evict those results first so an exact-cache failure cannot
    leave forgotten content replayable from the process-local graph cache.
    """
    from services.memory_service_v2 import MemoryServiceV2

    MemoryServiceV2.invalidate_personal_knowledge_graph_cache(
        user_id=user_id,
        all_tenants=True,
    )

    if getattr(container, "exact_cache", None) is not None:
        from services.cache.invalidation import invalidate_user_exact_cache

        await invalidate_user_exact_cache(container, user_id)


def _sanitize_filename(title: str) -> str:
    cleaned = _SANITIZE_TITLE_RE.sub("", title).strip()
    cleaned = re.sub(r"\s+", "_", cleaned)
    return (cleaned or "wisdom_map").lower()


class EpisodeResponse(BaseModel):
    id: str
    query: str
    answer: str
    citations: list = []
    intent: Optional[str] = None
    created_at: str


class EpisodeListResponse(BaseModel):
    episodes: list[EpisodeResponse]
    total: int
    page: int
    page_size: int


def _episode_from_row(r: dict) -> EpisodeResponse:
    created = r.get("created_at")
    if not isinstance(created, str):
        created = created.isoformat() if created else ""
    citations = r.get("citations") or []
    if isinstance(citations, str):
        import json as _json

        try:
            citations = _json.loads(citations)
        except Exception:
            citations = []
    return EpisodeResponse(
        id=str(r.get("id", "")),
        query=r.get("query", ""),
        answer=r.get("answer", ""),
        citations=list(citations),
        intent=r.get("intent"),
        created_at=created,
    )


@router.get("/memory/episodes", response_model=EpisodeListResponse)
async def list_episodes_endpoint(
    page: int = 1,
    page_size: int = 20,
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
) -> EpisodeListResponse:
    """List the authenticated user's recent conversation episodes, paginated."""
    svc = getattr(container, "episodic_memory_service", None)
    if svc is None or not svc.available:
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )
    page = max(1, page)
    page_size = max(1, min(page_size, 100))
    rows = await svc.retrieve_recent(user["id"], limit=page_size)
    episodes = [_episode_from_row(r) for r in rows]
    return EpisodeListResponse(
        episodes=episodes, total=len(episodes), page=page, page_size=page_size
    )


@router.get("/memory/episodes/search", response_model=list[EpisodeResponse])
async def search_episodes_endpoint(
    q: str,
    limit: int = 20,
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
) -> list[EpisodeResponse]:
    """Substring search over the authenticated user's episodes (query + answer)."""
    svc = getattr(container, "episodic_memory_service", None)
    if svc is None or not svc.available:
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )
    if not q or not q.strip():
        return []
    rows = await svc.search(user["id"], q, limit=limit)
    return [_episode_from_row(r) for r in rows]


class MemorySourceRef(BaseModel):
    """Where a memory came from. Absent (None) means provenance is unavailable."""

    kind: str
    id: str


class GuruMemoryResponse(BaseModel):
    id: str
    claim: str
    confidence: float
    last_seen: str
    created_at: str
    decay_score: float
    source: str
    summary: Optional[str] = None
    source_ref: Optional[MemorySourceRef] = None


class MemoryListResponse(BaseModel):
    memories: list[GuruMemoryResponse]
    total: int
    page: int
    page_size: int


class CoreMemoryProfile(BaseModel):
    name: Optional[str] = None
    language: Optional[str] = None
    practice_level: Optional[str] = None
    dominant_themes: list[str] = []


class CoreMemoryResponse(BaseModel):
    profile: CoreMemoryProfile
    updated_at: str


class CoreMemoryWriteRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=2048)


class ForgetMemoryRequest(BaseModel):
    memory_id: str


class EditMemoryRequest(BaseModel):
    memory_id: str
    text: str


class AddMemoryRequest(BaseModel):
    text: str


class RelevantMemoryRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=1000, description="Semantic search query")
    limit: int = Field(default=5, ge=1, le=100, description="Max memories to return")


@router.get("/memory/list", response_model=MemoryListResponse)
async def list_memories_endpoint(
    page: int = 1,
    page_size: int = 50,
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
) -> MemoryListResponse:
    """List episodic memories for the authenticated user, paginated."""
    if not getattr(container, "memory_service", None):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )

    result = await container.memory_service.list_memories(
        user["id"], page=page, page_size=page_size
    )
    memories = []
    for m in result["memories"]:
        created_iso = m.get("created_at")
        updated_iso = m.get("updated_at")

        if not isinstance(created_iso, str):
            created_iso = created_iso.isoformat() if created_iso else ""
        if not isinstance(updated_iso, str):
            updated_iso = updated_iso.isoformat() if updated_iso else ""

        memories.append(
            GuruMemoryResponse(
                id=str(m["id"]),
                claim=m["content"],
                confidence=1.0,
                last_seen=updated_iso or created_iso,
                created_at=created_iso,
                decay_score=1.0,
                source=m.get("source", "extracted"),
                summary=m.get("summary"),
                source_ref=memory_source_ref(m),
            )
        )
    return MemoryListResponse(
        memories=memories,
        total=result["total"],
        page=page,
        page_size=page_size,
    )


@router.get("/memory/core", response_model=CoreMemoryResponse)
async def get_core_memory_endpoint(
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
) -> CoreMemoryResponse:
    """Retrieve core profile preferences aggregated with core facts."""
    if not container.user_profile:
        raise HTTPException(
            status_code=501, detail="Profile features are not available at this time."
        )

    profile = await container.user_profile.get_or_create_profile(user["id"])

    practice_level_map = {
        SpiritualLevel.BEGINNER: "beginner",
        SpiritualLevel.EXPLORER: "intermediate",
        SpiritualLevel.PRACTITIONER: "committed",
        SpiritualLevel.SEEKER: "advanced",
    }
    practice_level = practice_level_map.get(profile.spiritual_level, "beginner")
    language = profile.preferred_language.value if profile.preferred_language else "en"

    core_profile = CoreMemoryProfile(
        name=user.get("user_metadata", {}).get("full_name") or user.get("email", "Seeker"),
        language=language,
        practice_level=practice_level,
        dominant_themes=profile.topics_of_interest or [],
    )

    try:
        updated_at_dt = _dt.datetime.fromtimestamp(profile.updated_at, _dt.UTC)
        updated_at_iso = updated_at_dt.isoformat()
    except Exception:
        updated_at_iso = _dt.datetime.now(_dt.UTC).isoformat()

    return CoreMemoryResponse(
        profile=core_profile,
        updated_at=updated_at_iso,
    )


@router.put("/memory/core")
async def upsert_core_memory_endpoint(
    body: CoreMemoryWriteRequest,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Save the user's explicit guiding note through the consent-gated backend."""
    content = body.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Core memory content cannot be empty.")
    client = getattr(container, "supabase_client", None)
    if client is None:
        raise HTTPException(status_code=503, detail="Memory storage is unavailable.")

    await require_active_memory_consent(container, user["id"])
    from services.tenant_context import TenantContext

    payload = {
        "user_id": user["id"],
        "tenant_id": TenantContext.get(),
        "content": content,
        "updated_at": _dt.datetime.now(_dt.UTC).isoformat(),
    }
    try:

        def _do_upsert():
            builder = client.table("guru_core_memory").upsert(
                payload, on_conflict="user_id,tenant_id"
            )
            if hasattr(builder, "select"):
                sel = builder.select("id, content, updated_at")
                if hasattr(sel, "single"):
                    try:
                        return sel.single().execute()
                    except (AttributeError, TypeError):
                        pass
                return sel.execute()
            return builder.execute()

        result = await asyncio.to_thread(_do_upsert)
        data = getattr(result, "data", None)
        row = (
            data[0]
            if isinstance(data, list) and len(data) > 0
            else (data if isinstance(data, dict) else None)
        )
        if not isinstance(row, dict) or not row.get("id"):
            raise RuntimeError("core memory write returned no row")
        updated_at = row.get("updated_at")
        if not isinstance(updated_at, str):
            updated_at = updated_at.isoformat() if updated_at else payload["updated_at"]
        await _invalidate_personalized_answer_cache(container, user["id"])
        return {
            "id": str(row["id"]),
            "content": row.get("content", content),
            "updated_at": updated_at,
        }
    except Exception as exc:
        logger.warning("Core memory write failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Failed to save core memory.") from None


@router.post("/memory/add", response_model=GuruMemoryResponse)
async def add_memory_endpoint(
    body: AddMemoryRequest,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> GuruMemoryResponse:
    """Manually add an explicit memory."""
    if not getattr(container, "memory_service", None):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )

    content = body.text.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Memory text cannot be empty")

    await require_active_memory_consent(container, user["id"])
    m = await container.memory_service.add_explicit(user["id"], content, is_core=False)
    if not m:
        raise HTTPException(status_code=500, detail="Failed to save memory")
    await _invalidate_personalized_answer_cache(container, user["id"])

    created_iso = m.get("created_at")
    updated_iso = m.get("updated_at")
    if not isinstance(created_iso, str):
        created_iso = created_iso.isoformat() if created_iso else ""
    if not isinstance(updated_iso, str):
        updated_iso = updated_iso.isoformat() if updated_iso else ""

    return GuruMemoryResponse(
        id=str(m["id"]),
        claim=m["content"],
        confidence=1.0,
        last_seen=updated_iso or created_iso,
        created_at=created_iso,
        decay_score=1.0,
        source=m.get("source", "explicit"),
    )


@router.post("/memory/forget")
async def forget_memory_endpoint(
    body: ForgetMemoryRequest,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Forget/delete a specific memory by its ID."""
    if not getattr(container, "memory_service", None):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )

    from services.memory_service_v2 import MemoryMutationIncompleteError

    try:
        success = await container.memory_service.forget(user["id"], body.memory_id)
    except MemoryMutationIncompleteError as exc:
        # The primary store may already be changed. Evict process-local output
        # now, even when the graph still needs a retry, and never report 404.
        try:
            await _invalidate_personalized_answer_cache(container, user["id"])
        except Exception as cache_exc:
            logger.warning(
                "Privacy cache cleanup after incomplete forget failed (%s)",
                type(cache_exc).__name__,
            )
        raise HTTPException(
            status_code=503,
            detail="Memory deletion is incomplete across stores. Retry the forget operation.",
        ) from exc
    if not success:
        raise HTTPException(status_code=404, detail="Memory not found or not owned by user")
    await _invalidate_personalized_answer_cache(container, user["id"])

    return {"status": "ok", "message": "Memory forgotten"}


@router.post("/memory/edit")
async def edit_memory_endpoint(
    body: EditMemoryRequest,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Edit/correct a specific memory's text by its ID."""
    if not getattr(container, "memory_service", None):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )

    content = body.text.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Memory text cannot be empty")

    await require_active_memory_consent(container, user["id"])
    from services.memory_service_v2 import MemoryMutationIncompleteError

    try:
        m = await container.memory_service.edit(user["id"], body.memory_id, content)
    except MemoryMutationIncompleteError as exc:
        # Postgres may already hold the corrected text. Evict cached old text
        # while surfacing that graph synchronization still needs a retry.
        try:
            await _invalidate_personalized_answer_cache(container, user["id"])
        except Exception as cache_exc:
            logger.warning(
                "Privacy cache cleanup after incomplete edit failed (%s)", type(cache_exc).__name__
            )
        raise HTTPException(
            status_code=503,
            detail="Memory update is incomplete across stores. Retry the edit.",
        ) from exc
    if not m:
        raise HTTPException(status_code=404, detail="Memory not found or not owned by user")
    await _invalidate_personalized_answer_cache(container, user["id"])

    return {"status": "ok", "message": "Memory updated"}


@router.delete("/memory/reflections")
async def delete_all_reflections_endpoint(
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Delete all of the user's episodic memories (reflections). Core facts are durable."""
    if not getattr(container, "memory_service", None):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )
    count = await container.memory_service.forget_all_reflections(user["id"])
    await _invalidate_personalized_answer_cache(container, user["id"])
    return {"status": "ok", "deleted": count}


@router.delete("/account/purge-memory")
async def purge_account_memory_endpoint(
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Erase every memory plane before account deletion may proceed.

    Reuse the comprehensive deletion path so this endpoint cannot silently
    diverge from the user-facing erasure contract. The caller must treat any
    partial result as a hard failure and keep the Auth account intact.
    """
    result = await delete_all_memory_endpoint(_tenant=None, user=user, container=container)
    if result.get("status") != "completed":
        raise HTTPException(
            status_code=503,
            detail={
                "status": result.get("status", "partial_failure"),
                "receipt_id": result.get("receipt_id"),
                "failures": result.get("failures", []),
            },
        )
    return {**result, "status": "ok", "restore_protection": "confirmed"}


@router.post("/memory/regenerate-summary")
async def regenerate_summary_endpoint(
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Regenerate the `summary` column on episodic memories where it is null.

    Fills the column from the existing session_summary of the source conversation
    where correspondence can be inferred; falls back to a truncated claim. Cheap;
    used to surface the human-readable roll-up (Task 9 shows the summary on the
    Profile Memory tab).
    """
    if not getattr(container, "memory_service", None):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )
    await require_active_memory_consent(container, user["id"])
    count = await container.memory_service.regenerate_summary(user["id"])
    await _invalidate_personalized_answer_cache(container, user["id"])
    return {"status": "ok", "updated": count}


@router.get("/memory/summaries")
async def list_summaries_endpoint(
    limit: int = 10,
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
) -> list[dict]:
    """List recent session summaries for the authenticated user."""
    if not getattr(container, "memory_service", None):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )
    rows = await container.memory_service.recent_summaries(user["id"], limit=limit)
    out = []
    for r in rows:
        created = r.get("created_at")
        if not isinstance(created, str):
            created = created.isoformat() if created else ""
        out.append(
            {
                "id": str(r.get("id", "")),
                "session_id": str(r.get("session_id", "")),
                "summary": r.get("summary", ""),
                "created_at": created,
            }
        )
    return out


@router.get("/memory/persona")
async def get_persona_endpoint(
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Return the user's L3 generated persona Markdown."""
    from services.layered_memory.persona_store import get_persona

    if not getattr(container, "supabase_client", None):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )
    content, updated_at = await get_persona(container.supabase_client, user["id"])
    return {"content": content or "", "updated_at": updated_at or ""}


@router.post("/memory/persona/regenerate")
@limiter.limit(settings.memory_generation_rate_limit)
async def regenerate_persona_endpoint(
    request: Request,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Regenerate the user's L3 persona from recent L1 atoms."""
    from services.layered_memory.l1_extractor import get_recent_atoms
    from services.layered_memory.l3_persona_generator import generate_persona
    from services.layered_memory.persona_store import get_persona, save_persona

    if not getattr(container, "memory_service", None):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )
    await require_active_memory_consent(container, user["id"])
    atoms = await get_recent_atoms(container.memory_service, user["id"], limit=50)
    existing, _ = await get_persona(container.supabase_client, user["id"])
    persona = await generate_persona(atoms, existing)
    ok = await save_persona(container.supabase_client, user["id"], persona)
    if ok:
        await _invalidate_personalized_answer_cache(container, user["id"])
    return {"status": "ok" if ok else "error", "content": persona}


@router.post("/memory/reflect")
@limiter.limit(settings.memory_generation_rate_limit)
async def reflect_endpoint(
    request: Request,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """On-demand full reflection: L1 → L3 persona + skills + reset turn counter."""
    from services.layered_memory.l1_extractor import get_recent_atoms
    from services.layered_memory.l3_persona_generator import generate_persona
    from services.layered_memory.persona_store import get_persona, save_persona
    from services.layered_memory.skill_generator import generate_skills, get_skills, save_skills
    from services.tenant_context import TenantContext

    if not getattr(container, "memory_service", None) or not getattr(
        container, "supabase_client", None
    ):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )
    tenant_id = TenantContext.get()
    await require_active_memory_consent(container, user["id"])
    atoms = await get_recent_atoms(container.memory_service, user["id"], limit=50)
    if not atoms:
        return {"status": "ok", "persona": "", "skills": [], "note": "no atoms yet"}

    atoms_text = "\n".join(a.content for a in atoms)
    existing_persona, _ = await get_persona(container.supabase_client, user["id"])
    persona = await generate_persona(atoms, existing_persona)
    if persona:
        await save_persona(container.supabase_client, user["id"], persona)

    existing_skills = await get_skills(container.supabase_client, user["id"], tenant_id)
    new_skills = await generate_skills(atoms_text, existing_skills)
    if new_skills:
        await save_skills(container.supabase_client, user["id"], tenant_id, new_skills)

    _reset_turn_counter(user["id"])
    await _invalidate_personalized_answer_cache(container, user["id"])
    return {"status": "ok", "persona": persona or "", "skills": new_skills}


def _reset_turn_counter(user_id: str) -> None:
    try:
        import json
        import os

        import redis as sync_redis

        r = sync_redis.from_url(
            os.environ.get("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True
        )
        key = f"turn_counter:{user_id}"
        r.set(key, json.dumps({"count": 0, "last_ts": __import__("time").time()}), ex=7200)
    except Exception as _e:
        logger.debug("[memory api] suppressed non-critical error (%s)", type(_e).__name__)


@router.get("/memory/skills")
async def list_skills_endpoint(
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
) -> list[dict]:
    """List auto-generated skills for the current user."""
    from services.layered_memory.skill_generator import get_skills
    from services.tenant_context import TenantContext

    if not getattr(container, "supabase_client", None):
        return []
    tenant_id = TenantContext.get()
    return await get_skills(container.supabase_client, user["id"], tenant_id)


@router.post("/memory/skills/regenerate")
@limiter.limit(settings.memory_generation_rate_limit)
async def regenerate_skills_endpoint(
    request: Request,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Regenerate skills from recent L1 atoms."""
    from services.layered_memory.skill_generator import generate_skills, get_skills, save_skills
    from services.tenant_context import TenantContext

    if not getattr(container, "memory_service", None):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )
    tenant_id = TenantContext.get()
    await require_active_memory_consent(container, user["id"])
    atoms = await container.memory_service.get_recent_atoms(user["id"], limit=30)
    atoms_text = "\n".join(a.get("content", "") for a in atoms) if atoms else ""
    existing = await get_skills(container.supabase_client, user["id"], tenant_id)
    skills = await generate_skills(atoms_text, existing)
    if skills:
        await save_skills(container.supabase_client, user["id"], tenant_id, skills)
        await _invalidate_personalized_answer_cache(container, user["id"])
    return {"skills": skills, "count": len(skills)}


@router.post("/memory/relevant")
async def relevant_memories_endpoint(
    body: RelevantMemoryRequest,
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
) -> list[dict]:
    """Return memories semantically relevant to a query via match_user_memories RPC."""
    if not getattr(container, "memory_service", None):
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )
    rows = await container.memory_service.search_semantic(
        user["id"], body.query, limit=body.limit, min_similarity=0.6
    )
    out = []
    for r in rows:
        created = r.get("created_at")
        if not isinstance(created, str):
            created = created.isoformat() if created else ""
        out.append(
            {
                "id": str(r.get("id", "")),
                "content": r.get("content", ""),
                "similarity": float(r.get("similarity", 0.0)),
                "created_at": created,
            }
        )
    return out


@router.get("/memory/conversations")
async def list_conversation_continuity_endpoint(
    limit: int = 5,
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
) -> list[dict]:
    """List recent conversation memories (for continuity display)."""
    if not container.user_profile:
        raise HTTPException(
            status_code=501, detail="Profile features are not available at this time."
        )
    rows = await container.user_profile.get_recent_memories(user["id"], limit=limit)
    out = []
    for m in rows:
        started = m.started_at
        if not isinstance(started, str):
            try:
                started = _dt.datetime.fromtimestamp(float(started), _dt.UTC).isoformat()
            except Exception:
                started = str(started)
        out.append(
            {
                "session_id": m.session_id,
                "started_at": started,
                "key_insights": m.key_insights or [],
                "follow_up_suggestions": m.follow_up_suggestions or [],
            }
        )
    return out


class KGNodeAnalytics(BaseModel):
    degree: int = 0
    betweenness: float = 0.0
    closeness: float = 0.0
    pagerank: float = 0.0
    hits_hub: float = 0.0
    hits_authority: float = 0.0


class KGNode(BaseModel):
    id: str
    label: str
    type: str
    teacher: str | None = None
    state_category: str | None = None
    content: str | None = None
    analytics: KGNodeAnalytics | None = None
    community: int = -1
    source_ref: MemorySourceRef | None = None


class KGEdge(BaseModel):
    source: str
    target: str
    label: str | None = None


class PersonalKGResponse(BaseModel):
    nodes: list[KGNode]
    edges: list[KGEdge]
    count: int


@router.get("/memory/knowledge-graph", response_model=PersonalKGResponse)
async def personal_knowledge_graph_endpoint(
    request: Request,
    view: str = "personal",
    container: ServiceContainer = Depends(get_container_async),
) -> PersonalKGResponse:
    """Return the user's personal knowledge graph.

    With Supabase auth: returns personal consciousness graph if view == "personal".
    Supports view="ontology" to get the public teaching ontology.
    Anonymous access is allowed when no credentials are present.
    """
    svc = getattr(container, "memory_service_v2", None) or getattr(
        container, "memory_service", None
    )
    if svc is None:
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )

    resolved_user = await _resolve_kg_user(request)
    user_id = resolved_user.get("id") if resolved_user else None
    tenant_id = get_tenant_id_from_user(resolved_user)
    normalized_view = (view or "personal").strip().lower()
    if normalized_view not in {"personal", "ontology"}:
        raise HTTPException(status_code=400, detail="Unsupported knowledge-graph view.")

    # Personal graph access is user data. Anonymous callers may only request the
    # public ontology view; accepting "personal" with a missing user id silently
    # fell back to public data and made the auth contract dependent on service
    # implementation details.
    if normalized_view == "personal" and not user_id:
        raise HTTPException(
            status_code=401, detail="Authentication required for the personal knowledge graph."
        )

    with TenantContext.scope(
        tenant_id,
        email=(resolved_user or {}).get("email") or "",
        user_id=user_id or "",
    ):
        result = await svc.build_personal_knowledge_graph(user_id, view=normalized_view)

    return PersonalKGResponse(
        nodes=[KGNode(**n) for n in result["nodes"]],
        edges=[KGEdge(**e) for e in result["edges"]],
        count=len(result["nodes"]),
    )


async def _resolve_kg_user(request: Request) -> dict | None:
    """Resolve the full authenticated identity for a Knowledge Graph request.

    Personal graph routes need both user_id and tenant_id. Returning the entire
    auth-bridge identity avoids deriving a tenant from a user ID or relying on
    request.state being populated by a different router dependency.
    Missing credentials are allowed only for the public ontology view; invalid
    or expired bearer tokens continue to fail closed.
    """
    from fastapi.security.http import HTTPAuthorizationCredentials

    auth_header = request.headers.get("Authorization", "")
    token: HTTPAuthorizationCredentials | None = None
    if auth_header.startswith("Bearer "):
        token = HTTPAuthorizationCredentials(scheme="Bearer", credentials=auth_header[7:])
    try:
        user = await auth_bridge.get_user(request, token)
    except HTTPException:
        if token is not None:
            raise
        return None
    return user if isinstance(user, dict) and user.get("id") else None


async def _resolve_kg_user_id(request: Request) -> str | None:
    """Backward-compatible identity helper; new KG routes retain tenant claims."""
    user = await _resolve_kg_user(request)
    return user.get("id") if user else None


class KGExportRequest(BaseModel):
    view: str = "personal"
    title: str = "Wisdom Map"

    @field_validator("title", mode="before")
    @classmethod
    def _validate_title(cls, value: Any) -> str:
        if value is None:
            return "Wisdom Map"
        text = str(value)
        if len(text) > _MAX_EXPORT_TITLE_LEN:
            raise ValueError(f"title must be at most {_MAX_EXPORT_TITLE_LEN} characters")
        if not re.match(r"^[\w\s\-_.()]+$", text, re.UNICODE):
            raise ValueError("title contains disallowed characters")
        return text


@router.post("/memory/knowledge-graph/export")
async def export_knowledge_graph_endpoint(
    request: Request,
    body: KGExportRequest,
    container: ServiceContainer = Depends(get_container_async),
):
    """Export the current knowledge graph as a standalone interactive HTML file."""
    if not settings.kg_export_enabled:
        raise HTTPException(status_code=501, detail="Knowledge graph export is not enabled.")

    svc = getattr(container, "memory_service_v2", None) or getattr(
        container, "memory_service", None
    )
    if svc is None:
        raise HTTPException(
            status_code=501, detail="Memory features are not available at this time."
        )

    resolved_user = await _resolve_kg_user(request)
    user_id = resolved_user.get("id") if resolved_user else None
    tenant_id = get_tenant_id_from_user(resolved_user)
    normalized_view = (body.view or "personal").strip().lower()
    if normalized_view not in {"personal", "ontology"}:
        raise HTTPException(status_code=400, detail="Unsupported knowledge-graph view.")
    if normalized_view == "personal" and not user_id:
        raise HTTPException(
            status_code=401, detail="Authentication required for the personal knowledge graph."
        )

    with TenantContext.scope(
        tenant_id,
        email=(resolved_user or {}).get("email") or "",
        user_id=user_id or "",
    ):
        result = await svc.build_personal_knowledge_graph(user_id, view=normalized_view)

    try:
        html_content = await asyncio.wait_for(
            asyncio.to_thread(
                kg_analytics.export_d3blocks_html, result, title=html.escape(body.title)
            ),
            timeout=30.0,
        )
    except ImportError as e:
        raise HTTPException(status_code=501, detail=str(e))
    except TimeoutError:
        raise HTTPException(status_code=500, detail="Export failed: timed out")
    except Exception:
        logger.exception("Knowledge graph export failed")
        raise HTTPException(status_code=500, detail="Export failed")

    from io import StringIO

    from fastapi.responses import StreamingResponse

    filename = f"{_sanitize_filename(body.title)}_map.html"
    return StreamingResponse(
        StringIO(html_content),
        media_type="text/html",
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "Cache-Control": "private, no-store",
        },
    )


class ComprehensionFeedback(BaseModel):
    evidence_id: str = Field(min_length=1, max_length=256)
    signal: Literal["understood", "needs_example"]
    incognito: bool


@router.post("/memory/comprehension-feedback")
async def record_feedback(
    body: ComprehensionFeedback,
    user: dict = Depends(get_current_user_from_supabase),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    from services.evidence_governance import resolve_active_candidates
    from services.seeker.consent import SIGNALS_TABLE

    if body.incognito or not settings.seeker_comprehension_recovery_enabled:
        raise HTTPException(
            status_code=403, detail="Learning feedback is unavailable for this turn"
        )
    tenant_id = get_tenant_id_from_user(user)
    with TenantContext.scope(tenant_id, user_id=user["id"]):
        try:
            receipt = await container.memory_outbox.active_consent(
                user_id=user["id"], tenant_id=tenant_id
            )
            if not receipt:
                raise HTTPException(status_code=403, detail="Memory consent is required")
            candidates = await resolve_active_candidates([body.evidence_id])
            if body.evidence_id not in candidates:
                raise HTTPException(status_code=409, detail="The passage is no longer available")
            await asyncio.to_thread(
                lambda: (
                    container.supabase_client.table(SIGNALS_TABLE)
                    .insert(
                        {
                            "user_id": user["id"],
                            "tenant_id": tenant_id,
                            "consent_receipt_id": receipt["id"],
                            "signal_type": body.signal,
                            "strategy_used": "explicit_feedback",
                            "confidence": 1.0,
                            "evidence_id": body.evidence_id,
                            "concept_name": "unspecified",
                        }
                    )
                    .execute()
                )
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail="Learning feedback is temporarily unavailable"
            ) from exc
    return {"recorded": True}


class MemoryConsentRequest(BaseModel):
    granted: bool
    consent_version: str = Field(default="memory-v1", pattern=r"^memory-v1$")


@router.post("/memory/consent")
async def set_memory_consent_endpoint(
    body: MemoryConsentRequest,
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Record a revocable, versioned consent receipt for future memory writes."""
    outbox = getattr(container, "memory_outbox", None)

    if outbox is None:
        raise HTTPException(status_code=503, detail="Durable memory storage is unavailable")
    tenant_id = get_tenant_id_from_user(user)
    receipt = await outbox.record_consent(
        user_id=user["id"],
        tenant_id=tenant_id,
        granted=body.granted,
        consent_version=body.consent_version,
    )
    pending_deleted = 0
    pending_extractions_deleted = 0
    # Reported in the response so the caller can see progress rows were erased.
    learning_path_progress_deleted = 0
    cache_entries_invalidated = 0
    graph_cache_entries_invalidated = 0
    if not body.granted:
        # Revocation must make already-rendered private graph projections
        # unavailable immediately, not only after their 60-second cache TTL.
        from services.memory_service_v2 import MemoryServiceV2

        graph_cache_entries_invalidated = MemoryServiceV2.invalidate_personal_knowledge_graph_cache(
            user_id=user["id"],
            tenant_id=tenant_id,
        )
        try:
            pending_deleted = await outbox.delete_user_rows(user_id=user["id"], tenant_id=tenant_id)
            client = getattr(container, "supabase_client", None)
            if client is None:
                raise RuntimeError("pending extraction store unavailable")
            pending_extractions_deleted = await _delete_supabase_memory_rows(
                client,
                "pending_extractions",
                user["id"],
                tenant_id=tenant_id,
            )
            from services.cache.invalidation import invalidate_user_exact_cache

            cache_entries_invalidated = await invalidate_user_exact_cache(container, user["id"])
            from services.seeker.consent import erase_seeker_signals

            await erase_seeker_signals(container, user["id"], tenant_id)
            # Consent withdrawal erases learning-path progress too (consent: it was collected
            # under the memory consent); scoped to this user and tenant only.
            learning_path_progress_deleted = await _delete_supabase_memory_rows(
                client,
                "learning_path_progress",
                user["id"],
                tenant_id=tenant_id,
            )
        except Exception as exc:
            # The exception trace is useful for operations; the user ID is not.
            logger.error(
                "Memory consent was revoked but cleanup could not be confirmed (%s)",
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    "Consent revocation was recorded, but cleanup is incomplete. "
                    "Retry revocation before relying on memory removal."
                ),
            ) from exc
    return {
        "status": "granted" if body.granted else "revoked",
        "receipt_id": receipt.get("id"),
        "consent_version": body.consent_version,
        "pending_outbox_rows_deleted": pending_deleted,
        "pending_extractions_deleted": pending_extractions_deleted,
        "learning_path_progress_deleted": learning_path_progress_deleted,
        "personalized_cache_entries_invalidated": cache_entries_invalidated,
        "personal_graph_cache_entries_invalidated": graph_cache_entries_invalidated,
    }


async def _delete_supabase_memory_rows(
    client: Any,
    table: str,
    user_id: str,
    tenant_id: str | None = None,
    *,
    ignore_missing_table: bool = False,
) -> int:
    def _delete() -> Any:
        query = client.table(table).delete().eq("user_id", user_id)
        if tenant_id is not None:
            query = query.eq("tenant_id", tenant_id)
        # All tables handled here must expose user_id, while several use
        # it as their primary key and do not have an id column. Request only
        # this guaranteed, non-content field to count confirmed deletions.
        return query.select("user_id").execute()

    if ignore_missing_table:
        from postgrest.exceptions import APIError

        try:
            result = await asyncio.to_thread(_delete)
        except APIError as exc:
            if str(getattr(exc, "code", "")) in {"42P01", "PGRST205"}:
                return 0
            raise
    else:
        result = await asyncio.to_thread(_delete)
    rows = getattr(result, "data", None) or []
    return len(rows)


async def _clear_user_seen_clips(container: Any, user_id: str) -> int:
    """Clear server-side seen-clip tracking in Redis and local fallback across tenants."""
    import inspect

    from services import first_person_seen_store as seen_store

    if not seen_store._is_safe_id(user_id):
        return 0

    cleared = 0
    local_tenants = {"default", "oneness"}
    current_tenant = TenantContext.get()
    if current_tenant and seen_store._is_safe_id(current_tenant):
        local_tenants.add(current_tenant)

    user_marker = f":{user_id}:"
    for key in list(seen_store._LOCAL_STORE):
        if key.startswith("fp_seen:") and user_marker in key:
            parts = key.split(":", 3)
            if len(parts) >= 3 and parts[2] == user_id and seen_store._is_safe_id(parts[1]):
                local_tenants.add(parts[1])

    for tid in sorted(local_tenants):
        c_key = seen_store._clip_key(tid, user_id)
        v_key = seen_store._video_key(tid, user_id)
        had_local = c_key in seen_store._LOCAL_STORE or v_key in seen_store._LOCAL_STORE
        await asyncio.to_thread(seen_store.clear_seen_clips, user_id, tid, None)
        if had_local:
            cleared += 1

    redis_client = getattr(container, "redis_client", None)
    if redis_client is not None:
        pattern = f"fp_seen:*:{user_id}:*"
        scan_iter = getattr(redis_client, "scan_iter", None)
        keys: list[Any] = []
        if callable(scan_iter):
            iterator = scan_iter(match=pattern)
            if hasattr(iterator, "__aiter__"):
                keys = [k async for k in iterator]
            else:
                keys = await asyncio.to_thread(lambda: list(iterator))
        elif callable(getattr(redis_client, "keys", None)):
            res = await asyncio.to_thread(redis_client.keys, pattern)
            if inspect.isawaitable(res):
                res = await res
            keys = list(res or [])

        discovered = set(local_tenants)
        for raw_key in keys:
            key_str = (
                raw_key.decode("utf-8", errors="ignore")
                if isinstance(raw_key, bytes)
                else str(raw_key)
            )
            parts = key_str.split(":")
            if (
                len(parts) >= 3
                and parts[0] == "fp_seen"
                and parts[2] == user_id
                and seen_store._is_safe_id(parts[1])
            ):
                discovered.add(parts[1])

        if keys:
            delete_fn = redis_client.delete
            for offset in range(0, len(keys), 500):
                batch = keys[offset : offset + 500]
                if inspect.iscoroutinefunction(delete_fn):
                    await delete_fn(*batch)
                else:
                    del_res = await asyncio.to_thread(delete_fn, *batch)
                    if inspect.isawaitable(del_res):
                        await del_res
            cleared += len(keys)

        if not inspect.iscoroutinefunction(getattr(redis_client, "delete", None)):
            for tid in sorted(discovered):
                if not await asyncio.to_thread(
                    seen_store.clear_seen_clips, user_id, tid, redis_client
                ):
                    raise RuntimeError("seen-clip cleanup failed")
        return cleared

    memory_service = getattr(container, "memory_service", None)
    get_redis = getattr(memory_service, "_get_redis", None)
    if callable(get_redis):
        async_redis = await get_redis()
        if async_redis is not None:
            pattern = f"fp_seen:*:{user_id}:*"
            keys = [k async for k in async_redis.scan_iter(match=pattern, count=500)]
            for offset in range(0, len(keys), 500):
                await async_redis.delete(*keys[offset : offset + 500])
            cleared += len(keys)
    return cleared


async def _delete_user_study_notebook_items(client: Any, user_id: str) -> int:
    """Delete saved Q/A payloads through the user's notebook ownership chain.

    study_notebook_items has no user_id/tenant_id column of its own. Resolve
    the parent notebook IDs first, then delete children before deleting parents;
    RLS/foreign-key cascade remains a second layer, not the deletion contract.
    """

    def _list_notebooks() -> Any:
        return client.table("study_notebooks").select("id").eq("user_id", user_id).execute()

    notebooks_result = await asyncio.to_thread(_list_notebooks)
    notebook_rows = getattr(notebooks_result, "data", None) or []
    notebook_ids = [
        row["id"] for row in notebook_rows if isinstance(row, dict) and row.get("id") is not None
    ]
    if not notebook_ids:
        return 0

    def _delete_items() -> Any:
        return (
            client.table("study_notebook_items")
            .delete()
            .in_("notebook_id", notebook_ids)
            .select("id")
            .execute()
        )

    items_result = await asyncio.to_thread(_delete_items)
    return len(getattr(items_result, "data", None) or [])


@router.delete("/memory/all")
async def delete_all_memory_endpoint(
    user: dict = Depends(get_current_user_from_supabase),
    _tenant: None = Depends(set_tenant_from_request),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Irreversibly erase every durable memory plane owned by this user.

    Failures are retained in the deletion receipt so the caller can retry. The
    endpoint never reports a full erasure when any known store could not be
    reached.
    """
    return await erase_all_memory(user_id=user["id"], container=container)


async def erase_all_memory(
    *, user_id: str, container: ServiceContainer, record_receipt: bool = True
) -> dict:
    """Apply the same erasure operations to live requests and restore replays."""
    # The endpoint means whole-account erasure, not deletion in the currently
    # selected tenant. User IDs are globally unique; all derived stores must be
    # purged for this identity across every tenant namespace.
    receipt_tenant_id = "*"
    counts: dict[str, int] = {}
    failures: list[str] = []
    outbox = getattr(container, "memory_outbox", None)

    if record_receipt:
        # Writes may have occurred while a previous attempt was pending, so
        # first resolve its mirror, then run a fresh full-store erasure.
        try:
            from services.personalization.restore_fence import retry_user_mirrors

            await asyncio.to_thread(
                retry_user_mirrors,
                getattr(container, "supabase_client", None),
                getattr(settings, "redis_url", None),
                user_id,
            )
        except Exception as exc:
            logger.error("Pending erasure mirror retry failed (%s)", type(exc).__name__)
            return {
                "status": "restore_protection_pending",
                "receipt_id": None,
                "store_erasure": "unverified",
                "deleted": {},
                "failures": [],
            }

    def _unavailable(name: str) -> None:
        """Refuse to certify erasure when a known memory plane cannot be inspected."""
        counts[name] = 0
        failures.append(f"{name}: Storage adapter unavailable")

    async def _attempt(name: str, operation: Any) -> None:
        try:
            result = operation()
            if hasattr(result, "__await__"):
                result = await result
            if isinstance(result, dict):
                counts[name] = int(result.get("deleted", result.get("count", 1)))
            elif isinstance(result, bool):
                counts[name] = int(result)
            else:
                counts[name] = int(result)
        except Exception:
            counts[name] = 0
            failures.append(f"{name}: Operation failed")
            logger.exception("Memory erasure failed for %s", name)

    if outbox is not None:
        await _attempt(
            "memory_outbox",
            lambda: outbox.delete_user_rows(user_id=user_id, tenant_id=None),
        )
    else:
        _unavailable("memory_outbox")

    from services.cache.invalidation import invalidate_user_exact_cache

    await _attempt(
        "exact_answer_cache",
        lambda: invalidate_user_exact_cache(container, user_id, all_tenants=True),
    )

    # The personal KG cache stores rendered private memory text separately
    # from the answer cache. Full erasure must evict it across every tenant.
    from services.memory_service_v2 import MemoryServiceV2

    await _attempt(
        "personal_knowledge_graph_cache",
        lambda: MemoryServiceV2.invalidate_personal_knowledge_graph_cache(
            user_id=user_id,
            all_tenants=True,
        ),
    )

    client = getattr(container, "supabase_client", None)
    if client is not None:
        for table in (
            "guru_core_memory",
            "guru_memories",
            "user_episodes",
            "guru_session_summaries",
            "memory_compaction_snapshots",
            "user_scene_blocks",
            "user_skills",
            # Canonical memory and everything that holds a plaintext copy of it:
            # the audit tables snapshot statements (old_state/new_state, reason,
            # metadata), so erasing only canonical_memories would leave the
            # seeker's words behind. user_profiles and conversation_memories are
            # what we know about the seeker too.
            "canonical_memories",
            "canonical_memory_events",
            "memory_audit_events",
            # These rollback snapshots contain serialized plaintext memory too.
            "canonical_memory_compaction_snapshots",
            "conversation_memories",
            "user_profiles",
            "user_personas",
            "pending_extractions",
        ):
            await _attempt(
                table,
                lambda table=table: _delete_supabase_memory_rows(client, table, user_id),
            )
        for optional_table in ("seeker_comprehension_signals", "learning_path_progress"):
            await _attempt(
                optional_table,
                lambda optional_table=optional_table: _delete_supabase_memory_rows(
                    client,
                    optional_table,
                    user_id,
                    ignore_missing_table=True,
                ),
            )
        # Saved notebook answers may contain full personal Q/A text and are
        # projected into the personal Knowledge Graph. Erase children first.
        await _attempt(
            "study_notebook_items",
            lambda: _delete_user_study_notebook_items(client, user_id),
        )
        await _attempt(
            "study_notebooks",
            lambda: _delete_supabase_memory_rows(client, "study_notebooks", user_id),
        )
    else:
        _unavailable("supabase_memory_tables")
        _unavailable("study_notebook_items")
        _unavailable("study_notebooks")

    memory_service = getattr(container, "memory_service", None)
    if memory_service is not None:

        async def _clear_ephemeral() -> int:
            cleared = await memory_service.clear_ephemeral(user_id, all_tenants=True)
            if cleared is not True:
                raise RuntimeError(
                    "Redis and process-local ephemeral memory deletion was not confirmed"
                )
            return 1

        await _attempt("ephemeral_memory", _clear_ephemeral)

        async def _delete_qdrant() -> int:
            from qdrant_client.http import models

            qdrant = await asyncio.to_thread(memory_service._get_qdrant_v2)
            if qdrant is None:
                raise RuntimeError("Qdrant adapter unavailable")
            collections_result = await asyncio.to_thread(qdrant.get_collections)
            collection_names = [
                str(item.name)
                for item in getattr(collections_result, "collections", [])
                if getattr(item, "name", None)
            ]
            # User facts can live in the global collection or a per-guru/
            # tenant-namespaced memory collection. Filter by the globally unique
            # user UUID in every recognized memory collection; never remove an
            # entire collection or any other user's points.
            candidate_names = sorted(
                name
                for name in collection_names
                if (
                    name.split("__tenant_", 1)[0] == "global_memory"
                    or name.split("__tenant_", 1)[0].endswith("_memory")
                )
            )
            selector = models.Filter(
                must=[
                    models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id)),
                ]
            )
            deleted_total = 0
            for collection in candidate_names:
                # Exact count includes every page; wait=True confirms the
                # server applied the deletion before a full-erasure receipt.
                count_result = await asyncio.to_thread(
                    qdrant.count,
                    collection_name=collection,
                    count_filter=selector,
                    exact=True,
                )
                await asyncio.to_thread(
                    qdrant.delete,
                    collection_name=collection,
                    points_selector=selector,
                    wait=True,
                )
                deleted_total += int(count_result.count)
            return deleted_total

        await _attempt("qdrant_global_memory", _delete_qdrant)

        async def _delete_neo4j() -> int:
            driver = await asyncio.to_thread(memory_service._get_neo4j)
            if driver is None:
                raise RuntimeError("Neo4j/Memgraph adapter unavailable")

            def _delete() -> int:
                with driver.session() as session:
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
                        RETURN size(memories) AS deleted
                        """,
                        user_id=user_id,
                    )
                    row = result.single()
                    return int(row["deleted"]) if row else 0

            return await asyncio.to_thread(_delete)

        await _attempt("neo4j_global_memory", _delete_neo4j)
    else:
        _unavailable("ephemeral_memory")
        _unavailable("qdrant_global_memory")
        _unavailable("neo4j_global_memory")

    await _attempt("seen_clips", lambda: _clear_user_seen_clips(container, user_id))

    integration = getattr(container, "canonical_memory_integration", None)
    canonical_index = getattr(getattr(integration, "memory_retriever", None), "_vector_index", None)
    if canonical_index is not None:
        await _attempt(
            "qdrant_canonical_memory",
            lambda: canonical_index.delete_all_user(user_id=user_id, all_tenants=True),
        )
    else:
        _unavailable("qdrant_canonical_memory")

    second_brain = getattr(container, "second_brain", None)
    if second_brain is not None:
        await _attempt("second_brain", lambda: second_brain.crypto_shred(user_id))
    else:
        _unavailable("second_brain")

    # The account purge calls this same erasure path. Local compliance files
    # can contain records from older releases, so completion requires the
    # logger to confirm its scrub even when the other stores were already empty.
    compliance_logger = getattr(container, "compliance_logger", None)
    pseudonymize = getattr(compliance_logger, "pseudonymize_user", None)
    if not callable(pseudonymize):
        _unavailable("compliance_audit_logs")
    else:
        try:
            scrubbed = await asyncio.to_thread(pseudonymize, user_id)
            if type(scrubbed) is not int or scrubbed < 0:
                raise ValueError("invalid audit scrub count")
            counts["compliance_audit_logs"] = scrubbed
        except Exception as exc:
            counts["compliance_audit_logs"] = 0
            failures.append("compliance_audit_logs: Operation failed")
            # Neither the identity nor filesystem exception text belongs in a
            # newly written log; the receipt gives the user a retryable result.
            logger.error("Compliance audit erasure failed (%s)", type(exc).__name__)

    status = "completed" if not failures else "partial_failure"
    receipt: dict[str, Any] = {
        "user_id": user_id,
        "tenant_id": receipt_tenant_id,
        "store_counts": counts,
        "status": status,
    }
    receipt_timestamp = None
    if record_receipt:
        try:
            if outbox is None or not callable(getattr(outbox, "write_deletion_receipt", None)):
                raise RuntimeError("deletion receipt adapter unavailable")
            persisted = await outbox.write_deletion_receipt(
                user_id=user_id,
                tenant_id=receipt_tenant_id,
                store_counts=counts,
                status=status,
                error="; ".join(failures) if failures else None,
            )
            if (
                not isinstance(persisted, dict)
                or not persisted.get("id")
                or not persisted.get("deleted_at")
                or persisted.get("status") != status
            ):
                raise ValueError("deletion receipt persistence was not confirmed")
            from datetime import datetime

            parsed_timestamp = datetime.fromisoformat(
                str(persisted["deleted_at"]).replace("Z", "+00:00")
            )
            if parsed_timestamp.tzinfo is None or parsed_timestamp.utcoffset() is None:
                raise ValueError("deletion receipt timestamp is not timezone-aware")
            receipt_timestamp = parsed_timestamp
            receipt = persisted
        except Exception as exc:
            failures.append("deletion_receipt: Persistence not confirmed")
            status = "partial_failure"
            receipt["status"] = status
            logger.error("Erasure receipt could not be verified (%s)", type(exc).__name__)
    if receipt_timestamp is not None:
        # Mirror the receipt time to the external ledger mark so a later
        # Postgres rollback is detected at startup (restore_fence finding a).
        # A failed mirror is degraded restore detection, but the database row
        # itself is confirmed and remains the source of the high-water mark.
        try:
            from services.personalization.restore_fence import mirror_receipt

            await asyncio.to_thread(
                mirror_receipt,
                getattr(container, "supabase_client", None),
                getattr(settings, "redis_url", None),
                str(receipt["id"]),
            )
        except Exception as exc:
            logger.error(
                "Erasure ledger mirror not updated (%s); restore rollback detection degraded",
                type(exc).__name__,
            )
            if status == "completed":
                status = "restore_protection_pending"
    return {
        "status": status,
        "store_erasure": "confirmed" if not failures else "unverified",
        "receipt_id": receipt.get("id"),
        "deleted": counts,
        "failures": failures,
    }

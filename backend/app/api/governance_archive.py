"""Section 13.3 Knowledge Archive & Rights Governance admin API."""

from __future__ import annotations

import asyncio
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from app import telemetry_db
from services.auth_service import require_aal2, require_admin
from services.knowledge_archive_governance import KnowledgeArchiveGovernanceService

router = APIRouter(prefix="/api/admin/governance", tags=["governance-archive"])


async def _require_admin(user: dict = Depends(require_aal2)) -> dict:
    """Enforce AAL2 + superuser + ADMIN_USER_IDS (P1-SEC-1)."""
    return await require_admin(user)


def _service() -> KnowledgeArchiveGovernanceService:
    client = telemetry_db._get_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Governance store is unavailable")
    return KnowledgeArchiveGovernanceService(client)


class ReleaseRightsUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rights_status: Literal["unverified", "licensed", "quarantined", "revoked"]
    rights_basis_ref: Optional[str] = Field(default=None, max_length=500)
    allowed_uses: Optional[dict[str, bool]] = None
    expires_at: Optional[str] = Field(default=None, max_length=64)
    review_due_at: Optional[str] = Field(default=None, max_length=64)


class ReleaseWithdrawRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1, max_length=1000)


class EvidenceCorrectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str = Field(..., min_length=1, max_length=256)
    corrected_text: str = Field(..., min_length=1, max_length=20000)
    reason: str = Field(default="", max_length=1000)
    approved: bool = False


class SpeakerReviewUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str = Field(..., min_length=1, max_length=256)
    teacher_id: str = Field(..., min_length=1, max_length=128)
    evidence_ref: str = Field(..., min_length=1, max_length=256)


@router.get("/inventory")
async def get_governance_inventory(
    corpus_id: Optional[str] = Query(default=None, max_length=160),
    rights_status: Optional[str] = Query(default=None, max_length=32),
    limit: int = Query(default=100, ge=1, le=200),
    _user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    svc = _service()
    return await asyncio.to_thread(
        svc.list_inventory,
        corpus_id=corpus_id,
        rights_filter=rights_status,
        limit=limit,
    )


@router.get("/sources/{source_identity:path}/history")
async def get_source_version_history(
    source_identity: str,
    corpus_id: Optional[str] = Query(default=None, max_length=160),
    _user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    svc = _service()
    return await asyncio.to_thread(svc.get_source_history, source_identity, corpus_id=corpus_id)


@router.post("/releases/{release_id}/rights")
async def update_release_rights(
    release_id: str,
    body: ReleaseRightsUpdateRequest,
    _user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    svc = _service()
    try:
        updated = await asyncio.to_thread(
            svc.update_release_rights,
            release_id,
            rights_status=body.rights_status,
            rights_basis_ref=body.rights_basis_ref,
            allowed_uses=body.allowed_uses,
            expires_at=body.expires_at,
            review_due_at=body.review_due_at,
        )
        return {"ok": True, "release": updated}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/releases/{release_id}/withdraw")
async def withdraw_governance_release(
    release_id: str,
    body: ReleaseWithdrawRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    svc = _service()
    try:
        out = await asyncio.to_thread(svc.withdraw_release, release_id, reason=body.reason)
        return {**out, "actor": str(user.get("id") or user.get("sub") or "")}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/corrections", status_code=201)
async def create_governance_correction(
    body: EvidenceCorrectionRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    svc = _service()
    try:
        row = await asyncio.to_thread(
            svc.record_correction,
            body.evidence_id,
            corrected_text=body.corrected_text,
            reason=body.reason,
            actor_id=str(user.get("id") or user.get("sub") or ""),
            approved=body.approved,
        )
        return {"ok": True, "correction": row}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/speaker-reviews")
async def upsert_governance_speaker_review(
    body: SpeakerReviewUpsertRequest,
    user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    svc = _service()
    try:
        row = await asyncio.to_thread(
            svc.record_speaker_review,
            body.evidence_id,
            teacher_id=body.teacher_id,
            evidence_ref=body.evidence_ref,
            reviewer_id=str(user.get("id") or ""),
        )
        return {"ok": True, "review": row}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/consistency")
async def get_governance_consistency(
    corpus_id: Optional[str] = Query(default=None, max_length=160),
    _user: dict = Depends(_require_admin),
) -> dict[str, Any]:
    svc = _service()
    return await asyncio.to_thread(svc.get_consistency_and_releases, corpus_id=corpus_id)

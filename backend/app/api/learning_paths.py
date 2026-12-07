"""Reviewed learning paths with consent-bound, tenant-scoped learner progress."""

from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from httpx import RequestError
from postgrest.exceptions import APIError
from pydantic import BaseModel, Field

from app import telemetry_db
from app.api.admin import _require_admin
from app.config import settings
from services.auth_service import get_current_user_from_supabase
from services.evidence_governance import EvidenceGovernanceStore, EvidenceGovernanceUnavailable
from services.learning_path_store import LearningPathStore
from services.learning_paths import (
    ReviewedPath,
    ReviewedPrerequisite,
    compile_reviewed_path,
    require_objectives_and_pacing,
)
from services.memory_outbox import MemoryOutbox
from services.personalization.restore_fence import require_restore_replay_complete
from services.tenant_context import get_tenant_id_from_user


def _store_guard():
    try:
        yield
    except (APIError, RequestError) as exc:
        if getattr(exc, "code", None) == "23505":
            raise HTTPException(409, "Path revision already reviewed") from exc
        raise HTTPException(503, "Learning path store unavailable") from exc


class PrivatePathRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private_response(request):
            try:
                response = await handler(request)
            except RequestValidationError as exc:
                response = await request_validation_exception_handler(request, exc)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), "Cache-Control": "private, no-store"}
                raise
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return private_response


router = APIRouter(
    prefix="/api/learning-paths",
    tags=["learning-paths"],
    dependencies=[Depends(_store_guard)],
    route_class=PrivatePathRoute,
)


class PrerequisiteInput(BaseModel):
    before: str = Field(min_length=1, max_length=200)
    after: str = Field(min_length=1, max_length=200)
    explanation: str = Field(min_length=1, max_length=1000)


class DraftInput(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    evidence_ids: list[str] = Field(min_length=1, max_length=100)
    prerequisites: list[PrerequisiteInput] = Field(default_factory=list, max_length=500)
    # Optional at draft time (a draft can be saved incomplete); enforced on approval.
    # why: each string was unbounded (only the list was capped), so one draft could carry
    # megabytes; 10 matches services.learning_paths.MAX_OBJECTIVES, enforced again on approval.
    objectives: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(
        default_factory=list, max_length=10
    )
    session_minutes: int | None = Field(default=None, ge=1, le=240)
    sessions_per_week: int | None = Field(default=None, ge=1, le=14)


class ProgressInput(BaseModel):
    evidence_id: str = Field(min_length=1, max_length=256)
    completed: bool


def _identity(user: dict) -> str:
    try:
        return str(UUID(str(user.get("sub") or user.get("id"))))
    except (ValueError, TypeError):
        raise HTTPException(403, "Authenticated identity required") from None


def _client():
    client = telemetry_db._get_client()
    if client is None:
        raise HTTPException(503, "Learning path store unavailable")
    return client


def _compile(row: dict, decision: dict, client, tenant: str):
    if decision["decision"] != "approved" or row["corpus_id"] != settings.default_corpus_id:
        raise HTTPException(404, "Path unavailable")
    reference = str(row["revision_id"])
    reviewer = str(decision["reviewer_id"])
    path = ReviewedPath(
        reference,
        row["title"],
        tuple(row["evidence_ids"]),
        tuple(
            ReviewedPrerequisite(**edge, review_ref=reference, reviewer_id=reviewer)
            for edge in row["prerequisites"]
        ),
        reference,
        reviewer,
        "approved",
        tuple(row.get("objectives") or ()),
        row.get("session_minutes"),
        row.get("sessions_per_week"),
    )
    try:
        return compile_reviewed_path(
            path, EvidenceGovernanceStore(client), tenant_id=tenant, corpus_id=row["corpus_id"]
        )
    except ValueError:
        raise HTTPException(404, "Path evidence unavailable") from None
    except EvidenceGovernanceUnavailable:
        raise HTTPException(503, "Evidence verification unavailable") from None


# Consent gate for progress: returns the user's ACTIVE memory-consent receipt id or refuses.
# Fail closed: a lookup error is 503 (cannot verify) and no/revoked consent is 403, so progress
# is never read or written without consent; the receipt id is stored on each event.
async def _active_progress_receipt(client, user_id: str, tenant: str) -> str:
    try:
        receipt = await MemoryOutbox(supabase_client=client).active_consent(
            user_id=user_id, tenant_id=tenant
        )
    except Exception as exc:
        raise HTTPException(503, "Learning consent could not be verified") from exc
    if not receipt or not receipt.get("id"):
        raise HTTPException(403, "Active learning consent is required")
    return str(receipt["id"])


@router.post("/drafts", status_code=201)
def create_draft(body: DraftInput, admin: dict = Depends(_require_admin)):
    tenant = get_tenant_id_from_user(admin)
    row = {
        "revision_id": str(uuid4()),
        "tenant_id": tenant,
        "corpus_id": settings.default_corpus_id,
        "title": body.title,
        "evidence_ids": body.evidence_ids,
        "prerequisites": [edge.model_dump() for edge in body.prerequisites],
        "author_id": _identity(admin),
        "objectives": body.objectives,
        "session_minutes": body.session_minutes,
        "sessions_per_week": body.sessions_per_week,
    }
    return LearningPathStore(_client()).create(row)


@router.post("/{revision_id}/approve")
def approve(revision_id: UUID, admin: dict = Depends(_require_admin)):
    tenant, actor, client = get_tenant_id_from_user(admin), _identity(admin), _client()
    store = LearningPathStore(client)
    row = store.revision(tenant, str(revision_id))
    if not row:
        raise HTTPException(404, "Path unavailable")
    if row["author_id"] == actor:
        raise HTTPException(403, "A different reviewer is required")
    if store.decision(tenant, str(revision_id)):
        raise HTTPException(409, "Path revision already reviewed")
    try:
        require_objectives_and_pacing(
            row.get("objectives") or [], row.get("session_minutes"), row.get("sessions_per_week")
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    decision = {
        "revision_id": str(revision_id),
        "tenant_id": tenant,
        "reviewer_id": actor,
        "decision": "approved",
    }
    _compile(row, decision, client, tenant)
    store.review(decision)
    return {"approved": True, "revision_id": str(revision_id)}


@router.get("")
def list_paths(
    response: Response,
    user: dict = Depends(get_current_user_from_supabase),
    offset: int = Query(0, ge=0, le=10000),
    limit: int = Query(20, ge=1, le=100),
):
    response.headers["Cache-Control"] = "private, no-store"
    _identity(user)
    tenant, client = get_tenant_id_from_user(user), _client()
    store = LearningPathStore(client)
    candidates = store.approved(tenant, offset, limit + 1)
    paths = []
    for row, decision in candidates[:limit]:
        try:
            paths.append(_compile(row, decision, client, tenant))
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
    next_offset = offset + limit if len(candidates) > limit and offset + limit <= 10000 else None
    return {"paths": paths, "offset": offset, "limit": limit, "next_offset": next_offset}


@router.get("/{revision_id}")
def read_path(
    revision_id: UUID, response: Response, user: dict = Depends(get_current_user_from_supabase)
):
    response.headers["Cache-Control"] = "private, no-store"
    _identity(user)
    tenant, client = get_tenant_id_from_user(user), _client()
    store = LearningPathStore(client)
    row, decision = (
        store.revision(tenant, str(revision_id)),
        store.decision(tenant, str(revision_id)),
    )
    if not row or not decision:
        raise HTTPException(404, "Path unavailable")
    return _compile(row, decision, client, tenant)


# Fenced: per-learner progress is personal data and must not be served after a
# restore until erasure receipts are replayed. Reviewed-path reads stay open.
@router.get("/{revision_id}/progress", dependencies=[Depends(require_restore_replay_complete)])
async def read_progress(
    revision_id: UUID, response: Response, user: dict = Depends(get_current_user_from_supabase)
):
    response.headers["Cache-Control"] = "private, no-store"
    user_id = _identity(user)
    tenant, client = get_tenant_id_from_user(user), _client()
    store = LearningPathStore(client)
    row, decision = (
        store.revision(tenant, str(revision_id)),
        store.decision(tenant, str(revision_id)),
    )
    if not row or not decision:
        raise HTTPException(404, "Path unavailable")
    path = _compile(row, decision, client, tenant)
    receipt_id = await _active_progress_receipt(client, user_id, tenant)
    events = store.progress_events(tenant, user_id, str(revision_id), receipt_id)
    # Only teachings that are steps of this reviewed revision are reported (no leakage of other
    # evidence ids), and only the latest event per teaching decides completed vs reopened.
    allowed = {step["evidence_id"] for step in path["steps"]}
    completed = sorted(
        evidence_id
        for evidence_id, event in ((event["evidence_id"], event) for event in events)
        if evidence_id in allowed and event["event_type"] == "completed"
    )
    return {"revision_id": str(revision_id), "completed_evidence_ids": completed}


# Fenced for the same reason: writing progress would resurrect erased learner data.
@router.post(
    "/{revision_id}/progress",
    status_code=201,
    dependencies=[Depends(require_restore_replay_complete)],
)
async def record_progress(
    revision_id: UUID,
    body: ProgressInput,
    response: Response,
    user: dict = Depends(get_current_user_from_supabase),
):
    response.headers["Cache-Control"] = "private, no-store"
    user_id = _identity(user)
    tenant, client = get_tenant_id_from_user(user), _client()
    store = LearningPathStore(client)
    row, decision = (
        store.revision(tenant, str(revision_id)),
        store.decision(tenant, str(revision_id)),
    )
    if not row or not decision:
        raise HTTPException(404, "Path unavailable")
    path = _compile(row, decision, client, tenant)
    # Reject ids outside the reviewed path so a client cannot write arbitrary rows under this revision.
    if body.evidence_id not in {step["evidence_id"] for step in path["steps"]}:
        raise HTTPException(404, "Teaching is not part of this path")
    receipt_id = await _active_progress_receipt(client, user_id, tenant)
    try:
        event = store.record_progress(
            {
                "tenant_id": tenant,
                "user_id": user_id,
                "revision_id": str(revision_id),
                "evidence_id": body.evidence_id,
                "event_type": "completed" if body.completed else "reopened",
                "consent_receipt_id": receipt_id,
            }
        )
    except (APIError, RequestError) as exc:
        raise HTTPException(503, "Learning progress could not be saved") from exc
    return {"recorded": True, "event_type": event["event_type"], "evidence_id": body.evidence_id}

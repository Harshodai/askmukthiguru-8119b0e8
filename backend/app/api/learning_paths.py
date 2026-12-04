"""Reviewed learning paths. No learner progress is persisted by this API."""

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
from services.learning_paths import ReviewedPath, ReviewedPrerequisite, compile_reviewed_path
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
    )
    try:
        return compile_reviewed_path(
            path, EvidenceGovernanceStore(client), tenant_id=tenant, corpus_id=row["corpus_id"]
        )
    except ValueError:
        raise HTTPException(404, "Path evidence unavailable") from None
    except EvidenceGovernanceUnavailable:
        raise HTTPException(503, "Evidence verification unavailable") from None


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

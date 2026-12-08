"""Research collections, comparisons, program plans and retreat resume for editorial scopes.

Why a builder function: the scope dependencies (legacy admin tenant vs. an explicitly selected
organization checked live for membership) live in ``editorial.py``. Injecting them keeps this
module free of an import cycle and guarantees these routes use exactly the same isolation rules
as the project routes. Reads need ``editorial.read``; writes need ``editorial.write``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, model_validator

from app.config import settings
from services.editorial.editorial_service import (
    EditorialIntelligenceService,
    EditorialProject,
    ProgramEvidenceError,
    ProgramPlan,
    ProgramSession,
)
from services.editorial.facilitator_followups import (
    FollowupLimit,
    SupabaseFollowupStore,
)
from services.editorial.research_workspace import (
    EvidenceSet,
    WorkspaceStore,
    compare_evidence_sets,
    evidence_view,
    program_view,
    resolve_in_batches,
)
from services.evidence_governance import EvidenceGovernanceUnavailable
from services.tenant_context import TenantContext


@dataclass(frozen=True)
class WorkspaceScope:
    """Authenticated actor plus the organization (None for the legacy personal tenant)."""

    actor: str
    organization_id: UUID | None


class CollectionRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1000)


class CollectionItemRequest(BaseModel):
    kind: Literal["dossier", "evidence"]
    project_id: UUID | None = None
    evidence_id: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def _exactly_one_reference(self) -> CollectionItemRequest:
        # Mirrors the table CHECK so a malformed item is a 422 here, not a database error.
        if (self.kind == "dossier") != (self.project_id is not None) or (
            self.kind == "evidence"
        ) != (self.evidence_id is not None):
            raise ValueError("A dossier item needs project_id; an evidence item needs evidence_id")
        return self


class ComparisonSetRequest(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    project_id: UUID | None = None
    collection_id: UUID | None = None
    evidence_ids: list[str] | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def _one_source(self) -> ComparisonSetRequest:
        if (
            sum(v is not None for v in (self.project_id, self.collection_id, self.evidence_ids))
            != 1
        ):
            raise ValueError("Give exactly one of project_id, collection_id or evidence_ids")
        return self


class ComparisonRequest(BaseModel):
    sets: list[ComparisonSetRequest] = Field(min_length=2, max_length=5)


class ProgramRequest(BaseModel):
    sessions: list[ProgramSession] = Field(min_length=1, max_length=24)

    @model_validator(mode="after")
    def _unique(self) -> ProgramRequest:
        # Reuse the plan model's uniqueness rule so duplicates are a 422 here, not a 500 later.
        ProgramPlan(sessions=self.sessions)
        return self


class FollowupRequest(BaseModel):
    # Facilitator-side to-do only: no learner identity field exists, on purpose (consent and a
    # delivery channel are owner decisions). extra="forbid" so a client cannot smuggle one in.
    model_config = {"extra": "forbid"}

    session_id: str = Field(min_length=1, max_length=80)
    action: str = Field(min_length=1, max_length=500)
    due_date: date | None = None

    @model_validator(mode="after")
    def _action_not_blank(self) -> FollowupRequest:
        if not self.action.strip():
            raise ValueError("action must not be blank")
        return self


class FollowupStatusRequest(BaseModel):
    model_config = {"extra": "forbid"}

    status: Literal["open", "done"]


def get_followup_store(container: Any) -> Any:
    """Same client as the workspace store; a missing client surfaces as 503, never in-memory."""
    sink = getattr(container, "telemetry_sink", None)
    return SupabaseFollowupStore(getattr(sink, "client", None))


class EvidenceViewRevalidationRequest(BaseModel):
    view_token: str = Field(min_length=1, max_length=262_144)


_EVIDENCE_VIEW_TOKEN_VERSION = "rv1"
_EVIDENCE_VIEW_TOKEN_TTL_SECONDS = 5 * 60
_MAX_EVIDENCE_VIEW_ITEMS = 1_000  # 5 comparison sets x 200 evidence IDs each.
_MAX_EVIDENCE_VIEW_TOKEN_BYTES = 262_144
_MAX_EVIDENCE_VIEW_PAYLOAD_BYTES = 512_000
_EVIDENCE_VIEW_DOMAIN = b"editorial-research-evidence-view\x00v1\x00"


def _view_signing_key() -> bytes:
    secret = getattr(settings, "anon_session_hmac_secret", None)
    if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
        raise EvidenceGovernanceUnavailable("Evidence view signing is unavailable")
    return secret.encode("utf-8")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _view_scope_fingerprint(scope: WorkspaceScope) -> str:
    identity = "\x00".join(
        (
            scope.actor,
            TenantContext.get(),
            str(scope.organization_id) if scope.organization_id else "",
        )
    )
    return hmac.new(
        _view_signing_key(),
        b"editorial-research-view-scope\x00" + identity.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _issue_evidence_view_token(scope: WorkspaceScope, evidence: Any) -> str | None:
    """Sign the exact evidence identities and versions returned in one research view."""
    if isinstance(evidence, dict):
        rows = list(evidence.values())
    else:
        rows = list(evidence)
    by_id: dict[str, list[str]] = {}
    for row in rows:
        if hasattr(row, "model_dump"):
            row = row.model_dump(mode="json")
        if not isinstance(row, dict):
            raise EvidenceGovernanceUnavailable("Evidence view returned malformed evidence")
        evidence_id = row.get("evidence_id")
        source_id = row.get("source_id")
        source_version = row.get("source_version")
        content_hash = row.get("content_hash")
        if not (
            isinstance(evidence_id, str)
            and 0 < len(evidence_id) <= 256
            and isinstance(source_id, str)
            and 0 < len(source_id) <= 256
            and isinstance(source_version, str)
            and 0 < len(source_version) <= 256
        ):
            raise EvidenceGovernanceUnavailable("Evidence view is missing stable identity")
        if not isinstance(content_hash, str) or not 0 < len(content_hash) <= 128:
            raise EvidenceGovernanceUnavailable("Evidence view is missing a content fingerprint")
        identity = [source_id, source_version, content_hash]
        previous = by_id.get(evidence_id)
        if previous is not None and previous != identity:
            raise EvidenceGovernanceUnavailable("Evidence view contains conflicting versions")
        by_id[evidence_id] = identity
    if not by_id:
        return None
    if len(by_id) > _MAX_EVIDENCE_VIEW_ITEMS:
        raise EvidenceGovernanceUnavailable("Research evidence view exceeds the revalidation limit")

    now = int(time.time())
    payload = {
        "v": 1,
        "iat": now,
        "exp": now + _EVIDENCE_VIEW_TOKEN_TTL_SECONDS,
        "scope": _view_scope_fingerprint(scope),
        "items": [[eid, *by_id[eid]] for eid in sorted(by_id)],
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    compressed = zlib.compress(raw, level=6)
    encoded = _b64url(compressed)
    signed = f"{_EVIDENCE_VIEW_TOKEN_VERSION}.{encoded}"
    signature = hmac.new(
        _view_signing_key(), _EVIDENCE_VIEW_DOMAIN + signed.encode("ascii"), hashlib.sha256
    ).digest()
    token = f"{signed}.{_b64url(signature)}"
    if len(token) > _MAX_EVIDENCE_VIEW_TOKEN_BYTES:
        raise EvidenceGovernanceUnavailable("Research evidence view token exceeds its size limit")
    return token


def _decode_evidence_view_token(
    token: str, scope: WorkspaceScope
) -> list[tuple[str, str, str, str]]:
    """Verify signature, TTL, and actor/tenant binding before touching canonical evidence."""
    if len(token) > _MAX_EVIDENCE_VIEW_TOKEN_BYTES or not re.fullmatch(
        r"rv1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid evidence view token",
            headers={"Cache-Control": "private, no-store"},
        )
    _, encoded, presented = token.split(".")
    signed = f"{_EVIDENCE_VIEW_TOKEN_VERSION}.{encoded}"
    expected = hmac.new(
        _view_signing_key(), _EVIDENCE_VIEW_DOMAIN + signed.encode("ascii"), hashlib.sha256
    ).digest()
    try:
        provided = base64.b64decode(
            presented + "=" * (-len(presented) % 4), altchars=b"-_", validate=True
        )
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=400,
            detail="Invalid evidence view token",
            headers={"Cache-Control": "private, no-store"},
        ) from None
    if not hmac.compare_digest(expected, provided):
        raise HTTPException(
            status_code=401,
            detail="Invalid evidence view token",
            headers={"Cache-Control": "private, no-store"},
        )
    try:
        compressed = base64.b64decode(
            encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True
        )
        decompressor = zlib.decompressobj()
        raw = decompressor.decompress(compressed, _MAX_EVIDENCE_VIEW_PAYLOAD_BYTES + 1)
        if (
            len(raw) > _MAX_EVIDENCE_VIEW_PAYLOAD_BYTES
            or decompressor.unconsumed_tail
            or decompressor.unused_data
            or not decompressor.eof
        ):
            raise ValueError("oversized or incomplete token payload")
        payload = json.loads(raw)
    except (ValueError, TypeError, zlib.error, json.JSONDecodeError):
        raise HTTPException(
            status_code=400,
            detail="Invalid evidence view token",
            headers={"Cache-Control": "private, no-store"},
        ) from None

    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise HTTPException(
            status_code=400,
            detail="Invalid evidence view token",
            headers={"Cache-Control": "private, no-store"},
        )
    now = int(time.time())
    issued = payload.get("iat")
    expires = payload.get("exp")
    if (
        type(issued) is not int
        or type(expires) is not int
        or issued > now + 30
        or expires <= now
        or expires - issued > _EVIDENCE_VIEW_TOKEN_TTL_SECONDS
    ):
        raise HTTPException(
            status_code=401,
            detail="Expired evidence view token",
            headers={"Cache-Control": "private, no-store"},
        )
    presented_scope = payload.get("scope")
    if not isinstance(presented_scope, str) or not hmac.compare_digest(
        presented_scope, _view_scope_fingerprint(scope)
    ):
        # The same response is used for a token copied to another member/tenant.
        raise HTTPException(
            status_code=404,
            detail="Evidence view not found",
            headers={"Cache-Control": "private, no-store"},
        )
    items = payload.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= _MAX_EVIDENCE_VIEW_ITEMS:
        raise HTTPException(
            status_code=400,
            detail="Invalid evidence view token",
            headers={"Cache-Control": "private, no-store"},
        )
    result: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()
    for item in items:
        if (
            not isinstance(item, list)
            or len(item) != 4
            or any(not isinstance(part, str) or not 0 < len(part) <= 256 for part in item[:3])
            or not isinstance(item[3], str)
            or not 0 < len(item[3]) <= 128
            or item[0] in seen
        ):
            raise HTTPException(
                status_code=400,
                detail="Invalid evidence view token",
                headers={"Cache-Control": "private, no-store"},
            )
        seen.add(item[0])
        result.append((item[0], item[1], item[2], item[3]))
    return result


def build_workspace_router(
    *,
    read_scope: Callable[..., Any],
    write_scope: Callable[..., Any],
    get_service: Callable[[Any], EditorialIntelligenceService],
    get_workspace_store: Callable[[Any], WorkspaceStore],
    get_container_async: Callable[..., Any],
) -> APIRouter:
    router = APIRouter()
    no_store = {"Cache-Control": "private, no-store"}

    def resolver(svc: EditorialIntelligenceService):
        # Fail closed: without a resolver we cannot prove evidence is current, so show nothing.
        if svc._evidence_resolver is None:
            raise EvidenceGovernanceUnavailable("Evidence verification unavailable")
        return svc._evidence_resolver

    def not_found(what: str) -> HTTPException:
        # One shape for "missing" and "belongs to another tenant" so existence never leaks.
        return HTTPException(status_code=404, detail=f"{what} not found", headers=no_store)

    # ---- collections ----------------------------------------------------------------------

    @router.get("/collections")
    async def list_collections(
        response: Response,
        _scope: WorkspaceScope = Depends(read_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        response.headers.update(no_store)
        store = get_workspace_store(container)
        return {"collections": await asyncio.to_thread(store.list_collections)}

    @router.post("/collections", status_code=201)
    async def create_collection(
        body: CollectionRequest,
        response: Response,
        scope: WorkspaceScope = Depends(write_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        response.headers.update(no_store)
        store = get_workspace_store(container)
        return await asyncio.to_thread(
            store.create_collection, body.name.strip(), body.description, scope.actor
        )

    @router.get("/collections/{collection_id}")
    async def get_collection(
        collection_id: UUID,
        response: Response,
        _scope: WorkspaceScope = Depends(read_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        response.headers.update(no_store)
        svc = get_service(container)
        store = get_workspace_store(container)
        collection = await asyncio.to_thread(store.get_collection, str(collection_id))
        if collection is None:
            raise not_found("Collection")
        evidence_ids = [i["evidence_id"] for i in collection["items"] if i["kind"] == "evidence"]
        current = (
            await asyncio.to_thread(resolve_in_batches, resolver(svc), evidence_ids)
            if evidence_ids
            else {}
        )
        items = []
        for item in collection["items"]:
            if item["kind"] == "evidence":
                now = current.get(item["evidence_id"])
                # Withdrawn evidence is reported by ID/status only; no text is retained to show.
                items.append(
                    {
                        **item,
                        "status": "available" if now else "unavailable",
                        "evidence": evidence_view(now) if now else None,
                    }
                )
            else:
                project = await asyncio.to_thread(svc.get_project, item["project_id"])
                items.append(
                    {
                        **item,
                        "status": "available" if project and project.dossier else "unavailable",
                        "title": project.title if project else None,
                        "topic": project.topic if project else None,
                    }
                )
        return {
            **collection,
            "items": items,
            "evidence_view_token": _issue_evidence_view_token(_scope, current),
        }

    @router.delete("/collections/{collection_id}", status_code=204)
    async def delete_collection(
        collection_id: UUID,
        _scope: WorkspaceScope = Depends(write_scope),
        container: Any = Depends(get_container_async),
    ) -> Response:
        store = get_workspace_store(container)
        if not await asyncio.to_thread(store.delete_collection, str(collection_id)):
            raise not_found("Collection")
        return Response(status_code=204, headers=no_store)

    @router.post("/collections/{collection_id}/items", status_code=201)
    async def add_collection_item(
        collection_id: UUID,
        body: CollectionItemRequest,
        response: Response,
        scope: WorkspaceScope = Depends(write_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        response.headers.update(no_store)
        svc = get_service(container)
        store = get_workspace_store(container)
        # Validate the reference in THIS scope first, so another tenant's project/evidence
        # can never be attached by guessing its ID.
        if body.kind == "dossier":
            project = await asyncio.to_thread(svc.get_project, str(body.project_id))
            if project is None or project.dossier is None:
                raise HTTPException(status_code=422, detail="Saved dossier not found")
        else:
            assert body.evidence_id is not None
            found = await asyncio.to_thread(resolver(svc), [body.evidence_id])
            if body.evidence_id not in found:
                raise HTTPException(status_code=422, detail="Evidence is not available")
        try:
            return await asyncio.to_thread(
                store.add_item,
                str(collection_id),
                kind=body.kind,
                project_id=str(body.project_id) if body.project_id else None,
                evidence_id=body.evidence_id,
                actor=scope.actor,
            )
        except KeyError as exc:
            raise not_found("Collection") from exc

    @router.delete("/collections/{collection_id}/items/{item_id}", status_code=204)
    async def remove_collection_item(
        collection_id: UUID,
        item_id: UUID,
        _scope: WorkspaceScope = Depends(write_scope),
        container: Any = Depends(get_container_async),
    ) -> Response:
        store = get_workspace_store(container)
        if not await asyncio.to_thread(store.remove_item, str(collection_id), str(item_id)):
            raise not_found("Collection item")
        return Response(status_code=204, headers=no_store)

    # ---- comparison -----------------------------------------------------------------------

    def expand_set(
        svc: EditorialIntelligenceService, store: WorkspaceStore, spec: ComparisonSetRequest
    ) -> EvidenceSet:
        """Turn one requested source into evidence IDs (sync; runs in a worker thread)."""

        def from_project(project_id: str) -> EvidenceSet | None:
            project = svc.get_project(project_id)
            if project is None or project.dossier is None:
                return None
            d = project.dossier
            return EvidenceSet(
                spec.label,
                [e.evidence_id for e in d.evidence_items],
                {e.evidence_id: e for e in d.evidence_items},
                d.potential_conflicts,
            )

        if spec.evidence_ids is not None:
            return EvidenceSet(spec.label, spec.evidence_ids)
        if spec.project_id is not None:
            found = from_project(str(spec.project_id))
            if found is None:
                raise LookupError("Dossier")
            return found
        collection = store.get_collection(str(spec.collection_id))
        if collection is None:
            raise LookupError("Collection")
        merged = EvidenceSet(spec.label, [])
        for item in collection["items"]:
            if item["kind"] == "evidence":
                merged.evidence_ids.append(item["evidence_id"])
            elif (part := from_project(item["project_id"])) is not None:
                merged.evidence_ids += part.evidence_ids
                merged.saved.update(part.saved)
                merged.conflicts += part.conflicts
        return merged

    @router.post("/comparisons")
    async def compare(
        body: ComparisonRequest,
        response: Response,
        _scope: WorkspaceScope = Depends(read_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        # POST because the body is large, but it is a pure read: nothing is persisted.
        response.headers.update(no_store)
        svc = get_service(container)
        store = get_workspace_store(container)
        try:
            sets = [await asyncio.to_thread(expand_set, svc, store, s) for s in body.sets]
        except LookupError as exc:
            raise not_found(str(exc)) from exc
        result = await asyncio.to_thread(compare_evidence_sets, sets, resolver(svc))
        result["evidence_view_token"] = _issue_evidence_view_token(_scope, result["evidence"])
        return result

    @router.post("/research/views/revalidate")
    async def revalidate_research_view(
        body: EvidenceViewRevalidationRequest,
        response: Response,
        scope: WorkspaceScope = Depends(read_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        """Recheck a displayed excerpt set without returning or reloading its text."""
        response.headers.update(no_store)
        try:
            bound = _decode_evidence_view_token(body.view_token, scope)
            svc = get_service(container)
            current = await asyncio.to_thread(
                resolve_in_batches, resolver(svc), [evidence_id for evidence_id, *_ in bound]
            )
        except EvidenceGovernanceUnavailable as exc:
            raise HTTPException(
                status_code=503,
                detail="Evidence verification unavailable",
                headers=no_store,
            ) from exc
        statuses = []
        for evidence_id, source_id, source_version, content_hash in bound:
            candidate = current.get(evidence_id)
            if candidate is None:
                status = "unavailable"
            elif (
                candidate.source_id != source_id
                or str(candidate.source_version) != source_version
                or candidate.content_hash != content_hash
            ):
                status = "changed"
            else:
                status = "available"
            statuses.append({"evidence_id": evidence_id, "status": status})
        return {"statuses": statuses}

    # ---- program plan and retreat resume --------------------------------------------------

    async def project_or_404(
        svc: EditorialIntelligenceService, project_id: UUID
    ) -> EditorialProject:
        project = await asyncio.to_thread(svc.get_project, str(project_id))
        if project is None:
            raise not_found("Editorial project")
        return project

    @router.get("/projects/{project_id}/program")
    async def get_program(
        project_id: UUID,
        response: Response,
        _scope: WorkspaceScope = Depends(read_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        response.headers.update(no_store)
        svc = get_service(container)
        project = await project_or_404(svc, project_id)
        if project.program is None:
            return {"project_id": str(project_id), "program": None}
        view = await asyncio.to_thread(program_view, project.program, resolver(svc))
        return {"project_id": str(project_id), "program": view}

    @router.put("/projects/{project_id}/program")
    async def put_program(
        project_id: UUID,
        body: ProgramRequest,
        response: Response,
        scope: WorkspaceScope = Depends(write_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        response.headers.update(no_store)
        svc = get_service(container)
        await project_or_404(svc, project_id)
        try:
            updated = await asyncio.to_thread(
                svc.set_program, str(project_id), body.sessions, actor_id=scope.actor
            )
        except ProgramEvidenceError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        assert updated.program is not None
        view = await asyncio.to_thread(program_view, updated.program, resolver(svc))
        return {"project_id": str(project_id), "program": view}

    @router.post("/projects/{project_id}/retreat/resume")
    async def resume_retreat(
        project_id: UUID,
        response: Response,
        scope: WorkspaceScope = Depends(write_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        response.headers.update(no_store)
        svc = get_service(container)
        await project_or_404(svc, project_id)
        try:
            project = await asyncio.to_thread(
                svc.resume_retreat, str(project_id), actor_id=scope.actor
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # Progress flags only: no snapshot text, so organization callers see nothing extra.
        return {
            "project_id": project.project_id,
            "status": project.status,
            "has_dossier": project.dossier is not None,
            "has_brief": project.brief is not None,
            "has_outline": project.outline is not None,
        }

    # ---- facilitator follow-up ------------------------------------------------------------
    # Reads need editorial.read, writes editorial.write (the same scope dependencies as the
    # program routes), so a read-only member or an outsider never mutates, and the project lookup
    # is tenant-filtered so another organization's project is a 404.

    @router.get("/projects/{project_id}/followups")
    async def list_followups(
        project_id: UUID,
        response: Response,
        _scope: WorkspaceScope = Depends(read_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        response.headers.update(no_store)
        await project_or_404(get_service(container), project_id)
        store = get_followup_store(container)
        rows = await asyncio.to_thread(store.list, str(project_id))
        return {"project_id": str(project_id), "followups": rows}

    @router.post("/projects/{project_id}/followups", status_code=201)
    async def create_followup(
        project_id: UUID,
        body: FollowupRequest,
        response: Response,
        scope: WorkspaceScope = Depends(write_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        response.headers.update(no_store)
        project = await project_or_404(get_service(container), project_id)
        # 422 rather than an orphan row: the session must exist in the project's current program.
        if project.program is None or body.session_id not in {
            s.session_id for s in project.program.sessions
        }:
            raise HTTPException(status_code=422, detail="Session is not in this program")
        store = get_followup_store(container)
        try:
            return await asyncio.to_thread(
                store.create,
                str(project_id),
                body.session_id,
                body.action.strip(),
                body.due_date,
                scope.actor,
            )
        except FollowupLimit as exc:
            raise HTTPException(status_code=409, detail="Follow-up limit reached") from exc

    @router.patch("/projects/{project_id}/followups/{followup_id}")
    async def set_followup_status(
        project_id: UUID,
        followup_id: UUID,
        body: FollowupStatusRequest,
        response: Response,
        _scope: WorkspaceScope = Depends(write_scope),
        container: Any = Depends(get_container_async),
    ) -> dict[str, Any]:
        response.headers.update(no_store)
        await project_or_404(get_service(container), project_id)
        store = get_followup_store(container)
        row = await asyncio.to_thread(
            store.set_status, str(project_id), str(followup_id), body.status
        )
        if row is None:
            raise not_found("Follow-up")
        return row

    @router.delete("/projects/{project_id}/followups/{followup_id}", status_code=204)
    async def delete_followup(
        project_id: UUID,
        followup_id: UUID,
        _scope: WorkspaceScope = Depends(write_scope),
        container: Any = Depends(get_container_async),
    ) -> Response:
        await project_or_404(get_service(container), project_id)
        store = get_followup_store(container)
        deleted = await asyncio.to_thread(store.delete, str(project_id), str(followup_id))
        if not deleted:
            raise not_found("Follow-up")
        return Response(status_code=204, headers=no_store)

    return router

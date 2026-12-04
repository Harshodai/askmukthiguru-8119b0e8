"""Research collections, comparisons, program plans and retreat resume for editorial scopes.

Why a builder function: the scope dependencies (legacy admin tenant vs. an explicitly selected
organization checked live for membership) live in ``editorial.py``. Injecting them keeps this
module free of an import cycle and guarantees these routes use exactly the same isolation rules
as the project routes. Reads need ``editorial.read``; writes need ``editorial.write``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, model_validator

from services.editorial.editorial_service import (
    EditorialIntelligenceService,
    EditorialProject,
    ProgramEvidenceError,
    ProgramPlan,
    ProgramSession,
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
        return {**collection, "items": items}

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
        return await asyncio.to_thread(compare_evidence_sets, sets, resolver(svc))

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

    return router

"""Editorial Intelligence API endpoints (role-gated, human-approval enforced)."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app import telemetry_db
from app.api.admin import _require_admin
from app.api.organization_workspace import WorkspaceScope, build_workspace_router
from app.config import settings
from app.dependencies import ServiceContainer, get_container_async
from domain.evidence_contract import EvidenceCandidate
from services.editorial.editorial_service import (
    EditorialApprovalError,
    EditorialIntelligenceService,
    EditorialProject,
    LaneResults,
    ScriptBlock,
)
from services.editorial.editorial_store import (
    EditorialStoreConflict,
    EditorialStoreError,
    SupabaseEditorialStore,
)
from services.editorial.media_captions import render_srt
from services.editorial.media_render import (
    EditorialMediaStore,
    MediaRenderDenied,
    MediaRenderUnavailable,
    editorial_media_root,
)
from services.editorial.research_export import export_research_dossier
from services.editorial.research_workspace import (
    SupabaseWorkspaceStore,
    WorkspaceStore,
)
from services.evidence_adapters import (
    MemgraphEvidenceAdapter,
    OKFEvidenceAdapter,
    QdrantEvidenceAdapter,
)
from services.evidence_adapters.okf_projection import GovernedOKFEvidenceAdapter
from services.evidence_adapters.qdrant_projection import (
    GOVERNED_QDRANT_PREFIX,
    governed_collection_name,
)
from services.evidence_governance import (
    EvidenceGovernanceStore,
    EvidenceGovernanceUnavailable,
    resolve_active_candidates,
)
from services.organization_access import require_organization_permission
from services.semantic_understanding import get_shared_semantic_engine
from services.tenant_context import TenantContext, get_tenant_id_from_user, resolve_corpus_scope
from services.unified_evidence_harness import HarnessConfig, UnifiedEvidenceHarness

logger = logging.getLogger(__name__)


def _legacy_editorial_tenant(admin: dict) -> str:
    tenant = get_tenant_id_from_user(admin)
    # Organization tenants require a fresh membership check, even for admins.
    if tenant.startswith("org_"):
        raise HTTPException(status_code=403, detail="Organization selection required")
    return tenant


async def _editorial_admin(
    request: Request, admin: dict = Depends(_require_admin)
) -> AsyncIterator[dict]:
    # Selected-organization support is deliberately limited to project reads.
    if "x-organization-id" in request.headers:
        raise HTTPException(
            status_code=400, detail="Organization selection is unavailable for this operation"
        )
    with TenantContext.scope(_legacy_editorial_tenant(admin)):
        yield admin


_require_org_editorial_read = require_organization_permission("editorial.read")


async def _editorial_project_reader(
    request: Request, admin: dict = Depends(_require_admin)
) -> AsyncIterator[bool]:
    selected = request.headers.get("x-organization-id")
    if selected is None:
        tenant = _legacy_editorial_tenant(admin)
    else:
        try:
            organization_id = UUID(selected)
        except (TypeError, ValueError, AttributeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid organization selection") from exc
        access = await _require_org_editorial_read(user=admin, organization_id=organization_id)
        tenant = access.tenant_id
    with TenantContext.scope(tenant):
        yield selected is not None


async def _store_errors_as_503() -> AsyncIterator[None]:
    """Router-wide: a persistence failure is a 503 on every editorial route, never a 500."""
    try:
        yield
    except EditorialStoreConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MediaRenderDenied as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (EditorialStoreError, EvidenceGovernanceUnavailable, MediaRenderUnavailable) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _editorial_scope(permission: str):
    """Scope dependency for routes that accept an explicit organization selection.

    Why: the legacy admin tenant and a selected organization must be resolved through the same
    code for every route that supports both. Membership is checked live on each request (no
    caching) so a revoked member loses access immediately, and the permission is the explicit
    grant (editorial.read for reads, editorial.write for writes) rather than a role claim.
    """
    org_dependency = require_organization_permission(permission)  # type: ignore[arg-type]

    async def dependency(
        request: Request, admin: dict = Depends(_require_admin)
    ) -> AsyncIterator[WorkspaceScope]:
        selected = request.headers.get("x-organization-id")
        organization_id: UUID | None = None
        if selected is None:
            tenant = _legacy_editorial_tenant(admin)
        else:
            try:
                organization_id = UUID(selected)
            except (TypeError, ValueError, AttributeError) as exc:
                raise HTTPException(
                    status_code=400, detail="Invalid organization selection"
                ) from exc
            access = await org_dependency(user=admin, organization_id=organization_id)
            tenant = access.tenant_id
        with TenantContext.scope(tenant):
            yield WorkspaceScope(actor=_actor(admin), organization_id=organization_id)

    return dependency


_editorial_read_scope = _editorial_scope("editorial.read")
_editorial_write_scope = _editorial_scope("editorial.write")
_editorial_approve_scope = _editorial_scope("editorial.approve")


router = APIRouter(
    prefix="/api/editorial", tags=["editorial"], dependencies=[Depends(_store_errors_as_503)]
)

_EDITORIAL_SINGLETON: EditorialIntelligenceService | None = None


def _actor(user: dict) -> str:
    """Acting user comes from the authenticated request, never from the body."""
    identity = str(user.get("sub") or user.get("id") or "").strip()
    if not identity:
        raise HTTPException(status_code=403, detail="Authenticated editor identity required")
    return identity


def _lane_err(lane: str, exc: Exception) -> str:
    return f"{lane}: {type(exc).__name__}: {str(exc)[:200]}"


def _book_coverage_status(
    client, qdrant, collection: str, tenant: str, corpus: str
) -> dict[str, str]:
    """Report current registration and projection separately; never infer completeness."""
    status = {"book_registration": "unknown", "book_projection": "unknown"}
    if client is None:
        return status
    try:
        ids: list[str] = []
        # Refuse to call a truncated scan complete. Candidate resolution checks
        # current rights, source version, checksum and corpus scope.
        for offset in range(0, 1000, 100):
            rows = (
                client.table("canonical_evidence")
                .select("evidence_id")
                .eq("tenant_id", tenant)
                .eq("source_type", "book")
                .order("evidence_id")
                .range(offset, offset + 99)
                .execute()
                .data
            )
            if not isinstance(rows, list):
                return status
            ids.extend(
                str(row["evidence_id"])
                for row in rows
                if isinstance(row, dict) and row.get("evidence_id")
            )
            if len(rows) < 100:
                break
        else:
            return status
        active = {}
        store = EvidenceGovernanceStore(client)
        for offset in range(0, len(ids), 100):
            active.update(
                store.resolve(ids[offset : offset + 100], corpus_id=corpus, tenant_id=tenant)
            )
        status["book_registration"] = "present" if active else "none"
        if not active:
            return status
        if not collection.startswith(GOVERNED_QDRANT_PREFIX) or qdrant is None:
            return status
        adapter = QdrantEvidenceAdapter(qdrant, collection, tenant_id=tenant, corpus_id=corpus)
        projected = {}
        active_ids = list(active)
        for offset in range(0, len(active_ids), 100):
            projected.update(adapter.fetch_by_ids(active_ids[offset : offset + 100]))
        status["book_projection"] = (
            "present"
            if any(
                eid in projected
                and projected[eid].content_hash == candidate.content_hash
                and projected[eid].source_version == candidate.source_version
                and projected[eid].source_id == candidate.source_id
                and hashlib.sha256(projected[eid].text.encode("utf-8")).hexdigest()
                == candidate.content_hash
                and projected[eid].provenance.get("release_checksum")
                == candidate.provenance.get("release_checksum")
                for eid, candidate in active.items()
            )
            else "none"
        )
    except Exception:
        logger.warning("[EditorialAPI] Book coverage lookup unavailable", exc_info=True)
    return status


def get_editorial_service(container: ServiceContainer) -> EditorialIntelligenceService:
    global _EDITORIAL_SINGLETON
    if _EDITORIAL_SINGLETON is not None:
        return _EDITORIAL_SINGLETON

    def _guarded(name: str, lane_errors: list[str], fn: Callable[[], Any]) -> Any:
        """Run one retrieval lane; a failure is logged and surfaced in lane_errors, never hidden."""
        try:
            return fn()
        except Exception as exc:
            logger.warning("[EditorialAPI] %s lane failed: %s", name, exc, exc_info=True)
            lane_errors.append(_lane_err(name, exc))
            return None

    def _search_fn(topic: str, teacher_scope: str | None, limit: int) -> list[EvidenceCandidate]:
        lane_errors: list[str] = []
        embedding = getattr(container, "embedding", None)
        vector: list[float] = []
        if embedding is None:
            lane_errors.append("embedding: service unavailable")
        else:
            vector = (
                _guarded("embedding", lane_errors, lambda: list(embedding.encode([topic])[0])) or []
            )

        tenant_id, corpus_id = resolve_corpus_scope()
        collection = governed_collection_name()
        qdrant = getattr(container, "qdrant_client", None)
        graph = getattr(container, "memgraph_driver", None)
        okf: GovernedOKFEvidenceAdapter | OKFEvidenceAdapter | None = None
        if settings.canonical_evidence_okf_projection_enabled:
            client = getattr(getattr(container, "telemetry_sink", None), "client", None)
            if client is not None:
                okf = GovernedOKFEvidenceAdapter(client, tenant_id=tenant_id, corpus_id=corpus_id)
        elif vector:
            okf = OKFEvidenceAdapter()

        from services.guru_registry import registered_teacher_ids, shared_attribution

        default_tenant = (settings.default_tenant_id or "oneness").strip().lower()
        allowed_teachers: tuple[str, ...] = ()
        if tenant_id.strip().lower() == default_tenant:
            primary_shared, _ = shared_attribution()
            allowed_teachers = tuple(
                dict.fromkeys(
                    t.strip().lower()
                    for t in [
                        *registered_teacher_ids(),
                        *([primary_shared] if primary_shared else []),
                    ]
                    if t
                )
            )

        def _resolve_harness_candidates(ids: list[str]) -> dict[str, EvidenceCandidate]:
            if not ids:
                return {}
            import services.evidence_governance as evidence_governance_mod

            fn = evidence_governance_mod.resolve_active_candidates
            sig = inspect.signature(fn)
            if "tenant_id" in sig.parameters or "corpus_id" in sig.parameters:
                return asyncio.run(fn(ids, tenant_id=tenant_id, corpus_id=corpus_id))
            return asyncio.run(fn(ids))

        embed_fn = getattr(embedding, "encode", None)
        harness = UnifiedEvidenceHarness(
            qdrant_adapter=QdrantEvidenceAdapter(
                qdrant, collection, tenant_id=tenant_id, corpus_id=corpus_id
            )
            if qdrant is not None
            else None,
            memgraph_adapter=MemgraphEvidenceAdapter(
                graph, tenant_id=tenant_id, corpus_id=corpus_id
            )
            if graph is not None
            else None,
            okf_adapter=okf,
            resolve_candidates=_resolve_harness_candidates,
            semantic_engine=get_shared_semantic_engine(
                embed_fn=embed_fn if callable(embed_fn) else None
            ),
            config=HarnessConfig(allowed_teachers=allowed_teachers),
        )
        package = harness.retrieve_and_verify(
            query=topic, query_dense=vector, teacher_scope=teacher_scope, research_mode=True
        )
        evidence = package.evidence_items[:limit]
        evidence_ids = {item.evidence_id for item in evidence}
        return LaneResults(
            evidence,
            [*lane_errors, *package.degraded_stores],
            concept_relationships=package.concept_relationships,
            potential_conflicts=[
                conflict
                for conflict in package.source_discovery.get("potential_conflicts", [])
                if {conflict["evidence_a"], conflict["evidence_b"]} <= evidence_ids
            ],
        )

    def _ingestion_status_fn() -> dict[str, Any]:
        tenant, corpus = resolve_corpus_scope()
        client = telemetry_db._get_client()
        collection = governed_collection_name()
        return _book_coverage_status(
            client,
            getattr(container, "qdrant_client", None),
            collection,
            tenant,
            corpus,
        )

    def _resolve_evidence(ids: list[str]) -> dict[str, EvidenceCandidate]:
        if not ids:
            return {}
        tenant_id, corpus_id = resolve_corpus_scope()
        sig = inspect.signature(resolve_active_candidates)
        if "tenant_id" in sig.parameters or "corpus_id" in sig.parameters:
            return asyncio.run(
                resolve_active_candidates(ids, tenant_id=tenant_id, corpus_id=corpus_id)
            )
        return asyncio.run(resolve_active_candidates(ids))

    def _seeker_demand() -> list[dict[str, Any]]:
        # Topic clusters are a keyword proxy for demand; telemetry has no per-topic abstain
        # rate, so it is reported as unknown (None) rather than invented.
        clusters = asyncio.run(telemetry_db.get_topic_clusters())
        return [
            {"topic": c["cluster_label"], "query_count": c["size"], "abstain_rate": None}
            for c in clusters
        ]

    _seeker_demand.is_unavailable = lambda: telemetry_db._get_client() is None  # type: ignore[attr-defined]

    sink = getattr(container, "telemetry_sink", None)
    store = SupabaseEditorialStore(getattr(sink, "client", None))

    _EDITORIAL_SINGLETON = EditorialIntelligenceService(
        evidence_resolver=_resolve_evidence,
        store=store,
        search_fn=_search_fn,
        ingestion_status_fn=_ingestion_status_fn,
        seeker_demand_fn=_seeker_demand,
        provenance_versions={
            "corpus_collection": settings.first_person_context_collection
            or settings.first_person_collection,
            "serving_posture": settings.first_person_serving_posture,
        },
    )
    return _EDITORIAL_SINGLETON


class ResearchRequest(BaseModel):
    topic: str = Field(min_length=2, max_length=300)
    objective: str = Field(default="", max_length=1000)
    teacher_scope: str | None = None
    max_evidence: int = Field(default=20, ge=1, le=50)


class ProjectCreateRequest(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    topic: str = Field(min_length=2, max_length=300)
    objective: str = Field(default="", max_length=1000)
    target_format: str = Field(default="youtube_video")
    # Client-chosen ID makes a retried create idempotent (an uncertain first attempt is safe).
    project_id: UUID | None = None


class FactCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    blocks: list[ScriptBlock] = Field(max_length=32)


class ScriptAttachRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=2, max_length=200)
    topic: str = Field(min_length=2, max_length=300)
    blocks: list[ScriptBlock] = Field(max_length=32)
    expected_script_id: str | None = Field(default=None, min_length=1, max_length=80)


class ApprovalRequest(BaseModel):
    script_id: str = Field(min_length=1, max_length=80)
    notes: str = Field(default="", max_length=2000)


@router.post("/research")
async def create_research_dossier(
    body: ResearchRequest,
    _admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    dossier = await asyncio.to_thread(
        svc.generate_dossier,
        topic=body.topic,
        objective=body.objective,
        teacher_scope=body.teacher_scope,
        max_evidence=body.max_evidence,
    )
    return dossier.model_dump(mode="json")


@router.post("/opportunities")
async def discover_content_opportunities(
    limit: int = 10,
    _admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    opps = await asyncio.to_thread(svc.discover_opportunities, limit=max(1, min(limit, 30)))
    return {"opportunities": [o.model_dump(mode="json") for o in opps]}


@router.post("/fact-check")
async def fact_check_script(
    body: FactCheckRequest,
    _admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    report = await asyncio.to_thread(svc.fact_check_blocks, body.blocks)
    return {**report.model_dump(mode="json"), "evidence_pool_trust": "server"}


async def _project_view(
    svc: EditorialIntelligenceService, project: EditorialProject
) -> dict[str, Any]:
    return (await asyncio.to_thread(svc.project_read_views, [project]))[0]


def _organization_project_summary(project: EditorialProject) -> dict[str, Any]:
    return {
        "project_id": project.project_id,
        "title": project.title,
        "topic": project.topic,
        "status": project.status,
    }


@router.get("/projects")
async def list_editorial_projects(
    response: Response,
    _organization: bool = Depends(_editorial_project_reader),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    projects = await asyncio.to_thread(svc.list_projects)
    response.headers["Cache-Control"] = "no-store"
    if _organization:
        return {"projects": [_organization_project_summary(project) for project in projects]}
    return {"projects": await asyncio.to_thread(svc.project_read_views, projects)}


async def _write_response(
    svc: EditorialIntelligenceService, project: EditorialProject, scope: WorkspaceScope
) -> dict[str, Any]:
    """Organization writers get the minimized summary: snapshot text stays out of org payloads."""
    if scope.organization_id is not None:
        return {
            **_organization_project_summary(project),
            "has_dossier": project.dossier is not None,
        }
    return await _project_view(svc, project)


@router.post("/projects", status_code=status.HTTP_201_CREATED)
async def create_editorial_project(
    body: ProjectCreateRequest,
    scope: WorkspaceScope = Depends(_editorial_write_scope),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    proj = await asyncio.to_thread(
        svc.create_project,
        title=body.title,
        topic=body.topic,
        objective=body.objective,
        target_format=body.target_format,
        author_id=scope.actor,
        project_id=str(body.project_id) if body.project_id else None,
    )
    return await _write_response(svc, proj, scope)


@router.get("/projects/{project_id}")
async def get_editorial_project(
    project_id: str,
    response: Response,
    _organization: bool = Depends(_editorial_project_reader),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    proj = await asyncio.to_thread(svc.get_project, project_id)
    if proj is None:
        raise HTTPException(status_code=404, detail="Editorial project not found")
    response.headers["Cache-Control"] = "no-store"
    if _organization:
        view = await _project_view(svc, proj)
        result = {
            **_organization_project_summary(proj),
            "has_dossier": proj.dossier is not None,
            "script_evidence_status": view["script_evidence_status"],
        }
        if proj.script is not None and view["script_evidence_status"] == "eligible":
            result["script"] = {
                "script_id": proj.script.script_id,
                "blocks": [
                    {"block_id": block.block_id, "text": block.text} for block in proj.script.blocks
                ],
            }
        return result
    return await _project_view(svc, proj)


@router.get("/projects/{project_id}/dossier/export")
async def export_project_dossier(
    project_id: str,
    _admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> Response:
    cache_headers = {"Cache-Control": "private, no-store"}
    svc = get_editorial_service(container)
    project = await asyncio.to_thread(svc.get_project, project_id)
    if project is None or project.dossier is None:
        raise HTTPException(
            status_code=404, detail="Saved research dossier not found", headers=cache_headers
        )
    if svc._evidence_resolver is None:
        raise HTTPException(
            status_code=503, detail="Evidence verification unavailable", headers=cache_headers
        )
    try:
        report = await asyncio.to_thread(
            export_research_dossier, project.dossier, svc._evidence_resolver
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc), headers=cache_headers) from exc
    except EvidenceGovernanceUnavailable as exc:
        raise HTTPException(
            status_code=503, detail="Evidence verification unavailable", headers=cache_headers
        ) from exc
    return JSONResponse(
        report,
        headers={
            **cache_headers,
            "Content-Disposition": 'attachment; filename="research-dossier.json"',
        },
    )


@router.get("/projects/{project_id}/script/export")
async def export_project_script(
    project_id: str,
    _admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> Response:
    headers = {"Cache-Control": "private, no-store"}
    svc = get_editorial_service(container)
    try:
        report = await asyncio.to_thread(svc.export_approved_script, project_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Editorial project not found") from exc
    except EditorialApprovalError as exc:
        raise HTTPException(status_code=409, detail=str(exc), headers=headers) from exc
    return JSONResponse(
        report,
        headers={**headers, "Content-Disposition": 'attachment; filename="editorial-script.json"'},
    )


@router.post("/projects/{project_id}/script")
async def attach_editorial_script(
    project_id: str,
    body: ScriptAttachRequest,
    _admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    try:
        updated = await asyncio.to_thread(
            svc.attach_script_revision,
            project_id,
            title=body.title,
            topic=body.topic,
            blocks=body.blocks,
            actor_id=_actor(_admin),
            expected_script_id=body.expected_script_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Editorial project not found") from exc
    out = await _project_view(svc, updated)
    out["evidence_pool_trust"] = "server"
    return out


@router.post("/projects/{project_id}/dossier")
async def build_and_attach_dossier(
    project_id: str,
    body: ResearchRequest,
    scope: WorkspaceScope = Depends(_editorial_write_scope),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    if await asyncio.to_thread(svc.get_project, project_id) is None:
        raise HTTPException(status_code=404, detail="Editorial project not found")
    dossier = await asyncio.to_thread(
        svc.generate_dossier,
        topic=body.topic,
        objective=body.objective,
        teacher_scope=body.teacher_scope,
        max_evidence=body.max_evidence,
    )
    updated = await asyncio.to_thread(svc.attach_dossier, project_id, dossier, actor_id=scope.actor)
    return await _write_response(svc, updated, scope)


@router.post("/projects/{project_id}/brief")
async def build_and_attach_brief(
    project_id: str,
    scope: WorkspaceScope = Depends(_editorial_write_scope),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    proj = await asyncio.to_thread(svc.get_project, project_id)
    if proj is None:
        raise HTTPException(status_code=404, detail="Editorial project not found")
    dossier = (
        proj.dossier
        if proj.dossier is not None
        else await asyncio.to_thread(
            svc.generate_dossier, topic=proj.topic, objective=proj.objective, max_evidence=15
        )
    )
    brief = svc.generate_brief(dossier=dossier, target_format=proj.target_format)
    updated = await asyncio.to_thread(svc.attach_brief, project_id, brief, actor_id=scope.actor)
    return await _write_response(svc, updated, scope)


@router.post("/projects/{project_id}/outline")
async def build_and_attach_outline(
    project_id: str,
    scope: WorkspaceScope = Depends(_editorial_write_scope),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    proj = await asyncio.to_thread(svc.get_project, project_id)
    if proj is None:
        raise HTTPException(status_code=404, detail="Editorial project not found")
    dossier = (
        proj.dossier
        if proj.dossier is not None
        else await asyncio.to_thread(
            svc.generate_dossier, topic=proj.topic, objective=proj.objective, max_evidence=15
        )
    )
    outline = svc.generate_outline(title=proj.title, dossier=dossier, brief=proj.brief)
    updated = await asyncio.to_thread(svc.attach_outline, project_id, outline, actor_id=scope.actor)
    return await _write_response(svc, updated, scope)


@router.post("/projects/{project_id}/approve")
async def approve_editorial_project(
    project_id: str,
    body: ApprovalRequest,
    scope: WorkspaceScope = Depends(_editorial_approve_scope),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    reviewer = scope.actor
    try:
        updated = await asyncio.to_thread(
            svc.approve_project,
            project_id,
            reviewer_id=reviewer,
            notes=body.notes,
            expected_script_id=body.script_id,
        )
        return await _write_response(svc, updated, scope)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except EditorialApprovalError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/projects/{project_id}/publish")
async def publish_editorial_project(
    project_id: str,
    admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    svc = get_editorial_service(container)
    publisher = _actor(admin)
    try:
        updated = await asyncio.to_thread(svc.publish_project, project_id, publisher_id=publisher)
        return await _project_view(svc, updated)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except EditorialApprovalError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class EditorialRenderSegmentRequest(BaseModel):
    evidence_id: str = Field(min_length=1, max_length=256)
    start_time_ms: int | None = Field(default=None, ge=0)
    end_time_ms: int | None = Field(default=None, ge=1)


class EditorialRenderRequest(BaseModel):
    script_id: str = Field(min_length=1, max_length=80)
    evidence_id: str | None = Field(default=None, min_length=1, max_length=256)
    segments: list[EditorialRenderSegmentRequest] | None = Field(
        default=None, min_length=2, max_length=16
    )

    @model_validator(mode="after")
    def _validate_target(self) -> EditorialRenderRequest:
        if (self.evidence_id is None) == (self.segments is None):
            raise ValueError("Provide either evidence_id or segments, not both.")
        if self.segments:
            for seg in self.segments:
                if (seg.start_time_ms is None) != (seg.end_time_ms is None):
                    raise ValueError(
                        "Provide both start_time_ms and end_time_ms when specifying a range."
                    )
                if (
                    seg.start_time_ms is not None
                    and seg.end_time_ms is not None
                    and seg.end_time_ms <= seg.start_time_ms
                ):
                    raise ValueError("end_time_ms must exceed start_time_ms.")
        return self


def _media_store(container: ServiceContainer) -> EditorialMediaStore:
    sink = getattr(container, "telemetry_sink", None)
    return EditorialMediaStore(getattr(sink, "client", None))


def _dispatch_editorial_render_drain() -> None:
    """Wake the editorial worker immediately after queueing; Beat drain stays fallback."""
    try:
        from tasks.editorial_media_tasks import drain_editorial_render

        drain_editorial_render.apply_async(retry=False, ignore_result=True)
    except Exception:
        logger.debug("Immediate editorial render drain dispatch skipped", exc_info=True)


@router.post("/projects/{project_id}/renders", status_code=202)
async def queue_editorial_render(
    project_id: UUID,
    body: EditorialRenderRequest,
    background_tasks: BackgroundTasks,
    admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    editorial_media_root()
    store = _media_store(container)
    if body.segments is not None:
        job = await asyncio.to_thread(
            store.enqueue_sequence,
            project=str(project_id),
            tenant=TenantContext.get(),
            corpus=settings.default_corpus_id,
            script=body.script_id,
            segments=[seg.model_dump(exclude_none=True) for seg in body.segments],
            actor=_actor(admin),
        )
    else:
        assert body.evidence_id is not None
        job = await asyncio.to_thread(
            store.enqueue,
            project=str(project_id),
            tenant=TenantContext.get(),
            corpus=settings.default_corpus_id,
            evidence=body.evidence_id,
            script=body.script_id,
            actor=_actor(admin),
        )
    if job.get("state") == "queued":
        background_tasks.add_task(_dispatch_editorial_render_drain)
    return job


@router.get("/projects/{project_id}/renders")
async def list_editorial_renders(
    project_id: UUID,
    response: Response,
    _admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    renders = await asyncio.to_thread(
        _media_store(container).list_jobs, str(project_id), TenantContext.get()
    )
    return {"renders": renders}


@router.post("/projects/{project_id}/renders/{job_id}/cancel")
async def cancel_editorial_render(
    project_id: UUID,
    job_id: UUID,
    admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    # Only queued/rendering jobs can be cancelled; a finished job is left untouched (409).
    cancelled = await asyncio.to_thread(
        lambda: _media_store(container).cancel(
            project=str(project_id),
            tenant=TenantContext.get(),
            job=str(job_id),
            actor=_actor(admin),
        )
    )
    if not cancelled:
        raise HTTPException(status_code=409, detail="Render is not cancellable")
    return {"id": str(job_id), "state": "cancelled"}


@router.get("/projects/{project_id}/renders/{job_id}/authorization", status_code=204)
async def check_editorial_render_authorization(
    project_id: UUID,
    job_id: UUID,
    _admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> Response:
    store = _media_store(container)
    job = await asyncio.to_thread(store.get_job, str(project_id), TenantContext.get(), str(job_id))
    if job is None:
        raise HTTPException(status_code=404, detail="Editorial render not found")
    await asyncio.to_thread(store.authorize_preview_policy, job)
    return Response(status_code=204, headers={"Cache-Control": "private, no-store"})


@router.get("/projects/{project_id}/renders/{job_id}/artifact")
async def download_editorial_render(
    project_id: UUID,
    job_id: UUID,
    _admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> FileResponse:
    store = _media_store(container)
    job = await asyncio.to_thread(store.get_job, str(project_id), TenantContext.get(), str(job_id))
    if job is None:
        raise HTTPException(status_code=404, detail="Editorial render not found")
    artifact = await asyncio.to_thread(store.authorized_artifact, job, editorial_media_root())
    return FileResponse(
        artifact,
        media_type="video/mp4",
        filename=f"editorial-{job_id}.mp4",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/projects/{project_id}/renders/{job_id}/captions")
async def download_editorial_render_captions(
    project_id: UUID,
    job_id: UUID,
    format: Literal["vtt", "srt", "json"] = Query(default="vtt"),
    _admin: dict = Depends(_editorial_admin),
    container: ServiceContainer = Depends(get_container_async),
) -> Response:
    store = _media_store(container)
    job = await asyncio.to_thread(store.get_job, str(project_id), TenantContext.get(), str(job_id))
    if job is None:
        raise HTTPException(status_code=404, detail="Editorial render not found")
    vtt_path, manifest = await asyncio.to_thread(
        store.authorized_captions, job, editorial_media_root()
    )
    common_headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Caption-Status": str(manifest.get("caption_status") or "missing"),
    }
    if format == "json":
        public_manifest = {
            "job_id": manifest["job_id"],
            "script_id": manifest["script_id"],
            "job_kind": manifest["job_kind"],
            "sequence_digest": manifest.get("sequence_digest"),
            "format": "vtt",
            "total_duration_ms": manifest["total_duration_ms"],
            "caption_status": manifest["caption_status"],
            "cue_count": manifest["cue_count"],
            "segments": manifest["segments"],
            "cues": manifest["cues"],
            "missing_segments": manifest["missing_segments"],
        }
        return JSONResponse(content=public_manifest, headers=common_headers)
    if format == "srt":
        return Response(
            content=render_srt(manifest),
            media_type="application/x-subrip; charset=utf-8",
            headers={
                **common_headers,
                "Content-Disposition": f'attachment; filename="editorial-{job_id}.srt"',
            },
        )
    return FileResponse(
        vtt_path,
        media_type="text/vtt; charset=utf-8",
        filename=f"editorial-{job_id}.vtt",
        headers=common_headers,
    )


# Collections/plans persist through the same Supabase client as telemetry; None client surfaces
# as a store-unavailable error in the store (503), not a silent in-memory fallback.
def _workspace_store(container: ServiceContainer) -> WorkspaceStore:
    sink = getattr(container, "telemetry_sink", None)
    return SupabaseWorkspaceStore(getattr(sink, "client", None))


# Collections, comparisons, program plans and retreat resume share this router's tenant/org
# scope dependencies; they are injected so the new module needs no import of this one.
router.include_router(
    build_workspace_router(
        read_scope=_editorial_read_scope,
        write_scope=_editorial_write_scope,
        # Late-bound so tests (and any future override) can replace these module attributes.
        get_service=lambda container: get_editorial_service(container),
        get_workspace_store=lambda container: _workspace_store(container),
        # Named for what it is: the async container dependency (L-DOCKER-18 guard).
        get_container_async=get_container_async,
    )
)

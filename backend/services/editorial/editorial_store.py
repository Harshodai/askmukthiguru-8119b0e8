"""Persistence adapters for editorial project revisions and audit events."""

from __future__ import annotations

from threading import Lock
from typing import TYPE_CHECKING, Any, Protocol

from postgrest.exceptions import APIError

from app.config import settings
from services.tenant_context import TenantContext

if TYPE_CHECKING:
    from services.editorial.editorial_service import EditorialProject


class EditorialStoreError(RuntimeError):
    """Raised when the persistent store is unavailable or rejects a write. Never swallowed."""


class EditorialStoreConflict(EditorialStoreError):
    """The project has changed since this operation read it."""


class EditorialStore(Protocol):
    def commit(
        self, project: EditorialProject, entry: dict[str, Any], *, previous: EditorialProject | None
    ) -> None: ...

    def get(self, project_id: str) -> EditorialProject | None: ...

    def list(self) -> list[EditorialProject]: ...


class InMemoryEditorialStore:
    """Process-local store: the audit trail lives inside ``project.audit_log`` only."""

    def __init__(self) -> None:
        self._projects: dict[str, EditorialProject] = {}
        self._lock = Lock()

    def commit(
        self, project: EditorialProject, entry: dict[str, Any], *, previous: EditorialProject | None
    ) -> None:
        with self._lock:
            current = self._projects.get(project.project_id)
            if current != previous or project.tenant_id != TenantContext.get():
                raise EditorialStoreConflict("Editorial project changed. Reload and retry.")
            self._projects[project.project_id] = project.model_copy(deep=True)

    def get(self, project_id: str) -> EditorialProject | None:
        with self._lock:
            project = self._projects.get(project_id)
            return (
                project.model_copy(deep=True)
                if project and project.tenant_id == TenantContext.get()
                else None
            )

    def list(self) -> list[EditorialProject]:
        with self._lock:
            return [
                project.model_copy(deep=True)
                for project in self._projects.values()
                if project.tenant_id == TenantContext.get()
            ]


class SupabaseEditorialStore:
    """Persists to ``editorial_projects`` (full snapshot) and append-only ``editorial_audit_log``.

    A database transaction commits the snapshot and audit entry together.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    def _require(self) -> Any:
        if self._client is None:
            raise EditorialStoreError("Supabase client unavailable for editorial persistence.")
        return self._client

    def _execute(self, request: Any) -> Any:
        try:
            return request.execute()
        except APIError as exc:
            if exc.code == "40001":
                raise EditorialStoreConflict(
                    "Editorial project changed. Reload and retry."
                ) from exc
            raise EditorialStoreError("Editorial persistence request failed.") from exc
        except Exception as exc:
            raise EditorialStoreError("Editorial persistence is unavailable.") from exc

    def commit(
        self, project: EditorialProject, entry: dict[str, Any], *, previous: EditorialProject | None
    ) -> None:
        self._execute(
            self._require().rpc(
                "commit_editorial_project",
                {
                    "p_snapshot": project.model_dump(mode="json"),
                    "p_entry": entry,
                    "p_corpus_id": settings.default_corpus_id,
                    "p_expected_updated_at": previous.updated_at.isoformat() if previous else None,
                },
            )
        )

    def get(self, project_id: str) -> EditorialProject | None:
        from services.editorial.editorial_service import EditorialProject

        resp = self._execute(
            self._require()
            .table("editorial_projects")
            .select("snapshot")
            .eq("tenant_id", TenantContext.get())
            .eq("id", project_id)
            .limit(1)
        )
        rows = list(getattr(resp, "data", None) or [])
        return EditorialProject.model_validate(rows[0]["snapshot"]) if rows else None

    def list(self) -> list[EditorialProject]:
        from services.editorial.editorial_service import EditorialProject

        resp = self._execute(
            self._require()
            .table("editorial_projects")
            .select("snapshot")
            .eq("tenant_id", TenantContext.get())
        )
        return [EditorialProject.model_validate(r["snapshot"]) for r in (resp.data or [])]

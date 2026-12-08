"""Facilitator follow-ups for a retreat/program plan (closure row X2).

Why this exists: after a retreat session a facilitator needs a durable to-do ("send the breath
practice link", "check in on week-2 sitting") tied to the program's sessions. This is the
FACILITATOR side only. A follow-up stores an action, an optional due date and open/done -- never a
learner identity, a message to a learner, or a delivery channel. Delivering anything to a learner
would need a learner-facing route, consent and a channel, which are owner decisions (N4).

Every statement carries the active TenantContext, same as research collections, so an organization
can never see or touch another organization's follow-ups.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from threading import Lock
from typing import Any

from postgrest.exceptions import APIError

from services.editorial.editorial_store import EditorialStoreError
from services.tenant_context import TenantContext

MAX_FOLLOWUPS_PER_PROJECT = 200
_COLUMNS = (
    "id",
    "project_id",
    "session_id",
    "action",
    "due_date",
    "status",
    "created_by",
    "created_at",
    "completed_at",
)


class FollowupStoreError(EditorialStoreError):
    """Persistence unavailable or rejected (mapped to 503 by the editorial router)."""


class FollowupLimit(Exception):
    """Per-project cap reached; the route turns this into a 409, not a 503."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


class InMemoryFollowupStore:
    def __init__(self) -> None:
        self._rows: dict[str, dict[str, Any]] = {}
        self._lock = Lock()

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        return {k: row[k] for k in _COLUMNS}

    def create(
        self, project_id: str, session_id: str, action: str, due_date: date | None, actor: str
    ) -> dict[str, Any]:
        tenant = TenantContext.get()
        with self._lock:
            if (
                sum(
                    r["tenant_id"] == tenant and r["project_id"] == project_id
                    for r in self._rows.values()
                )
                >= MAX_FOLLOWUPS_PER_PROJECT
            ):
                raise FollowupLimit()
            row = {
                "id": str(uuid.uuid4()),
                "tenant_id": tenant,
                "project_id": project_id,
                "session_id": session_id,
                "action": action,
                "due_date": due_date.isoformat() if due_date else None,
                "status": "open",
                "created_by": actor,
                "created_at": _now(),
                "completed_at": None,
            }
            self._rows[row["id"]] = row
            return self._public(row)

    def list(self, project_id: str) -> list[dict[str, Any]]:
        tenant = TenantContext.get()
        with self._lock:
            return [
                self._public(r)
                for r in self._rows.values()
                if r["tenant_id"] == tenant and r["project_id"] == project_id
            ]

    def set_status(self, project_id: str, followup_id: str, status: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._rows.get(followup_id)
            if (
                not row
                or row["tenant_id"] != TenantContext.get()
                or row["project_id"] != project_id
            ):
                return None
            row["status"] = status
            row["completed_at"] = _now() if status == "done" else None
            return self._public(row)

    def delete(self, project_id: str, followup_id: str) -> bool:
        with self._lock:
            row = self._rows.get(followup_id)
            if (
                not row
                or row["tenant_id"] != TenantContext.get()
                or row["project_id"] != project_id
            ):
                return False
            del self._rows[followup_id]
            return True

    def delete_for_project(self, project_id: str) -> int:
        tenant = TenantContext.get()
        with self._lock:
            to_delete = [
                fid
                for fid, r in self._rows.items()
                if r["tenant_id"] == tenant and r["project_id"] == project_id
            ]
            for fid in to_delete:
                del self._rows[fid]
            return len(to_delete)

    def erase_by_actor(self, actor_id: str, *, all_tenants: bool = False) -> int:
        tenant = TenantContext.get()
        with self._lock:
            to_delete = [
                fid
                for fid, r in self._rows.items()
                if r["created_by"] == actor_id and (all_tenants or r["tenant_id"] == tenant)
            ]
            for fid in to_delete:
                del self._rows[fid]
            return len(to_delete)


class SupabaseFollowupStore:
    """PostgREST store; every statement filters on the active tenant AND the project."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def _table(self) -> Any:
        if self._client is None:
            raise FollowupStoreError("Supabase client unavailable for facilitator follow-ups.")
        return self._client.table("facilitator_followups")

    @staticmethod
    def _run(request: Any) -> list[dict[str, Any]]:
        try:
            data = request.execute().data
        except APIError as exc:
            raise FollowupStoreError("Facilitator follow-up request failed.") from exc
        except Exception as exc:
            raise FollowupStoreError("Facilitator follow-up store is unavailable.") from exc
        if not isinstance(data, list):
            raise FollowupStoreError("Facilitator follow-up store returned an invalid response.")
        return data

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        return {k: row.get(k) for k in _COLUMNS}

    def create(
        self, project_id: str, session_id: str, action: str, due_date: date | None, actor: str
    ) -> dict[str, Any]:
        tenant = TenantContext.get()
        existing = self._run(
            self._table()
            .select("id")
            .eq("tenant_id", tenant)
            .eq("project_id", project_id)
            .limit(MAX_FOLLOWUPS_PER_PROJECT)
        )
        # ponytail: count-then-insert can overshoot the cap slightly under concurrency; the cap
        # is abuse control, not a correctness invariant, so no DB trigger.
        if len(existing) >= MAX_FOLLOWUPS_PER_PROJECT:
            raise FollowupLimit()
        rows = self._run(
            self._table().insert(
                {
                    "tenant_id": tenant,
                    "organization_id": tenant[4:] if tenant.startswith("org_") else None,
                    "project_id": project_id,
                    "session_id": session_id,
                    "action": action,
                    "due_date": due_date.isoformat() if due_date else None,
                    "created_by": actor,
                }
            )
        )
        if len(rows) != 1:
            raise FollowupStoreError("Facilitator follow-up was not created.")
        return self._public(rows[0])

    def list(self, project_id: str) -> list[dict[str, Any]]:
        rows = self._run(
            self._table()
            .select(",".join(_COLUMNS))
            .eq("tenant_id", TenantContext.get())
            .eq("project_id", project_id)
            .order("created_at")
            .limit(MAX_FOLLOWUPS_PER_PROJECT)
        )
        return [self._public(r) for r in rows]

    def set_status(self, project_id: str, followup_id: str, status: str) -> dict[str, Any] | None:
        rows = self._run(
            self._table()
            .update(
                {
                    "status": status,
                    "completed_at": _now() if status == "done" else None,
                    "updated_at": _now(),
                }
            )
            .eq("tenant_id", TenantContext.get())
            .eq("project_id", project_id)
            .eq("id", followup_id)
        )
        return self._public(rows[0]) if rows else None

    def delete(self, project_id: str, followup_id: str) -> bool:
        rows = self._run(
            self._table()
            .delete()
            .eq("tenant_id", TenantContext.get())
            .eq("project_id", project_id)
            .eq("id", followup_id)
        )
        return bool(rows)

    def delete_for_project(self, project_id: str) -> int:
        rows = self._run(
            self._table().delete().eq("tenant_id", TenantContext.get()).eq("project_id", project_id)
        )
        return len(rows)

    def erase_by_actor(self, actor_id: str, *, all_tenants: bool = False) -> int:
        query = self._table().delete().eq("created_by", actor_id)
        if not all_tenants:
            query = query.eq("tenant_id", TenantContext.get())
        rows = self._run(query)
        return len(rows)

"""Research collections, evidence-set comparison and program views.

Why this module exists: editors need to group saved research and compare it, but the teachers'
words may only ever be shown from the CURRENT canonical record. So collections store IDs only and
every view re-resolves evidence at read time; withdrawn or changed evidence simply drops out.
There is no LLM here: agreement/divergence is set arithmetic over resolved evidence IDs.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock
from typing import Any, Protocol

from postgrest.exceptions import APIError

from domain.evidence_contract import EvidenceCandidate
from services.editorial.editorial_service import ProgramPlan
from services.editorial.editorial_store import EditorialStoreConflict, EditorialStoreError
from services.tenant_context import TenantContext

MAX_ITEMS_PER_COLLECTION = 200
_RESOLVE_BATCH = 256  # resolve_active_candidates rejects larger batches.

# Citation fields shown to the reader. `text` comes only from the freshly resolved record.
EVIDENCE_VIEW_FIELDS = frozenset(
    {
        "evidence_id",
        "source_id",
        "source_type",
        "source_title",
        "source_url",
        "source_version",
        "content_hash",
        "text",
        "teacher_id",
        "speaker_label",
        "speaker_verified",
        "start_time",
        "end_time",
        "page_number",
        "chapter",
        "language",
    }
)


class WorkspaceStoreError(EditorialStoreError):
    """Persistence unavailable or rejected (mapped to 503 by the editorial router)."""


class WorkspaceConflict(EditorialStoreConflict):
    """Duplicate item or capacity reached (mapped to 409 by the editorial router)."""


def evidence_view(candidate: EvidenceCandidate) -> dict[str, Any]:
    # Allowlist, not a denylist, so a new provenance field is never exposed by accident.
    return candidate.model_dump(mode="json", include=set(EVIDENCE_VIEW_FIELDS))


def resolve_in_batches(
    resolve: Callable[[list[str]], dict[str, EvidenceCandidate]], ids: list[str]
) -> dict[str, EvidenceCandidate]:
    """Resolve many IDs in the batch size the canonical store accepts."""
    current: dict[str, EvidenceCandidate] = {}
    unique = list(dict.fromkeys(ids))
    for offset in range(0, len(unique), _RESOLVE_BATCH):
        current.update(resolve(unique[offset : offset + _RESOLVE_BATCH]))
    return current


# --- persistence -------------------------------------------------------------------------------


class WorkspaceStore(Protocol):
    def create_collection(self, name: str, description: str, actor: str) -> dict[str, Any]: ...
    def list_collections(self) -> list[dict[str, Any]]: ...
    def get_collection(self, collection_id: str) -> dict[str, Any] | None: ...
    def add_item(
        self,
        collection_id: str,
        *,
        kind: str,
        project_id: str | None,
        evidence_id: str | None,
        actor: str,
    ) -> dict[str, Any]: ...
    def remove_item(self, collection_id: str, item_id: str) -> bool: ...
    def delete_collection(self, collection_id: str) -> bool: ...


class InMemoryWorkspaceStore:
    """Process-local store. Every read/write is filtered by the active TenantContext."""

    def __init__(self) -> None:
        self._collections: dict[str, dict[str, Any]] = {}
        self._items: dict[str, list[dict[str, Any]]] = {}
        self._lock = Lock()

    def create_collection(self, name: str, description: str, actor: str) -> dict[str, Any]:
        tenant = TenantContext.get()
        row = {
            "id": str(uuid.uuid4()),
            "tenant_id": tenant,
            "organization_id": tenant[4:] if tenant.startswith("org_") else None,
            "name": name,
            "description": description,
            "created_by": actor,
            "created_at": datetime.now(UTC).isoformat(),
        }
        with self._lock:
            self._collections[row["id"]] = row
            self._items[row["id"]] = []
        return dict(row)

    def _owned(self, collection_id: str) -> dict[str, Any] | None:
        row = self._collections.get(collection_id)
        return row if row and row["tenant_id"] == TenantContext.get() else None

    def list_collections(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {**row, "item_count": len(self._items[row["id"]])}
                for row in self._collections.values()
                if row["tenant_id"] == TenantContext.get()
            ]

    def get_collection(self, collection_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._owned(collection_id)
            return {**row, "items": [dict(i) for i in self._items[collection_id]]} if row else None

    def add_item(
        self,
        collection_id: str,
        *,
        kind: str,
        project_id: str | None,
        evidence_id: str | None,
        actor: str,
    ) -> dict[str, Any]:
        with self._lock:
            if self._owned(collection_id) is None:
                raise KeyError(collection_id)
            items = self._items[collection_id]
            if len(items) >= MAX_ITEMS_PER_COLLECTION:
                raise WorkspaceConflict("Collection is full")
            if any(
                i["kind"] == kind
                and (i["project_id"], i["evidence_id"]) == (project_id, evidence_id)
                for i in items
            ):
                raise WorkspaceConflict("Item is already in the collection")
            item = {
                "id": str(uuid.uuid4()),
                "collection_id": collection_id,
                "kind": kind,
                "project_id": project_id,
                "evidence_id": evidence_id,
                "added_by": actor,
            }
            items.append(item)
            return dict(item)

    def remove_item(self, collection_id: str, item_id: str) -> bool:
        with self._lock:
            if self._owned(collection_id) is None:
                return False
            items = self._items[collection_id]
            kept = [i for i in items if i["id"] != item_id]
            self._items[collection_id] = kept
            return len(kept) != len(items)

    def delete_collection(self, collection_id: str) -> bool:
        with self._lock:
            if self._owned(collection_id) is None:
                return False
            del self._collections[collection_id], self._items[collection_id]
            return True


class SupabaseWorkspaceStore:
    """PostgREST-backed store; every statement carries the active tenant filter."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def _table(self, name: str) -> Any:
        if self._client is None:
            raise WorkspaceStoreError("Supabase client unavailable for research collections.")
        return self._client.table(name)

    @staticmethod
    def _run(request: Any) -> list[dict[str, Any]]:
        try:
            data = request.execute().data
        except APIError as exc:
            # 23505 = duplicate item (unique index); anything else is an opaque store failure.
            if exc.code == "23505":
                raise WorkspaceConflict("Item is already in the collection") from exc
            raise WorkspaceStoreError("Research collection request failed.") from exc
        except Exception as exc:
            raise WorkspaceStoreError("Research collection store is unavailable.") from exc
        if not isinstance(data, list):
            raise WorkspaceStoreError("Research collection store returned an invalid response.")
        return data

    def create_collection(self, name: str, description: str, actor: str) -> dict[str, Any]:
        tenant = TenantContext.get()
        rows = self._run(
            self._table("research_collections").insert(
                {
                    "tenant_id": tenant,
                    "organization_id": tenant[4:] if tenant.startswith("org_") else None,
                    "name": name,
                    "description": description,
                    "created_by": actor,
                }
            )
        )
        if len(rows) != 1:
            raise WorkspaceStoreError("Research collection was not created.")
        return rows[0]

    def list_collections(self) -> list[dict[str, Any]]:
        tenant = TenantContext.get()
        rows = self._run(
            self._table("research_collections")
            .select("id,name,description,created_by,created_at")
            .eq("tenant_id", tenant)
            .order("created_at")
            .limit(200)
        )
        if not rows:
            return []
        items = self._run(
            self._table("research_collection_items")
            .select("collection_id")
            .eq("tenant_id", tenant)
            .in_("collection_id", [r["id"] for r in rows])
            .limit(200 * MAX_ITEMS_PER_COLLECTION)
        )
        counts: dict[str, int] = {}
        for item in items:
            counts[item["collection_id"]] = counts.get(item["collection_id"], 0) + 1
        return [{**r, "item_count": counts.get(r["id"], 0)} for r in rows]

    def get_collection(self, collection_id: str) -> dict[str, Any] | None:
        tenant = TenantContext.get()
        rows = self._run(
            self._table("research_collections")
            .select("id,name,description,created_by,created_at")
            .eq("tenant_id", tenant)
            .eq("id", collection_id)
            .limit(1)
        )
        if not rows:
            return None
        items = self._run(
            self._table("research_collection_items")
            .select("id,collection_id,kind,project_id,evidence_id,added_by")
            .eq("tenant_id", tenant)
            .eq("collection_id", collection_id)
            .order("added_at")
            .limit(MAX_ITEMS_PER_COLLECTION)
        )
        return {**rows[0], "items": items}

    def add_item(
        self,
        collection_id: str,
        *,
        kind: str,
        project_id: str | None,
        evidence_id: str | None,
        actor: str,
    ) -> dict[str, Any]:
        current = self.get_collection(collection_id)  # tenant-filtered ownership check
        if current is None:
            raise KeyError(collection_id)
        if len(current["items"]) >= MAX_ITEMS_PER_COLLECTION:
            raise WorkspaceConflict("Collection is full")
        rows = self._run(
            self._table("research_collection_items").insert(
                {
                    "collection_id": collection_id,
                    "tenant_id": TenantContext.get(),
                    "kind": kind,
                    "project_id": project_id,
                    "evidence_id": evidence_id,
                    "added_by": actor,
                }
            )
        )
        if len(rows) != 1:
            raise WorkspaceStoreError("Collection item was not created.")
        return rows[0]

    def remove_item(self, collection_id: str, item_id: str) -> bool:
        return bool(
            self._run(
                self._table("research_collection_items")
                .delete()
                .eq("tenant_id", TenantContext.get())
                .eq("collection_id", collection_id)
                .eq("id", item_id)
            )
        )

    def delete_collection(self, collection_id: str) -> bool:
        return bool(
            self._run(
                self._table("research_collections")
                .delete()
                .eq("tenant_id", TenantContext.get())
                .eq("id", collection_id)
            )
        )


# --- comparison --------------------------------------------------------------------------------


@dataclass
class EvidenceSet:
    """One side of a comparison: evidence IDs plus what a saved dossier recorded about them."""

    label: str
    evidence_ids: list[str]
    # Saved snapshot (dossier items). Used only to detect content that changed since saving.
    saved: dict[str, EvidenceCandidate] = field(default_factory=dict)
    conflicts: list[dict[str, str]] = field(default_factory=list)


def compare_evidence_sets(
    sets: list[EvidenceSet], resolve: Callable[[list[str]], dict[str, EvidenceCandidate]]
) -> dict[str, Any]:
    """Compare sets using only currently resolved evidence.

    Withdrawn evidence is reported by ID only; evidence whose content or version changed since a
    dossier saved it is also dropped (never shown as the old claim, never as silently new text).
    """
    current = resolve_in_batches(resolve, [i for s in sets for i in s.evidence_ids])
    usable: list[list[str]] = []
    report: list[dict[str, Any]] = []
    for s in sets:
        ids = list(dict.fromkeys(s.evidence_ids))
        available, withdrawn, stale = [], [], []
        for evidence_id in ids:
            now = current.get(evidence_id)
            saved = s.saved.get(evidence_id)
            if now is None:
                withdrawn.append(evidence_id)
            elif saved is not None and (
                saved.content_hash != now.content_hash or saved.source_version != now.source_version
            ):
                stale.append(evidence_id)
            else:
                available.append(evidence_id)
        usable.append(available)
        report.append(
            {
                "label": s.label,
                "available": available,
                "withdrawn": withdrawn,
                "stale": stale,
            }
        )
    membership: dict[str, int] = {}
    for available in usable:
        for evidence_id in available:
            membership[evidence_id] = membership.get(evidence_id, 0) + 1
    shared = sorted(i for i, n in membership.items() if n >= 2)
    for entry, available in zip(report, usable, strict=True):
        entry["only_here"] = [i for i in available if membership[i] == 1]
    conflicts = []
    for s, available in zip(sets, usable, strict=True):
        live = set(available)
        for edge in s.conflicts:
            # Same rule as the dossier export: a conflict edge survives only while both ends do.
            if edge.get("evidence_a") in live and edge.get("evidence_b") in live:
                conflicts.append(
                    {
                        "set": s.label,
                        "evidence_a": edge["evidence_a"],
                        "evidence_b": edge["evidence_b"],
                    }
                )
    return {
        "sets": report,
        "agreement": shared,
        "potential_conflicts": conflicts,
        "evidence": {i: evidence_view(current[i]) for i in sorted(membership)},
    }


# --- program view ------------------------------------------------------------------------------


def program_view(
    plan: ProgramPlan, resolve: Callable[[list[str]], dict[str, EvidenceCandidate]]
) -> dict[str, Any]:
    """Return the saved session order with each teaching re-resolved; withdrawn ones are flagged."""
    current = resolve_in_batches(resolve, [e for s in plan.sessions for e in s.evidence_ids])
    return {
        "sessions": [
            {
                "session_id": s.session_id,
                "title": s.title,
                "notes": s.notes,
                "teachings": [
                    {"evidence_id": e, "status": "available", **evidence_view(current[e])}
                    if e in current
                    else {"evidence_id": e, "status": "unavailable"}
                    for e in s.evidence_ids
                ],
            }
            for s in plan.sessions
        ]
    }

"""Tenant-filtered access to append-only learning path revisions and decisions."""

from typing import Any


class LearningPathStore:
    def __init__(self, client: Any):
        self.client = client

    def create(self, row: dict) -> dict:
        return self.client.table("learning_path_revisions").insert(row).execute().data[0]

    def revision(self, tenant: str, revision_id: str) -> dict | None:
        rows = (
            self.client.table("learning_path_revisions")
            .select("*")
            .eq("tenant_id", tenant)
            .eq("revision_id", revision_id)
            .limit(1)
            .execute()
            .data
        )
        return rows[0] if rows else None

    def decision(self, tenant: str, revision_id: str) -> dict | None:
        rows = (
            self.client.table("learning_path_reviews")
            .select("*")
            .eq("tenant_id", tenant)
            .eq("revision_id", revision_id)
            .limit(1)
            .execute()
            .data
        )
        return rows[0] if rows else None

    def review(self, row: dict) -> dict:
        return self.client.table("learning_path_reviews").insert(row).execute().data[0]

    def approved(self, tenant: str, offset: int, limit: int) -> list[tuple[dict, dict]]:
        decisions = (
            self.client.table("learning_path_reviews")
            .select("*")
            .eq("tenant_id", tenant)
            .eq("decision", "approved")
            .order("created_at", desc=True)
            .order("revision_id", desc=True)
            .range(offset, offset + limit - 1)
            .execute()
            .data
        )
        if not decisions:
            return []
        revisions = (
            self.client.table("learning_path_revisions")
            .select("*")
            .eq("tenant_id", tenant)
            .in_("revision_id", [row["revision_id"] for row in decisions])
            .execute()
            .data
        )
        by_id = {row["revision_id"]: row for row in revisions}
        return [
            (by_id[row["revision_id"]], row) for row in decisions if row["revision_id"] in by_id
        ]

    # Reads one user's progress for one path revision, scoped by tenant, user and the consent receipt
    # the events were recorded under (so progress from a withdrawn consent is never replayed).
    # Paged in 500-row slices to stay under PostgREST's row cap; latest event per evidence wins.
    def progress_events(
        self, tenant: str, user_id: str, revision_id: str, consent_receipt_id: str
    ) -> list[dict]:
        rows = []
        while True:
            page = (
                self.client.table("learning_path_progress")
                .select("event_sequence,evidence_id,event_type,created_at")
                .eq("tenant_id", tenant)
                .eq("user_id", user_id)
                .eq("revision_id", revision_id)
                .eq("consent_receipt_id", consent_receipt_id)
                .order("event_sequence")
                .range(len(rows), len(rows) + 499)
                .execute()
                .data
                or []
            )
            rows.extend(page)
            if len(page) < 500:
                break
        latest: dict[str, dict] = {}
        for row in rows or []:
            latest[row["evidence_id"]] = row
        return list(latest.values())

    # Append-only insert; the caller supplies tenant, user and consent receipt (checked in the API layer).
    def record_progress(self, row: dict) -> dict:
        return self.client.table("learning_path_progress").insert(row).execute().data[0]

    # Data-subject export: every progress row for this user in this tenant only (no consent filter,
    # since export must return all held data). Paged for the same row-cap reason as progress_events.
    def export_progress(self, tenant: str, user_id: str) -> list[dict]:
        rows = []
        while True:
            page = (
                self.client.table("learning_path_progress")
                .select("revision_id,evidence_id,event_type,created_at")
                .eq("tenant_id", tenant)
                .eq("user_id", user_id)
                .order("event_sequence")
                .range(len(rows), len(rows) + 499)
                .execute()
                .data
                or []
            )
            rows.extend(page)
            if len(page) < 500:
                return rows

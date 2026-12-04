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

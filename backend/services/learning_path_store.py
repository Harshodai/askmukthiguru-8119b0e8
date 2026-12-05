"""Tenant-filtered access to append-only learning path revisions and decisions."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ExportReadResult:
    rows: list[dict]
    total_count: int | None
    complete: bool | None
    # Cursor for the next bounded page. Existing aggregate callers can ignore it.
    next_cursor: str | None = None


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
        cursor = None
        offset = 0
        while True:
            query = (
                self.client.table("learning_path_progress")
                .select("event_sequence,evidence_id,event_type,created_at")
                .eq("tenant_id", tenant)
                .eq("user_id", user_id)
                .eq("revision_id", revision_id)
                .eq("consent_receipt_id", consent_receipt_id)
            )
            paged_by_cursor = True
            if cursor is not None:
                gt = getattr(query, "gt", None)
                if callable(gt):
                    query = gt("event_sequence", cursor)
                else:  # compatibility for minimal test doubles; PostgREST has gt.
                    query = query.range(offset, offset + 499)
                    paged_by_cursor = False
            page_query = query.order("event_sequence")
            if paged_by_cursor:
                page_query = page_query.limit(500)
            page = page_query.execute().data or []
            rows.extend(page)
            if len(page) < 500:
                break
            cursor = page[-1].get("event_sequence")
            offset += len(page)
            if cursor is None:
                raise ValueError("learning progress page is missing its event_sequence cursor")
        # Latest event per teaching wins (rows are ordered by event_sequence). This block had
        # drifted below export_progress_page's return during the keyset rewrite, so the
        # seeker progress read returned None; the regression test pins it.
        latest: dict[str, dict] = {}
        for row in rows:
            latest[row["evidence_id"]] = row
        return list(latest.values())

    def export_progress_page(
        self,
        tenant: str,
        user_id: str,
        *,
        limit: int = 500,
        cursor: str | None = None,
        offset: int = 0,
    ) -> ExportReadResult:
        """Read one bounded, tenant/user-scoped export page.

        ``event_sequence`` is append-only and is therefore a stable keyset
        cursor. ``offset`` exists only for small test doubles that do not
        implement PostgREST's ``gt`` operator.
        """
        limit = max(1, min(int(limit), 1000))
        query = (
            self.client.table("learning_path_progress")
            .select("event_sequence,revision_id,evidence_id,event_type,created_at", count="exact")
            .eq("tenant_id", tenant)
            .eq("user_id", user_id)
        )
        paged_by_cursor = True
        if cursor is not None:
            try:
                sequence = int(cursor)
            except (TypeError, ValueError) as exc:
                raise ValueError("invalid learning progress cursor") from exc
            gt = getattr(query, "gt", None)
            if callable(gt):
                query = gt("event_sequence", sequence)
            else:
                query = query.range(offset, offset + limit - 1)
                paged_by_cursor = False
        page_query = query.order("event_sequence")
        if paged_by_cursor:
            page_query = page_query.limit(limit)
        response = page_query.execute()
        page = list(response.data or [])
        if page and page[-1].get("event_sequence") is None:
            raise ValueError("learning progress page is missing its event_sequence cursor")
        next_cursor = str(page[-1]["event_sequence"]) if len(page) >= limit else None
        total = getattr(response, "count", None)
        if type(total) is not int or total < 0:
            total = None
        return ExportReadResult(page, total, next_cursor is None, next_cursor)

    # Append-only insert; the caller supplies tenant, user and consent receipt (checked in the API layer).
    def record_progress(self, row: dict) -> dict:
        return self.client.table("learning_path_progress").insert(row).execute().data[0]

    # Data-subject export: every progress row for this user in this tenant only (no consent filter,
    # since export must return all held data). Paged for the same row-cap reason as progress_events.
    def export_progress(self, tenant: str, user_id: str) -> list[dict]:
        return self.export_progress_result(tenant, user_id).rows

    def export_progress_result(
        self,
        tenant: str,
        user_id: str,
        *,
        page_limit: int | None = None,
        cursor: str | None = None,
        offset: int = 0,
    ) -> ExportReadResult:
        if page_limit is not None:
            return self.export_progress_page(
                tenant, user_id, limit=page_limit, cursor=cursor, offset=offset
            )
        rows = []
        cursor = None
        offset = 0
        page_size = 500

        def scoped_count() -> int | None:
            response = (
                self.client.table("learning_path_progress")
                .select("event_sequence", count="exact")
                .eq("tenant_id", tenant)
                .eq("user_id", user_id)
                .limit(1)
                .execute()
            )
            count = getattr(response, "count", None)
            return (
                count
                if isinstance(count, int) and not isinstance(count, bool) and count >= 0
                else None
            )

        expected_total = scoped_count()
        while True:
            query = (
                self.client.table("learning_path_progress")
                .select("event_sequence,revision_id,evidence_id,event_type,created_at")
                .eq("tenant_id", tenant)
                .eq("user_id", user_id)
            )
            paged_by_cursor = True
            if cursor is not None:
                gt = getattr(query, "gt", None)
                if callable(gt):
                    query = gt("event_sequence", cursor)
                else:  # compatibility for minimal test doubles; PostgREST has gt.
                    query = query.range(offset, offset + 499)
                    paged_by_cursor = False
            page_query = query.order("event_sequence")
            if paged_by_cursor:
                page_query = page_query.limit(500)
            response = page_query.execute()
            page = response.data or []
            next_cursor = page[-1].get("event_sequence") if page else None
            for row in page:
                row.pop("event_sequence", None)
            rows.extend(page)
            if expected_total is not None and len(rows) >= expected_total:
                final_total = scoped_count()
                complete = len(rows) == expected_total and final_total == expected_total
                return ExportReadResult(rows, expected_total, complete)
            if not page:
                return ExportReadResult(
                    rows, expected_total, False if expected_total is not None else None
                )
            if len(page) < page_size and expected_total is None:
                return ExportReadResult(rows, None, None)
            cursor = next_cursor
            offset += len(page)
            if cursor is None:
                raise ValueError("learning progress page is missing its event_sequence cursor")

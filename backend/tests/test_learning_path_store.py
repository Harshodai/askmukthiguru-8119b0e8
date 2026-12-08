"""LearningPathStore paging and scoping, against an in-memory fake PostgREST client.

Fixture-backed: FakeClient/FakeQuery stand in for Supabase and only model eq/order/range. They
prove the store pages past the 500-row slice and takes the latest event per teaching; they do not
prove PostgREST's real row cap or RLS (see the integration test_learning_path_postgrest.py).
"""

from types import SimpleNamespace

from services.learning_path_store import LearningPathStore


class FakeQuery:
    def __init__(self, rows, cap=None, counts=None):
        self.rows = rows
        self.cap = cap
        self.counts = counts
        self.filters = {}
        self.range_start = 0
        self.range_end = len(rows) - 1
        self.greater_than = {}
        self.limit_value = None

    def select(self, _fields, **kwargs):
        self.count_exact = kwargs.get("count") == "exact"
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def order(self, _key, **_kwargs):
        return self

    def gt(self, key, value):
        self.greater_than[key] = value
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def range(self, start, end):
        self.range_start, self.range_end = start, end
        return self

    def execute(self):
        rows = [
            row
            for row in self.rows
            if all(row.get(key, 0) > value for key, value in self.greater_than.items())
        ]
        total_count = len(rows)
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        page = rows[self.range_start : self.range_end + 1]
        if self.limit_value is not None:
            page = page[: self.limit_value]
        if self.cap is not None:
            page = page[: self.cap]
        count = None
        if self.count_exact:
            count = self.counts.pop(0) if self.counts else total_count
        return SimpleNamespace(data=page, count=count)


class FakeClient:
    def __init__(self, rows, cap=None, counts=None):
        self.rows = rows
        self.cap = cap
        self.counts = list(counts or [])
        self.queries = []

    def table(self, _name):
        query = FakeQuery(self.rows, cap=self.cap, counts=self.counts)
        self.queries.append(query)
        return query


def test_progress_events_page_full_history_and_take_latest_event_per_teaching():
    rows = [
        {"event_sequence": index + 1, "evidence_id": f"e-{index}", "event_type": "completed"}
        for index in range(500)
    ]
    rows.extend(
        [
            {"event_sequence": 501, "evidence_id": "e-0", "event_type": "reopened"},
            {"event_sequence": 502, "evidence_id": "e-last", "event_type": "completed"},
        ]
    )
    client = FakeClient(rows)
    events = LearningPathStore(client).progress_events(
        "tenant-a", "user-a", "revision-a", "receipt-a"
    )
    by_id = {row["evidence_id"]: row for row in events}
    assert by_id["e-0"]["event_type"] == "reopened"
    assert by_id["e-last"]["event_type"] == "completed"
    assert len(client.queries) == 2
    assert client.queries[0].filters == {
        "tenant_id": "tenant-a",
        "user_id": "user-a",
        "revision_id": "revision-a",
        "consent_receipt_id": "receipt-a",
    }


def test_progress_export_pages_beyond_postgrest_default_limit():
    rows = [
        {
            "event_sequence": index + 1,
            "revision_id": f"revision-{index}",
            "evidence_id": f"evidence-{index}",
        }
        for index in range(1001)
    ]
    client = FakeClient(rows)
    exported = LearningPathStore(client).export_progress("tenant-a", "user-a")
    assert len(exported) == 1001
    assert [query.greater_than for query in client.queries] == [
        {},
        {},
        {"event_sequence": 500},
        {"event_sequence": 1000},
        {},
    ]
    assert all(
        query.filters == {"tenant_id": "tenant-a", "user_id": "user-a"} for query in client.queries
    )


def test_progress_export_result_continues_under_a_100_row_server_cap():
    rows = [
        {"event_sequence": index + 1, "revision_id": f"r-{index}", "evidence_id": f"e-{index}"}
        for index in range(1001)
    ]
    result = LearningPathStore(FakeClient(rows, cap=100)).export_progress_result("t", "u")
    assert len(result.rows) == 1001
    assert result.total_count == 1001
    assert result.complete is True


def test_progress_export_result_unknown_count_is_not_claimed_complete():
    rows = [
        {"event_sequence": index + 1, "revision_id": f"r-{index}", "evidence_id": f"e-{index}"}
        for index in range(1001)
    ]
    # A short page with no trustworthy count cannot establish completeness.
    client = FakeClient(rows[:100], cap=100, counts=[None])
    result = LearningPathStore(client).export_progress_result("t", "u")
    assert len(result.rows) == 100
    assert result.total_count is None
    assert result.complete is None


def test_progress_export_result_marks_count_drift_incomplete():
    rows = [
        {"event_sequence": index + 1, "revision_id": f"r-{index}", "evidence_id": f"e-{index}"}
        for index in range(600)
    ]
    result = LearningPathStore(
        FakeClient(rows, cap=100, counts=[600, 599, 599, 599, 599, 599, 599])
    ).export_progress_result("t", "u")
    assert result.total_count == 600
    assert result.complete is False

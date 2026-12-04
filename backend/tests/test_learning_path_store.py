"""LearningPathStore paging and scoping, against an in-memory fake PostgREST client.

Fixture-backed: FakeClient/FakeQuery stand in for Supabase and only model eq/order/range. They
prove the store pages past the 500-row slice and takes the latest event per teaching; they do not
prove PostgREST's real row cap or RLS (see the integration test_learning_path_postgrest.py).
"""

from types import SimpleNamespace

from services.learning_path_store import LearningPathStore


class FakeQuery:
    def __init__(self, rows):
        self.rows = rows
        self.filters = {}
        self.range_start = 0
        self.range_end = len(rows) - 1

    def select(self, _fields):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def order(self, _key, **_kwargs):
        return self

    def range(self, start, end):
        self.range_start, self.range_end = start, end
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows[self.range_start : self.range_end + 1])


class FakeClient:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    def table(self, _name):
        query = FakeQuery(self.rows)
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
        {"revision_id": f"revision-{index}", "evidence_id": f"evidence-{index}"}
        for index in range(1001)
    ]
    client = FakeClient(rows)
    exported = LearningPathStore(client).export_progress("tenant-a", "user-a")
    assert len(exported) == 1001
    assert [query.range_start for query in client.queries] == [0, 500, 1000]
    assert all(
        query.filters == {"tenant_id": "tenant-a", "user_id": "user-a"} for query in client.queries
    )

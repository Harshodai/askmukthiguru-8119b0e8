from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from services.personalization import restore_fence as rf


class MirrorDB:
    def __init__(self):
        self.row = {
            "receipt_id": "r1",
            "user_id": "u1",
            "deleted_at": "2026-12-05T00:00:00+00:00",
            "mirrored_at": None,
        }

    def table(self, name):
        assert name == rf.MIRROR_TABLE
        return Query(self)


class Query:
    def __init__(self, db):
        self.db, self.changes = db, None

    def select(self, *_):
        return self

    def update(self, changes):
        self.changes = changes
        return self

    def eq(self, *_):
        return self

    def is_(self, *_):
        return self

    def limit(self, *_):
        return self

    def execute(self):
        if self.changes:
            self.db.row.update(self.changes)
        return SimpleNamespace(data=[dict(self.db.row)])


def test_retry_uses_persisted_timestamp_and_never_moves_watermark_back(monkeypatch):
    db = MirrorDB()
    attempted = []
    high_water = [datetime(2026, 12, 6, tzinfo=UTC).timestamp()]

    def mirror(_url, timestamp):
        attempted.append(timestamp)
        if len(attempted) == 1:
            raise ConnectionError("redis unavailable")
        high_water[0] = max(high_water[0], timestamp.timestamp())

    monkeypatch.setattr(rf, "record_ledger_high_water", mirror)
    with pytest.raises(ConnectionError):
        rf.mirror_receipt(db, "redis", "r1")
    assert db.row["mirrored_at"] is None
    rf.mirror_receipt(db, "redis", "r1")
    assert attempted == [datetime(2026, 12, 5, tzinfo=UTC)] * 2
    assert high_water[0] == datetime(2026, 12, 6, tzinfo=UTC).timestamp()
    assert db.row["mirrored_at"] is not None


class PagedMirrorDB:
    def __init__(self, count):
        self.rows = [
            {
                "receipt_id": f"r{index}",
                "user_id": "u1",
                "deleted_at": "2026-12-05T00:00:00+00:00",
                "mirrored_at": None,
            }
            for index in range(count)
        ]

    def table(self, _name):
        return PagedQuery(self)


class PagedQuery:
    def __init__(self, db):
        self.db = db
        self.filters = []
        self.changes = None
        # Mimic PostgREST's server-side response cap even when the caller does
        # not request an explicit limit.
        self.row_limit = 1000

    def select(self, *_):
        return self

    def update(self, changes):
        self.changes = changes
        return self

    def eq(self, field, value):
        self.filters.append((field, value, False))
        return self

    def is_(self, field, value):
        assert value == "null"
        self.filters.append((field, None, True))
        return self

    def limit(self, limit):
        self.row_limit = min(limit, 1000)
        return self

    def execute(self):
        matching = []
        for row in self.db.rows:
            if all(
                (row.get(field) is expected if is_null else row.get(field) == expected)
                for field, expected, is_null in self.filters
            ):
                matching.append(row)
        if self.changes:
            for row in matching[: self.row_limit]:
                row.update(self.changes)
        return SimpleNamespace(data=[dict(row) for row in matching[: self.row_limit]])


def test_retry_drains_all_pages_beyond_postgrest_response_limit(monkeypatch):
    db = PagedMirrorDB(1005)
    mirrored = []
    monkeypatch.setattr(rf, "record_ledger_high_water", lambda _url, ts: mirrored.append(ts))

    rf.retry_user_mirrors(db, "redis", "u1")

    assert len(mirrored) == 1005
    assert all(row["mirrored_at"] is not None for row in db.rows)

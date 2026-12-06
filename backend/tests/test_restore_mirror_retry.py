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
        self.gt_filters = []
        self.order_by = None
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

    def gt(self, field, value):
        self.gt_filters.append((field, value))
        return self

    def order(self, field, desc=False):
        self.order_by = (field, desc)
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
            ) and all(str(row.get(field) or "") > str(value) for field, value in self.gt_filters):
                matching.append(row)
        if self.order_by:
            field, desc = self.order_by
            matching.sort(key=lambda r: str(r.get(field) or ""), reverse=desc)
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


def test_sweep_pending_mirrors_drains_1005_receipts_across_users_and_batches(monkeypatch):
    db = PagedMirrorDB(1005)
    # Give rows distinct zero-padded UUID-like receipt_ids across multiple users
    for index, row in enumerate(db.rows):
        row["receipt_id"] = f"00000000-0000-4000-8000-{index:012d}"
        row["user_id"] = f"u-{index % 7}"
    mirrored = []
    monkeypatch.setattr(rf, "record_ledger_high_water", lambda _url, ts: mirrored.append(ts))

    # Bounded first pass: 1 batch of 500 leaves 505 pending -> has_more=True.
    first = rf.sweep_pending_mirrors(db, "redis", max_batches=1, batch_size=500)
    assert first == {
        "attempted": 500,
        "mirrored": 500,
        "failed": 0,
        "batches": 1,
        "has_more": True,
    }
    # Second bounded pass: 2 batches drain remaining 505 -> has_more=False.
    second = rf.sweep_pending_mirrors(db, "redis", max_batches=10, batch_size=500)
    assert second == {
        "attempted": 505,
        "mirrored": 505,
        "failed": 0,
        "batches": 2,
        "has_more": False,
    }
    assert len(mirrored) == 1005
    assert all(row["mirrored_at"] is not None for row in db.rows)


def test_sweep_pending_mirrors_stops_cleanly_on_error_and_resumes(monkeypatch):
    db = PagedMirrorDB(5)
    for index, row in enumerate(db.rows):
        row["receipt_id"] = f"00000000-0000-4000-8000-{index:012d}"
    calls = 0

    def flaky(_url, _ts):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise ConnectionError("redis down")

    monkeypatch.setattr(rf, "record_ledger_high_water", flaky)

    first = rf.sweep_pending_mirrors(db, "redis", max_batches=2, batch_size=5)
    assert first == {
        "attempted": 3,
        "mirrored": 2,
        "failed": 1,
        "batches": 1,
        "has_more": True,
    }
    assert sum(1 for r in db.rows if r["mirrored_at"] is not None) == 2

    second = rf.sweep_pending_mirrors(db, "redis", max_batches=2, batch_size=5)
    assert second == {
        "attempted": 3,
        "mirrored": 3,
        "failed": 0,
        "batches": 1,
        "has_more": False,
    }
    assert all(row["mirrored_at"] is not None for row in db.rows)


def test_restore_mirror_sweeper_lifecycle_and_lifespan_wiring(monkeypatch):
    import asyncio

    db = PagedMirrorDB(3)
    for index, row in enumerate(db.rows):
        row["receipt_id"] = f"00000000-0000-4000-8000-{index:012d}"
    monkeypatch.setattr(rf, "record_ledger_high_water", lambda _url, _ts: None)

    async def exercise():
        sweeper = rf.RestoreMirrorSweeper(
            client_getter=lambda: db,
            redis_url_getter=lambda: "redis://localhost:6379/15",
            interval_seconds=60.0,
            max_batches=2,
            batch_size=2,
        )
        task = sweeper.start()
        assert task is not None
        # Allow the initial run_once() pass to complete
        for _ in range(50):
            if all(r["mirrored_at"] is not None for r in db.rows):
                break
            await asyncio.sleep(0.01)
        assert all(r["mirrored_at"] is not None for r in db.rows)
        await sweeper.stop()
        assert sweeper._task is None

        # Unconfigured client returns None without raising
        noop = rf.RestoreMirrorSweeper(client_getter=lambda: None, redis_url_getter=lambda: None)
        assert await noop.run_once() is None

    asyncio.run(exercise())

    # Verify app/main.py lifespan wires RestoreMirrorSweeper
    import inspect

    import app.main as main_mod

    source = inspect.getsource(main_mod.lifespan)
    assert "RestoreMirrorSweeper" in source
    assert "restore_mirror_sweeper" in source

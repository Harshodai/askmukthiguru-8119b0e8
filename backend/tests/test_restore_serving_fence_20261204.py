"""Restore serving fence tests (plan section 26.5.6).

What is real: the production dependency, the Python fence module and the real
FastAPI route wiring (inspected on the actual app).
What is fixture-backed: Postgres. ``FakeDB`` is an in-memory stand-in for the
supabase client; it does NOT run the SQL trigger. The trigger is exercised
separately against a throwaway local Postgres (see the lane report), and the
Docker restore runner is the end-to-end proof.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

from app.dependencies import get_container_async
from services.personalization import restore_fence as rf

WATERMARK = datetime(2026, 1, 1, tzinfo=UTC)
# Captured at import, before conftest's autouse fixture patches the module attribute.
_REAL_IS_SERVING_ALLOWED = rf.is_serving_allowed
_REAL_RECORD_LEDGER = rf.record_ledger_high_water
_REAL_AUTO_FENCE = rf.auto_fence_if_ledger_behind
RECEIPT = "11111111-1111-4111-8111-111111111111"


class _Query:
    """Minimal supabase query builder over FakeDB tables."""

    def __init__(self, db: FakeDB, name: str) -> None:
        self.db, self.name = db, name
        self.op, self.payload, self.filters = "select", None, []

    def select(self, *_a: Any) -> _Query:
        return self

    def limit(self, size: int) -> _Query:
        self.page_size = size
        return self

    def order(self, col: str, desc: bool = False) -> _Query:
        # Needed by the startup ledger check (newest receipt first).
        self.sort = (col, desc)
        return self

    def eq(self, col: str, val: Any) -> _Query:
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def gte(self, col: str, val: str) -> _Query:
        self.filters.append(lambda r: r.get(col) >= val)
        return self

    def gt(self, col: str, val: str) -> _Query:
        self.filters.append(lambda r: r.get(col) > val)
        return self

    def update(self, payload: dict) -> _Query:
        self.op, self.payload = "update", payload
        return self

    def insert(self, payload: dict) -> _Query:
        self.op, self.payload = "insert", payload
        return self

    def execute(self) -> Any:
        if self.db.broken:
            raise ConnectionError("db down")
        rows = self.db.tables[self.name]
        if self.op == "insert":
            rows.append(dict(self.payload))
            return SimpleNamespace(data=[self.payload])
        hit = [r for r in rows if all(f(r) for f in self.filters)]
        if getattr(self, "sort", None):
            col, desc = self.sort
            hit.sort(key=lambda r: r.get(col) or "", reverse=desc)
        if self.op == "update":
            for r in hit:
                r.update(self.payload)
        size = min(getattr(self, "page_size", len(hit)), self.db.row_cap)
        return SimpleNamespace(data=[dict(r) for r in hit[:size]])


class FakeDB:
    def __init__(self, state: str = "fenced") -> None:
        self.broken = False
        self.row_cap = 1000
        self.tables: dict[str, list[dict]] = {
            rf.FENCE_TABLE: [
                {
                    "singleton": True,
                    "state": state,
                    "snapshot_watermark": WATERMARK.isoformat(),
                    # Mirrors the trigger-maintained monotonic ledger column.
                    "ledger_last_receipt_at": "2026-02-01T00:00:00+00:00",
                }
            ],
            rf.MARKER_TABLE: [],
            rf.RECEIPT_TABLE: [
                {"id": RECEIPT, "deleted_at": "2026-02-01T00:00:00+00:00", "status": "completed"}
            ],
        }

    def table(self, name: str) -> _Query:
        return _Query(self, name)


def test_pending_receipts_reads_all_pages_even_with_a_smaller_server_cap() -> None:
    db = FakeDB()
    db.row_cap = 2
    ids = [f"00000000-0000-4000-8000-{index:012d}" for index in range(6)]
    db.tables[rf.RECEIPT_TABLE] = [
        {"id": receipt_id, "deleted_at": "2026-02-01T00:00:00+00:00"}
        for receipt_id in reversed(ids)
    ]
    db.tables[rf.MARKER_TABLE] = [{"receipt_id": receipt_id} for receipt_id in ids[1:5]]
    assert rf.pending_receipts(db) == [ids[0], ids[-1]]


def test_clear_refuses_an_inventory_missing_a_receipt_even_after_replay() -> None:
    db = FakeDB()
    rf.record_verified_replay(db, RECEIPT, {"status": "completed", "failures": []})
    assert rf.pending_receipts(db) == []
    high_water = datetime(2026, 3, 1, tzinfo=UTC)
    missing = "33333333-3333-4333-8333-333333333333"
    with pytest.raises(rf.RestoreFenceError, match="differs from the preserved ledger"):
        rf.clear_fence(
            db,
            ledger_high_water=high_water,
            expected_receipt_digest=rf.receipt_inventory_digest({RECEIPT, missing}),
        )
    assert rf.read_fence(db)["state"] == "fenced"
    rf.clear_fence(
        db,
        ledger_high_water=high_water,
        expected_receipt_digest=rf.receipt_inventory_digest({RECEIPT}),
    )
    assert rf.read_fence(db)["state"] == "clear"


def test_clear_refuses_a_missing_out_of_order_receipt_from_preserved_inventory() -> None:
    """A receipt with an older timestamp can commit after the visible high-water row."""
    db = FakeDB()
    late_commit_old_timestamp = "22222222-2222-4222-8222-222222222222"
    # The restore contains and replays the newer receipt, but missed an older
    # receipt that committed out of timestamp order. Both were in the source
    # ledger's snapshot window and its independently supplied digest.
    db.tables[rf.FENCE_TABLE][0]["snapshot_watermark"] = "2026-02-01T00:00:00+00:00"
    db.tables[rf.FENCE_TABLE][0]["ledger_last_receipt_at"] = "2026-03-01T00:00:00+00:00"
    db.tables[rf.RECEIPT_TABLE] = [
        {"id": RECEIPT, "deleted_at": "2026-02-20T00:00:00+00:00", "status": "completed"}
    ]
    rf.record_verified_replay(db, RECEIPT, {"status": "completed", "failures": []})
    assert rf.pending_receipts(db) == []

    preserved_source_inventory = {RECEIPT, late_commit_old_timestamp}
    with pytest.raises(rf.RestoreFenceError, match="differs from the preserved ledger"):
        rf.clear_fence(
            db,
            ledger_high_water=datetime(2026, 3, 1, tzinfo=UTC),
            expected_receipt_digest=rf.receipt_inventory_digest(preserved_source_inventory),
        )
    assert rf.read_fence(db)["state"] == "fenced"


def test_invalid_imported_receipt_stays_pending_and_blocks_fence_clear() -> None:
    db = FakeDB()
    db.tables[rf.RECEIPT_TABLE][0].update(status="partial_failure", store_counts={})
    assert rf.pending_receipts(db) == [RECEIPT]
    with pytest.raises(rf.RestoreFenceError, match="not replayed and verified"):
        rf.clear_fence(
            db,
            ledger_high_water=datetime(2026, 3, 1, tzinfo=UTC),
            expected_receipt_digest=rf.receipt_inventory_digest({RECEIPT}),
        )
    assert rf.read_fence(db)["state"] == "fenced"


@pytest.fixture(autouse=True)
def _real_fence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo conftest's open-fence patch so these tests exercise the real check."""
    monkeypatch.setattr(rf, "is_serving_allowed", _REAL_IS_SERVING_ALLOWED)


def _client(db: Any) -> TestClient:
    """App with a fenced personal route plus unfenced teacher and crisis routes."""
    app = FastAPI()
    fenced = APIRouter(dependencies=[Depends(rf.require_restore_replay_complete)])

    @fenced.get("/personal")
    async def personal() -> dict:
        return {"ok": "personal"}

    # Mirrors the real consent route shape: one path, grant vs revoke by body.
    @fenced.post("/memory/consent")
    async def consent(body: dict) -> dict:
        return {"ok": "consent"}

    @fenced.delete("/personal")
    async def erase() -> dict:
        return {"ok": "erased"}

    @app.get("/teacher-evidence")
    async def teacher() -> dict:
        return {"ok": "teacher"}

    @app.post("/crisis")
    async def crisis() -> dict:
        return {"ok": "crisis"}

    app.include_router(fenced)
    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(supabase_client=db)
    return TestClient(app)


def test_fenced_returns_503_but_teacher_crisis_and_erasure_stay_open() -> None:
    c = _client(FakeDB("fenced"))
    r = c.get("/personal")
    assert r.status_code == 503 and r.json()["detail"] == rf.DETAIL_PENDING
    assert c.get("/teacher-evidence").status_code == 200
    assert c.post("/crisis").status_code == 200
    # Erasure must never be blockable by the fence (it is how replay happens).
    assert c.delete("/personal").status_code == 200


def test_replay_incomplete_keeps_fence() -> None:
    db = FakeDB("fenced")
    assert rf.pending_receipts(db) == [RECEIPT]
    with pytest.raises(rf.RestoreFenceError, match="not replayed"):
        rf.clear_fence(db, ledger_high_water=datetime(2026, 3, 1, tzinfo=UTC))
    assert _client(db).get("/personal").status_code == 503


def test_unverified_replay_cannot_be_recorded() -> None:
    db = FakeDB("fenced")
    for bad in (
        {"status": "partial_failure", "failures": []},
        {"status": "completed", "failures": ["x"]},
        {},
    ):
        with pytest.raises(rf.RestoreFenceError):
            rf.record_verified_replay(db, RECEIPT, bad)
    assert db.tables[rf.MARKER_TABLE] == []


def test_verified_replay_clears_fence() -> None:
    db = FakeDB("fenced")
    rf.record_verified_replay(db, RECEIPT, {"status": "completed", "failures": []})
    rf.clear_fence(db, ledger_high_water=datetime(2026, 3, 1, tzinfo=UTC))
    assert db.tables[rf.FENCE_TABLE][0]["state"] == "clear"
    assert _client(db).get("/personal").status_code == 200


@pytest.mark.parametrize("mode", ["db_down", "no_client", "no_row", "bad_state"])
def test_unreadable_state_stays_fenced(mode: str) -> None:
    db: Any = FakeDB("clear")  # even a 'clear' DB must not serve if it cannot be read
    if mode == "db_down":
        db.broken = True
    elif mode == "no_client":
        db = None
    elif mode == "no_row":
        db.tables[rf.FENCE_TABLE] = []
    else:
        db.tables[rf.FENCE_TABLE][0]["state"] = "weird"
    r = _client(db).get("/personal")
    assert r.status_code == 503 and "restore replay pending" in r.json()["detail"]


def test_refencing_keeps_earlier_watermark() -> None:
    db = FakeDB("fenced")
    rf.set_fence(db, snapshot_watermark=datetime(2026, 6, 1, tzinfo=UTC), reason="second restore")
    assert db.tables[rf.FENCE_TABLE][0]["snapshot_watermark"] == WATERMARK.isoformat()
    assert rf.pending_receipts(db) == [RECEIPT]


def test_set_fence_closes_a_clear_fence() -> None:
    db = FakeDB("clear")
    rf.set_fence(db, snapshot_watermark=WATERMARK, reason="restore 2026-12-04")
    assert db.tables[rf.FENCE_TABLE][0]["state"] == "fenced"


def test_real_app_personal_routes_are_fenced_and_evidence_routes_are_not() -> None:
    """Hits the REAL app wiring while fenced: a route moved out of the fence fails here.

    The fence dependency runs before auth, so unauthenticated requests are enough
    to observe it.
    """
    from app.main import app

    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(
        supabase_client=FakeDB("fenced")
    )
    c = TestClient(app, raise_server_exceptions=False)
    for method, path in [
        ("GET", "/api/memory/canonical"),
        ("GET", "/api/memory/export"),
        ("GET", "/api/memory/knowledge-graph"),
        ("POST", "/api/memory/knowledge-graph/export"),
        ("GET", "/api/memory/list"),
        ("GET", "/api/kg/personal-subgraph"),
        ("GET", "/api/brain/export"),
    ]:
        r = c.request(method, path)
        assert r.status_code == 503, (method, path, r.status_code)
        assert r.json()["detail"] == rf.DETAIL_PENDING
    # Public ontology/evidence graph is not personal data and must not be fenced.
    assert c.get("/api/kg/subgraph").status_code != 503


def test_fenced_consent_revocation_succeeds_but_grant_read_and_junk_stay_503() -> None:
    """DPDP: withdrawing consent is never blocked; granting or reading still is."""
    c = _client(FakeDB("fenced"))
    # Revocation only reduces processing, so the fence must let it through.
    assert c.post("/memory/consent", json={"granted": False}).status_code == 200
    # A grant widens processing: fenced.
    assert c.post("/memory/consent", json={"granted": True}).status_code == 503
    # Truthy-looking or missing values are not a provable revocation: fenced.
    for body in ({"granted": 0}, {"granted": "false"}, {}):
        assert c.post("/memory/consent", json=body).status_code == 503, body
    # Unparseable body: FastAPI rejects it (422) before any handler runs, so
    # nothing is served and nothing is mistaken for a revocation.
    junk = c.post(
        "/memory/consent", content=b"not json", headers={"content-type": "application/json"}
    )
    assert junk.status_code in (422, 503)


def test_real_app_consent_revoke_open_grant_and_progress_fenced() -> None:
    """Real wiring while fenced: revoke passes the fence, grant/read/progress get 503.

    The fence runs before auth, so a revoke that clears the fence then fails auth
    (401/403), which is the observable proof it was not fenced.
    """
    from app.main import app

    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(
        supabase_client=FakeDB("fenced")
    )
    c = TestClient(app, raise_server_exceptions=False)
    rid = "22222222-2222-4222-8222-222222222222"
    revoke = c.post("/api/memory/consent", json={"granted": False})
    assert revoke.status_code != 503, revoke.text
    assert c.post("/api/memory/consent", json={"granted": True}).status_code == 503
    assert c.get("/api/memory/consent").status_code == 503
    # Learner progress is personal data: both verbs fenced.
    assert c.get(f"/api/learning-paths/{rid}/progress").status_code == 503
    assert (
        c.post(
            f"/api/learning-paths/{rid}/progress", json={"evidence_id": "e", "completed": True}
        ).status_code
        == 503
    )
    # Reviewed-path reads (teacher evidence) and admin draft/approve stay unfenced.
    assert c.get(f"/api/learning-paths/{rid}").status_code != 503
    assert c.get("/api/learning-paths").status_code != 503
    assert c.post("/api/learning-paths/drafts", json={}).status_code != 503
    assert c.post(f"/api/learning-paths/{rid}/approve", json={}).status_code != 503


# --- Privacy review 2026-12-04 fixes -----------------------------------------


def test_real_app_forget_profile_srs_and_personal_subgraph_fencing() -> None:
    """Erasure (POST /memory/forget) passes the fence; profile and SRS are fenced.

    Same proof style as above: a request that clears the fence then fails auth
    (not 503) shows it was not fenced.
    """
    from app.main import app

    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(
        supabase_client=FakeDB("fenced")
    )
    c = TestClient(app, raise_server_exceptions=False)
    assert c.post("/api/memory/forget", json={"memory_id": "m1"}).status_code != 503
    assert c.get("/api/profile").status_code == 503
    assert c.put("/api/profile", json={}).status_code == 503
    assert c.get("/api/srs/due").status_code == 503
    assert c.post("/api/srs/review", json={}).status_code == 503
    app.dependency_overrides.clear()


def test_chat_memory_read_and_write_skip_while_fenced() -> None:
    """Chat stays open, but personal memory is neither recalled nor persisted."""
    import asyncio

    asyncio.run(_chat_memory_checks())


async def _chat_memory_checks() -> None:
    # No async pytest plugin here, so the async body runs under asyncio.run.
    container = SimpleNamespace(supabase_client=FakeDB("fenced"))
    assert await rf.personal_memory_allowed(container) is False
    broken = FakeDB("clear")
    broken.broken = True
    # Unreadable fence: no personal memory this turn (fail closed).
    assert await rf.personal_memory_allowed(SimpleNamespace(supabase_client=broken)) is False
    assert await rf.personal_memory_allowed(SimpleNamespace(supabase_client=FakeDB("clear")))

    from unittest.mock import AsyncMock

    from app.orchestrator_utils import prepare_user_memory

    # A consented, persistable user, so the read path reaches the fence check
    # (it now runs after the consent check). Any durable-store access would
    # need attributes this namespace does not have and would raise.
    user = "44444444-4444-4444-8444-444444444444"
    consented = SimpleNamespace(
        supabase_client=FakeDB("fenced"),
        memory_outbox=SimpleNamespace(active_consent=AsyncMock(return_value={"id": "r"})),
    )
    ctx_out = await prepare_user_memory(consented, user, [], "how do I find peace")
    assert ctx_out[0] == "" and ctx_out[2] is None
    consented.memory_outbox.active_consent.assert_awaited()

    from app.pipeline.stages.memory_stage import MemoryStage

    stage_ctx = SimpleNamespace(incognito=False, container=container, user_id=user, session_id="s1")
    assert await MemoryStage().run(stage_ctx) is None


class _FakeRedis:
    """In-process stand-in for the external ledger mirror (no real Redis)."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    def eval(self, _script: str, _n: int, key: str, value: str) -> int:
        cur = self.store.get(key)
        if cur is None or float(cur) < float(value):
            self.store[key] = value
        return 1

    def get(self, key: str) -> str | None:
        return self.store.get(key)


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> _FakeRedis:
    """Restore the real ledger functions (conftest stubs them) over a fake Redis."""
    # Real functions were captured at import, before conftest stubbed them.
    r = _FakeRedis()
    monkeypatch.setattr(rf, "_redis", lambda _url: r)
    monkeypatch.setattr(rf, "record_ledger_high_water", _REAL_RECORD_LEDGER)
    monkeypatch.setattr(rf, "auto_fence_if_ledger_behind", _REAL_AUTO_FENCE)
    return r


def test_ledger_mark_never_moves_backwards(fake_redis: _FakeRedis) -> None:
    rf.record_ledger_high_water("redis://x", datetime(2026, 3, 1, tzinfo=UTC))
    rf.record_ledger_high_water("redis://x", datetime(2026, 2, 1, tzinfo=UTC))
    assert float(fake_redis.store[rf._ledger_key()]) == datetime(2026, 3, 1, tzinfo=UTC).timestamp()


def test_restored_db_behind_external_ledger_is_fenced_automatically(fake_redis: _FakeRedis) -> None:
    """A snapshot restored while 'clear' no longer serves unreplayed data."""
    db = FakeDB("clear")  # restored row says clear; newest DB receipt is 2026-02-01
    rf.record_ledger_high_water("redis://x", datetime(2026, 3, 1, tzinfo=UTC))
    assert rf.auto_fence_if_ledger_behind(db, "redis://x") == "fenced"
    fence = rf.read_fence(db)
    assert fence["state"] == "fenced"
    # Window starts a safety margin BEFORE the DB mark (out-of-order commits):
    # the receipt at the mark is replayed again rather than risk missing one.
    assert fence["snapshot_watermark"] == "2026-01-31T23:55:00+00:00"
    assert rf.pending_receipts(db) == [RECEIPT]


def test_consistent_ledger_or_no_mirror_leaves_fence_alone(fake_redis: _FakeRedis) -> None:
    db = FakeDB("clear")
    assert rf.auto_fence_if_ledger_behind(db, "redis://x") == "no_external_ledger"
    rf.record_ledger_high_water("redis://x", datetime(2026, 2, 1, tzinfo=UTC))
    assert rf.auto_fence_if_ledger_behind(db, "redis://x") == "consistent"
    assert rf.read_fence(db)["state"] == "clear"


def test_ops_replay_marks_original_without_creating_another_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restore replay must not mint a later receipt that masks a missing one."""
    import asyncio
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "ops"))
    import importlib

    ops = importlib.import_module("restore_fence")
    db = FakeDB("fenced")
    db.tables[rf.RECEIPT_TABLE][0]["user_id"] = "user-1"

    async def fake_erase_all_memory(*, user_id: str, container: Any, record_receipt: bool) -> dict:
        assert user_id == "user-1"
        assert record_receipt is False
        return {"status": "completed", "deleted": {}, "failures": []}

    import app.api.memory as memory_api

    monkeypatch.setattr(memory_api, "erase_all_memory", fake_erase_all_memory)
    assert asyncio.run(ops._replay(db, SimpleNamespace())) == 1
    marked = {m["receipt_id"] for m in db.tables[rf.MARKER_TABLE]}
    assert marked == {RECEIPT}
    assert [r["id"] for r in db.tables[rf.RECEIPT_TABLE]] == [RECEIPT]
    assert rf.pending_receipts(db) == []


def test_ops_replay_failure_does_not_mark_original_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed shared erasure core must leave the restored fence pending."""
    import asyncio
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "ops"))
    import importlib

    ops = importlib.import_module("restore_fence")
    db = FakeDB("fenced")
    db.tables[rf.RECEIPT_TABLE][0]["user_id"] = "user-1"

    async def fake_erase_all_memory(**_kw: Any) -> dict:
        return {
            "status": "partial_failure",
            "deleted": {},
            "failures": ["qdrant unavailable"],
        }

    import app.api.memory as memory_api

    monkeypatch.setattr(memory_api, "erase_all_memory", fake_erase_all_memory)
    with pytest.raises(rf.RestoreFenceError, match="Replay is not verified"):
        asyncio.run(ops._replay(db, SimpleNamespace()))
    assert db.tables[rf.MARKER_TABLE] == []
    assert rf.pending_receipts(db) == [RECEIPT]


def test_restore_with_cascade_removed_receipt_stays_fenced_against_external_mark(
    fake_redis: _FakeRedis,
) -> None:
    """A timestamp-only external mark cannot replace a receipt deleted by Auth cascade."""
    db = FakeDB("clear")
    pre_delete_mark = "2026-01-01T00:00:00+00:00"
    db.tables[rf.FENCE_TABLE][0]["ledger_last_receipt_at"] = pre_delete_mark
    # Snapshot predates the memory purge. The live full-account delete later
    # removes its user-scoped receipt through the FK cascade; no subject row is
    # present in this restored snapshot to drive replay.
    db.tables[rf.RECEIPT_TABLE].clear()
    rf.record_ledger_high_water("redis://x", datetime(2026, 2, 1, tzinfo=UTC))

    assert rf.auto_fence_if_ledger_behind(db, "redis://x") == "fenced"
    assert rf.pending_receipts(db) == []
    with pytest.raises(rf.RestoreFenceError, match="behind the external"):
        rf.clear_fence(
            db,
            ledger_high_water=datetime(2026, 2, 1, tzinfo=UTC),
            redis_url="redis://x",
        )
    assert rf.read_fence(db)["state"] == "fenced"


def test_receipt_deletion_on_healthy_db_does_not_fence(fake_redis: _FakeRedis) -> None:
    """Re-review blocker: account erasure cascades receipts away; the monotonic
    column (not max(receipts)) keeps a healthy DB consistent."""
    db = FakeDB("clear")
    rf.record_ledger_high_water("redis://x", datetime(2026, 2, 1, tzinfo=UTC))
    db.tables[rf.RECEIPT_TABLE].clear()  # cascade-deleted with the account
    assert rf.auto_fence_if_ledger_behind(db, "redis://x") == "consistent"
    assert rf.read_fence(db)["state"] == "clear"


def test_clear_refused_while_imported_ledger_lags_external_mark(fake_redis: _FakeRedis) -> None:
    db = FakeDB("fenced")
    db.tables[rf.MARKER_TABLE].append({"receipt_id": RECEIPT})
    rf.record_ledger_high_water("redis://x", datetime(2026, 3, 1, tzinfo=UTC))
    with pytest.raises(rf.RestoreFenceError, match="behind the external"):
        rf.clear_fence(
            db, ledger_high_water=datetime(2026, 4, 1, tzinfo=UTC), redis_url="redis://x"
        )
    # Once the import catches up (column advanced), clearing proceeds.
    db.tables[rf.FENCE_TABLE][0]["ledger_last_receipt_at"] = "2026-03-01T00:00:00+00:00"
    rf.clear_fence(db, ledger_high_water=datetime(2026, 4, 1, tzinfo=UTC), redis_url="redis://x")
    assert rf.read_fence(db)["state"] == "clear"


def test_ledger_key_is_namespaced_per_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "supabase_url", "https://proj-a.supabase.co")
    key_a = rf._ledger_key()
    monkeypatch.setattr(settings, "supabase_url", "https://proj-b.supabase.co")
    assert key_a != rf._ledger_key() and key_a.endswith("proj-a.supabase.co")

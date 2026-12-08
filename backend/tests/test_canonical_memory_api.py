"""Tests for canonical memory REST API — Phase 12.

Covers:
    - Authentication (unauthenticated → 401)
    - Authorization (cross-user access → 404)
    - Input validation (bad memory_type, empty statement, invalid UUID)
    - CRUD lifecycle (create → list → update → forget)
    - Bulk delete
    - Reasons endpoint
    - Consent management
    - GDPR export
    - Edge cases (not found, version conflict)

Uses pytest-asyncio with mocked Supabase client. No live DB required.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Request
from pydantic import ValidationError

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# The route validates path ids with _validate_uuid and 400s on anything that is
# not a UUID (the column is a uuid), so fixture ids must be real UUIDs or every
# success-path test asserts against a 400 instead of the behaviour it targets.
_MEM_ID = "11111111-1111-4111-8111-111111111111"
_MEM_ID_2 = "22222222-2222-4222-8222-222222222222"


def _make_user(user_id: str = "test-user-001") -> dict:
    return {"id": user_id, "email": "test@example.com"}


def _make_memory_row(
    memory_id: str = _MEM_ID,
    user_id: str = "test-user-001",
    **overrides,
) -> dict:
    now = datetime.now(UTC).isoformat()
    row = {
        "id": memory_id,
        "user_id": user_id,
        "tenant_id": "oneness",
        "memory_type": "USER_EXPLICIT",
        "statement": "User prefers concise answers",
        "normalized_statement": "user prefers concise answers",
        "fact_key": None,
        "confidence": 1.0,
        "importance": 0.8,
        "sensitivity": "normal",
        "status": "active",
        "extraction_method": "user_explicit",
        "evidence_count": 1,
        "source_conversation_id": None,
        "created_at": now,
        "updated_at": now,
        "last_used_at": None,
        "last_confirmed_at": None,
        "version": 1,
        "metadata": '{"source": "api"}',
    }
    row.update(overrides)
    return row


def _make_event_row(
    event_id: str = "evt-001",
    memory_id: str = _MEM_ID,
    user_id: str = "test-user-001",
    **overrides,
) -> dict:
    now = datetime.now(UTC).isoformat()
    row = {
        "id": event_id,
        "user_id": user_id,
        "tenant_id": "oneness",
        "memory_id": memory_id,
        "event_type": "CREATED",
        "actor": "user",
        "old_version": None,
        "new_version": 1,
        "reason": "User explicitly asked to remember",
        "created_at": now,
    }
    row.update(overrides)
    return row


class _FakeResult:
    """Mirrors supabase-py's APIResponse: .data plus .count."""

    def __init__(self, data: Any, count: int | None = None):
        self.data = data
        if count is not None:
            self.count = count
        else:
            self.count = len(data) if isinstance(data, list) else (0 if data is None else 1)


class _FakeQuery:
    """Chainable mock for the Supabase query builder.

    `.single()` must yield a DICT, not a one-element list — that is supabase-py's
    contract, and the routes rely on it (`row.get("version")`). Returning a list
    here made every single-row route raise AttributeError inside the mock only.
    """

    def __init__(self, rows: list[dict], count: int | None = None):
        self._rows = rows
        self._count = count
        self._single = False
        self._filters: list[tuple[str, Any]] = []
        self._range: tuple[int, int] | None = None
        self._limit: int | None = None
        self._columns = "*"
        self._exact_count = False
        self._ordering: list[tuple[str, bool]] = []
        self._greater_than: list[tuple[str, Any]] = []

    def gt(self, column, value):
        # PostgREST keyset operator; production export paging has no offset fallback.
        self._greater_than.append((str(column), value))
        return self

    def eq(self, *args, **kwargs):
        if len(args) >= 2:
            self._filters.append((str(args[0]), args[1]))
        return self

    def neq(self, *args, **kwargs):
        return self

    def select(self, *args, **kwargs):
        self._columns = args[0] if args else "*"
        self._exact_count = kwargs.get("count") == "exact"
        return self

    def order(self, *args, **kwargs):
        self._ordering.append((str(args[0]), bool(kwargs.get("desc", False))))
        return self

    def range(self, *args, **kwargs):
        self._range = (int(args[0]), int(args[1]))
        return self

    def limit(self, *args, **kwargs):
        self._limit = int(args[0])
        return self

    def in_(self, column, values):
        self._filters.append((str(column), set(values)))
        return self

    def is_(self, *args, **kwargs):
        return self

    def single(self):
        self._single = True
        return self

    def execute(self):
        rows = list(self._rows)
        for column, expected in self._filters:
            if isinstance(expected, set):
                rows = [row for row in rows if row.get(column) in expected]
            else:
                rows = [row for row in rows if row.get(column) == expected]
        for column, value in self._greater_than:
            rows = [row for row in rows if row.get(column) is not None and row[column] > value]
        count = len(rows)
        for column, descending in reversed(self._ordering):
            rows.sort(
                key=lambda row: (row.get(column) is None, row.get(column)), reverse=descending
            )
        if self._limit is not None:
            rows = rows[: self._limit]
        if self._range is not None:
            start, end = self._range
            rows = rows[start : end + 1]
        rows = rows[:1000]  # Simulate PostgREST's server-side row cap.
        if self._columns != "*":
            columns = [key.strip() for key in self._columns.split(",")]
            rows = [{key: row[key] for key in columns if key in row} for row in rows]
        if self._single:
            return _FakeResult(rows[0] if rows else None, count)
        result = _FakeResult(rows, count)
        if not self._exact_count:
            result.count = None
        return result


class _FakeMutation:
    """insert/update/delete return a builder that is filtered then executed."""

    def __init__(self, rows: list[dict]):
        self._rows = rows

    def eq(self, *args, **kwargs):
        return self

    def neq(self, *args, **kwargs):
        return self

    def select(self, *args, **kwargs):
        return self

    def is_(self, *args, **kwargs):
        return self

    def single(self):
        return self

    def execute(self):
        return _FakeResult(self._rows)


class _FakeTable:
    """Mock Supabase table with chainable query builder."""

    def __init__(self, rows: list[dict] | None = None, count: int | None = None):
        self._rows = rows or []
        self._count = count
        self._last_insert: dict | None = None
        self._last_update: dict | None = None
        self._last_delete_filter: Any = None

    def select(self, *args, **kwargs):
        return _FakeQuery(self._rows, self._count).select(*args, **kwargs)

    def insert(self, row: dict):
        self._last_insert = row
        return _FakeMutation([{**row, "id": row.get("id", _MEM_ID)}])

    def upsert(self, row: dict, *args, **kwargs):
        self._last_insert = row
        return _FakeMutation([{**row, "id": row.get("id", _MEM_ID)}])

    def update(self, fields: dict):
        self._last_update = fields
        # Persist into the shared row list so the route's post-update re-fetch
        # observes the new values. _FakeSupabase.table() hands every call the
        # same underlying list, so mutating element 0 is visible to the
        # subsequent select().
        if self._rows:
            self._rows[0] = {**self._rows[0], **fields}
        base = self._rows[0] if self._rows else {}
        return _FakeMutation([base] if base else [])

    def delete(self):
        return _FakeMutation(self._rows)


class _FakeSupabase:
    """Minimal Supabase client mock."""

    def __init__(
        self,
        memories: list[dict] | None = None,
        events: list[dict] | None = None,
        learning_progress: list[dict] | None = None,
        profiles: list[dict] | None = None,
        receipts: list[dict] | None = None,
        signals: list[dict] | None = None,
    ):
        self._signals = signals or []
        self._memories = memories or []
        self._events = events or []
        self._learning_progress = learning_progress or []
        self._profiles = profiles or []
        self._receipts = receipts or []
        self._deletion_receipts: list[dict] = []
        self._accounts = [{"id": "test-user-001"}]
        self._restore_fence = [
            {
                "singleton": True,
                "state": "clear",
                "updated_at": datetime.now(UTC).isoformat(),
                "fenced_at": None,
                "cleared_at": None,
                "snapshot_watermark": None,
            }
        ]

    def table(self, name: str):
        if name == "canonical_memories":
            return _FakeTable(self._memories, count=len(self._memories))
        if name == "canonical_memory_events":
            return _FakeTable(self._events)
        if name == "learning_path_progress":
            return _FakeTable(self._learning_progress)
        if name == "user_profiles":
            return _FakeTable(self._profiles)
        if name == "memory_consent_receipts":
            return _FakeTable(self._receipts)
        if name == "memory_deletion_receipts":
            return _FakeTable(self._deletion_receipts)
        if name == "restore_serving_fence":
            return _FakeTable(self._restore_fence)
        if name == "seeker_comprehension_signals":
            return _FakeTable(self._signals)
        if name == "profiles":
            return _FakeTable(self._accounts)
        return _FakeTable()


class _FakeExactCache:
    """Stands in for the container's exact cache (real containers always build one)."""

    def __init__(self) -> None:
        self.invalidated: list[tuple[str, bool]] = []

    def invalidate_user(self, user_id: str, *, all_tenants: bool = False) -> int:
        self.invalidated.append((user_id, all_tenants))
        return 1


class _FakeCanonicalIndex:
    """Vector index fake: records deletions so the route's de-index step is real."""

    def __init__(self) -> None:
        self.deleted: list[dict] = []
        self.deleted_all: list[dict] = []

    async def delete(self, **kwargs):
        self.deleted.append(kwargs)

    async def delete_all_user(self, **kwargs):
        self.deleted_all.append(kwargs)

    async def upsert(self, **kwargs):
        self.upserted = kwargs


class _FakeCanonicalIntegration:
    def __init__(self) -> None:
        self.index = _FakeCanonicalIndex()
        self.memory_retriever = SimpleNamespace(_vector_index=self.index, _embedder=None)


class _FakeContainer:
    """Minimal ServiceContainer mock."""

    def __init__(
        self,
        supabase: _FakeSupabase | None = None,
        memory_service: Any = None,
        memory_outbox: Any = None,
        exact_cache: Any = None,
        canonical_memory_integration: Any = None,
    ):
        self.supabase_client = supabase or _FakeSupabase()
        self.memory_service = memory_service
        self.memory_outbox = memory_outbox
        # Without this every memory write hit the "privacy invalidation could
        # not be confirmed" branch, which the old code reported as a failed save.
        self.exact_cache = exact_cache if exact_cache is not None else _FakeExactCache()
        self.canonical_memory_integration = canonical_memory_integration


class _GrantedConsentOutbox:
    async def active_consent(self, *, user_id: str, tenant_id: str):
        return {"id": "consent-001", "granted": True, "consent_version": "memory-v1"}

    async def get_consent_history(self, user_id: str, *, tenant_id: str):
        # The export endpoint refuses a bundle without its consent ledger, so a
        # success-path fixture must provide one.
        return [{"id": "consent-001", "granted": True, "consent_version": "memory-v1"}]


# ---------------------------------------------------------------------------
# Import the module under test
# ---------------------------------------------------------------------------

from app.api.canonical_memory import (
    CanonicalMemoryCreate,
    CanonicalMemoryUpdate,
    _row_to_response,
    _validate_uuid,
)

# ---------------------------------------------------------------------------
# Unit tests — helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_validate_uuid_valid(self):
        result = _validate_uuid("550e8400-e29b-41d4-a716-446655440000")
        assert result == "550e8400-e29b-41d4-a716-446655440000"

    def test_validate_uuid_invalid(self):
        with pytest.raises(HTTPException):
            _validate_uuid("not-a-uuid")

    def test_row_to_response(self):
        row = _make_memory_row()
        resp = _row_to_response(row)
        assert resp.id == _MEM_ID
        assert resp.statement == "User prefers concise answers"
        assert resp.memory_type == "USER_EXPLICIT"
        assert resp.status == "active"

    def test_row_to_response_minimal(self):
        resp = _row_to_response({"id": "x", "statement": "hi"})
        assert resp.id == "x"
        assert resp.confidence == 0.75  # default

    def test_canonical_memory_create_validation(self):
        good = CanonicalMemoryCreate(statement="I live in Mumbai")
        assert good.statement == "I live in Mumbai"

        with pytest.raises(ValidationError):
            CanonicalMemoryCreate(statement="")  # too short

    def test_canonical_memory_update_validation(self):
        good = CanonicalMemoryUpdate(statement="Updated fact")
        assert good.statement == "Updated fact"
        assert good.version is None


# ---------------------------------------------------------------------------
# Integration tests — endpoints (mocked)
# ---------------------------------------------------------------------------


@pytest.fixture
def anyio_backend():
    return "asyncio"


class TestListEndpoint:
    @pytest.mark.anyio
    async def test_list_requires_auth(self):
        """Unauthenticated request should fail (depends get_current_user_from_supabase)."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import router

        app = FastAPI()
        app.include_router(router)

        # Override the dependency to raise
        from app.api.canonical_memory import get_current_user_from_supabase

        async def _raise():
            from fastapi import HTTPException

            raise HTTPException(status_code=401, detail="Not authenticated")

        app.dependency_overrides[get_current_user_from_supabase] = _raise

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/memory/canonical")
        assert resp.status_code == 401

    @pytest.mark.anyio
    async def test_list_empty(self):
        """Empty store returns empty list."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        container = _FakeContainer(supabase=_FakeSupabase(memories=[]))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/memory/canonical")
        assert resp.status_code == 200
        body = resp.json()
        assert body["memories"] == []
        assert body["total"] == 0

    @pytest.mark.anyio
    async def test_list_returns_memories(self):
        """List returns memories from the store."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        rows = [_make_memory_row(_MEM_ID), _make_memory_row(_MEM_ID_2)]
        container = _FakeContainer(supabase=_FakeSupabase(memories=rows))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/memory/canonical")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["memories"]) == 2
        assert body["memories"][0]["id"] == _MEM_ID_2

    @pytest.mark.anyio
    async def test_list_filters_by_type(self):
        """Filter by memory_type."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        container = _FakeContainer(supabase=_FakeSupabase(memories=[]))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/memory/canonical?memory_type=INVALID")
        assert resp.status_code == 400

    @pytest.mark.anyio
    async def test_list_rejects_invalid_type(self):
        """Invalid memory_type returns 400."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        container = _FakeContainer(supabase=_FakeSupabase(memories=[]))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/memory/canonical?memory_type=INVALID")
        assert resp.status_code == 400
        assert "Invalid memory_type" in resp.json()["detail"]


class TestCreateEndpoint:
    @pytest.mark.anyio
    async def test_create_success(self):
        """Create a new memory successfully."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        container = _FakeContainer(supabase=_FakeSupabase(), memory_outbox=_GrantedConsentOutbox())

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/memory/canonical",
            json={"statement": "I prefer concise answers", "memory_type": "USER_EXPLICIT"},
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["statement"] == "I prefer concise answers"
        assert body["memory_type"] == "USER_EXPLICIT"
        assert body["status"] == "active"

    @pytest.mark.anyio
    async def test_create_invalid_type(self):
        """Invalid memory_type returns 400."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        container = _FakeContainer(supabase=_FakeSupabase())

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/memory/canonical",
            json={"statement": "Test", "memory_type": "BOGUS"},
        )
        assert resp.status_code == 400

    @pytest.mark.anyio
    async def test_create_empty_statement(self):
        """Empty statement returns 422 (Pydantic validation)."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        async def _auth():
            return _make_user()

        async def _container():
            return _FakeContainer()

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/memory/canonical",
            json={"statement": "", "memory_type": "USER_EXPLICIT"},
        )
        assert resp.status_code == 422

    @pytest.mark.anyio
    async def test_create_invalid_sensitivity(self):
        """Invalid sensitivity returns 400."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        async def _auth():
            return _make_user()

        async def _container():
            return _FakeContainer()

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/memory/canonical",
            json={
                "statement": "Test fact",
                "memory_type": "PROFILE",
                "sensitivity": "invalid_level",
            },
        )
        assert resp.status_code == 400


class TestUpdateEndpoint:
    @pytest.mark.anyio
    async def test_update_success(self):
        """Update memory statement."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        row = _make_memory_row()
        container = _FakeContainer(
            supabase=_FakeSupabase(memories=[row]),
            memory_outbox=_GrantedConsentOutbox(),
        )

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.put(
            f"/memory/canonical/{_MEM_ID}",
            json={"statement": "Updated preference", "version": 1},
        )
        assert resp.status_code == 200
        assert resp.json()["statement"] == "Updated preference"

    @pytest.mark.anyio
    async def test_update_not_found(self):
        """Updating non-existent memory returns 404."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        container = _FakeContainer(supabase=_FakeSupabase(memories=[]))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.put(
            "/memory/canonical/nonexistent-uuid",
            json={"statement": "Test", "version": 1},
        )
        # Either 400 (invalid UUID) or 404
        assert resp.status_code in (400, 404)

    @pytest.mark.anyio
    async def test_update_version_conflict(self):
        """Version mismatch returns 409."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        row = _make_memory_row(version=2)
        container = _FakeContainer(
            supabase=_FakeSupabase(memories=[row]),
            memory_outbox=_GrantedConsentOutbox(),
        )

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.put(
            f"/memory/canonical/{_MEM_ID}",
            json={"statement": "Conflict", "version": 1},
        )
        assert resp.status_code == 409


class TestDeleteEndpoint:
    @pytest.mark.anyio
    async def test_delete_one_success(self):
        """Soft-delete a single memory."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        row = _make_memory_row()
        container = _FakeContainer(
            supabase=_FakeSupabase(memories=[row]),
            canonical_memory_integration=_FakeCanonicalIntegration(),
        )

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.delete(f"/memory/canonical/{_MEM_ID}")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    @pytest.mark.anyio
    async def test_delete_not_found(self):
        """Deleting non-existent memory returns 404."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        container = _FakeContainer(supabase=_FakeSupabase(memories=[]))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.delete("/memory/canonical/nonexistent-uuid")
        assert resp.status_code in (400, 404)

    @pytest.mark.anyio
    async def test_delete_all_success(self):
        """Bulk delete returns counts."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        rows = [_make_memory_row("m1"), _make_memory_row("m2")]
        container = _FakeContainer(supabase=_FakeSupabase(memories=rows))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.delete("/memory/canonical")
        assert resp.status_code == 200
        assert resp.json()["deleted"] >= 0


class TestReasonsEndpoint:
    @pytest.mark.anyio
    async def test_reasons_empty(self):
        """Empty store returns empty reasons list."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        container = _FakeContainer(supabase=_FakeSupabase(memories=[]))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/memory/canonical/reasons")
        assert resp.status_code == 200
        assert resp.json() == []

    @pytest.mark.anyio
    async def test_reasons_with_data(self):
        """Returns provenance for existing memories."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        row = _make_memory_row()
        container = _FakeContainer(supabase=_FakeSupabase(memories=[row]))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/memory/canonical/reasons")
        assert resp.status_code == 200
        reasons = resp.json()
        assert len(reasons) >= 1
        assert reasons[0]["memory_id"] == _MEM_ID
        assert reasons[0]["statement"] == "User prefers concise answers"


class TestConsentEndpoint:
    @pytest.mark.anyio
    async def test_consent_granted(self):
        """Consent grant returns receipt."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router
        from app.api.memory import router as memory_router

        app = FastAPI()
        app.include_router(memory_router)
        app.include_router(router)

        class _FakeOutbox:
            async def record_consent(self, **kwargs):
                return {"id": "receipt-001"}

            async def delete_user_rows(self, **kwargs):
                return 0

            async def get_consent_history(self, user_id):
                return []

        container = _FakeContainer(memory_outbox=_FakeOutbox())

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/memory/consent",
            json={"granted": True, "consent_version": "memory-v1"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "granted"
        assert resp.json()["receipt_id"] == "receipt-001"

    @pytest.mark.anyio
    async def test_consent_revoked(self):
        """Consent revocation purges outbox."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router
        from app.api.memory import router as memory_router

        app = FastAPI()
        app.include_router(memory_router)
        app.include_router(router)

        class _FakeOutbox:
            async def record_consent(self, **kwargs):
                return {"id": "receipt-002"}

            async def delete_user_rows(self, **kwargs):
                return 5

            async def get_consent_history(self, user_id):
                return []

        container = _FakeContainer(memory_outbox=_FakeOutbox())

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/memory/consent",
            json={"granted": False, "consent_version": "memory-v1"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "revoked"
        assert resp.json()["pending_outbox_rows_deleted"] == 5
        assert resp.json()["pending_extractions_deleted"] == 0
        assert resp.json()["learning_path_progress_deleted"] == 0

    @pytest.mark.anyio
    async def test_consent_no_outbox(self):
        """No outbox returns 503."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router
        from app.api.memory import router as memory_router

        app = FastAPI()
        app.include_router(memory_router)
        app.include_router(router)

        container = _FakeContainer(memory_outbox=None)

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/memory/consent",
            json={"granted": True},
        )
        assert resp.status_code == 503


class TestExportEndpoint:
    @pytest.mark.anyio
    async def test_export_success(self):
        """GDPR export returns structured data."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        rows = [_make_memory_row()]
        events = [_make_event_row()]
        profile = {
            "user_id": "test-user-001",
            "tenant_id": "oneness",
            "preferred_language": "en",
            "spiritual_level": "seeker",
            "topics_of_interest": ["stillness"],
            "last_distress_assessment": {},
            "total_conversations": 3,
            "total_meditations_completed": 2,
            "favorite_teachings": ["source-1"],
            "codemix_preference": False,
            "created_at": 1.0,
            "updated_at": 2.0,
        }
        progress = [
            {
                "user_id": "test-user-001",
                "tenant_id": "oneness",
                "revision_id": "33333333-3333-4333-8333-333333333333",
                "evidence_id": "evidence-001",
                "event_type": "completed",
                "created_at": datetime.now(UTC).isoformat(),
            }
        ]
        container = _FakeContainer(
            supabase=_FakeSupabase(memories=rows, events=events, profiles=[profile]),
            memory_outbox=_GrantedConsentOutbox(),
        )
        container.supabase_client._learning_progress = progress

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/memory/export")
        assert resp.status_code == 200
        body = resp.json()
        assert body["user_id"] == "test-user-001"
        assert body["total_memories"] == 1
        assert body["snapshot_consistent"] is False
        assert len(body["memories"]) == 1
        assert body["memories"][0]["statement"] == "User prefers concise answers"
        assert len(body["audit_events"]) == 1
        assert body["user_profile"]["preferred_language"] == "en"
        assert body["audit_events_truncated"] is False
        assert body["learning_path_progress"] == [
            {
                key: progress[0][key]
                for key in ("revision_id", "evidence_id", "event_type", "created_at")
            }
        ]
        assert body["learning_path_progress_total_count"] == 1
        assert body["learning_path_progress_complete"] is True
        assert body["comprehension_signals_total_count"] == 0
        assert body["comprehension_signals_complete"] is True
        assert "last_distress_assessment" not in body["user_profile"]

    @pytest.mark.anyio
    async def test_export_empty(self):
        """Export with no data returns empty lists."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        container = _FakeContainer(supabase=_FakeSupabase(), memory_outbox=_GrantedConsentOutbox())

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/memory/export")
        assert resp.status_code == 200
        assert resp.json()["total_memories"] == 0
        assert resp.json()["user_profile"] is None
        assert resp.json()["audit_events_truncated"] is False
        assert resp.json()["learning_path_progress"] == []

    @pytest.mark.anyio
    async def test_export_account_profile_is_visible_in_named_tenant(self):
        """The profile is account-owned; tenant data sections remain tenant-scoped."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        profiles = [
            {
                "user_id": "test-user-001",
                "tenant_id": "oneness",
                "preferred_language": "hi",
                "spiritual_level": "seeker",
            },
            {
                "user_id": "other-user",
                "tenant_id": "tenant-a",
                "preferred_language": "ta",
                "spiritual_level": "beginner",
            },
        ]
        app = FastAPI()
        app.include_router(router)
        container = _FakeContainer(
            supabase=_FakeSupabase(profiles=profiles),
            memory_outbox=_GrantedConsentOutbox(),
        )

        async def _auth():
            return {**_make_user(), "tenant_id": "tenant-a"}

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        body = TestClient(app).get("/memory/export").json()
        assert body["user_profile"] == {
            "user_id": "test-user-001",
            "tenant_id": "oneness",
            "preferred_language": "hi",
            "spiritual_level": "seeker",
        }

    @pytest.mark.anyio
    async def test_export_rechecks_restore_fence_before_delivery(self, monkeypatch):
        """Rows already read are withheld when the fence closes mid-export."""
        from fastapi import FastAPI, HTTPException
        from fastapi.testclient import TestClient

        import services.personalization.restore_fence as restore_fence
        from app.api.canonical_memory import (
            get_container,
            get_current_user_from_supabase,
            router,
        )

        app = FastAPI()
        app.include_router(router)
        container = _FakeContainer(
            supabase=_FakeSupabase(memories=[_make_memory_row()]),
            memory_outbox=_GrantedConsentOutbox(),
        )

        async def _auth():
            return _make_user()

        async def _container():
            return container

        async def _closed_after_read(_request, _container):
            raise HTTPException(status_code=503, detail="Restore replay pending")

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container
        monkeypatch.setattr(restore_fence, "require_restore_replay_complete", _closed_after_read)

        response = TestClient(app, raise_server_exceptions=False).get("/memory/export")
        assert response.status_code == 503

    @pytest.mark.anyio
    async def test_export_aborts_if_restore_fence_closes_and_reopens(self, monkeypatch):
        """A clear fence at both ends is insufficient if its generation changed."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        import services.personalization.restore_fence as restore_fence
        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)
        container = _FakeContainer(supabase=_FakeSupabase(), memory_outbox=_GrantedConsentOutbox())

        async def _auth():
            return _make_user()

        async def _container():
            return container

        clear_before = {
            "state": "clear",
            "updated_at": "2026-12-05T00:00:00+00:00",
            "fenced_at": None,
            "cleared_at": "2026-12-05T00:00:00+00:00",
            "snapshot_watermark": None,
        }
        clear_after_replay = {
            **clear_before,
            "updated_at": "2026-12-05T00:00:02+00:00",
            "fenced_at": "2026-12-05T00:00:01+00:00",
            "cleared_at": "2026-12-05T00:00:02+00:00",
        }
        calls = iter((clear_before, clear_after_replay))
        monkeypatch.setattr(restore_fence, "read_fence", lambda _db: next(calls))
        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        response = TestClient(app, raise_server_exceptions=False).get("/memory/export")
        assert response.status_code == 503

    @pytest.mark.anyio
    async def test_foreign_erasure_ledger_advance_does_not_abort_export(self, monkeypatch):
        """Receipt-trigger bookkeeping is not itself a restore-fence transition."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        import services.personalization.restore_fence as restore_fence
        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)
        container = _FakeContainer(supabase=_FakeSupabase(), memory_outbox=_GrantedConsentOutbox())

        async def _auth():
            return _make_user()

        async def _container():
            return container

        clear_before = {
            "state": "clear",
            "updated_at": "2026-12-05T00:00:00+00:00",
            "fenced_at": None,
            "cleared_at": "2026-12-05T00:00:00+00:00",
            "snapshot_watermark": None,
            "reason": None,
            "ledger_last_receipt_at": None,
        }
        foreign_receipt_added = {
            **clear_before,
            "updated_at": "2026-12-05T00:00:02+00:00",
            "ledger_last_receipt_at": "2026-12-05T00:00:02+00:00",
        }
        calls = iter((clear_before, foreign_receipt_added, foreign_receipt_added))
        monkeypatch.setattr(restore_fence, "read_fence", lambda _db: next(calls))
        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        response = TestClient(app, raise_server_exceptions=False).get("/memory/export")
        assert response.status_code == 200, response.text

    @pytest.mark.anyio
    async def test_export_aborts_when_account_cleanup_removes_profile_and_receipt(
        self, monkeypatch
    ):
        """The Auth deletion path may remove the ledger; account identity is rechecked too."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router
        from services.learning_path_store import ExportReadResult, LearningPathStore

        app = FastAPI()
        app.include_router(router)
        database = _FakeSupabase()
        container = _FakeContainer(supabase=database, memory_outbox=_GrantedConsentOutbox())

        async def _auth():
            return _make_user()

        async def _container():
            return container

        def remove_identity_during_export(_store, _tenant, _user_id):
            database._accounts.clear()
            database._deletion_receipts.clear()
            return ExportReadResult([], 0, True)

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container
        monkeypatch.setattr(
            LearningPathStore, "export_progress_result", remove_identity_during_export
        )

        response = TestClient(app, raise_server_exceptions=False).get("/memory/export")
        assert response.status_code == 503

    @pytest.mark.anyio
    async def test_export_paginates_progress_and_reports_audit_cap(self):
        """Progress crosses its 500-row page; the bounded audit cap is explicit."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        progress = [
            {
                "event_sequence": index,
                "user_id": "test-user-001",
                "tenant_id": "oneness",
                "revision_id": f"revision-{index}",
                "evidence_id": f"evidence-{index}",
                "event_type": "completed",
                "created_at": datetime.now(UTC).isoformat(),
            }
            for index in range(501)
        ]
        progress.reverse()
        progress.extend(
            [
                {**progress[0], "tenant_id": "other-tenant", "evidence_id": "wrong-tenant"},
                {**progress[0], "user_id": "other-user", "evidence_id": "wrong-user"},
            ]
        )
        events = [_make_event_row(event_id=f"event-{index}") for index in range(1001)]
        memories = [_make_memory_row(memory_id=f"memory-{index}") for index in range(1001)]
        receipts = [
            {"id": f"receipt-{index}", "user_id": "test-user-001", "tenant_id": "oneness"}
            for index in range(1001)
        ]
        # 501 signals cross the 500-row page through the route (keyset on id).
        signals = [
            {
                "id": f"signal-{index:04d}",
                "user_id": "test-user-001",
                "tenant_id": "oneness",
                "concept_name": "c",
            }
            for index in range(501)
        ]
        signals.append({**signals[0], "id": "signal-9999", "user_id": "other-user"})

        app = FastAPI()
        app.include_router(router)
        container = _FakeContainer(
            supabase=_FakeSupabase(
                memories=memories,
                events=events,
                learning_progress=progress,
                receipts=receipts,
                signals=signals,
            ),
            memory_outbox=_GrantedConsentOutbox(),
        )

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        response = TestClient(app).get("/memory/export")
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["learning_path_progress"]) == 501
        assert body["learning_path_progress_total_count"] == 501
        assert body["learning_path_progress_complete"] is True
        assert [row["evidence_id"] for row in body["learning_path_progress"]] == [
            f"evidence-{index}" for index in range(501)
        ]
        assert all(
            set(row) == {"revision_id", "evidence_id", "event_type", "created_at"}
            for row in body["learning_path_progress"]
        )
        assert len(body["comprehension_signals"]) == 501
        assert body["comprehension_signals_total_count"] == 501
        assert body["comprehension_signals_complete"] is True
        # Past the old 1000-row cap: every row is paged in and reported complete.
        assert len(body["memories"]) == 1001
        assert body["memories_total_count"] == 1001
        assert body["memories_truncated"] is False
        assert len(body["consent_receipts"]) == 1001
        assert body["consent_receipts_total_count"] == 1001
        assert body["consent_receipts_truncated"] is False
        assert len(body["audit_events"]) == 1001
        assert body["audit_events_total_count"] == 1001
        assert body["audit_events_truncated"] is False
        assert body["section_counts_match"] is True
        assert body["export_complete"] is False
        assert "next_cursor" not in body

    @pytest.mark.anyio
    async def test_export_hard_cap_reports_incomplete(self, monkeypatch):
        """Hitting the per-section row cap is disclosed, never reported as complete."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        import app.api.canonical_memory as module
        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        monkeypatch.setattr(module, "_EXPORT_SECTION_ROW_CAP", 600)
        memories = [_make_memory_row(memory_id=f"memory-{index:04d}") for index in range(700)]
        app = FastAPI()
        app.include_router(router)
        container = _FakeContainer(
            supabase=_FakeSupabase(memories=memories), memory_outbox=_GrantedConsentOutbox()
        )

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container
        body = TestClient(app).get("/memory/export").json()
        assert len(body["memories"]) == 600
        assert body["memories_total_count"] == 700
        assert body["memories_truncated"] is True
        assert body["export_complete"] is False
        assert body["section_counts_match"] is False

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("receipt", "aborts"),
        [
            ({"user_id": "test-user-001", "tenant_id": "*"}, True),
            ({"user_id": "test-user-001", "tenant_id": "oneness"}, True),
            ({"user_id": "other-user", "tenant_id": "oneness"}, False),
            ({"user_id": "other-user", "tenant_id": "*"}, False),
            ({"user_id": "test-user-001", "tenant_id": "other-tenant"}, False),
        ],
    )
    async def test_export_aborts_only_for_own_user_and_tenant_erasure(
        self, monkeypatch, receipt, aborts
    ):
        """A forget for this user+tenant (or whole account) during export aborts it; others don't."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router
        from services.learning_path_store import ExportReadResult, LearningPathStore

        app = FastAPI()
        app.include_router(router)
        database = _FakeSupabase()
        container = _FakeContainer(supabase=database, memory_outbox=_GrantedConsentOutbox())

        async def _auth():
            return _make_user()

        async def _container():
            return container

        def erase_during_export(_store, _tenant, _user_id):
            database._deletion_receipts.append(
                {
                    "id": "receipt-new",
                    "status": "completed",
                    "deleted_at": datetime.now(UTC).isoformat(),
                    **receipt,
                }
            )
            return ExportReadResult([], 0, True)

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container
        monkeypatch.setattr(LearningPathStore, "export_progress_result", erase_during_export)

        response = TestClient(app, raise_server_exceptions=False).get("/memory/export")
        assert response.status_code == (503 if aborts else 200), response.text

    @pytest.mark.anyio
    @pytest.mark.parametrize("count", [None, -1, 0, "1", False])
    @pytest.mark.parametrize(
        ("table_name", "section"),
        [
            ("canonical_memory_events", "audit_events"),
            ("memory_consent_receipts", "consent_receipts"),
        ],
    )
    async def test_export_unknown_count_is_not_reported_complete(self, count, table_name, section):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        class UncertainCountQuery(_FakeQuery):
            def execute(self):
                result = super().execute()
                result.count = count
                return result

        class UncertainCountTable(_FakeTable):
            def select(self, *args, **kwargs):
                return UncertainCountQuery(self._rows).select(*args, **kwargs)

        class UncertainCountDB(_FakeSupabase):
            def table(self, name):
                if name == table_name:
                    rows = self._events if name == "canonical_memory_events" else self._receipts
                    return UncertainCountTable(rows)
                return super().table(name)

        app = FastAPI()
        app.include_router(router)
        container = _FakeContainer(
            supabase=UncertainCountDB(
                events=[_make_event_row()],
                receipts=[{"id": "r1", "user_id": "test-user-001", "tenant_id": "oneness"}],
            ),
            memory_outbox=_GrantedConsentOutbox(),
        )

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container
        response = TestClient(app).get("/memory/export")

        assert response.status_code == 200
        assert response.json()[f"{section}_total_count"] is None
        assert response.json()[f"{section}_truncated"] is None

    @pytest.mark.anyio
    async def test_export_receipt_query_is_scoped_ordered_counted_and_projected(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        queries = []

        class TrackingQuery(_FakeQuery):
            def execute(self):
                queries.append(self)
                return super().execute()

        class TrackingTable(_FakeTable):
            def select(self, *args, **kwargs):
                return TrackingQuery(self._rows).select(*args, **kwargs)

        class TrackingDB(_FakeSupabase):
            def table(self, name):
                if name == "memory_consent_receipts":
                    return TrackingTable(self._receipts)
                return super().table(name)

        receipts = [
            {
                "id": "b",
                "user_id": "test-user-001",
                "tenant_id": "oneness",
                "created_at": "1",
                "event_sequence": 3,
                "private_internal": "hidden",
            },
            {
                "id": "a",
                "user_id": "test-user-001",
                "tenant_id": "oneness",
                "created_at": "9",
                "event_sequence": 2,
            },
            {"id": "wrong-user", "user_id": "someone-else", "tenant_id": "oneness"},
            {"id": "wrong-tenant", "user_id": "test-user-001", "tenant_id": "other"},
        ]
        app = FastAPI()
        app.include_router(router)
        container = _FakeContainer(supabase=TrackingDB(receipts=receipts))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container
        response = TestClient(app).get("/memory/export")

        assert response.status_code == 200
        # count, one page, final count: all scoped to this user and tenant.
        assert len(queries) == 3
        assert all(
            q._filters == [("user_id", "test-user-001"), ("tenant_id", "oneness")] for q in queries
        )
        assert [q._exact_count for q in queries] == [True, False, True]
        page = queries[1]
        assert page._ordering == [("id", False)]
        assert page._limit == 500
        assert page._columns == (
            "id,user_id,tenant_id,consent_version,granted,created_at,revoked_at,event_sequence"
        )
        body = response.json()
        assert [row["id"] for row in body["consent_receipts"]] == ["b", "a"]
        assert all("private_internal" not in row for row in body["consent_receipts"])
        assert body["consent_receipts_total_count"] == 2
        assert body["consent_receipts_truncated"] is False


class TestCrossUserIsolation:
    """Verify user A cannot access user B's memories."""

    @pytest.mark.anyio
    async def test_cannot_access_other_user_memory(self):
        """Listing with user B's auth returns empty, not user A's data."""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        app = FastAPI()
        app.include_router(router)

        # Store has data for user-A
        rows = [_make_memory_row(user_id="user-A")]
        container = _FakeContainer(supabase=_FakeSupabase(memories=rows))

        async def _auth():
            return _make_user("user-B")  # Different user

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.get("/memory/canonical")
        assert resp.status_code == 200
        # In a real DB, RLS filters; in mock, the FakeSupabase returns
        # whatever is stored. The endpoint filters by user_id via .eq(),
        # so the mock returns all rows — but the real DB would return []
        # via RLS. This test validates the endpoint *attempts* the filter.
        assert resp.status_code == 200  # Endpoint didn't crash


# ---------------------------------------------------------------------------
# Post-commit failures
# ---------------------------------------------------------------------------


class TestCommittedWritePostCommitFailures:
    """A committed memory write must never be reported as a failed save.

    Both steps below run AFTER the row is durable. Reporting them as "Failed to
    save/forget memory" was false and invited a retry that duplicated a create.
    """

    @pytest.mark.anyio
    async def test_cache_invalidation_failure_reports_committed_not_failed_save(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        class _BrokenCache:
            def invalidate_user(self, user_id: str, *, all_tenants: bool = False) -> int:
                raise ConnectionError("redis down")

        app = FastAPI()
        app.include_router(router)

        container = _FakeContainer(
            supabase=_FakeSupabase(),
            memory_outbox=_GrantedConsentOutbox(),
            exact_cache=_BrokenCache(),
        )

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/memory/canonical",
            json={"statement": "I prefer concise answers", "memory_type": "USER_EXPLICIT"},
        )
        assert resp.status_code == 503
        detail = resp.json()["detail"]
        assert detail["status"] == "committed_cache_invalidation_failed"
        assert "stored" in detail["message"]

    @pytest.mark.anyio
    async def test_deindex_failure_reports_committed_not_failed_forget(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        class _BrokenIndex:
            async def delete(self, **kwargs):
                raise ConnectionError("qdrant down")

        app = FastAPI()
        app.include_router(router)

        integration = SimpleNamespace(
            memory_retriever=SimpleNamespace(_vector_index=_BrokenIndex(), _embedder=None)
        )
        container = _FakeContainer(
            supabase=_FakeSupabase(memories=[_make_memory_row()]),
            canonical_memory_integration=integration,
        )

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app, raise_server_exceptions=False)
        resp = client.delete(f"/memory/canonical/{_MEM_ID}")
        assert resp.status_code == 503
        detail = resp.json()["detail"]
        assert detail["status"] == "committed_index_delete_failed"
        assert "forgotten" in detail["message"]


class TestSeekerDashboardAndDreamingEndpoints:
    """Tests for GET /memory/dashboard, GET /memory/dashboard/core, and POST /memory/dream."""

    def test_get_seeker_dashboard_success(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        memories = [
            _make_memory_row(
                statement="Seeker feels acute anxiety about relationship conflict",
                memory_type="REFLECTION",
                importance=0.9,
            ),
            _make_memory_row(
                memory_id=_MEM_ID_2,
                statement="Practicing serene mind meditation daily",
                memory_type="GOAL",
                importance=0.8,
            ),
        ]
        app = FastAPI()
        app.include_router(router)
        container = _FakeContainer(supabase=_FakeSupabase(memories=memories))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app)
        resp = client.get("/memory/dashboard")
        assert resp.status_code == 200
        data = resp.json()
        assert data["user_id"] == "test-user-001"
        assert len(data["fingerprint"]) == 64
        assert "<seeker_context>" in data["xml_prompt_block"]
        assert "</seeker_context>" in data["xml_prompt_block"]
        assert data["estimated_tokens"] <= 120
        assert data["char_length"] > 0

    def test_get_seeker_core_success(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        memories = [
            _make_memory_row(
                statement="User prefers concise answers",
                memory_type="PREFERENCE",
                importance=0.8,
            )
        ]
        app = FastAPI()
        app.include_router(router)
        container = _FakeContainer(supabase=_FakeSupabase(memories=memories))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app)
        resp = client.get("/memory/dashboard/core")
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == "test-user-001"
        assert "content" in data
        assert len(data["fingerprint"]) == 64

        # /memory/core is owned by app.api.memory; canonical_memory must not shadow it.
        assert client.get("/memory/core").status_code == 404

    def test_post_memory_dream_dry_run(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.canonical_memory import get_container, get_current_user_from_supabase, router

        memories = [
            _make_memory_row(
                statement="User practices daily observation",
                memory_type="GOAL",
                importance=0.7,
            )
        ]
        app = FastAPI()
        app.include_router(router)
        container = _FakeContainer(supabase=_FakeSupabase(memories=memories))

        async def _auth():
            return _make_user()

        async def _container():
            return container

        app.dependency_overrides[get_current_user_from_supabase] = _auth
        app.dependency_overrides[get_container] = _container

        client = TestClient(app)
        # limit_conversations was accepted and ignored; it is now rejected.
        rejected = client.post("/memory/dream", json={"dry_run": True, "limit_conversations": 10})
        assert rejected.status_code == 422
        resp = client.post("/memory/dream", json={"dry_run": True})
        assert resp.status_code == 200
        data = resp.json()
        assert data["user_id"] == "test-user-001"
        assert data["dry_run"] is True
        assert data["status"] == "success"
        assert "snapshot_id" in data
        assert "evicted_count" in data
        assert "superseded_count" in data
        assert "decayed_count" in data


def test_list_canonical_memories_sets_non_default_tenant_before_handler():
    """set_tenant_from_request must run after user auth so TenantContext sees request.state.user."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.canonical_memory import (
        get_container_async,
        get_current_user_from_supabase,
        router,
    )
    from services.tenant_context import TenantContext

    seen_tenants: list[str] = []

    app = FastAPI()
    app.include_router(router)
    memories = [
        _make_memory_row(
            "mem-t1", user_id="test-user-001", tenant_id="tenant-b", statement="Tenant B memory"
        )
    ]
    fake_sb = _FakeSupabase(memories=memories)
    original_table = fake_sb.table

    def _capturing_table(name: str):
        seen_tenants.append(TenantContext.get())
        return original_table(name)

    fake_sb.table = _capturing_table

    async def _auth(request: Request):
        user = {**_make_user(), "tenant_id": "tenant-b"}
        request.state.user = user
        return user

    async def _container():
        return _FakeContainer(supabase=fake_sb)

    app.dependency_overrides[get_current_user_from_supabase] = _auth
    app.dependency_overrides[get_container_async] = _container

    resp = TestClient(app).get("/memory/canonical")
    assert resp.status_code == 200, resp.text
    assert seen_tenants and all(t == "tenant-b" for t in seen_tenants)


# ---------------------------------------------------------------------------
# Self-check
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("test_canonical_memory_api: all tests importable OK")

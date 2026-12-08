"""Real-DB DSAR export, Opus M1-M4, LearningPathStore concurrent paging & race tests."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from postgrest import SyncPostgrestClient

from app import telemetry_db
from app.api import canonical_memory, memory
from app.config import settings
from app.dependencies import get_container_async
from services.auth_service import SupabaseAuthStrategy
from services.cache.memory_adapter import InMemoryCacheAdapter
from services.learning_path_store import LearningPathStore
from services.memory_outbox import MemoryOutbox
from services.personalization import restore_fence
from services.tenant_context import TenantContext

pytestmark = pytest.mark.skipif(
    os.getenv("CHAT_DISPOSABLE_EVIDENCE") != "1",
    reason="Requires the isolated evidence Compose project",
)

OWNER = "81818181-1111-4111-8111-111111111111"
OTHER_SEEKER = "81818181-2222-4222-8222-222222222222"
DELETE_RACE_SEEKER = "81818181-3333-4333-8333-333333333333"
POSTGREST_URL = "http://editorial-integration-rest:3000"

_REAL_IS_SERVING_ALLOWED = restore_fence.is_serving_allowed


@pytest.fixture(autouse=True)
def _restore_fence_open_for_route_tests(monkeypatch: pytest.MonkeyPatch):
    """Opt OUT of tests/conftest.py's autouse stub so real DB fence checks run."""
    monkeypatch.setattr(restore_fence, "is_serving_allowed", _REAL_IS_SERVING_ALLOWED)
    yield


def _auth_headers(signing_key: str, user_id: str, tenant_id: str) -> dict[str, str]:
    token = jwt.encode(
        {
            "sub": user_id,
            "email": "dsar-real-db@example.invalid",
            "aud": settings.supabase_jwt_audience,
            "iss": "http://localhost:54321/auth/v1",
            "exp": int(time.time()) + 300,
            "tenant_id": tenant_id,
        },
        signing_key,
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


def _build_app(db: SyncPostgrestClient) -> FastAPI:
    app = FastAPI()
    for router in (canonical_memory.router, memory.router):
        app.include_router(router, prefix="/api")
    container = SimpleNamespace(
        supabase_client=db,
        memory_outbox=MemoryOutbox(supabase_client=db),
        exact_cache=InMemoryCacheAdapter(),
        redis_client=None,
    )
    app.dependency_overrides[get_container_async] = lambda: container
    return app


def _ensure_revision(db: SyncPostgrestClient, tenant_id: str, revision_id: str) -> None:
    db.table("learning_path_revisions").insert(
        {
            "revision_id": revision_id,
            "tenant_id": tenant_id,
            "corpus_id": "dsar-test-corpus",
            "title": f"Path {tenant_id}",
            "evidence_ids": ["ev-1"],
            "prerequisites": [],
            "author_id": OWNER,
        }
    ).execute()


def _insert_batches(
    db: SyncPostgrestClient, table: str, rows: list[dict], chunk: int = 200
) -> list[dict]:
    inserted: list[dict] = []
    for start in range(0, len(rows), chunk):
        res = db.table(table).insert(rows[start : start + chunk]).execute()
        inserted.extend(res.data or [])
    return inserted


@pytest.mark.asyncio
async def test_real_db_dsar_export_scope_keyset_paging_and_truncation(monkeypatch):
    """Verify real-DB account profile scope, tenant isolation, 500+ keyset paging, and cap flags."""
    signing_key = uuid4().hex + uuid4().hex
    monkeypatch.setattr(settings, "jwt_secret", signing_key)
    monkeypatch.setattr(SupabaseAuthStrategy, "_check_admin_role", AsyncMock(return_value=False))

    tenant_a = f"dsar-alpha-{uuid4().hex[:8]}"
    tenant_b = f"dsar-beta-{uuid4().hex[:8]}"
    rev_a = str(uuid4())
    rev_b = str(uuid4())

    with SyncPostgrestClient(POSTGREST_URL) as db, TenantContext.scope("unexpected-ambient"):
        monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
        assert restore_fence.is_serving_allowed(db) is True

        # Account-owned profile lives under default 'oneness' tenant (1 row per user).
        db.table("user_profiles").upsert(
            [
                {
                    "user_id": OWNER,
                    "tenant_id": "oneness",
                    "preferred_language": "ta",
                    "spiritual_level": "seeker",
                },
                {
                    "user_id": OTHER_SEEKER,
                    "tenant_id": tenant_a,
                    "preferred_language": "hi",
                    "spiritual_level": "beginner",
                },
            ],
            on_conflict="user_id",
        ).execute()

        # Seed 505 consent receipts for (OWNER, tenant_a) so consent_receipts crosses 500-page boundary,
        # ending with an active granted receipt used by downstream tables.
        receipt_rows = [
            {
                "id": str(uuid4()),
                "user_id": OWNER,
                "tenant_id": tenant_a,
                "consent_version": "memory-v1",
                "granted": True,
                "source": "user_explicit",
            }
            for _ in range(505)
        ]
        inserted_receipts = _insert_batches(db, "memory_consent_receipts", receipt_rows)
        owner_receipt_a = inserted_receipts[-1]["id"]

        owner_receipt_b = (
            db.table("memory_consent_receipts")
            .insert(
                {
                    "id": str(uuid4()),
                    "user_id": OWNER,
                    "tenant_id": tenant_b,
                    "consent_version": "memory-v1",
                    "granted": True,
                    "source": "user_explicit",
                }
            )
            .execute()
            .data[0]["id"]
        )
        other_receipt_a = (
            db.table("memory_consent_receipts")
            .insert(
                {
                    "id": str(uuid4()),
                    "user_id": OTHER_SEEKER,
                    "tenant_id": tenant_a,
                    "consent_version": "memory-v1",
                    "granted": True,
                    "source": "user_explicit",
                }
            )
            .execute()
            .data[0]["id"]
        )

        # Seed 505 canonical_memories + 505 canonical_memory_events + 505 signals + 505 progress rows
        # in tenant_a for OWNER, plus decoy rows in tenant_b and for OTHER_SEEKER.
        mem_rows = [
            {
                "id": str(uuid4()),
                "user_id": OWNER,
                "tenant_id": tenant_a,
                "memory_type": "REFLECTION",
                "statement": f"Owner tenant-a memory {idx}",
                "extraction_method": "user_explicit",
                "status": "active",
            }
            for idx in range(505)
        ]
        _insert_batches(db, "canonical_memories", mem_rows)
        _insert_batches(
            db,
            "canonical_memories",
            [
                {
                    "id": str(uuid4()),
                    "user_id": OWNER,
                    "tenant_id": tenant_b,
                    "memory_type": "REFLECTION",
                    "statement": "Owner tenant-b memory decoy",
                    "extraction_method": "user_explicit",
                    "status": "active",
                },
                {
                    "id": str(uuid4()),
                    "user_id": OTHER_SEEKER,
                    "tenant_id": tenant_a,
                    "memory_type": "REFLECTION",
                    "statement": "Other seeker tenant-a memory decoy",
                    "extraction_method": "user_explicit",
                    "status": "active",
                },
            ],
        )

        event_rows = [
            {
                "id": str(uuid4()),
                "user_id": OWNER,
                "tenant_id": tenant_a,
                "memory_id": mem_rows[idx]["id"],
                "event_type": "CREATED",
                "actor": "user",
                "reason": f"event-{idx}",
            }
            for idx in range(505)
        ]
        _insert_batches(db, "canonical_memory_events", event_rows)
        _insert_batches(
            db,
            "canonical_memory_events",
            [
                {
                    "id": str(uuid4()),
                    "user_id": OWNER,
                    "tenant_id": tenant_b,
                    "event_type": "CREATED",
                    "actor": "user",
                    "reason": "decoy-tenant-b",
                },
                {
                    "id": str(uuid4()),
                    "user_id": OTHER_SEEKER,
                    "tenant_id": tenant_a,
                    "event_type": "CREATED",
                    "actor": "user",
                    "reason": "decoy-other-user",
                },
            ],
        )

        signal_rows = [
            {
                "id": str(uuid4()),
                "user_id": OWNER,
                "tenant_id": tenant_a,
                "concept_name": "stillness",
                "evidence_id": f"sig-ev-{idx}",
                "signal_type": "needs_example",
                "strategy_used": "explicit_feedback",
                "consent_receipt_id": owner_receipt_a,
            }
            for idx in range(505)
        ]
        _insert_batches(db, "seeker_comprehension_signals", signal_rows)
        _insert_batches(
            db,
            "seeker_comprehension_signals",
            [
                {
                    "id": str(uuid4()),
                    "user_id": OWNER,
                    "tenant_id": tenant_b,
                    "concept_name": "decoy-b",
                    "evidence_id": "decoy-sig-b",
                    "signal_type": "understood",
                    "strategy_used": "explicit_feedback",
                    "consent_receipt_id": owner_receipt_b,
                },
                {
                    "id": str(uuid4()),
                    "user_id": OTHER_SEEKER,
                    "tenant_id": tenant_a,
                    "concept_name": "decoy-other",
                    "evidence_id": "decoy-sig-other",
                    "signal_type": "understood",
                    "strategy_used": "explicit_feedback",
                    "consent_receipt_id": other_receipt_a,
                },
            ],
        )

        _ensure_revision(db, tenant_a, rev_a)
        _ensure_revision(db, tenant_b, rev_b)
        progress_rows = [
            {
                "tenant_id": tenant_a,
                "user_id": OWNER,
                "revision_id": rev_a,
                "evidence_id": f"lp-ev-{idx:04d}",
                "event_type": "completed",
                "consent_receipt_id": owner_receipt_a,
            }
            for idx in range(505)
        ]
        _insert_batches(db, "learning_path_progress", progress_rows)
        _insert_batches(
            db,
            "learning_path_progress",
            [
                {
                    "tenant_id": tenant_b,
                    "user_id": OWNER,
                    "revision_id": rev_b,
                    "evidence_id": "lp-decoy-tenant-b",
                    "event_type": "completed",
                    "consent_receipt_id": owner_receipt_b,
                },
                {
                    "tenant_id": tenant_a,
                    "user_id": OTHER_SEEKER,
                    "revision_id": rev_a,
                    "evidence_id": "lp-decoy-other-user",
                    "event_type": "completed",
                    "consent_receipt_id": other_receipt_a,
                },
            ],
        )

        app = _build_app(db)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
            resp = await http.get(
                "/api/memory/export",
                headers=_auth_headers(signing_key, OWNER, tenant_a),
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()

            # Account-scoped user_profiles visible across named tenant; content sections scoped by (tenant_a, OWNER).
            assert body["user_profile"]["user_id"] == OWNER
            assert body["user_profile"]["tenant_id"] == "oneness"
            assert body["user_profile"]["preferred_language"] == "ta"

            assert len(body["memories"]) == 505
            assert body["memories_total_count"] == 505
            assert body["memories_truncated"] is False
            assert all("decoy" not in row["statement"] for row in body["memories"])

            assert len(body["audit_events"]) == 505
            assert body["audit_events_total_count"] == 505
            assert body["audit_events_truncated"] is False
            assert all(row["tenant_id"] == tenant_a for row in body["audit_events"])

            assert len(body["consent_receipts"]) == 505
            assert body["consent_receipts_total_count"] == 505
            assert body["consent_receipts_truncated"] is False
            assert all(row["tenant_id"] == tenant_a for row in body["consent_receipts"])

            assert len(body["comprehension_signals"]) == 505
            assert body["comprehension_signals_total_count"] == 505
            assert body["comprehension_signals_complete"] is True
            assert all(
                not str(row.get("evidence_id", "")).startswith("decoy")
                for row in body["comprehension_signals"]
            )

            assert len(body["learning_path_progress"]) == 505
            assert body["learning_path_progress_total_count"] == 505
            assert body["learning_path_progress_complete"] is True
            assert all(
                not str(row.get("evidence_id", "")).startswith("lp-decoy")
                for row in body["learning_path_progress"]
            )
            assert body["section_counts_match"] is True
            assert body["export_complete"] is False

            # Honest truncation flag when per-section cap is hit on real DB rows.
            monkeypatch.setattr(canonical_memory, "_EXPORT_SECTION_ROW_CAP", 502)
            capped = await http.get(
                "/api/memory/export",
                headers=_auth_headers(signing_key, OWNER, tenant_a),
            )
            assert capped.status_code == 200, capped.text
            capped_body = capped.json()
            assert len(capped_body["memories"]) == 502
            assert capped_body["memories_total_count"] == 505
            assert capped_body["memories_truncated"] is True
            assert capped_body["export_complete"] is False


def test_real_db_learning_path_store_concurrent_pagination_and_drift():
    """Exercise LearningPathStore.export_progress_result directly against real Postgres under concurrent writes."""
    tenant = f"dsar-lp-race-{uuid4().hex[:8]}"
    rev_id = str(uuid4())

    with SyncPostgrestClient(POSTGREST_URL) as db:
        receipt_id = (
            db.table("memory_consent_receipts")
            .insert(
                {
                    "id": str(uuid4()),
                    "user_id": OWNER,
                    "tenant_id": tenant,
                    "consent_version": "memory-v1",
                    "granted": True,
                    "source": "user_explicit",
                }
            )
            .execute()
            .data[0]["id"]
        )
        _ensure_revision(db, tenant, rev_id)
        _insert_batches(
            db,
            "learning_path_progress",
            [
                {
                    "tenant_id": tenant,
                    "user_id": OWNER,
                    "revision_id": rev_id,
                    "evidence_id": f"lp-concurrent-{idx:04d}",
                    "event_type": "completed",
                    "consent_receipt_id": receipt_id,
                }
                for idx in range(505)
            ],
        )

        # Clean baseline keyset pagination across 505 real rows.
        clean = LearningPathStore(db).export_progress_result(tenant, OWNER)
        assert len(clean.rows) == 505
        assert clean.total_count == 505
        assert clean.complete is True

        # Concurrent writer inserts a real row into Postgres AFTER page 1 (500 rows) is read
        # and BEFORE page 2 + final count execute.
        page_1_done = threading.Event()
        writer_committed = threading.Event()

        class _SyncProxyTable:
            def __init__(self, inner_table, table_name: str):
                self._inner = inner_table
                self._table_name = table_name
                self._has_gt = False
                self._is_count = False

            def select(self, *args, **kwargs):
                self._is_count = kwargs.get("count") == "exact"
                self._inner = self._inner.select(*args, **kwargs)
                return self

            def gt(self, *args, **kwargs):
                self._has_gt = True
                self._inner = self._inner.gt(*args, **kwargs)
                return self

            def __getattr__(self, name: str):
                attr = getattr(self._inner, name)
                if not callable(attr):
                    return attr

                def wrapped(*args, **kwargs):
                    res = attr(*args, **kwargs)
                    if res is self._inner:
                        return self
                    return res

                return wrapped

            def execute(self):
                result = self._inner.execute()
                if (
                    self._table_name == "learning_path_progress"
                    and not self._is_count
                    and not self._has_gt
                ):
                    page_1_done.set()
                    assert writer_committed.wait(timeout=10)
                return result

        class _ProxyClient:
            def __init__(self, real_db):
                self._real_db = real_db

            def table(self, name: str):
                return _SyncProxyTable(self._real_db.table(name), name)

        writer_error: list[BaseException] = []

        def _concurrent_writer():
            try:
                assert page_1_done.wait(timeout=10)
                with SyncPostgrestClient(POSTGREST_URL) as writer_db:
                    writer_db.table("learning_path_progress").insert(
                        {
                            "tenant_id": tenant,
                            "user_id": OWNER,
                            "revision_id": rev_id,
                            "evidence_id": "lp-concurrent-late-insert",
                            "event_type": "completed",
                            "consent_receipt_id": receipt_id,
                        }
                    ).execute()
            except BaseException as exc:  # pragma: no cover
                writer_error.append(exc)
            finally:
                writer_committed.set()

        t = threading.Thread(target=_concurrent_writer, daemon=True)
        t.start()
        raced = LearningPathStore(_ProxyClient(db)).export_progress_result(tenant, OWNER)
        t.join(timeout=10)
        assert not writer_error
        assert raced.total_count == 505
        assert raced.complete is False


@pytest.mark.asyncio
async def test_real_db_export_erasure_receipt_scope_and_restore_fence_races(monkeypatch):
    """Verify real-DB mid-export erasure receipts, close/reopen fence transitions, and account deletion."""
    signing_key = uuid4().hex + uuid4().hex
    monkeypatch.setattr(settings, "jwt_secret", signing_key)
    monkeypatch.setattr(SupabaseAuthStrategy, "_check_admin_role", AsyncMock(return_value=False))

    tenant = f"dsar-race-{uuid4().hex[:8]}"
    other_tenant = f"dsar-other-{uuid4().hex[:8]}"

    with SyncPostgrestClient(POSTGREST_URL) as db:
        monkeypatch.setattr(telemetry_db, "_get_client", lambda: db)
        assert restore_fence.is_serving_allowed(db) is True

        app = _build_app(db)

        def _run_paused_export(user_id: str, req_tenant: str, on_paused):
            """Pause real export right before LearningPathStore reads, mutate real Postgres, then resume."""
            paused = threading.Event()
            resume = threading.Event()
            original_export_progress = LearningPathStore.export_progress_result

            def _pause_and_run_real(store, t_id, u_id):
                paused.set()
                if not resume.wait(timeout=15):
                    raise TimeoutError("test did not release paused export")
                return original_export_progress(store, t_id, u_id)

            async def _exec():
                monkeypatch.setattr(
                    LearningPathStore, "export_progress_result", _pause_and_run_real
                )
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as http:
                    task = asyncio.create_task(
                        http.get(
                            "/api/memory/export",
                            headers=_auth_headers(signing_key, user_id, req_tenant),
                        )
                    )
                    try:
                        assert await asyncio.to_thread(paused.wait, 10)
                        on_paused()
                    finally:
                        resume.set()
                    return await task

            return _exec()

        # 1. Unrelated user and unrelated tenant erasure receipts must NOT abort export.
        inserted_unrelated: list[str] = []

        def _insert_unrelated():
            for u_id, t_id in ((OTHER_SEEKER, "*"), (OTHER_SEEKER, tenant), (OWNER, other_tenant)):
                rid = str(uuid4())
                inserted_unrelated.append(rid)
                db.table("memory_deletion_receipts").insert(
                    {
                        "id": rid,
                        "user_id": u_id,
                        "tenant_id": t_id,
                        "deleted_at": datetime.now(UTC).isoformat(),
                        "store_counts": {},
                        "status": "completed",
                    }
                ).execute()

        ok_resp = await _run_paused_export(OWNER, tenant, _insert_unrelated)
        assert ok_resp.status_code == 200, ok_resp.text

        # 2. Tenant-scoped forget receipt for (OWNER, tenant) aborts with 503.
        def _insert_tenant_forget():
            db.table("memory_deletion_receipts").insert(
                {
                    "id": str(uuid4()),
                    "user_id": OWNER,
                    "tenant_id": tenant,
                    "deleted_at": datetime.now(UTC).isoformat(),
                    "store_counts": {},
                    "status": "completed",
                }
            ).execute()

        tenant_aborted = await _run_paused_export(OWNER, tenant, _insert_tenant_forget)
        assert tenant_aborted.status_code == 503, tenant_aborted.text

        # 3. Whole-account erasure receipt (OWNER, '*') aborts with 503.
        def _insert_account_erasure():
            db.table("memory_deletion_receipts").insert(
                {
                    "id": str(uuid4()),
                    "user_id": OWNER,
                    "tenant_id": "*",
                    "deleted_at": datetime.now(UTC).isoformat(),
                    "store_counts": {},
                    "status": "completed",
                }
            ).execute()

        account_aborted = await _run_paused_export(OWNER, tenant, _insert_account_erasure)
        assert account_aborted.status_code == 503, account_aborted.text

        # 4. Restore-fence close and reopen (clear -> fenced -> clear) mid-export aborts with 503.
        def _close_and_reopen_fence():
            watermark = datetime(2026, 12, 1, tzinfo=UTC)
            restore_fence.set_fence(db, snapshot_watermark=watermark, reason="mid-export test")
            for pending_id in restore_fence.pending_receipts(db):
                restore_fence.record_verified_replay(
                    db, pending_id, {"status": "completed", "failures": []}
                )
            restore_fence.clear_fence(db, ledger_high_water=datetime.now(UTC))

        fence_aborted = await _run_paused_export(OWNER, tenant, _close_and_reopen_fence)
        assert fence_aborted.status_code == 503, fence_aborted.text
        assert restore_fence.is_serving_allowed(db) is True

        # 5. Paused-export account deletion (profiles deleted in real Postgres) aborts with 503.
        def _delete_profile_during_export():
            db.table("profiles").delete().eq("id", DELETE_RACE_SEEKER).execute()

        try:
            profile_aborted = await _run_paused_export(
                DELETE_RACE_SEEKER, tenant, _delete_profile_during_export
            )
            assert profile_aborted.status_code == 503, profile_aborted.text
        finally:
            if not db.table("profiles").select("id").eq("id", DELETE_RACE_SEEKER).execute().data:
                db.table("profiles").insert({"id": DELETE_RACE_SEEKER}).execute()

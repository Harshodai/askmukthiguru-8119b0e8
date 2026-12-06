"""GDPR & DPDP erasure parity, pseudonymization, and export completeness tests (2026-12-05)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError

from app.api import compliance
from app.dependencies import get_container
from app.main import app, get_current_user_from_supabase
from services import first_person_seen_store as seen_store
from services.compliance_logger import _AUDIT_FILE_PREFIX, ComplianceLogger
from services.personalization import cascade_erasure

REPO_ROOT = Path(__file__).resolve().parents[2]
USER_ID = "00000000-0000-4000-8000-00000000e123"
OTHER_USER_ID = "00000000-0000-4000-8000-00000000e999"


@pytest.fixture(autouse=True)
def mirror_calls(monkeypatch):
    """Unit stub for the restore-mirror (fence) layer; NOT restore-protection proof.

    Why: these tests cover erasure parity. The mirror needs a real
    restore_receipt_mirror row + Redis ledger, and fails closed (restore_protection_pending)
    without them; that behaviour is covered by tests/test_restore_mirror_retry.py.
    """
    from services.personalization import restore_fence

    calls: list[tuple] = []
    monkeypatch.setattr(restore_fence, "retry_user_mirrors", lambda *_: None)
    monkeypatch.setattr(restore_fence, "mirror_receipt", lambda *a: calls.append(a))
    return calls


def test_compliance_logger_pseudonymize_user_preserves_counts_and_strips_raw_id(tmp_path):
    logger = ComplianceLogger(audit_dir=tmp_path)
    # Seed a legacy file directly because current writes intentionally strip
    # these fields before they reach disk.
    legacy_path = tmp_path / f"{_AUDIT_FILE_PREFIX}_{datetime.now(tz=UTC):%Y-%m-%d}.jsonl"
    legacy_records = [
        {
            "ts": "2026-12-05T00:00:00+00:00",
            "user_id": USER_ID,
            "action": "generate",
            "status": "ok",
            "response_preview": "private teaching response",
            "error": "private provider diagnostic",
        },
        {
            "ts": "2026-12-05T00:01:00+00:00",
            "user_id": OTHER_USER_ID,
            "action": "generate",
            "status": "ok",
            "response_preview": "other user's response",
            "error": "other user's diagnostic",
        },
        {
            "ts": "2026-12-05T00:02:00+00:00",
            "user_id": USER_ID,
            "action": "gdpr_deletion_request",
            "status": "completed",
        },
    ]
    legacy_path.write_text(
        "".join(json.dumps(record) + "\n" for record in legacy_records), encoding="utf-8"
    )

    updated = logger.pseudonymize_user(USER_ID)
    assert updated == 2

    # Raw user_id is no longer discoverable in audit exports
    assert logger.list_sessions_for_user(USER_ID) == []
    # Unrelated user records remain intact
    assert len(logger.list_sessions_for_user(OTHER_USER_ID)) == 1

    expected_pseudo = f"erased:{hashlib.sha256(USER_ID.encode('utf-8')).hexdigest()[:16]}"
    files = list(tmp_path.glob(f"{_AUDIT_FILE_PREFIX}_*.jsonl"))
    assert len(files) == 1
    rows = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines() if line]
    assert len(rows) == 3
    assert [r["action"] for r in rows] == ["generate", "generate", "gdpr_deletion_request"]
    assert rows[0]["user_id"] == expected_pseudo
    assert rows[1]["user_id"] == OTHER_USER_ID
    assert rows[2]["user_id"] == expected_pseudo
    assert "response_preview" not in rows[0]
    assert "error" not in rows[0]
    assert rows[1]["response_preview"] == "other user's response"
    assert rows[1]["error"] == "other user's diagnostic"


def test_compliance_logger_does_not_write_response_or_error_content(tmp_path):
    logger = ComplianceLogger(audit_dir=tmp_path)
    logger.log_interaction(
        tenant_id="tenant",
        user_id=USER_ID,
        session_id="session",
        action="generate",
        model="model",
        system_prompt="system prompt",
        user_prompt="private user prompt",
        response="private spiritual response",
        error="private provider error",
        status="error",
        tokens_in=12,
        tokens_out=3,
    )

    files = list(tmp_path.glob(f"{_AUDIT_FILE_PREFIX}_*.jsonl"))
    assert len(files) == 1
    raw = files[0].read_text(encoding="utf-8")
    record = json.loads(raw)
    assert "private spiritual response" not in raw
    assert "private provider error" not in raw
    assert "private user prompt" not in raw
    assert "response_preview" not in record
    assert "error" not in record
    assert record["tokens_in"] == 12
    assert record["tokens_out"] == 3
    assert record["status"] == "error"


def test_cascade_erasure_uses_scan_iter_whatsapp_seen_clips_and_second_brain():
    assert "whatsapp_account_links" in cascade_erasure.EXTENDED_USER_TABLES
    assert "whatsapp_account_links" in cascade_erasure.CASCADE_DELETION_ORDER
    order = cascade_erasure.CASCADE_DELETION_ORDER
    assert order.index("whatsapp_account_links") < order.index("user_profiles")
    assert order.index("whatsapp_account_links") < order.index("profiles")

    seen_store.record_seen_clip(
        user_id=USER_ID, tenant_id="oneness", clip_id="clip-1", video_id="vid-1"
    )
    seen_store.record_seen_clip(
        user_id=OTHER_USER_ID, tenant_id="oneness", clip_id="clip-other", video_id="vid-other"
    )

    class _ScanRedis:
        def __init__(self):
            self.deleted: list[tuple[str, ...]] = []
            self.scan_patterns: list[str] = []

        def scan_iter(self, match: str, count: int = 500):
            self.scan_patterns.append(match)
            return iter(
                [
                    f"ephemeral:oneness:{USER_ID}:turn1",
                    f"fp_seen:custom_t:{USER_ID}:clips",
                ]
            )

        def keys(self, _pattern: str):
            raise AssertionError("blocking KEYS must not be called when scan_iter is available")

        def delete(self, *keys: str):
            self.deleted.append(keys)
            return len(keys)

    class _KeysOnlyRedis:
        def __init__(self):
            self.deleted: list[tuple[str, ...]] = []

        def keys(self, _pattern: str):
            return [f"ephemeral:default:{USER_ID}:k1"]

        def delete(self, *keys: str):
            self.deleted.append(keys)
            return len(keys)

    supabase = MagicMock()
    table_q = supabase.table.return_value
    table_q.select.return_value = table_q
    table_q.eq.return_value = table_q
    table_q.in_.return_value = table_q
    table_q.delete.return_value = table_q
    table_q.execute.return_value = SimpleNamespace(data=[])

    second_brain = SimpleNamespace(crypto_shred=AsyncMock(return_value={"shredded": True}))
    scan_redis = _ScanRedis()

    receipt = asyncio.run(
        cascade_erasure.hard_cascade_account_erasure(
            user_id=USER_ID,
            supabase_client=supabase,
            redis_client=scan_redis,
            second_brain=second_brain,
        )
    )
    assert receipt.audit_verified is True
    assert receipt.vault_shredded is True
    assert receipt.failures == []
    second_brain.crypto_shred.assert_awaited_once_with(USER_ID)
    assert scan_redis.scan_patterns == [f"*{USER_ID}*"]
    flattened_deleted = {k for batch in scan_redis.deleted for k in batch}
    assert f"ephemeral:oneness:{USER_ID}:turn1" in flattened_deleted
    assert f"fp_seen:custom_t:{USER_ID}:clips" in flattened_deleted
    assert seen_store.get_seen_clips(user_id=USER_ID, tenant_id="oneness") == (set(), set())
    assert seen_store.get_seen_clips(user_id=OTHER_USER_ID, tenant_id="oneness") == (
        {"clip-other"},
        {"vid-other"},
    )
    seen_store.clear_seen_clips(OTHER_USER_ID, "oneness", None)

    keys_only = _KeysOnlyRedis()
    receipt2 = asyncio.run(
        cascade_erasure.hard_cascade_account_erasure(
            user_id=USER_ID,
            supabase_client=supabase,
            redis_client=keys_only,
        )
    )
    assert receipt2.audit_verified is True
    assert (f"ephemeral:default:{USER_ID}:k1",) in keys_only.deleted


def test_cascade_erasure_fails_closed_when_second_brain_shred_fails():
    supabase = MagicMock()
    q = supabase.table.return_value
    q.select.return_value = q
    q.eq.return_value = q
    q.in_.return_value = q
    q.delete.return_value = q
    q.execute.return_value = SimpleNamespace(data=[])

    broken_brain = SimpleNamespace(crypto_shred=AsyncMock(side_effect=RuntimeError("vault error")))
    receipt = asyncio.run(
        cascade_erasure.hard_cascade_account_erasure(
            user_id=USER_ID,
            supabase_client=supabase,
            second_brain=broken_brain,
        )
    )
    assert receipt.status == "partial_failure"
    assert receipt.audit_verified is False
    assert receipt.vault_shredded is False
    assert any(f.startswith("SecondBrain:") for f in receipt.failures)


def test_cascade_erasure_removes_only_owned_assistants_and_access_idempotently():
    """Account erasure removes the same assistant rows returned by DSAR export."""

    class _Query:
        def __init__(self, client, table):
            self.client = client
            self.table_name = table
            self.operation = "select"
            self.filters = []

        def select(self, *_args, **_kwargs):
            self.operation = "select"
            return self

        def delete(self):
            self.operation = "delete"
            return self

        def eq(self, column, value):
            self.filters.append((column, value))
            return self

        def in_(self, column, values):
            self.filters.append((column, set(values)))
            return self

        def execute(self):
            rows = self.client.rows.setdefault(self.table_name, [])

            def matches(row):
                return all(
                    row.get(column) in value if isinstance(value, set) else row.get(column) == value
                    for column, value in self.filters
                )

            if self.operation == "delete":
                deleted = [row for row in rows if matches(row)]
                self.client.rows[self.table_name] = [row for row in rows if not matches(row)]
                return SimpleNamespace(data=deleted)
            return SimpleNamespace(data=[row for row in rows if matches(row)])

    class _Supabase:
        def __init__(self):
            self.rows = {
                "assistant_access": [
                    {"user_id": USER_ID, "assistant_id": "granted"},
                    {"user_id": OTHER_USER_ID, "assistant_id": "other-grant"},
                ],
                "assistants": [
                    {"id": "owned", "created_by": USER_ID},
                    {"id": "other", "created_by": OTHER_USER_ID},
                    {"id": "curated", "created_by": None},
                ],
            }

        def table(self, name):
            return _Query(self, name)

    supabase = _Supabase()
    order = cascade_erasure.CASCADE_DELETION_ORDER
    assert order.index("assistant_access") < order.index("assistants")

    first = asyncio.run(
        cascade_erasure.hard_cascade_account_erasure(USER_ID, supabase_client=supabase)
    )
    second = asyncio.run(
        cascade_erasure.hard_cascade_account_erasure(USER_ID, supabase_client=supabase)
    )

    assert first.status == second.status == "completed"
    assert first.audit_verified and second.audit_verified
    assert first.tables_wiped["assistant_access"] == 1
    assert first.tables_wiped["assistants"] == 1
    assert second.tables_wiped["assistant_access"] == 0
    assert second.tables_wiped["assistants"] == 0
    assert supabase.rows["assistant_access"] == [
        {"user_id": OTHER_USER_ID, "assistant_id": "other-grant"}
    ]
    assert supabase.rows["assistants"] == [
        {"id": "other", "created_by": OTHER_USER_ID},
        {"id": "curated", "created_by": None},
    ]


def test_cascade_erasure_fails_closed_when_assistant_rows_cannot_be_verified():
    class _UnavailableTable:
        def select(self, *_args, **_kwargs):
            return self

        def delete(self):
            return self

        def eq(self, *_args):
            return self

        def execute(self):
            raise RuntimeError("permission denied")

    class _Supabase:
        def table(self, name):
            if name in cascade_erasure.REQUIRED_ERASURE_TABLES:
                return _UnavailableTable()
            query = MagicMock()
            query.select.return_value = query
            query.eq.return_value = query
            query.in_.return_value = query
            query.delete.return_value = query
            query.execute.return_value = SimpleNamespace(data=[])
            return query

    receipt = asyncio.run(
        cascade_erasure.hard_cascade_account_erasure(USER_ID, supabase_client=_Supabase())
    )
    assert receipt.status == "partial_failure"
    assert receipt.audit_verified is False
    assert any(item.startswith("Postgres:assistant_access:") for item in receipt.failures)
    assert any(item.startswith("Postgres:assistants:") for item in receipt.failures)
    assert any(item.startswith("VerificationError:assistant_access:") for item in receipt.failures)
    assert any(item.startswith("VerificationError:assistants:") for item in receipt.failures)


def test_admin_deletion_erases_signals_shreds_vault_mirrors_receipt_and_pseudonymizes(
    tmp_path, monkeypatch, mirror_calls
):
    audit_logger = ComplianceLogger(audit_dir=tmp_path)
    audit_logger.write_record(
        {
            "ts": "2026-12-05T00:00:00+00:00",
            "user_id": USER_ID,
            "action": "generate",
            "status": "ok",
        }
    )

    supabase = MagicMock()
    q = supabase.table.return_value
    q.select.return_value = q
    q.eq.return_value = q
    q.order.return_value = q
    q.range.return_value = q
    q.in_.return_value = q
    q.delete.return_value = q
    q.execute.return_value = SimpleNamespace(data=[])

    deleted_at = datetime(2026, 12, 5, 1, 0, tzinfo=UTC).isoformat()
    outbox = AsyncMock()
    outbox.write_deletion_receipt.return_value = {
        "id": "rec-admin-1",
        "deleted_at": deleted_at,
        "status": "completed",
    }

    second_brain = SimpleNamespace(crypto_shred=AsyncMock(return_value={"shredded": True}))
    memory_service = SimpleNamespace(purge_all_user_data=AsyncMock(return_value={"qdrant": 2}))

    erase_calls: list[tuple[str, str]] = []

    async def _fake_erase_signals(_container, uid: str, tid: str) -> None:
        erase_calls.append((uid, tid))

    monkeypatch.setattr("services.seeker.consent.erase_seeker_signals", _fake_erase_signals)

    container = SimpleNamespace(
        supabase=supabase,
        supabase_client=supabase,
        qdrant_client=None,
        neo4j_driver=None,
        redis_client=None,
        second_brain=second_brain,
        memory_outbox=outbox,
        memory_service=memory_service,
        compliance_logger=audit_logger,
    )
    monkeypatch.setattr(compliance, "get_container", lambda: container)

    req = MagicMock()
    req.query_params = {"tenant_id": "oneness"}
    req.headers = {}

    fn = getattr(compliance.request_data_deletion, "__wrapped__", compliance.request_data_deletion)
    out = asyncio.run(
        fn(request=req, user_id=USER_ID, _admin={"id": "admin", "is_superuser": True})
    )

    assert out["status"] == "deletion_completed"
    assert erase_calls == [(USER_ID, "oneness")]
    second_brain.crypto_shred.assert_awaited_once_with(USER_ID)
    outbox.write_deletion_receipt.assert_awaited_once()
    # Mirror ack is attempted exactly once, for the receipt the outbox returned.
    assert [c[-1] for c in mirror_calls] == ["rec-admin-1"]
    assert audit_logger.list_sessions_for_user(USER_ID) == []


def test_admin_deletion_failure_preserves_user_id_for_retry(tmp_path, monkeypatch):
    audit_logger = ComplianceLogger(audit_dir=tmp_path)
    supabase = MagicMock()
    q = supabase.table.return_value
    q.select.return_value = q
    q.eq.return_value = q
    q.order.return_value = q
    q.range.return_value = q
    q.delete.return_value = q
    q.execute.return_value = SimpleNamespace(data=[])

    container = SimpleNamespace(
        supabase=supabase,
        supabase_client=supabase,
        qdrant_client=None,
        neo4j_driver=None,
        redis_client=None,
        second_brain=None,
        memory_outbox=None,
        memory_service=SimpleNamespace(
            purge_all_user_data=AsyncMock(side_effect=RuntimeError("down"))
        ),
        compliance_logger=audit_logger,
    )
    monkeypatch.setattr(compliance, "get_container", lambda: container)

    req = MagicMock()
    req.query_params = {"tenant_id": "oneness"}
    req.headers = {}

    fn = getattr(compliance.request_data_deletion, "__wrapped__", compliance.request_data_deletion)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(fn(request=req, user_id=USER_ID, _admin={"id": "admin", "is_superuser": True}))
    assert exc.value.status_code == 502
    records = audit_logger.list_sessions_for_user(USER_ID)
    assert len(records) == 1
    assert records[0]["status"] == "purge_failed"


def test_delete_all_memory_erases_signals_learning_progress_and_seen_clips():
    class _SupabaseMissingOptional:
        def __init__(self, fail_code: str = "42P01"):
            self.fail_code = fail_code
            self.deleted_tables: list[str] = []

        def table(self, name: str):
            outer = self

            class _Q:
                def delete(self):
                    return self

                def select(self, *_args, **_kwargs):
                    return self

                def eq(self, *_args, **_kwargs):
                    return self

                def in_(self, column, _values):
                    assert column == "notebook_id"
                    return self

                def execute(self):
                    if name in {"seeker_comprehension_signals", "learning_path_progress"}:
                        if outer.fail_code:
                            raise APIError(
                                {
                                    "message": "missing table",
                                    "code": outer.fail_code,
                                    "hint": None,
                                    "details": None,
                                }
                            )
                    outer.deleted_tables.append(name)
                    return SimpleNamespace(data=[{"id": 1}])

            return _Q()

    class _SyncRedis:
        def __init__(self):
            self.deleted: list[tuple[str, ...]] = []

        def scan_iter(self, match: str):
            assert USER_ID in match
            return iter([f"fp_seen:oneness:{USER_ID}:clips", f"fp_seen:oneness:{USER_ID}:videos"])

        def delete(self, *keys: str):
            self.deleted.append(keys)
            return len(keys)

    seen_store.record_seen_clip(
        user_id=USER_ID, tenant_id="oneness", clip_id="clip-1", video_id="vid-1"
    )
    outbox = AsyncMock()
    outbox.delete_user_rows.return_value = 1
    outbox.write_deletion_receipt.return_value = {
        "id": "del-1",
        "deleted_at": datetime.now(UTC).isoformat(),
        "status": "completed",
    }
    qdrant = MagicMock()
    qdrant.get_collections.return_value = SimpleNamespace(collections=[])
    graph_driver = MagicMock()
    graph_driver.session.return_value.__enter__.return_value.run.return_value.single.return_value = {
        "deleted": 0
    }
    memory_service = SimpleNamespace(
        clear_ephemeral=AsyncMock(return_value=True),
        _get_qdrant_v2=lambda: qdrant,
        _get_neo4j=lambda: graph_driver,
    )
    canonical_index = SimpleNamespace(delete_all_user=AsyncMock(return_value=0))
    second_brain = SimpleNamespace(crypto_shred=AsyncMock(return_value={"shredded": True}))
    exact_cache = SimpleNamespace(invalidate_user=lambda _uid, *, all_tenants=False: 0)
    sync_redis = _SyncRedis()

    # 1. Tolerates missing 42P01 optional tables while still purging seen_clips
    db_missing = _SupabaseMissingOptional(fail_code="42P01")
    container = SimpleNamespace(
        supabase_client=db_missing,
        exact_cache=exact_cache,
        memory_outbox=outbox,
        memory_service=memory_service,
        second_brain=second_brain,
        compliance_logger=SimpleNamespace(pseudonymize_user=lambda _user_id: 0),
        redis_client=sync_redis,
        canonical_memory_integration=SimpleNamespace(
            memory_retriever=SimpleNamespace(_vector_index=canonical_index)
        ),
    )
    app.dependency_overrides[get_current_user_from_supabase] = lambda: {"id": USER_ID}
    app.dependency_overrides[get_container] = lambda: container
    try:
        resp = TestClient(app).delete("/api/memory/all")
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "completed", body
    assert body["failures"] == []
    assert body["deleted"]["seeker_comprehension_signals"] == 0
    assert body["deleted"]["learning_path_progress"] == 0
    assert body["deleted"]["seen_clips"] >= 2
    assert seen_store.get_seen_clips(user_id=USER_ID, tenant_id="oneness") == (set(), set())

    # 2. Fails closed on non-missing-table APIError (e.g., 500)
    db_error = _SupabaseMissingOptional(fail_code="500")
    container.supabase_client = db_error
    app.dependency_overrides[get_current_user_from_supabase] = lambda: {"id": USER_ID}
    app.dependency_overrides[get_container] = lambda: container
    try:
        resp_err = TestClient(app).delete("/api/memory/all")
    finally:
        app.dependency_overrides.clear()

    assert resp_err.status_code == 200
    body_err = resp_err.json()
    assert body_err["status"] == "partial_failure"
    assert any(f.startswith("seeker_comprehension_signals") for f in body_err["failures"])
    assert any(f.startswith("learning_path_progress") for f in body_err["failures"])


def test_edge_functions_erasure_and_export_parity_contracts():
    delete_index = (
        REPO_ROOT / "supabase" / "functions" / "delete-my-account" / "index.ts"
    ).read_text(encoding="utf-8")
    assert "deleteMyAccount" in delete_index
    delete_fn = (
        REPO_ROOT / "supabase" / "functions" / "delete-my-account" / "handler.ts"
    ).read_text(encoding="utf-8")
    for required_table in (
        "seeker_comprehension_signals",
        "learning_path_progress",
        "whatsapp_account_links",
        "user_healing_progress",
        "notes",
        "pending_extractions",
        "feedback_events",
        "canonical_memory_events",
        "canonical_memory_compaction_snapshots",
        "memory_audit_events",
        "memory_compaction_snapshots",
        "guru_core_memory",
        "guru_session_summaries",
        "study_notebook_items",
        "study_notebooks",
    ):
        assert required_table in delete_fn, f"{required_table} missing from delete-my-account"
    assert "deleteStudyNotebooks" in delete_fn
    assert ".in_('notebook_id'" in delete_fn or ".in('notebook_id'" in delete_fn
    # Ensure non-existent schema tables are NOT referenced in delete-my-account
    for nonexistent in (
        "user_sadhana",
        "daily_practices",
        "user_pre_practice_logs",
        "memory_entities",
    ):
        assert nonexistent not in delete_fn

    export_fn = (REPO_ROOT / "supabase" / "functions" / "export-my-data" / "handler.ts").read_text(
        encoding="utf-8"
    )
    for export_table in (
        "memory_consent_receipts",
        "seeker_comprehension_signals",
        "learning_path_progress",
        "study_notebooks",
        "study_notebook_items",
        "user_episodes",
        "user_profiles",
    ):
        assert export_table in export_fn, f"{export_table} missing from export-my-data"
    # Why: export is now paginated (readExportPages + count:"exact" + stable order + range),
    # so the old single-shot `.select("*").eq(...).order(` shape no longer exists.
    assert (
        '.from("user_profiles").select("*", { count: "exact" }).eq("user_id", userId).order('
        in export_fn
    )
    assert '"user_id"' in export_fn
    assert "CASCADE_LEDGER_TABLES" in delete_fn
    assert "auth.admin.deleteUser" in delete_fn


def test_cascade_erasure_deletes_chat_messages_via_conversations_and_ignores_pgrst205():
    deleted_calls: list[tuple[str, str, object]] = []

    class _TableQ:
        def __init__(self, table_name: str):
            self.table_name = table_name
            self.op = None
            self.col = None
            self.val = None

        def select(self, _cols: str):
            self.op = "select"
            return self

        def delete(self):
            self.op = "delete"
            return self

        def eq(self, col: str, val):
            self.col = col
            self.val = val
            return self

        def in_(self, col: str, vals):
            self.col = col
            self.val = vals
            return self

        def execute(self):
            if self.table_name == "conversations" and self.op == "select":
                return SimpleNamespace(data=[{"id": "conv-1"}, {"id": "conv-2"}])
            if self.table_name == "whatsapp_account_links" and self.op == "delete":
                raise APIError(
                    {
                        "code": "PGRST205",
                        "message": "Could not find the table 'public.whatsapp_account_links'",
                    }
                )
            if self.op == "delete":
                deleted_calls.append((self.table_name, str(self.col), self.val))
                return SimpleNamespace(data=[{"id": "row-1"}])
            return SimpleNamespace(data=[])

    supabase = SimpleNamespace(table=lambda name: _TableQ(name))
    receipt = asyncio.run(
        cascade_erasure.hard_cascade_account_erasure(user_id=USER_ID, supabase_client=supabase)
    )
    assert receipt.failures == []
    assert ("chat_messages", "conversation_id", ["conv-1", "conv-2"]) in deleted_calls
    assert all(not (tbl == "chat_messages" and col == "user_id") for tbl, col, _ in deleted_calls)
    assert receipt.tables_wiped.get("whatsapp_account_links") == 0


def test_cascade_erasure_post_audit_verifies_study_notebook_items_by_notebook_id():
    nb_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    class _RealSchemaTableQ:
        def __init__(self, table_name: str):
            self.table_name = table_name
            self.op = "select"
            self.cols = ""
            self.filter_col = None

        def select(self, cols: str):
            self.op = "select"
            self.cols = cols
            return self

        def delete(self):
            self.op = "delete"
            return self

        def eq(self, col: str, val):
            self.filter_col = col
            return self

        def in_(self, col: str, vals):
            self.filter_col = col
            return self

        def execute(self):
            if self.table_name == "study_notebook_items" and self.filter_col == "user_id":
                raise RuntimeError("column study_notebook_items.user_id does not exist (42703)")
            if self.table_name == "study_notebooks" and self.op == "select" and self.cols == "id":
                return SimpleNamespace(data=[{"id": nb_id}])
            return SimpleNamespace(data=[])

    supabase = SimpleNamespace(table=lambda name: _RealSchemaTableQ(name))
    receipt = asyncio.run(
        cascade_erasure.hard_cascade_account_erasure(user_id=USER_ID, supabase_client=supabase)
    )
    assert receipt.failures == []
    assert receipt.audit_verified is True
    assert receipt.status == "completed"

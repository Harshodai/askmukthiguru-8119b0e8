"""Account and memory erasure must include the local compliance audit files."""

import hashlib
import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api import memory
from app.dependencies import get_container
from app.main import app, get_current_user_from_supabase
from services.compliance_logger import _AUDIT_FILE_PREFIX, ComplianceLogger

USER_ID = "00000000-0000-0000-0000-00000000abcd"


@pytest.fixture
def complete_container(monkeypatch):
    from services.personalization import restore_fence

    monkeypatch.setattr(restore_fence, "retry_user_mirrors", lambda *_: None)
    monkeypatch.setattr(restore_fence, "mirror_receipt", lambda *_: None)
    supabase = MagicMock()
    supabase.table.return_value.delete.return_value.eq.return_value.select.return_value.execute.return_value.data = []
    supabase.table.return_value.select.return_value.eq.return_value.execute.return_value.data = []
    qdrant = MagicMock()
    qdrant.get_collections.return_value = SimpleNamespace(collections=[])
    graph = MagicMock()
    graph.session.return_value.__enter__.return_value.run.return_value.single.return_value = {
        "deleted": 0
    }
    outbox = SimpleNamespace(
        delete_user_rows=AsyncMock(return_value=0),
        write_deletion_receipt=AsyncMock(
            side_effect=lambda **kwargs: {
                **kwargs,
                "id": "receipt",
                "deleted_at": "2026-12-05T00:00:00+00:00",
            }
        ),
    )
    monkeypatch.setattr(memory, "_clear_user_seen_clips", AsyncMock(return_value=0))
    return SimpleNamespace(
        supabase_client=supabase,
        exact_cache=SimpleNamespace(invalidate_all=lambda: 0),
        memory_outbox=outbox,
        memory_service=SimpleNamespace(
            clear_ephemeral=AsyncMock(return_value=True),
            _get_qdrant_v2=lambda: qdrant,
            _get_neo4j=lambda: graph,
        ),
        canonical_memory_integration=SimpleNamespace(
            memory_retriever=SimpleNamespace(
                _vector_index=SimpleNamespace(delete_all_user=AsyncMock(return_value=0))
            )
        ),
        second_brain=SimpleNamespace(crypto_shred=AsyncMock(return_value={"deleted": 1})),
    )


@pytest.mark.asyncio
async def test_mirror_outage_keeps_confirmed_receipt_and_blocks_account(
    complete_container, monkeypatch
):
    from services.personalization import restore_fence

    complete_container.compliance_logger = SimpleNamespace(pseudonymize_user=lambda _: 0)

    def unavailable(*_):
        raise RuntimeError("redis unavailable")

    monkeypatch.setattr(restore_fence, "mirror_receipt", unavailable)
    result = await memory.erase_all_memory(user_id=USER_ID, container=complete_container)
    assert result["status"] == "restore_protection_pending"
    assert result["store_erasure"] == "confirmed"
    assert (
        complete_container.memory_outbox.write_deletion_receipt.await_args.kwargs["status"]
        == "completed"
    )
    with pytest.raises(HTTPException) as exc:
        await memory.purge_account_memory_endpoint(
            user={"id": USER_ID}, _tenant=None, container=complete_container
        )
    assert exc.value.status_code == 503
    assert exc.value.detail["status"] == "restore_protection_pending"


@pytest.mark.asyncio
async def test_pending_mirror_retry_blocks_a_second_purge(complete_container, monkeypatch):
    from services.personalization import restore_fence

    def unavailable(*_):
        raise RuntimeError("redis unavailable")

    monkeypatch.setattr(restore_fence, "retry_user_mirrors", unavailable)
    result = await memory.erase_all_memory(user_id=USER_ID, container=complete_container)
    assert result["status"] == "restore_protection_pending"
    assert result["store_erasure"] == "unverified"
    complete_container.memory_outbox.delete_user_rows.assert_not_awaited()


@pytest.mark.asyncio
async def test_audit_scrub_is_counted_in_receipt_and_runs_on_every_retry(complete_container):
    calls = []
    main_thread = threading.get_ident()

    def pseudonymize(user_id):
        calls.append((user_id, threading.get_ident()))
        return 2 if len(calls) == 1 else 0

    complete_container.compliance_logger = SimpleNamespace(pseudonymize_user=pseudonymize)
    first = await memory.erase_all_memory(user_id=USER_ID, container=complete_container)
    second = await memory.erase_all_memory(user_id=USER_ID, container=complete_container)

    assert first["status"] == second["status"] == "completed"
    assert first["deleted"]["compliance_audit_logs"] == 2
    assert second["deleted"]["compliance_audit_logs"] == 0
    assert [call[0] for call in calls] == [USER_ID, USER_ID]
    assert all(call[1] != main_thread for call in calls)
    receipts = complete_container.memory_outbox.write_deletion_receipt.await_args_list
    assert receipts[0].kwargs["store_counts"]["compliance_audit_logs"] == 2
    assert receipts[1].kwargs["store_counts"]["compliance_audit_logs"] == 0


@pytest.mark.parametrize("path", ["/api/memory/all", "/api/account/purge-memory"])
def test_both_erasure_http_routes_invoke_audit_scrub(complete_container, path):
    scrub = MagicMock(return_value=3)
    complete_container.compliance_logger = SimpleNamespace(pseudonymize_user=scrub)
    app.dependency_overrides[get_current_user_from_supabase] = lambda: {"id": USER_ID}
    app.dependency_overrides[get_container] = lambda: complete_container
    try:
        response = TestClient(app).delete(path)
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["deleted"]["compliance_audit_logs"] == 3
    assert response.json()["status"] == ("ok" if "account" in path else "completed")
    scrub.assert_called_once_with(USER_ID)


def test_account_erasure_http_route_scrubs_real_legacy_audit_file(
    complete_container, tmp_path: Path
):
    compliance_logger = ComplianceLogger(audit_dir=tmp_path)
    path = tmp_path / (f"{_AUDIT_FILE_PREFIX}_{datetime.now(tz=UTC):%Y-%m-%d}.jsonl")
    path.write_text(
        json.dumps(
            {
                "user_id": USER_ID,
                "action": "chat",
                "response_preview": "legacy private response",
                "nested": {"error": "legacy provider detail", "safe": "kept"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    complete_container.compliance_logger = compliance_logger
    app.dependency_overrides[get_current_user_from_supabase] = lambda: {"id": USER_ID}
    app.dependency_overrides[get_container] = lambda: complete_container
    try:
        response = TestClient(app).delete("/api/account/purge-memory")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ok"
    assert response.json()["deleted"]["compliance_audit_logs"] == 1
    [record] = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    expected_id = f"erased:{hashlib.sha256(USER_ID.encode()).hexdigest()[:16]}"
    assert record["user_id"] == expected_id
    assert "response_preview" not in record
    assert record["nested"] == {"safe": "kept"}


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_audit_scrub_failure_blocks_account_purge_without_exposing_exception(
    complete_container, caplog, missing
):
    if not missing:

        def fail(_user_id):
            raise OSError(f"sensitive audit file and identity {USER_ID}")

        complete_container.compliance_logger = SimpleNamespace(pseudonymize_user=fail)

    with pytest.raises(HTTPException) as exc:
        await memory.purge_account_memory_endpoint(
            user={"id": USER_ID}, _tenant=None, container=complete_container
        )

    assert exc.value.status_code == 503
    assert exc.value.detail["status"] == "partial_failure"
    assert any(item.startswith("compliance_audit_logs:") for item in exc.value.detail["failures"])
    assert USER_ID not in str(exc.value.detail)
    assert USER_ID not in caplog.text
    assert "sensitive audit file" not in caplog.text
    receipt = complete_container.memory_outbox.write_deletion_receipt.await_args.kwargs
    assert receipt["status"] == "partial_failure"
    assert receipt["store_counts"]["compliance_audit_logs"] == 0


@pytest.mark.asyncio
async def test_missing_persisted_receipt_prevents_completed_erasure(complete_container):
    complete_container.memory_outbox.write_deletion_receipt = AsyncMock(
        return_value={
            "user_id": USER_ID,
            "tenant_id": "*",
            "store_counts": {},
            "status": "completed",
        }
    )
    complete_container.compliance_logger = SimpleNamespace(pseudonymize_user=lambda _user_id: 0)

    result = await memory.erase_all_memory(user_id=USER_ID, container=complete_container)

    assert result["status"] == "partial_failure"
    assert result["receipt_id"] is None
    assert any(item.startswith("deletion_receipt:") for item in result["failures"])


@pytest.mark.asyncio
async def test_naive_persisted_receipt_timestamp_never_advances_restore_fence(
    complete_container, monkeypatch
):
    complete_container.compliance_logger = SimpleNamespace(pseudonymize_user=lambda _user_id: 0)
    complete_container.memory_outbox.write_deletion_receipt = AsyncMock(
        return_value={
            "id": "receipt-naive-time",
            "deleted_at": "2026-12-05T00:00:00",
            "status": "completed",
        }
    )
    ledger_calls = []
    monkeypatch.setattr(
        "services.personalization.restore_fence.record_ledger_high_water",
        lambda *args: ledger_calls.append(args),
    )

    result = await memory.erase_all_memory(user_id=USER_ID, container=complete_container)

    assert result["status"] == "partial_failure"
    assert result["receipt_id"] is None
    assert ledger_calls == []

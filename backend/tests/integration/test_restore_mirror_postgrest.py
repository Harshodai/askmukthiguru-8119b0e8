"""Disposable Postgres/PostgREST/Redis exercise for receipt mirror recovery."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime

import pytest
import redis
from postgrest import SyncPostgrestClient

from services.personalization import restore_fence

USER_ID = "81818181-1111-4111-8111-111111111111"
# conftest deliberately replaces this function for normal route tests. Capture
# the production implementation before that autouse fixture runs so this
# disposable integration drill exercises the real Redis write.
_REAL_RECORD_LEDGER_HIGH_WATER = restore_fence.record_ledger_high_water


@pytest.mark.skipif(
    os.getenv("RESTORE_MIRROR_DISPOSABLE") != "1",
    reason="Requires the private disposable PostgreSQL/PostgREST/Redis project",
)
def test_pending_mirror_survives_client_restart_and_retries_original_receipt(monkeypatch):
    receipt_id = str(uuid.uuid4())
    deleted_at = datetime(2026, 12, 5, 12, 30, tzinfo=UTC).isoformat()
    redis_url = os.environ["REDIS_URL"]
    redis_client = redis.Redis.from_url(redis_url, decode_responses=True)
    ledger_key = restore_fence._ledger_key()
    monkeypatch.setattr(restore_fence, "record_ledger_high_water", _REAL_RECORD_LEDGER_HIGH_WATER)
    restore_fence.record_ledger_high_water(redis_url, datetime.now(UTC))
    assert redis_client.get(ledger_key) is not None
    redis_client.delete(ledger_key)

    with SyncPostgrestClient("http://editorial-integration-rest:3000") as first_client:
        created = (
            first_client.table("memory_deletion_receipts")
            .insert(
                {
                    "id": receipt_id,
                    "user_id": USER_ID,
                    "tenant_id": "*",
                    "deleted_at": deleted_at,
                    "store_counts": {"synthetic": 1},
                    "status": "completed",
                }
            )
            .execute()
            .data
        )
        assert created and created[0]["id"] == receipt_id
        [initial_mirror] = (
            first_client.table(restore_fence.MIRROR_TABLE)
            .select("mirrored_at")
            .eq("receipt_id", receipt_id)
            .execute()
            .data
        )
        assert initial_mirror["mirrored_at"] is None

        def unavailable(_redis_url, _deleted_at):
            raise redis.exceptions.ConnectionError("synthetic Redis outage")

        with monkeypatch.context() as outage:
            outage.setattr(restore_fence, "record_ledger_high_water", unavailable)
            with pytest.raises(redis.exceptions.RedisError):
                restore_fence.mirror_receipt(first_client, redis_url, receipt_id)

    # A fresh API-side database client sees the retry state committed in the
    # same Postgres transaction as the deletion receipt.
    with SyncPostgrestClient("http://editorial-integration-rest:3000") as restarted_client:
        [pending] = (
            restarted_client.table(restore_fence.MIRROR_TABLE)
            .select("receipt_id,deleted_at,mirrored_at")
            .eq("receipt_id", receipt_id)
            .execute()
            .data
        )
        assert pending["mirrored_at"] is None
        assert pending["deleted_at"] == deleted_at

        try:
            restore_fence.retry_user_mirrors(restarted_client, redis_url, USER_ID)
            [mirrored] = (
                restarted_client.table(restore_fence.MIRROR_TABLE)
                .select("mirrored_at")
                .eq("receipt_id", receipt_id)
                .execute()
                .data
            )
            assert mirrored["mirrored_at"] is not None
            high_water = redis_client.get(ledger_key)
            assert high_water is not None, (
                f"missing {ledger_key}; keys={list(redis_client.scan_iter())}"
            )
            assert float(high_water) == datetime.fromisoformat(deleted_at).timestamp()
            # Idempotent retry does not add a receipt or change the high-water.
            before = float(redis_client.get(restore_fence._ledger_key()))
            restore_fence.retry_user_mirrors(restarted_client, redis_url, USER_ID)
            assert float(redis_client.get(restore_fence._ledger_key())) == before
            assert (
                len(
                    restarted_client.table("memory_deletion_receipts")
                    .select("id")
                    .eq("id", receipt_id)
                    .execute()
                    .data
                )
                == 1
            )
        finally:
            # Deletion guard proves the receipt cannot disappear before mirror
            # confirmation; after confirmation test cleanup can remove the pair.
            restarted_client.table("memory_deletion_receipts").delete().eq(
                "id", receipt_id
            ).execute()

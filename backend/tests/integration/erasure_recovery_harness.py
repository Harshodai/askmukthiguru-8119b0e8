"""Offline, fixture-only consumer for a persisted erasure receipt."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from postgrest.exceptions import APIError

from scripts.ops.restore_fence import _replay


def read_completed_receipt(db: Any, receipt_id: str, expected_user_id: str) -> dict[str, Any]:
    """Read a completed receipt from the restored fixture DB and enforce its scope."""
    try:
        normalized_id = str(uuid.UUID(receipt_id))
        normalized_user = str(uuid.UUID(expected_user_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise RuntimeError("Fixture receipt identifiers must be UUIDs") from exc

    rows = (
        db.table("memory_deletion_receipts")
        .select("id,user_id,tenant_id,status,store_counts")
        .eq("id", normalized_id)
        .limit(2)
        .execute()
        .data
        or []
    )
    if len(rows) != 1:
        raise RuntimeError("Recovery requires exactly one persisted receipt")
    receipt = rows[0]
    counts = receipt.get("store_counts")
    if (
        receipt.get("id") != normalized_id
        or receipt.get("user_id") != normalized_user
        or receipt.get("tenant_id") != "*"
        or receipt.get("status") != "completed"
        or not isinstance(counts, dict)
        or not counts
        or any(
            not isinstance(key, str)
            or not key
            or isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
            for key, value in counts.items()
        )
    ):
        raise RuntimeError("Persisted receipt does not satisfy the synthetic replay contract")
    return receipt


async def replay_completed_receipt(db: Any, receipt_id: str, container: Any) -> dict[str, Any]:
    """Use the imported completed receipt to call the established erasure core.

    This fixture helper is deliberately not a production endpoint. The caller
    must provide the synthetic identity expected by the fixture and an offline
    container connected only to the disposable restore Compose project.
    """
    read_completed_receipt(
        db,
        receipt_id,
        expected_user_id="81818181-3333-4333-8333-333333333333",
    )
    from services.personalization import restore_fence as fence

    if fence.pending_receipts(db) != [receipt_id] or await _replay(db, container) != 1:
        raise RuntimeError("The recovery command did not replay the isolated receipt")
    rows = (
        db.table(fence.MARKER_TABLE).select("verification").eq("receipt_id", receipt_id).execute()
    ).data
    if len(rows) != 1:
        raise RuntimeError("The recovery command did not record exactly one marker")
    return rows[0]["verification"]


async def replay_receipt_and_clear_fence(
    db: Any, receipt_id: str, container: Any
) -> dict[str, Any]:
    """Fixture-only fence proof: replay, record markers, then clear the fence.

    Real: the production fence module, the DB trigger and the shared erasure
    core. Fixture: the receipt ledger is the one receipt the controller copied.
    The caller must have applied migration 20261204100000 to the restore DB and
    called ``set_fence`` first; this asserts serving stays refused until the
    marker exists. Returns the erasure core's result for the caller's asserts.
    """
    from services.personalization import restore_fence as fence

    if fence.is_serving_allowed(db):
        raise RuntimeError("Restore DB must be fenced before replay")
    result = await replay_completed_receipt(db, receipt_id, container)
    high_water = datetime.now(UTC)
    for untrusted in ({}, {"receipt_inventory_sha256": "0" * 64}):
        try:
            db.table(fence.FENCE_TABLE).update(
                {"state": "clear", "ledger_high_water": high_water.isoformat(), **untrusted}
            ).eq("singleton", True).execute()
        except APIError as exc:
            if exc.code != "55000" or "receipt inventory differs" not in str(exc):
                raise
        else:
            raise AssertionError("Database cleared the fence without a matching receipt inventory")
    with_missing_receipt = fence.receipt_inventory_digest(
        {receipt_id, "99999999-9999-4999-8999-999999999999"}
    )
    try:
        fence.clear_fence(
            db, ledger_high_water=high_water, expected_receipt_digest=with_missing_receipt
        )
    except fence.RestoreFenceError as exc:
        if "differs from the preserved ledger" not in str(exc):
            raise
    else:
        raise AssertionError("Restore accepted an incomplete receipt inventory")
    fence.clear_fence(
        db,
        ledger_high_water=high_water,
        expected_receipt_digest=fence.receipt_inventory_digest({receipt_id}),
    )
    if not fence.is_serving_allowed(db):
        raise RuntimeError("Fence did not clear after verified replay")
    return result

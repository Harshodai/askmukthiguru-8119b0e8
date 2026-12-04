"""Offline, fixture-only consumer for a persisted erasure receipt."""

from __future__ import annotations

import uuid
from typing import Any

from app.api.memory import delete_all_memory_endpoint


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
    receipt = read_completed_receipt(
        db,
        receipt_id,
        expected_user_id="81818181-3333-4333-8333-333333333333",
    )
    result = await delete_all_memory_endpoint(
        user={"id": receipt["user_id"]},
        _tenant=None,
        container=container,
    )
    if result.get("status") != "completed" or result.get("failures") != []:
        raise RuntimeError("The shared erasure core did not complete receipt replay")
    return result

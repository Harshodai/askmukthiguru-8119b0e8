"""Disposable browser fixture that adds receipt setup to the real path router."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

from fastapi import Header, HTTPException
from learning_path_browser_api import app, db, fixture_secret

from app.dependencies import get_container_async


async def _fixture_container():
    # The restore fence must query the same disposable database as the route.
    return SimpleNamespace(supabase_client=db)


app.dependency_overrides[get_container_async] = _fixture_container


@app.post("/__test/consent/{user_id}")
def set_fixture_consent(
    user_id: UUID,
    granted: bool,
    x_learning_fixture_key: str | None = Header(default=None),
) -> dict[str, str | bool]:
    """Append a consent event for the synthetic Supabase user under test.

    Receipts are append-only: the consent trigger treats the newest row as the
    current state, so granting then revoking exercises the real "current
    receipt required" guarantee for learning progress rather than a mock.
    """
    if x_learning_fixture_key != fixture_secret:
        raise HTTPException(404, "Not found")
    # The user lives in local Supabase Auth, not in this disposable DB; the
    # receipt FK to auth.users needs a mirror row (fixture-only, keyed endpoint).
    db.rpc("fixture_mirror_auth_user", {"p_id": str(user_id)}).execute()
    receipt = {
        "user_id": str(user_id),
        "tenant_id": "fixture-a",
        "consent_version": "memory-v1",
        "granted": granted,
        "revoked_at": None if granted else datetime.now(UTC).isoformat(),
        "source": "user_explicit",
    }
    row = db.table("memory_consent_receipts").insert(receipt).execute().data[0]
    return {"granted": granted, "receipt_id": str(row["id"])}

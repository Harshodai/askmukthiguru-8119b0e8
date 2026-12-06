"""Seeker-live harness app plus the production account cancel-flow router.

Why: the Settings "Delete Account" dialog walks the real retention flow
(/api/account/cancel-intent, exit-survey, save-offer) before it reaches the Edge
delete. The seeker-live harness mounts only memory/chat routers, so those calls would
404 and the dialog could never reach "Permanently Delete". The router is production
code; it persists through Supabase with the caller's own JWT (RLS), like production.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import Header, HTTPException

from app import dependencies
from app.api import cancel_flow
from tests.integration.seeker_live_app import app

app.include_router(cancel_flow.router, prefix="/api")

_FIXTURE_KEY = "settings-deletion-fixture-only"


@app.post("/__test/mirror-auth-user/{user_id}")
def mirror_auth_user(user_id: UUID, x_fixture_key: str = Header("")) -> dict[str, str]:
    """Fixture only (keyed, disposable loopback DB): mirror a real Auth user id into the
    backend's disposable auth.users shell so receipt/consent FKs resolve."""
    if x_fixture_key != _FIXTURE_KEY:
        raise HTTPException(404, "Not found")
    dependencies._container.supabase_client.rpc(
        "fixture_mirror_auth_user", {"p_id": str(user_id)}
    ).execute()
    return {"mirrored": str(user_id)}

"""AAL2 admin discovery of the caller's active organization memberships."""

import asyncio
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response

from app import telemetry_db
from services.auth_service import require_admin

router = APIRouter(prefix="/api/organizations", tags=["organizations"])
_ALLOWED_PERMISSIONS = frozenset({"editorial.read", "editorial.write", "editorial.approve"})


@router.get("")
async def list_organizations(response: Response, user: dict = Depends(require_admin)) -> dict:
    # The actor comes from the authenticated dependency, never from request parameters.
    if not isinstance(user, dict) or user.get("aal") != "aal2" or user.get("is_anonymous"):
        raise HTTPException(status_code=403, detail="Authenticated AAL2 identity required")
    try:
        user_id = UUID(str(user.get("id", "")))
    except (TypeError, ValueError, AttributeError) as exc:
        raise HTTPException(status_code=403, detail="Authenticated identity required") from exc
    try:
        client = telemetry_db._get_client()
        if client is None:
            raise RuntimeError("Membership store unavailable")

        def lookup():
            return client.rpc("list_user_organizations", {"p_user_id": str(user_id)}).execute().data

        rows = await asyncio.to_thread(lookup)
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise ValueError("Invalid membership response")
        organizations = rows[0].get("organizations")
        if not isinstance(organizations, list) or len(organizations) > 500:
            raise ValueError("Invalid membership response")
        result = []
        for item in organizations:
            if not isinstance(item, dict):
                raise ValueError("Invalid membership response")
            org_id = UUID(str(item.get("id", "")))
            name, permissions = item.get("name"), item.get("permissions")
            if (
                not isinstance(name, str)
                or not name.strip()
                or not isinstance(permissions, list)
                or any(not isinstance(p, str) or p not in _ALLOWED_PERMISSIONS for p in permissions)
            ):
                raise ValueError("Invalid membership response")
            result.append({"id": str(org_id), "name": name, "permissions": permissions})
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Organization discovery unavailable") from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {"organizations": result}

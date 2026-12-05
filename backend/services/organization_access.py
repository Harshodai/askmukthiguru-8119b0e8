"""Service-only authorization boundary for explicitly selected organizations.

This foundation is not wired to any route. Call the dependency only through
FastAPI so identity is supplied by the authenticated AAL2 dependency, not by
request data. TenantContext and personal learner scopes are not changed here.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from fastapi import Depends, Header, HTTPException

from app import telemetry_db
from services.auth_service import require_aal2

Permission = Literal["editorial.read", "editorial.write", "editorial.approve"]
_PERMISSIONS = frozenset({"editorial.read", "editorial.write", "editorial.approve"})


@dataclass(frozen=True)
class OrganizationAccess:
    organization_id: UUID
    tenant_id: str
    user_id: UUID
    permission: Permission


def require_organization_permission(permission: Permission) -> Callable:
    """Create an AAL2-protected FastAPI dependency for a specific permission."""
    if permission not in _PERMISSIONS:
        raise ValueError("Unknown organization permission")

    async def dependency(
        user: dict = Depends(require_aal2),
        organization_id: UUID = Header(alias="X-Organization-ID"),
    ) -> OrganizationAccess:
        # Defend direct invocation as well as the FastAPI dependency chain.
        if not isinstance(user, dict) or user.get("aal") != "aal2" or user.get("is_anonymous"):
            raise HTTPException(status_code=403, detail="Authenticated AAL2 identity required")
        try:
            user_id = UUID(str(user.get("id", "")))
            selected = UUID(str(organization_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise HTTPException(status_code=403, detail="Organization access denied") from exc
        try:
            client = telemetry_db._get_client()
            if client is None:
                raise RuntimeError("Membership store unavailable")

            def lookup():
                return (
                    client.rpc(
                        "resolve_organization_access",
                        {"p_organization_id": str(selected), "p_user_id": str(user_id)},
                    )
                    .execute()
                    .data
                )

            rows = await asyncio.to_thread(lookup)
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Organization access unavailable") from exc
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise HTTPException(status_code=403, detail="Organization access denied")
        row = rows[0]
        tenant = row.get("tenant_id")
        permissions = row.get("permissions")
        if (
            not isinstance(tenant, str)
            or not tenant.strip()
            or tenant != f"org_{selected}"
            or not isinstance(permissions, list)
            or any(not isinstance(item, str) or item not in _PERMISSIONS for item in permissions)
            or permission not in permissions
        ):
            raise HTTPException(status_code=403, detail="Organization access denied")
        return OrganizationAccess(selected, tenant, user_id, permission)

    return dependency

"""
Push notification API routes (Task 7 — mobile app launch).

- POST /push/register  : register/upsert a device token (auth optional; user_id derived from auth only).
- POST /push/send       : admin-only broadcast / targeted push.
"""

from typing import Optional

from fastapi import APIRouter, Depends, Request

from app.config import settings
from app.core.limiter import limiter
from app.dependencies import get_container
from schemas.push import (
    PushRegisterRequest,
    PushRegisterResponse,
    PushSendRequest,
    PushSendResponse,
    PushUnregisterRequest,
    PushUnregisterResponse,
)
from services.auth_service import get_current_user_from_supabase, require_aal2, require_admin

router = APIRouter(prefix="/push", tags=["Push"])


async def _require_admin(user: dict = Depends(require_aal2)) -> dict:
    """Enforce AAL2 + superuser + ADMIN_USER_IDS (never accept HTTP service_role)."""
    return await require_admin(user)


@router.post("/register", response_model=PushRegisterResponse)
@limiter.limit(settings.push_register_rate_limit)
async def register_device(
    request: Request,
    payload: PushRegisterRequest,
    user: Optional[dict] = Depends(get_current_user_from_supabase),
):
    """Register or refresh a device token. Anonymous devices allowed (no user_id)."""
    # Derive user_id exclusively from the authenticated session — never trust payload.user_id.
    user_id = user.get("id") if user and not user.get("is_anonymous") else None
    service = get_container().push_service
    device_id = await service.register_device(
        platform=payload.platform,
        token=payload.token,
        user_id=user_id,
    )
    return PushRegisterResponse(ok=True, device_id=device_id)


@router.delete("/unregister", response_model=PushUnregisterResponse)
@limiter.limit(settings.push_register_rate_limit)
async def unregister_device(
    request: Request,
    payload: PushUnregisterRequest,
    user: Optional[dict] = Depends(get_current_user_from_supabase),
):
    """Deactivate a device token — logout / notifications-off (audit OH-P1-02).

    Scoped to the caller's own user_id when authenticated, so no one can
    deactivate another user's device by guessing/replaying a token.
    """
    user_id = user.get("id") if user and not user.get("is_anonymous") else None
    service = get_container().push_service
    ok = await service.unregister_device(token=payload.token, user_id=user_id)
    return PushUnregisterResponse(ok=ok)


@router.post("/send", response_model=PushSendResponse)
@limiter.limit(settings.push_send_rate_limit)
async def send_push(
    request: Request,
    payload: PushSendRequest,
    user: dict = Depends(_require_admin),
):
    """Admin-only: send a push to a user (or broadcast if user_id is None)."""
    service = get_container().push_service
    result = await service.send(
        user_id=payload.user_id,
        title=payload.title,
        body=payload.body,
        deep_link=payload.deep_link,
        data=payload.data,
    )
    return PushSendResponse(
        ok=bool(result.get("ok", True)),
        sent=int(result.get("sent", 0)),
        failed=int(result.get("failed", 0)),
        errors=list(result.get("errors", []) or []),
    )

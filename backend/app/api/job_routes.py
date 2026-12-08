from __future__ import annotations

import logging
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from app.config import settings
from app.dependencies import ServiceContainer, get_container_async
from app.sanitization import sanitize_log_input
from services.auth_service import get_optional_user, require_scoped_identity, resolve_anon_identity
from services.tenant_context import get_tenant_id_from_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/jobs", tags=["Jobs"])


def _owns_job(job: dict, user: dict) -> bool:
    owner = str(job.get("user_id") or "")
    uid = str(user.get("id") or "")
    tenant = job.get("tenant_id")
    return bool(owner) and owner == uid and tenant == get_tenant_id_from_user(user)


@router.get("/{job_id}")
async def get_job(
    job_id: str,
    request: Request,
    container: ServiceContainer = Depends(get_container_async),
    user: dict = Depends(get_optional_user),
):
    """Poll job status and result. Only the job owner may read."""
    if not container.job_queue:
        raise HTTPException(status_code=503, detail="Job tracking is not available.")
    session_id: Optional[str] = request.headers.get("X-Session-Id")
    user = resolve_anon_identity(user, session_id)
    require_scoped_identity(user)
    job = await container.job_queue.get_job(job_id)
    if job is None or not _owns_job(job, user):
        # Return 404 on mismatch to avoid confirming existence.
        raise HTTPException(status_code=404, detail="Job not found or expired")
    if job.get("status") == "completed" and isinstance(job.get("result"), dict):
        from services.chat_evidence import queued_evidence_current

        if not await queued_evidence_current(job["result"], user):
            raise HTTPException(
                status_code=409, detail="The teaching evidence is no longer available."
            )
    job = dict(job)
    job.pop("tenant_id", None)
    if job.get("error"):
        from app.sanitization import sanitize_client_error

        job["error"] = sanitize_client_error(job["error"])
    if settings.log_turn_trace_enabled and job.get("status") == "completed":
        _log_result_fetched(job_id, job)
    return job


def _log_result_fetched(job_id: str, job: dict) -> None:
    """Server-visible part of poll quantization: result published -> this poll saw it.

    Ids and durations only (no user id). The client stops polling once it sees
    ``completed``, so this is about one line per question.
    """
    try:
        now = time.time()
        completed_at = job.get("completed_at")
        created_at = job.get("created_at")
        logger.info(
            "JOB_RESULT_FETCHED job_id=%s fetch_lag_ms=%d since_created_ms=%d",
            sanitize_log_input(job_id),
            round(max(0.0, now - float(completed_at)) * 1000) if completed_at else -1,
            round(max(0.0, now - float(created_at)) * 1000) if created_at else -1,
        )
    except (TypeError, ValueError, OverflowError):
        return


@router.delete("/{job_id}")
async def cancel_job(
    job_id: str,
    request: Request,
    container: ServiceContainer = Depends(get_container_async),
    user: dict = Depends(get_optional_user),
):
    """Cancel a queued job. Only the job owner may cancel."""
    if not container.job_queue:
        raise HTTPException(status_code=503, detail="Job tracking is not available.")
    session_id: Optional[str] = request.headers.get("X-Session-Id")
    user = resolve_anon_identity(user, session_id)
    require_scoped_identity(user)
    job = await container.job_queue.get_job(job_id)
    if job is None or not _owns_job(job, user):
        raise HTTPException(status_code=404, detail="Job not found or already processing")
    cancelled = await container.job_queue.cancel_job(job_id)
    if not cancelled:
        raise HTTPException(status_code=404, detail="Job not found or already processing")
    # A cancelled chat job never reaches the worker, so its anonymous-quota
    # reservation (made at the endpoint gate) must be returned here.
    request_data = await container.job_queue.get_request_data(job_id)
    reservation_id = request_data.get("quota_reservation_id")
    if reservation_id:
        try:
            await container.anon_quota_service.release(request_data.get("user", {}), reservation_id)
        except Exception as exc:
            logger.warning(f"anon quota release on job cancel failed (non-fatal): {exc}")
    return {"status": "cancelled", "job_id": job_id}

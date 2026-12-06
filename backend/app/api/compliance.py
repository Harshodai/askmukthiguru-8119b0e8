"""
Unit 24 — Compliance & EU AI Act Provenance Router

Provides endpoints for EU AI Act Article 50 transparency obligations, W3C PROV-O
provenance querying, and GDPR audit log operations.

Endpoints:
  GET /api/compliance/eu-ai-act/status            — Article 50 compliance & watermarking overview
  GET /api/compliance/provenance/search           — Search provenance records (origin, model, dates)
  GET /api/compliance/provenance/manifest/{id}    — Retrieve W3C PROV-O JSON-LD manifest by artifact ID
  GET /api/compliance/audit/sessions/{user_id}   — List audit sessions for GDPR requests
  GET /api/compliance/audit/stats                — Aggregate stats (record count, date range)
  DELETE /api/compliance/audit/sessions/{user_id} — Mark data deletion request (GDPR Art. 17)
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import inspect
import logging
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.config import settings
from app.core.limiter import limiter
from app.dependencies import ServiceContainer, get_container
from app.sanitization import sanitize_log_input
from app.schemas.compliance_provenance import (
    ArtifactModality,
    ComplianceStandard,
    EUComplianceRiskTier,
    OriginType,
    WatermarkType,
)
from services.auth_service import require_aal2
from services.personalization.restore_fence import STORE_ERRORS
from services.provenance_ontology_service import get_provenance_ontology_service
from services.tenant_context import TenantContext, set_tenant_from_request

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/compliance", tags=["compliance"])


async def _get_container_safely() -> Optional[ServiceContainer]:
    """Safely resolve container if available, returning None during unit testing.

    Async per L-DOCKER-18: sync Depends callables run in the AnyIO threadpool.
    """
    try:
        from app.dependencies import get_container

        return get_container()
    except Exception:
        return None


async def _require_admin(user: dict = Depends(require_aal2)) -> dict:
    """Gate: only superusers can access compliance endpoints."""
    if not user.get("is_superuser"):
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


@router.get("/eu-ai-act/status")
async def get_eu_ai_act_status(
    container: Optional[ServiceContainer] = Depends(_get_container_safely),
    _admin: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """
    Return system-wide EU AI Act (Regulation (EU) 2024/1689) Article 50 Transparency status,
    including watermarking engines, supported modalities, risk tiers, and lineage statistics.
    """
    prov_service = get_provenance_ontology_service(
        neo4j_driver=getattr(container, "neo4j_driver", None)
    )
    stats = prov_service.get_eu_compliance_stats()

    return {
        "status": "compliant",
        "standard": ComplianceStandard.EU_AI_ACT_ARTICLE_50.value,
        "system_name": "AskMukthiGuru AI System",
        "regulation": "Regulation (EU) 2024/1689 (EU AI Act)",
        "classification": "General-Purpose AI & Interactive Assistant under Article 50 Transparency Obligations",
        "article_50_transparency_enabled": True,
        "watermarking_engine": "active",
        "watermarking_methods": [
            WatermarkType.ZERO_WIDTH_TEXT.value,
            WatermarkType.AUDIO_TAG.value,
            WatermarkType.HTTP_HEADER.value,
        ],
        "article_50_compliance": {
            "ai_interaction_disclosure": True,
            "synthetic_content_marking": True,
            "emotion_recognition_categorization": False,
            "deepfake_synthetic_audio_disclosure": True,
        },
        "supported_risk_tiers": [m.value for m in EUComplianceRiskTier],
        "supported_origin_types": [m.value for m in OriginType],
        "supported_modalities": [m.value for m in ArtifactModality],
        "provenance_schema_version": "1.0",
        "stats": stats,
        "legal_basis": getattr(settings, "compliance_legal_basis", "consent"),
        "retention_policy_days": getattr(settings, "compliance_retention_days", 365),
        "disclaimer_disclosure": (
            "AskMukthiGuru AI interactions provide synthetic guidance grounded in authentic "
            "teachings with tamper-evident provenance and W3C PROV-O lineage."
        ),
        "timestamp": _dt.datetime.now(_dt.UTC).isoformat(),
    }


@router.get("/provenance/search")
async def search_provenance(
    content_id: Optional[str] = Query(None, description="Filter by content / artifact ID"),
    origin_type: Optional[str] = Query(
        None, description="Filter by origin type (e.g. ai_generated, ai_assisted)"
    ),
    model: Optional[str] = Query(
        None, description="Filter by model name (e.g. bulbul:v3, meta-llama/llama-3.1-8b-instruct)"
    ),
    start_date: Optional[str] = Query(None, description="Start date filter (ISO format)"),
    end_date: Optional[str] = Query(None, description="End date filter (ISO format)"),
    limit: int = Query(50, ge=1, le=200, description="Max records to return"),
    container: Optional[ServiceContainer] = Depends(_get_container_safely),
    _admin: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """
    Search and verify provenance records for EU AI Act Article 50 compliance.
    """
    prov_service = get_provenance_ontology_service(
        neo4j_driver=getattr(container, "neo4j_driver", None)
    )
    records = prov_service.search_provenance(
        origin_type=origin_type,
        model_name=model,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
    )

    if content_id:
        matching = [r for r in records if r.get("artifact_id") == content_id]
        if matching:
            # Why: a content_id search asks for that artifact's provenance, which is
            # the W3C PROV-O JSON-LD manifest (what the no-match branch below and
            # /provenance/manifest/{id} already return), not the flat search-summary
            # row. The summary only served to apply the origin/model/date filters.
            manifests = [prov_service.get_provenance_manifest(r["artifact_id"]) for r in matching]
            records = [m for m in manifests if m]
        else:
            direct_ld = prov_service.get_provenance_manifest(content_id)
            records = [direct_ld] if direct_ld else []

    return {
        "query": {
            "content_id": content_id,
            "origin_type": origin_type,
            "model": model,
            "start_date": start_date,
            "end_date": end_date,
            "limit": limit,
        },
        "count": len(records),
        "results": records,
        "timestamp": _dt.datetime.now(_dt.UTC).isoformat(),
    }


@router.get("/provenance/manifest/{artifact_id:path}")
async def get_provenance_manifest(
    artifact_id: str,
    container: Optional[ServiceContainer] = Depends(_get_container_safely),
    _admin: dict = Depends(_require_admin),
) -> dict[str, Any]:
    """
    Retrieve W3C PROV-O JSON-LD manifest for a specific artifact identifier.
    """
    prov_service = get_provenance_ontology_service(
        neo4j_driver=getattr(container, "neo4j_driver", None)
    )
    manifest_ld = prov_service.get_provenance_manifest(artifact_id)

    if not manifest_ld:
        raise HTTPException(
            status_code=404,
            detail=f"Provenance manifest for artifact '{artifact_id}' not found.",
        )

    return manifest_ld


@router.get("/audit/sessions/{user_id}")
async def get_audit_sessions(
    user_id: str,
    days: int = 30,
    _admin: dict = Depends(_require_admin),
):
    """Return all audit records for a specific user (GDPR Art. 17 data export).

    Prompts are returned as SHA-256 hashes only — no plaintext is exposed.
    """
    container = get_container()
    records = await asyncio.to_thread(
        container.compliance_logger.list_sessions_for_user, user_id, days=days
    )
    return {
        "user_id": user_id,
        "days_queried": days,
        "record_count": len(records),
        "records": records,
    }


@router.get("/audit/stats")
async def get_audit_stats(
    _admin: dict = Depends(require_aal2),
    _superuser: dict = Depends(_require_admin),
):
    """Return high-level stats from audit logs (record count per day)."""
    import os
    from pathlib import Path

    from services.compliance_logger import _AUDIT_FILE_PREFIX, _DEFAULT_AUDIT_DIR

    audit_dir = Path(os.environ.get("COMPLIANCE_AUDIT_DIR", str(_DEFAULT_AUDIT_DIR)))
    stats = []
    if audit_dir.exists():
        for path in sorted(audit_dir.glob(f"{_AUDIT_FILE_PREFIX}_*.jsonl")):
            try:
                line_count = sum(1 for _ in path.open("r", encoding="utf-8"))
                stats.append(
                    {"date": path.stem.replace(f"{_AUDIT_FILE_PREFIX}_", ""), "records": line_count}
                )
            except OSError:
                continue
    return {"files": stats, "total_files": len(stats)}


async def _recent_failed_tenants(container: Any, user_id: str) -> set[str]:
    """Tenants recorded as failed by this user's most recent deletion attempt.

    A partially failed purge can delete some tenant's rows while another tenant
    still has rows. A retry that explicitly names the failed tenant must be
    allowed even though the lookup now sees only the surviving tenant.
    """
    logger_obj = getattr(container, "compliance_logger", None)
    lookup = getattr(logger_obj, "list_recent_failed_tenants_for_user", None)
    if not callable(lookup):
        return set()
    try:
        tenants = await asyncio.to_thread(lookup, user_id)
    except STORE_ERRORS:
        return set()
    if not isinstance(tenants, (set, list, tuple)):
        return set()
    return {tenant.strip() for tenant in tenants if isinstance(tenant, str) and tenant.strip()}


async def _resolve_target_tenant(
    container: Any, user_id: str, request: Request, admin: dict
) -> list[str]:
    """Resolve the tenant for a target user under admin deletion."""
    from collections.abc import Mapping

    override: str | None = None
    qp = getattr(request, "query_params", None)
    if isinstance(qp, Mapping):
        val = qp.get("tenant_id")
        if isinstance(val, str) and val.strip():
            override = val.strip()
    if not override:
        hdrs = getattr(request, "headers", None)
        if isinstance(hdrs, Mapping):
            val = hdrs.get("x-target-tenant")
            if isinstance(val, str) and val.strip():
                override = val.strip()

    client = getattr(container, "supabase", None) or getattr(
        getattr(container, "memory_service", None), "_supabase", None
    )
    last_exc_name: str | None = None
    found_tenants: set[str] = set()
    if client:
        # Stable pagination needs a unique ordering key per table:
        # canonical_memories/guru_memories have surrogate ``id``; user_profiles is
        # keyed by ``user_id`` (already fixed by the filter).
        order_key = {
            "canonical_memories": "id",
            "guru_memories": "id",
            "user_profiles": "user_id",
        }
        for table in ("canonical_memories", "guru_memories", "user_profiles"):
            try:

                def _fetch(t=table):
                    q = (
                        client.table(t)
                        .select("tenant_id")
                        .eq("user_id", user_id)
                        .order(order_key[t])
                    )
                    all_rows = []
                    offset = 0
                    page_size = 1000
                    while True:
                        res = q.range(offset, offset + page_size - 1).execute()
                        batch = getattr(res, "data", None) or []
                        all_rows.extend(batch)
                        if len(batch) < page_size:
                            break
                        offset += page_size
                    return all_rows

                res = await asyncio.to_thread(_fetch)
                data = res if isinstance(res, list) else getattr(res, "data", None)
                if data and isinstance(data, list):
                    for row in data:
                        if isinstance(row, dict) and row.get("tenant_id"):
                            tid = str(row["tenant_id"]).strip()
                            if tid:
                                found_tenants.add(tid)
            except STORE_ERRORS as exc:
                last_exc_name = type(exc).__name__
                logger.warning("Tenant lookup failed on %s (error=%s)", table, last_exc_name)

    if last_exc_name:
        # Any failed table makes the lookup incomplete: never act on partial tenants,
        # and never accept an admin override on top of an incomplete lookup.
        logger.error("Tenant lookup incomplete for user (error=%s)", last_exc_name)
        raise HTTPException(
            status_code=503,
            detail=f"Target tenant could not be resolved (tenant_lookup_failed:{last_exc_name})",
        )

    recent_failed = await _recent_failed_tenants(container, user_id)
    candidate_tenants = found_tenants | recent_failed

    if candidate_tenants:
        sorted_candidates = sorted(candidate_tenants)
        candidates_repr = ", ".join(sorted_candidates)
        if override:
            if override not in candidate_tenants:
                logger.error(
                    "Tenant override mismatch for user %s: requested %s, found %s",
                    sanitize_log_input(user_id),
                    sanitize_log_input(override),
                    sanitize_log_input(candidates_repr),
                )
                raise HTTPException(
                    status_code=409,
                    detail=f"Tenant override mismatch: user belongs to '{candidates_repr}', but '{override}' was requested.",
                )
            if override not in found_tenants and override in recent_failed:
                logger.info(
                    "Allowing retry of previously failed tenant override for user %s",
                    sanitize_log_input(user_id),
                )
            return [override]
        return sorted_candidates

    if override and client:
        # Lookup succeeded on every table and found no rows: admin override accepted.
        return [override]

    logger.error("Failed to resolve target tenant for user (reason=tenant_not_found)")
    raise HTTPException(
        status_code=503, detail="Target tenant could not be resolved (tenant_not_found)"
    )


@router.delete("/audit/sessions/{user_id}")
@limiter.limit(settings.registration_rate_limit)
async def request_data_deletion(
    request: Request,
    user_id: str,
    _admin: dict = Depends(_require_admin),
    _tenant: None = Depends(set_tenant_from_request),
):
    """Record a GDPR Art. 17 deletion request and run the purge (outside audit MULTI-001).

    Purges every memory-plane record the backend owns (Qdrant, graph, Redis, guru_* tables) through
    the same service the user-facing ``DELETE /account/purge-memory`` uses. A purge failure is
    recorded and returned as a 502, never reported as done.
    """
    container = get_container()
    compliance_logger = getattr(container, "compliance_logger", None)
    write_audit_record = getattr(compliance_logger, "write_record", None)
    pseudonymizer = getattr(compliance_logger, "pseudonymize_user", None)
    if not callable(write_audit_record) or not callable(pseudonymizer):
        raise HTTPException(
            status_code=503,
            detail="Purge is unavailable because audit erasure cannot be verified.",
        )
    base = {
        "ts": _dt.datetime.now(_dt.UTC).isoformat(),
        "action": "gdpr_deletion_request",
        "user_id": user_id,
    }
    try:
        target_tenants = await _resolve_target_tenant(container, user_id, request, _admin)
    except HTTPException as exc:
        await asyncio.to_thread(
            write_audit_record,
            {**base, "status": "tenant_lookup_failed", "note": exc.detail},
        )
        raise

    base["tenant_id"] = target_tenants[0] if len(target_tenants) == 1 else ", ".join(target_tenants)
    base["tenant_ids"] = target_tenants
    try:
        from services.personalization.restore_fence import retry_user_mirrors

        await asyncio.to_thread(
            retry_user_mirrors,
            getattr(container, "supabase_client", None),
            getattr(settings, "redis_url", None),
            user_id,
        )
    except STORE_ERRORS as exc:
        logger.error("Admin receipt mirror retry pending (%s)", type(exc).__name__)
        await asyncio.to_thread(
            write_audit_record,
            {**base, "status": "purge_incomplete", "note": "restore_protection_pending"},
        )
        raise HTTPException(status_code=503, detail="restore_protection_pending") from exc
    memory_service = getattr(container, "memory_service", None)
    if memory_service is None:
        await asyncio.to_thread(
            write_audit_record,
            {
                **base,
                "status": "pending",
                "note": "Memory service unavailable; purge not run.",
            },
        )
        raise HTTPException(status_code=501, detail="Memory purge is not available right now.")
    combined_results: dict[str, Any] = {}
    all_errors: list[Any] = []
    failed_tenants: dict[str, str] = {}
    exception_tenants: set[str] = set()
    from services.seeker.consent import erase_seeker_signals

    for target_tenant in target_tenants:
        try:
            with TenantContext.scope(target_tenant, user_id=user_id):
                result = await memory_service.purge_all_user_data(user_id)
                combined_results[target_tenant] = result
                if isinstance(result, dict) and result.get("errors"):
                    failed_tenants[target_tenant] = "result_errors"
                    all_errors.extend(result["errors"])
                if getattr(container, "supabase_client", None) is not None:
                    await erase_seeker_signals(container, user_id, target_tenant)
        except Exception as exc:
            # Tenant scope and purge failures are equal citizens: one tenant's
            # failure is recorded for that tenant, audited, and the loop moves on
            # (re-raising here would skip the audit record and every later
            # tenant). An HTTPException is only the *status* of a failure, not a
            # reason to abort the deletion request it was raised for.
            logger.error(
                "GDPR purge failed for user in tenant %s (type=%s)",
                sanitize_log_input(target_tenant),
                type(exc).__name__,
            )
            failed_tenants[target_tenant] = (
                f"http_{exc.status_code}" if isinstance(exc, HTTPException) else type(exc).__name__
            )
            exception_tenants.add(target_tenant)
            combined_results[target_tenant] = {"error": type(exc).__name__}

    # 26-table DPDP Act 2023 & GDPR Art 17 Hard Cascade Account Erasure across Postgres, Memgraph C++, Qdrant, & Redis
    try:
        from services.personalization.cascade_erasure import hard_cascade_account_erasure

        cascade_receipt = await hard_cascade_account_erasure(
            user_id=user_id,
            supabase_client=getattr(container, "supabase_client", None),
            qdrant_client=getattr(container, "qdrant_client", None),
            memgraph_driver=getattr(container, "neo4j_driver", None),
            redis_client=getattr(container, "redis_client", None),
            second_brain=getattr(container, "second_brain", None),
        )
        combined_results["dpdp_cascade_receipt"] = {
            "receipt_id": cascade_receipt.receipt_id,
            "status": cascade_receipt.status,
            "audit_verified": cascade_receipt.audit_verified,
            "primary_tables_covered": cascade_receipt.primary_tables_covered,
            "tables_wiped": len(cascade_receipt.tables_wiped),
            "second_brain_shredded": cascade_receipt.vault_shredded,
            "audit_hash": cascade_receipt.audit_hash,
        }
        if cascade_receipt.failures:
            all_errors.extend(cascade_receipt.failures)
    except Exception as cascade_exc:
        logger.warning(
            "Cascade erasure encountered error for user %s: %s",
            sanitize_log_input(user_id),
            cascade_exc,
        )
        all_errors.append(f"dpdp_cascade_erasure: {type(cascade_exc).__name__}")

    final_result = (
        combined_results[target_tenants[0]] if len(target_tenants) == 1 else combined_results
    )
    audit_scrub_count = 0
    if not (failed_tenants or all_errors):
        try:
            scrubbed_count = await asyncio.to_thread(pseudonymizer, user_id)
            if type(scrubbed_count) is not int or scrubbed_count < 0:
                raise ValueError("invalid compliance erasure count")
            audit_scrub_count = scrubbed_count
        except (*STORE_ERRORS, ValueError) as pseudo_exc:
            logger.warning(
                "Compliance audit pseudonymization failed (%s)",
                type(pseudo_exc).__name__,
            )
            all_errors.append("compliance_audit_logs: Operation failed")
            failed_tenants.update({tenant: "audit_scrub_failed" for tenant in target_tenants})
    erasure_status = "completed" if not (failed_tenants or all_errors) else "partial_failure"
    outbox = getattr(container, "memory_outbox", None)
    if outbox is not None and callable(getattr(outbox, "write_deletion_receipt", None)):
        try:
            receipt_counts: dict[str, Any] = {
                "compliance_audit_logs": audit_scrub_count,
            }
            dpdp_receipt = combined_results.get("dpdp_cascade_receipt")
            if isinstance(dpdp_receipt, dict):
                receipt_counts["dpdp_tables_wiped"] = int(dpdp_receipt.get("tables_wiped", 0))
                receipt_counts["second_brain_shredded"] = int(
                    bool(dpdp_receipt.get("second_brain_shredded"))
                )
            receipt_res = outbox.write_deletion_receipt(
                user_id=user_id,
                tenant_id="*",
                store_counts=receipt_counts,
                status=erasure_status,
                error="deletion_incomplete" if all_errors else None,
            )
            if inspect.isawaitable(receipt_res):
                receipt_res = await receipt_res
            if (
                not isinstance(receipt_res, dict)
                or not receipt_res.get("id")
                or not receipt_res.get("deleted_at")
                or receipt_res.get("status") != erasure_status
            ):
                raise RuntimeError("deletion receipt persistence was not confirmed")
            if receipt_res.get("deleted_at"):
                from services.personalization.restore_fence import mirror_receipt

                deleted_at = _dt.datetime.fromisoformat(
                    str(receipt_res["deleted_at"]).replace("Z", "+00:00")
                )
                if deleted_at.tzinfo is None or deleted_at.utcoffset() is None:
                    raise ValueError("deletion receipt timestamp is not timezone-aware")
                try:
                    await asyncio.to_thread(
                        mirror_receipt,
                        getattr(container, "supabase_client", None),
                        getattr(settings, "redis_url", None),
                        str(receipt_res["id"]),
                    )
                except STORE_ERRORS as mirror_exc:
                    logger.error("Admin receipt mirror pending (%s)", type(mirror_exc).__name__)
                    all_errors.append("restore_protection: Mirror pending")
                    failed_tenants.update(
                        {tenant: "restore_protection_pending" for tenant in target_tenants}
                    )
        except STORE_ERRORS as outbox_exc:
            logger.error(
                "Failed to mirror admin deletion receipt (%s)",
                type(outbox_exc).__name__,
            )
            all_errors.append("deletion_receipt: Operation failed")
            failed_tenants.update({tenant: "deletion_receipt_failed" for tenant in target_tenants})
    else:
        all_errors.append("deletion_receipt: Storage adapter unavailable")
        failed_tenants.update({tenant: "deletion_receipt_unavailable" for tenant in target_tenants})

    if failed_tenants or all_errors:
        audit_status = (
            "purge_failed"
            if (len(exception_tenants) == len(target_tenants))
            else "purge_incomplete"
        )
        await asyncio.to_thread(
            write_audit_record,
            {
                **base,
                "status": audit_status,
                "result": final_result,
                "failed_tenants": failed_tenants,
                "errors": all_errors,
            },
        )
        failed_tenant_ids = sorted(failed_tenants)
        detail = "Purge incomplete or failed; it was recorded for retry."
        if failed_tenant_ids:
            detail += f" Failed tenant_ids: {', '.join(failed_tenant_ids)}."
        raise HTTPException(status_code=502, detail=detail)
    await asyncio.to_thread(
        write_audit_record, {**base, "status": "completed", "result": final_result}
    )
    return {"status": "deletion_completed", "user_id": user_id, "result": final_result}

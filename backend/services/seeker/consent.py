"""Consent gate and persistence for seeker comprehension signals and seen-clip signals.

Both are personal learning signals. Nothing is read or written unless the request is an
authenticated, non-incognito, non-benchmark one with an active memory consent receipt.
A failed consent lookup (postgrest APIError, httpx.HTTPError, RuntimeError, OSError,
ConnectionError, TimeoutError, ValueError, KeyError) means "no consent": fail closed,
nothing is read or written, and the already-gated answer is unaffected.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
from postgrest.exceptions import APIError

from app.config import settings
from services.first_person_seen_store import clear_seen_clips
from services.seeker.comprehension_recovery import ComprehensionRecoveryService
from services.tenant_context import TenantContext
from services.user_profile_service import _is_persistable_user_id

logger = logging.getLogger(__name__)

SIGNALS_TABLE = "seeker_comprehension_signals"
SIGNAL_ERRORS = (
    APIError,
    httpx.HTTPError,
    RuntimeError,
    OSError,
    ConnectionError,
    TimeoutError,
    ValueError,
    KeyError,
)
# PostgREST/Postgres "table does not exist" codes (migration not applied yet).
_MISSING_TABLE_CODES = {"42P01", "PGRST205"}
_CONFUSION_CUES = (
    "didn't understand",
    "did not understand",
    "don't get",
    "explain differently",
    "confused",
    "simpler",
)


def requires_current_learning_state(user_id: str | None) -> bool:
    """Eligible chat turns must observe consent and feedback changes before reuse."""
    return bool(settings.seeker_comprehension_recovery_enabled and _is_persistable_user_id(user_id))


async def active_consent_receipt_id(ctx: Any, container: Any) -> str | None:
    """Receipt id when this turn may touch personal learning signals, else None."""
    if getattr(ctx, "incognito", False) or getattr(ctx, "is_benchmark", False):
        return None
    user_id = getattr(ctx, "user_id", None)
    if not user_id or not _is_persistable_user_id(user_id):
        return None
    outbox = getattr(container, "memory_outbox", None)
    tenant_id = TenantContext.get()
    if outbox is None or not tenant_id:
        return None
    try:
        receipt = await outbox.active_consent(user_id=str(user_id), tenant_id=tenant_id)
    except SIGNAL_ERRORS as exc:
        logger.warning(
            "Seeker consent lookup failed (%s); treating as no consent", type(exc).__name__
        )
        return None
    return str(receipt["id"]) if receipt and receipt.get("id") else None


def is_confusion_turn(user_msg: str) -> bool:
    low = (user_msg or "").lower()
    return any(c in low for c in _CONFUSION_CUES)


def _insert_signal(client: Any, receipt_id: str, payload: dict[str, Any]) -> bool:
    # Only structured fields: no question text. Scoped by user, tenant and consent receipt.
    row = {**payload, "consent_receipt_id": receipt_id}
    client.table(SIGNALS_TABLE).insert(row).execute()
    return True


async def record_comprehension_signal(
    ctx: Any, container: Any, citations: list[dict[str, Any]]
) -> bool:
    """Flag-gated, consent-gated, observational: never alters the served answer."""
    if not getattr(settings, "seeker_comprehension_recovery_enabled", False):
        return False
    if not is_confusion_turn(getattr(ctx, "user_msg", "")):
        return False
    client = getattr(container, "supabase_client", None)
    receipt_id = await active_consent_receipt_id(ctx, container)
    if client is None or receipt_id is None:
        return False
    from domain.evidence_contract import EvidenceCandidate

    # Candidates are the clips this turn already served (already fully gated, verbatim).
    served = [
        EvidenceCandidate(
            evidence_id=str(
                c.get("evidence_id") or c.get("id") or c.get("clip_id") or c.get("chunk_id")
            ),
            source_id=str(c.get("videoId") or c.get("video_id") or ""),
            text=str(c.get("text") or c.get("verbatim_text") or ""),
            retrieval_source="first_person_served",
        )
        for c in citations
        if (c.get("evidence_id") or c.get("id") or c.get("clip_id") or c.get("chunk_id"))
    ]
    concept = str((citations[0].get("concept") if citations else "") or "unspecified")
    service = ComprehensionRecoveryService(
        retrieve_fn=lambda _concept, _exclude: served,
        signal_sink=lambda payload: _insert_signal(client, receipt_id, payload),
    )
    result = await asyncio.to_thread(
        service.recover,
        concept=concept,
        user_query="",
        prior_evidence_ids=[],
        user_id=str(ctx.user_id),
        tenant_id=TenantContext.get() or "",
        consent_granted=True,
    )
    return result.learning_signal_recorded


async def erase_seeker_signals(container: Any, user_id: str, tenant_id: str) -> None:
    """Revocation/erasure: drop comprehension signals and seen-clip signals for the user."""
    client = getattr(container, "supabase_client", None)
    if client is None:
        raise RuntimeError("comprehension signal store unavailable")

    def _delete() -> None:
        client.table(SIGNALS_TABLE).delete().eq("user_id", user_id).eq(
            "tenant_id", tenant_id
        ).execute()

    try:
        await asyncio.to_thread(_delete)
    except APIError as exc:
        # Unapplied migration: nothing to delete. Every other error still propagates (503).
        if str(getattr(exc, "code", "")) not in _MISSING_TABLE_CODES:
            raise
        logger.info("seeker_comprehension_signals absent; nothing to erase")
    # Seen-clip keys use the bridge's tenant label ("default" when unset).
    redis_client = getattr(container, "redis_client", None)
    for tid in {tenant_id, "default"}:
        if not await asyncio.to_thread(clear_seen_clips, user_id, tid, redis_client):
            raise RuntimeError("seen-clip cleanup failed")


async def comprehension_diversity_signals(ctx: Any, container: Any) -> list[str]:
    """Demote previously confusing passages within the next turn's eligible alternatives."""
    if (
        not settings.seeker_comprehension_recovery_enabled
        or getattr(container, "supabase_client", None) is None
    ):
        return []
    receipt = await active_consent_receipt_id(ctx, container)
    if not receipt:
        return []
    try:

        def read():
            return (
                container.supabase_client.table(SIGNALS_TABLE)
                .select("evidence_id,signal_type")
                .eq("user_id", str(ctx.user_id))
                .eq("tenant_id", TenantContext.get())
                .eq("consent_receipt_id", receipt)
                .eq("strategy_used", "explicit_feedback")
                .order("created_at", desc=True)
                .limit(32)
                .execute()
                .data
            )

        latest = {}
        for row in await asyncio.to_thread(read):
            if row.get("evidence_id"):
                latest.setdefault(row["evidence_id"], row["signal_type"])
        return [eid for eid, signal in latest.items() if signal == "needs_example"]
    except SIGNAL_ERRORS:
        return []


async def export_comprehension_signals(db: Any, user_id: str, tenant_id: str) -> list[dict]:
    rows = []
    while True:
        page = await asyncio.to_thread(
            lambda: (
                db.table(SIGNALS_TABLE)
                .select(
                    "id,concept_name,evidence_id,signal_type,strategy_used,confidence,created_at"
                )
                .eq("user_id", user_id)
                .eq("tenant_id", tenant_id)
                .order("id")
                .range(len(rows), len(rows) + 499)
                .execute()
                .data
            )
        )
        rows.extend(page)
        if len(page) < 500:
            return rows

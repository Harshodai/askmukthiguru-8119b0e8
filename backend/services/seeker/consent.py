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
from dataclasses import dataclass
from typing import Any

import httpx
from postgrest.exceptions import APIError

from app.config import settings
from services.first_person_seen_store import clear_seen_clips
from services.seeker.comprehension_recovery import (
    DEFAULT_FEEDBACK_PROMPT,
    ComprehensionRecoveryService,
)
from services.tenant_context import TenantContext
from services.user_profile_service import _is_persistable_user_id

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExportReadResult:
    rows: list[dict]
    total_count: int | None
    complete: bool | None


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


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _extract_history_recovery_state(ctx: Any) -> tuple[list[str], list[str], str]:
    """Extract prior evidence/clip IDs, strategies, and concept from in-session history."""
    sources: list[Any] = []
    state = getattr(ctx, "state", None)
    for raw_list in (
        getattr(ctx, "conversation_history", None),
        getattr(ctx, "chat_body_messages", None),
        state.get("original_chat_history") if isinstance(state, dict) else None,
    ):
        if isinstance(raw_list, list):
            sources.extend(raw_list)

    prior_evidence_ids: list[str] = []
    seen_ids: set[str] = set()
    prior_strategies: list[str] = []
    seen_strategies: set[str] = set()
    concept = "unspecified"

    for msg in sources:
        role = str(_field(msg, "role", "") or "").strip().lower()
        if role not in {"assistant", "guru"}:
            continue

        msg_recovery = _field(msg, "comprehension_recovery")
        if not isinstance(msg_recovery, dict):
            route_meta = _field(msg, "route_metadata")
            if isinstance(route_meta, dict) and isinstance(
                route_meta.get("comprehension_recovery"), dict
            ):
                msg_recovery = route_meta.get("comprehension_recovery")

        for strat_cand in (
            _field(msg, "strategy_used"),
            msg_recovery.get("strategy_used") if isinstance(msg_recovery, dict) else None,
        ):
            if (
                isinstance(strat_cand, str)
                and strat_cand.strip()
                and strat_cand != "explicit_feedback"
                and strat_cand not in seen_strategies
            ):
                seen_strategies.add(strat_cand)
                prior_strategies.append(strat_cand)

        if concept == "unspecified" and isinstance(msg_recovery, dict):
            cand_concept = str(msg_recovery.get("concept") or "").strip()
            if cand_concept and cand_concept != "unspecified":
                concept = cand_concept
        if concept == "unspecified":
            cand_concept = str(_field(msg, "concept") or "").strip()
            if cand_concept and cand_concept != "unspecified":
                concept = cand_concept

        for explicit_list_key in ("evidence_ids", "prior_evidence_ids"):
            raw_ids = _field(msg, explicit_list_key)
            if isinstance(raw_ids, list):
                for raw_id in raw_ids:
                    eid = str(raw_id or "").strip()
                    if eid and eid not in seen_ids:
                        seen_ids.add(eid)
                        prior_evidence_ids.append(eid)

        citations = _field(msg, "citations")
        if isinstance(citations, list):
            for cit in citations:
                if not isinstance(cit, dict):
                    continue
                for id_key in (
                    "evidence_id",
                    "clip_id",
                    "id",
                    "chunk_id",
                    "point_id",
                    "source_span_id",
                ):
                    val = cit.get(id_key)
                    if val is not None:
                        eid = str(val).strip()
                        if eid and eid not in seen_ids:
                            seen_ids.add(eid)
                            prior_evidence_ids.append(eid)
                if concept == "unspecified":
                    cit_concept = str(cit.get("concept") or "").strip()
                    if (
                        not cit_concept
                        and isinstance(cit.get("concepts"), list)
                        and cit["concepts"]
                    ):
                        cit_concept = str(cit["concepts"][0] or "").strip()
                    if cit_concept and cit_concept != "unspecified":
                        concept = cit_concept

    return prior_evidence_ids, prior_strategies, concept


def _resolve_familiarity_level(ctx: Any) -> str:
    state = getattr(ctx, "state", None)
    user_profile = (
        state.get("user_profile") if isinstance(state, dict) else getattr(ctx, "user_profile", None)
    )
    raw_level = _field(user_profile, "spiritual_level")
    if hasattr(raw_level, "value"):
        raw_level = raw_level.value
    level = str(raw_level or "beginner").strip().lower()
    if level in {"", "none", "beginner", "new"}:
        return "beginner"
    return level


async def prepare_comprehension_recovery_context(ctx: Any, container: Any) -> dict[str, Any]:
    """Prepare in-session and (when consented) stored comprehension recovery context.

    - Flag-gated on ``settings.seeker_comprehension_recovery_enabled``.
    - Confusion-turn-gated on ``is_confusion_turn(user_msg)``.
    - Anonymous/incognito/benchmark/unconsented users still receive in-session
      prior-passage exclusion and pedagogical strategy selection without any
      database read or write.
    """
    inactive: dict[str, Any] = {
        "active": False,
        "strategy_used": None,
        "concept": "unspecified",
        "excluded_prior_evidence_ids": [],
        "prior_strategies": [],
        "feedback_prompt": None,
    }
    if not getattr(settings, "seeker_comprehension_recovery_enabled", False):
        return inactive
    user_msg = str(getattr(ctx, "user_msg", "") or "")
    if not is_confusion_turn(user_msg):
        return inactive

    prior_evidence_ids, prior_strategies, concept = _extract_history_recovery_state(ctx)
    seen_ids = set(prior_evidence_ids)
    seen_strategies = set(prior_strategies)

    client = getattr(container, "supabase_client", None)
    if client is not None:
        receipt = await active_consent_receipt_id(ctx, container)
        if receipt:
            try:

                def _read_signals() -> list[dict[str, Any]]:
                    resp = (
                        client.table(SIGNALS_TABLE)
                        .select("evidence_id,strategy_used,concept_name,signal_type")
                        .eq("user_id", str(ctx.user_id))
                        .eq("tenant_id", TenantContext.get())
                        .eq("consent_receipt_id", receipt)
                        .order("created_at", desc=True)
                        .limit(16)
                        .execute()
                    )
                    data = getattr(resp, "data", None)
                    return data if isinstance(data, list) else []

                for row in await asyncio.to_thread(_read_signals):
                    if not isinstance(row, dict):
                        continue
                    eid = str(row.get("evidence_id") or "").strip()
                    signal_type = str(row.get("signal_type") or "").strip()
                    strat = str(row.get("strategy_used") or "").strip()
                    # Only explicit "needs_example" feedback identifies a passage the
                    # seeker asked to replace; auto-logged "confused" rows store the
                    # recovery passage that was served on that turn and must not
                    # penalize the recovery passage itself on an immediate retry.
                    if eid and signal_type == "needs_example" and eid not in seen_ids:
                        seen_ids.add(eid)
                        prior_evidence_ids.append(eid)
                    if strat and strat != "explicit_feedback" and strat not in seen_strategies:
                        seen_strategies.add(strat)
                        prior_strategies.append(strat)
                    if concept == "unspecified":
                        cname = str(row.get("concept_name") or "").strip()
                        if cname and cname != "unspecified":
                            concept = cname
            except SIGNAL_ERRORS:
                logger.debug(
                    "Seeker comprehension prior-signal lookup failed; using session history only"
                )

    familiarity_level = _resolve_familiarity_level(ctx)
    strategy = ComprehensionRecoveryService.select_strategy(
        prior_strategies, familiarity_level=familiarity_level
    )
    return {
        "active": True,
        "strategy_used": strategy,
        "concept": concept,
        "excluded_prior_evidence_ids": prior_evidence_ids,
        "prior_strategies": prior_strategies,
        "feedback_prompt": DEFAULT_FEEDBACK_PROMPT,
    }


def build_recovery_metadata(
    recovery_context: dict[str, Any] | None,
    *,
    citations: list[dict[str, Any]] | None = None,
    detected_concepts: list[str] | None = None,
) -> dict[str, Any] | None:
    """Build structured public/wire metadata when comprehension recovery is active."""
    if not isinstance(recovery_context, dict) or not recovery_context.get("active"):
        return None
    concept = str(recovery_context.get("concept") or "unspecified").strip() or "unspecified"
    if concept == "unspecified" and detected_concepts:
        for cand in detected_concepts:
            c_str = str(cand or "").strip()
            if c_str and c_str != "unspecified":
                concept = c_str
                break
    if concept == "unspecified" and citations:
        for cit in citations:
            if not isinstance(cit, dict):
                continue
            c_str = str(cit.get("concept") or "").strip()
            if not c_str and isinstance(cit.get("concepts"), list) and cit["concepts"]:
                c_str = str(cit["concepts"][0] or "").strip()
            if c_str and c_str != "unspecified":
                concept = c_str
                break
    return {
        "active": True,
        "strategy_used": recovery_context.get("strategy_used"),
        "concept": concept,
        "excluded_prior_evidence_ids": list(
            recovery_context.get("excluded_prior_evidence_ids") or []
        ),
        "feedback_prompt": recovery_context.get("feedback_prompt") or DEFAULT_FEEDBACK_PROMPT,
    }


def _insert_signal(client: Any, receipt_id: str, payload: dict[str, Any]) -> bool:
    # Only structured fields: no question text. Scoped by user, tenant and consent receipt.
    row = {**payload, "consent_receipt_id": receipt_id}
    client.table(SIGNALS_TABLE).insert(row).execute()
    return True


async def record_comprehension_signal(
    ctx: Any,
    container: Any,
    citations: list[dict[str, Any]],
    *,
    recovery_context: dict[str, Any] | None = None,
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
    ctx_concept = (
        str(recovery_context.get("concept") or "").strip()
        if isinstance(recovery_context, dict)
        else ""
    )
    cit_concept = str((citations[0].get("concept") if citations else "") or "").strip()
    concept = (
        ctx_concept
        if ctx_concept and ctx_concept != "unspecified"
        else (cit_concept or "unspecified")
    )
    prior_ids = (
        list(recovery_context.get("excluded_prior_evidence_ids") or [])
        if isinstance(recovery_context, dict)
        else []
    )
    prior_strategies = (
        list(recovery_context.get("prior_strategies") or [])
        if isinstance(recovery_context, dict)
        else []
    )
    selected_strategy = (
        recovery_context.get("strategy_used") if isinstance(recovery_context, dict) else None
    )
    service = ComprehensionRecoveryService(
        retrieve_fn=lambda _concept, _exclude: served,
        signal_sink=lambda payload: _insert_signal(client, receipt_id, payload),
    )
    result = await asyncio.to_thread(
        service.recover,
        concept=concept,
        user_query="",
        prior_evidence_ids=prior_ids,
        prior_strategies=prior_strategies,
        strategy_used=selected_strategy,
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
    result = await export_comprehension_signals_result(db, user_id, tenant_id)
    return result.rows


async def export_comprehension_signals_result(
    db: Any, user_id: str, tenant_id: str
) -> ExportReadResult:
    rows = []
    cursor = None
    page_size = 500

    def scoped_count() -> int | None:
        response = (
            db.table(SIGNALS_TABLE)
            .select("id", count="exact")
            .eq("user_id", user_id)
            .eq("tenant_id", tenant_id)
            .limit(1)
            .execute()
        )
        count = getattr(response, "count", None)
        return (
            count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None
        )

    expected_total = await asyncio.to_thread(scoped_count)
    while True:
        # Bind the cursor at definition time (B023); the closure runs once per loop turn.
        def read_page(after=cursor):
            query = (
                db.table(SIGNALS_TABLE)
                .select(
                    "id,concept_name,evidence_id,signal_type,strategy_used,confidence,created_at"
                )
                .eq("user_id", user_id)
                .eq("tenant_id", tenant_id)
            )
            if after is not None:
                query = query.gt("id", after)
            return query.order("id").limit(page_size).execute()

        response = await asyncio.to_thread(read_page)
        page = response.data or []
        rows.extend(page)
        if expected_total is not None and len(rows) >= expected_total:
            final_total = await asyncio.to_thread(scoped_count)
            complete = len(rows) == expected_total and final_total == expected_total
            return ExportReadResult(rows, expected_total, complete)
        if not page:
            return ExportReadResult(
                rows, expected_total, False if expected_total is not None else None
            )
        if len(page) < page_size and expected_total is None:
            return ExportReadResult(rows, None, None)
        cursor = page[-1].get("id")
        if not cursor:
            raise ValueError("comprehension signal page is missing its id cursor")


async def export_comprehension_signals_page(
    db: Any,
    user_id: str,
    tenant_id: str,
    *,
    limit: int = 500,
    cursor: str | None = None,
    offset: int = 0,
) -> ExportReadResult:
    """Read one bounded comprehension export page.

    IDs are monotonic UUIDs in the production table and are used as a stable
    keyset cursor. ``offset`` is only a compatibility fallback for tiny fakes
    that lack ``gt``; real PostgREST requests always use the keyset path.
    """
    limit = max(1, min(int(limit), 1000))

    def read_page():
        query = (
            db.table(SIGNALS_TABLE)
            .select(
                "id,concept_name,evidence_id,signal_type,strategy_used,confidence,created_at",
                count="exact",
            )
            .eq("user_id", user_id)
            .eq("tenant_id", tenant_id)
        )
        paged_by_cursor = True
        if cursor is not None:
            gt = getattr(query, "gt", None)
            if callable(gt):
                query = gt("id", cursor)
            else:
                query = query.range(offset, offset + limit - 1)
                paged_by_cursor = False
        page_query = query.order("id")
        if paged_by_cursor:
            page_query = page_query.limit(limit)
        return page_query.execute()

    response = await asyncio.to_thread(read_page)
    page = list(response.data or [])
    if page and not page[-1].get("id"):
        raise ValueError("comprehension signal page is missing its id cursor")
    next_cursor = str(page[-1]["id"]) if len(page) >= limit else None
    total = getattr(response, "count", None)
    if type(total) is not int or total < 0:
        total = None
    return ExportReadResult(page, total, next_cursor is None, next_cursor)

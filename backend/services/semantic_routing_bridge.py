"""Bounded async bridge from pre-graph routing to SemanticUnderstandingEngine."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.config import settings
from services.semantic_understanding import (
    RetrievalPlan,
    SemanticInterpretation,
    get_shared_semantic_engine,
    plan_retrieval,
)

logger = logging.getLogger(__name__)


def shadow_metadata_from(interp: SemanticInterpretation, plan: RetrievalPlan) -> dict[str, Any]:
    """Return bounded, privacy-safe routing shadow metadata (never raw text)."""
    return {
        "intent": interp.intent,
        "emotional_signal": interp.emotional_signal,
        "strategy": plan.strategy,
        "budget_mode": plan.budget_mode,
        "confidence": round(float(interp.confidence), 4),
        "margin": round(float(interp.margin), 4),
        "uncertain": bool(interp.uncertain),
        "method": interp.method,
        "is_comparative": bool(interp.is_comparative),
        "confusion_signal": bool(interp.confusion_signal),
    }


async def assess_pregraph_semantics(
    query: str,
    *,
    container: Any = None,
    chat_history: list[dict[str, str]] | None = None,
    timeout_s: float | None = None,
) -> tuple[SemanticInterpretation, RetrievalPlan] | None:
    """Run SemanticUnderstandingEngine under a tight timeout for pre-graph routing."""
    cleaned = (query or "").strip()
    if not cleaned:
        return None
    embedding = getattr(container, "embedding", None) if container is not None else None
    embed_fn = getattr(embedding, "encode", None) if embedding is not None else None
    if not callable(embed_fn):
        embed_fn = None
    engine = get_shared_semantic_engine(embed_fn=embed_fn)
    budget = float(
        timeout_s
        if timeout_s is not None
        else getattr(settings, "semantic_engine_routing_timeout_s", 0.15)
    )
    try:
        interp = await asyncio.wait_for(
            asyncio.to_thread(engine.interpret, cleaned, conversation_history=chat_history),
            timeout=max(0.01, budget),
        )
        plan = plan_retrieval(interp)
        return interp, plan
    except (TimeoutError, RuntimeError, ValueError, TypeError, OSError) as exc:
        logger.debug("Pre-graph semantic assessment unavailable: %s", type(exc).__name__)
        return None

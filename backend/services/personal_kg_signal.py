"""Personal-KG retrieval signal for the first-person lane (owner decision 2026-12-10).

Why this exists: a consented seeker's personal knowledge graph links their
memories to ontology concepts (e.g. "Beautiful State"). Those concept LABELS can
nudge which verbatim teacher clips are *retrieved*. Nothing here ever produces
user-visible text: only ontology concept labels leave this module, never memory
text, and the result feeds the retrieval embedding only (never a gate, never
``citations[]``; root CLAUDE.md invariants 1, 15, 26).

Never raises: any failure/timeout yields ("failed", []) and a warning log.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

MAX_TERMS = 5
KG_TIMEOUT_S = 1.5
# Ontology-only node types. "Memory", "User", "NotebookItem" carry the seeker's own
# text and "Teacher"/"State" are not retrieval vocabulary, so none of them may leak in.
_CONCEPT_TYPES = frozenset({"Concept", "Practice"})
# Weight of the expanded-query vector in the retrieval blend (HyDE uses the same 25%).
EXPANSION_WEIGHT = 0.25


def concept_terms_from_graph(graph: dict[str, Any], max_terms: int = MAX_TERMS) -> list[str]:
    """Concept/practice labels adjacent to a memory node, most-referenced first."""
    nodes = {n.get("id"): n for n in graph.get("nodes") or [] if isinstance(n, dict)}
    counts: dict[str, int] = {}
    for edge in graph.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        src, dst = nodes.get(edge.get("source")), nodes.get(edge.get("target"))
        if not src or not dst or src.get("type") != "Memory":
            continue
        if dst.get("type") not in _CONCEPT_TYPES:
            continue
        label = " ".join(str(dst.get("label") or "").split())
        if label:
            counts[label] = counts.get(label, 0) + 1
    ranked = sorted(counts, key=lambda lbl: (-counts[lbl], lbl))
    return ranked[:max_terms]


async def personal_kg_terms(
    ctx: Any, container: Any, consent_receipt: str | None
) -> tuple[str, list[str]]:
    """Return (status, terms); status in no_consent | applied | empty | failed.

    The caller has already checked the flag and passes the result of the shared
    ``active_consent_receipt_id`` (no new consent logic here).
    """
    if not consent_receipt:
        return "no_consent", []
    svc = getattr(container, "memory_service_v2", None)
    user_id = str(getattr(ctx, "user_id", "") or "")
    if svc is None or not user_id:
        logger.warning("personal_kg signal skipped: reason=no_service")
        return "failed", []
    try:
        graph = await asyncio.wait_for(
            svc.build_personal_knowledge_graph(user_id, view="personal"), timeout=KG_TIMEOUT_S
        )
        terms = concept_terms_from_graph(graph if isinstance(graph, dict) else {})
    except TimeoutError:
        logger.warning("personal_kg signal skipped: reason=timeout")
        return "failed", []
    except Exception as exc:  # noqa: BLE001 - signal is optional, never fails chat
        logger.warning("personal_kg signal skipped: reason=%s", type(exc).__name__)
        return "failed", []
    return ("applied", terms) if terms else ("empty", [])


def blend_unit(
    base: list[float], expansion: list[float], weight: float = EXPANSION_WEIGHT
) -> list[float]:
    """Unit-normalised blend; keeps ``base`` on any dimension mismatch."""
    if not base or len(base) != len(expansion):
        return base
    mixed = [(1.0 - weight) * float(a) + weight * float(b) for a, b in zip(base, expansion)]
    norm = sum(x * x for x in mixed) ** 0.5
    return [x / norm for x in mixed] if norm > 0.0 else base

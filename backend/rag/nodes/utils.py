"""Shared utilities and helper functions for RAG pipeline nodes."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import re
import time
import uuid
from typing import Any, Optional


# Proxy to allow settings to be patched dynamically at the package level in tests
class SettingsProxy:
    def __getattr__(self, name: str) -> Any:
        import sys

        nodes = sys.modules.get("rag.nodes")
        if nodes is not None and hasattr(nodes, "settings") and nodes.settings is not None:
            from app.config import settings as app_settings

            if nodes.settings is not app_settings:
                return getattr(nodes.settings, name)
        from app.config import settings as app_settings

        return getattr(app_settings, name)


settings = SettingsProxy()

from datetime import UTC

from app.constants import BOOK_FOUR_SACRED_SECRETS_URL
from app.metrics import PIPELINE_STAGE_LATENCY
from domain.spiritual_ontology import (  # noqa: F401
    CANONICAL_ENTITY_ALIASES,
    canonical_entity_id,
    normalize_entity_name,
)
from rag.states import GraphState
from rag.timeout_utils import get_node_timeout  # noqa: F401
from services.rankers import _reciprocal_rank_fusion

from . import _services

logger = logging.getLogger(__name__)


async def emit_teaching_preview(config: Optional[dict], documents: list[dict] | None) -> None:
    """Emit a small, public-safe preview of retrieved teaching evidence.

    This is provenance, not model reasoning: only source metadata and a short
    excerpt from retrieved corpus documents are exposed. Personal memory,
    prompts, hidden state, and chain-of-thought are never serialized here.
    """
    if config is None or not documents:
        return
    try:
        configurable = (
            config.get("configurable", {})
            if hasattr(config, "get")
            else getattr(config, "configurable", {}) or {}
        )
        q = configurable.get("stream_queue")
        if q is None:
            return

        previews: list[dict] = []
        seen: set[str] = set()
        for doc in documents:
            if not isinstance(doc, dict):
                continue
            metadata = doc.get("metadata") or {}
            # Synthetic KG/graph relationship records explain topology, not the
            # teachers' words. Never present them as a "teaching" preview.
            if metadata.get("type") == "graph_context":
                continue
            url = str(doc.get("source_url") or doc.get("url") or "").strip()
            title = str(doc.get("title") or (doc.get("metadata") or {}).get("title") or "").strip()
            if not url and not title:
                continue
            key = url or title
            if key in seen:
                continue
            seen.add(key)

            teacher = str(
                doc.get("speaker")
                or doc.get("teacher")
                or (doc.get("metadata") or {}).get("teacher")
                or (doc.get("provenance") or {}).get("teacher")
                or ""
            ).strip()
            text_value = str(doc.get("text") or doc.get("content") or "").strip()
            excerpt = " ".join(text_value.split())
            if len(excerpt) > 220:
                excerpt = excerpt[:217].rstrip() + "…"

            previews.append(
                {
                    "title": title or "Teaching source",
                    "teacher": teacher or None,
                    "url": url or None,
                    "excerpt": excerpt or None,
                }
            )
            if len(previews) >= 3:
                break

        if previews:
            await q.put({"event": "teaching_preview", "data": {"items": previews}})
    except Exception as preview_exc:
        # Evidence preview is strictly best-effort and must never block retrieval.
        logger.debug("Evidence preview emission failed: %s", preview_exc)


# ---------------------------------------------------------------------------
# Phase-2 / Truth-3: SSE status & bounded stage emission helpers
# ---------------------------------------------------------------------------
STANDARD_NODE_STAGES: dict[str, tuple[int, int, str]] = {
    "input_guardrail": (1, 8, "standard"),
    "intent_router": (1, 8, "standard"),
    "handle_distress_check": (1, 8, "standard"),
    "resolve_parallel": (1, 8, "standard"),
    "resolve_followup": (2, 8, "standard"),
    "decompose_query": (3, 8, "standard"),
    "navigate_and_hyde": (3, 8, "standard"),
    "retrieve_documents": (3, 8, "standard"),
    "agentic_graph_traversal": (3, 8, "standard"),
    "rerank_documents": (4, 8, "standard"),
    "grade_documents": (5, 8, "standard"),
    "cross_teacher_reasoning": (5, 8, "standard"),
    "enrich_context": (6, 8, "standard"),
    "context_engineer": (6, 8, "standard"),
    "rewrite_query": (3, 8, "standard"),
    "generate_answer": (7, 8, "standard"),
    "reflect_on_answer": (7, 8, "standard"),
    "verify_answer": (8, 8, "standard"),
    "extract_citations": (8, 8, "standard"),
    "format_final_answer": (8, 8, "standard"),
    "handle_casual": (2, 2, "fast"),
    "handle_distress": (2, 2, "fast"),
    "handle_meditation": (2, 2, "fast"),
    "handle_fallback": (8, 8, "standard"),
    "web_search": (3, 8, "standard"),
}

STATUS_MESSAGE_TO_STAGE: dict[str, dict[str, Any]] = {
    "Checking message safety...": {
        "node": "input_guardrail",
        "step": 1,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Understanding your question...": {
        "node": "intent_router",
        "step": 1,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Connecting this to your previous question...": {
        "node": "resolve_followup",
        "step": 2,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Breaking the question into deeper parts...": {
        "node": "decompose_query",
        "step": 3,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Imagining the shape of the answer...": {
        "node": "navigate_and_hyde",
        "step": 3,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Searching knowledge base...": {
        "node": "retrieve_documents",
        "step": 3,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Walking the teaching graph...": {
        "node": "retrieve_documents",
        "step": 3,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Ranking the most relevant teachings...": {
        "node": "rerank_documents",
        "step": 4,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Filtering for relevance...": {
        "node": "grade_documents",
        "step": 5,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Gathering surrounding context...": {
        "node": "enrich_context",
        "step": 6,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Rephrasing the question for better retrieval...": {
        "node": "rewrite_query",
        "step": 3,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Composing the response...": {
        "node": "generate_answer",
        "step": 7,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Reviewing the response for clarity...": {
        "node": "reflect_on_answer",
        "step": 7,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Verifying alignment with the teachings...": {
        "node": "verify_answer",
        "step": 8,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Finalizing your response...": {
        "node": "format_final_answer",
        "step": 8,
        "total_steps": 8,
        "strategy": "standard",
    },
    "Saying hello...": {"node": "handle_casual", "step": 2, "total_steps": 2, "strategy": "fast"},
    "Holding space for what you're feeling...": {
        "node": "handle_distress",
        "step": 2,
        "total_steps": 2,
        "strategy": "fast",
    },
    "Guiding you into the practice...": {
        "node": "handle_meditation",
        "step": 2,
        "total_steps": 2,
        "strategy": "fast",
    },
    "Preparing a graceful response...": {
        "node": "handle_fallback",
        "step": 8,
        "total_steps": 8,
        "strategy": "standard",
    },
}


async def emit_stage(
    config: Optional[dict],
    node: str,
    step: Optional[int] = None,
    total_steps: Optional[int] = None,
    strategy: str = "standard",
) -> None:
    """
    Push an SSE `event: stage` frame onto the stream queue if available.
    Payload: { "node": node_name, "step": step_index, "total_steps": total_steps, "strategy": strategy }
    """
    if config is None:
        return
    try:
        if hasattr(config, "get"):
            configurable = config.get("configurable", {}) or {}
        elif hasattr(config, "configurable"):
            configurable = config.configurable or {}
        else:
            return
        q = configurable.get("stream_queue")
        if q is None:
            return

        if step is None or total_steps is None:
            stage_info = STANDARD_NODE_STAGES.get(node)
            if stage_info:
                step = step or stage_info[0]
                total_steps = total_steps or stage_info[1]
                strategy = strategy or stage_info[2]
            else:
                step = step or 1
                total_steps = total_steps or 8

        payload = {
            "node": node,
            "step": step,
            "total_steps": total_steps,
            "strategy": strategy,
        }
        await q.put({"event": "stage", "data": payload})
    except Exception as stage_exc:
        logger.debug("Stage emission failed: %s", stage_exc)


async def emit_status(config: Optional[dict], message: str, node: Optional[str] = None) -> None:
    """
    Push an SSE `event: status` frame onto the stream queue if the orchestrator
    provided one via LangGraph's `configurable`. Also emits matching bounded `event: stage`.

    Safe to call from any node. No-op when:
      - config is None (non-streaming /api/chat path)
      - config has no stream_queue (graph compiled without queue)
      - queue is full / not a Queue (defensive)
    """
    if config is None:
        return
    try:
        if hasattr(config, "get"):
            configurable = config.get("configurable", {}) or {}
        elif hasattr(config, "configurable"):
            configurable = config.configurable or {}
        else:
            return
        q = configurable.get("stream_queue")
        if q is None:
            return
        await q.put({"event": "status", "data": message})

        # Also emit matching bounded stage event
        if node:
            await emit_stage(config, node=node)
        elif message in STATUS_MESSAGE_TO_STAGE:
            stage_meta = STATUS_MESSAGE_TO_STAGE[message]
            await emit_stage(
                config,
                node=stage_meta["node"],
                step=stage_meta["step"],
                total_steps=stage_meta["total_steps"],
                strategy=stage_meta["strategy"],
            )
    except Exception as status_exc:
        # Status emission must never break the pipeline.
        logger.debug("Status emission failed: %s", status_exc)


# -----------------------------------------------------------------------
# COT Patterns & Reasoning Markers
# -----------------------------------------------------------------------
_COT_PATTERNS = [
    r"<think>.*?</think>",
    # Catch standard CoT preambles
    r"(?is)^\s*(we are given|we need to|we must|let me analyze|i need to analyze|analysis:|let's draft|now,?\s*count|we have used|we can write|we have cited|we must check|we must ensure|we must not|we must output).*?(?=\n\n|beloved|dear one|seeker|friend|the teaching|according to|$)",
    r"(?im)^\s*(step\s*\d+|reasoning|chain of thought|scratchpad)\s*[:.-].*$",
    r"(?im)^\s*(first,?\s*)?i(?:'| a)?ll analyze.*$",
    # Sarvam-specific: catch lines that are purely internal verification
    r"(?im)^\s*(?:Note|Checklist|Verification|Important):.*$",
    # Catch numbered bold lists of reasoning steps (e.g. 1. **Analyze...** or 1. **Deconstruct...**)
    # Applied iteratively in strip_cot so sequential steps like "2. **Initial Scan**" are all removed.
    r"(?im)^\s*\d+[\s.)]+(?:\*\*)?(?:Analyze|Scan|Initial Scan|Formulate|Draft|Evaluate|Check|Verify|Review|Identify|Translate|Filter|Retrieve|Select|Generate|Output|Synthesize|Compare|Determine|Process|Resolve|Find|Cite|Locate|Deconstruct|Read|Parse|Extract|Consider|Assess|Start|Address|Keep|Explain|Write|Answer|State|Structure)\b.*?(?=\n\s*\d+|\n\n(?![*\s])|\Z)",
    # Catch lines starting with bullets or drafts reasoning about rules
    r"(?im)^\s*\*?\s*(?:Draft|This seems|Let's|Final check|Start with|Address|Keep it|Drafting)\b.*$",
]

# Markers that signal start of Sarvam's internal reasoning monologue
# when they appear AFTER the real answer has already started.
_SARVAM_REASONING_MARKERS = [
    "now, count words:",
    "we must check:",
    "we must ensure",
    "we must not",
    "we can write:",
    "let's draft:",
    "we have cited",
    "we have used",
    "we have not repeated",
    "that's within",
    "that's acceptable",
    "we must output",
    "now, we must",
    "we must keep it within",
    "count words:",
    "we are consistent",
    "we must check the token count",
    # Sarvam-30b internal analysis markers
    "initial scan of the context",
    "i'll quickly read through",
    "quickly read through the provided",
    "scan of the context",
    "let me quickly scan",
]

# Canonical URL map: keywords that appear in LLM answers -> authoritative web URLs.
_CANONICAL_URL_MAP: list[tuple[list[str], str]] = [
    # Topic-keyword triggers -> canonical sources (for KG/LightRAG docs without source_url)
    (
        ["soul sync", "breath awareness", "humming", "golden light", "guided meditation"],
        "https://www.youtube.com/c/pkconsciousness",
    ),
    (
        [
            "four sacred secrets",
            "sacred secret",
            "inner truth",
            "spiritual vision",
            "spiritual right action",
            "universal intelligence",
            "connected consciousness",
        ],
        BOOK_FOUR_SACRED_SECRETS_URL,
    ),
    (
        [
            "manifest 2026",
            "monthly power",
            "karma cleansing",
            "power of intention",
            "lokaa foundation",
            "lokaa",
            "village welfare",
        ],
        "https://theonenessmovement.org/manifest",
    ),
    (
        [
            "deeksha",
            "oneness blessing",
            "parietal lobe",
            "frontal lobe",
            "neuroscience",
            "brain activation",
        ],
        "https://www.ekam.org/",
    ),
    (
        [
            "ekam world peace festival",
            "world peace festival",
            "day 7",
            "peace festival",
            "collective human evolution",
        ],
        "https://www.ekam.org/",
    ),
    (["serene mind", "breathing room app", "breathingroom"], "https://www.breathingroom.com/"),
    # URL-mention triggers -> direct citations
    (["ekam.org", "ekam world", "world centre for enlightenment"], "https://www.ekam.org/"),
    (
        ["youtube.com/c/pkconsciousness", "pkconsciousness", "official youtube channel"],
        "https://www.youtube.com/c/pkconsciousness",
    ),
    (["theonenessmovement.org", "oneness movement"], "https://theonenessmovement.org/"),
    (
        ["amazon.com/Four-Sacred-Secrets", "amazon"],
        BOOK_FOUR_SACRED_SECRETS_URL,
    ),
    (
        ["amazon.in/Four-Sacred-Secrets", "amazon.in", "amazon india"],
        BOOK_FOUR_SACRED_SECRETS_URL,
    ),
    (
        ["simon & schuster", "simonandschuster.com", "simon and schuster"],
        BOOK_FOUR_SACRED_SECRETS_URL,
    ),
]

# -----------------------------------------------------------------------
# Doctrinal Synonyms — Query Expansion for Spiritual Teachings
# -----------------------------------------------------------------------
DOCTRINE_SYNONYMS: dict[str, list[str]] = {
    # Core teachings
    "beautiful state": [
        "beautiful state",
        "blissful state",
        "state of bliss",
        "state of calm",
        "state of joy",
        "no-stress state",
    ],
    "suffering state": [
        "suffering state",
        "state of suffering",
        "painful state",
        "state of pain",
        "stressful state",
    ],
    "surrender": [
        "surrender",
        "letting go",
        "giving up control",
        "relinquishing",
        "total surrender",
    ],
    "oneness": ["oneness", "unity", "non-duality", "non-dual", "advaita", "non separation"],
    "consciousness": [
        "consciousness",
        "awareness",
        "higher consciousness",
        "divine consciousness",
        "universal consciousness",
    ],
    "witness awareness": [
        "witness awareness",
        "witness consciousness",
        "observing awareness",
        "sākṣī bhāva",
        "sakshi bhava",
    ],
    "साक्षी भाव": [
        "साक्षी भाव",
        "witness awareness",
        "witness consciousness",
        "observing awareness",
    ],
    "ekam": [
        "ekam",
        "ekam world",
        "world centre for enlightenment",
        "world center for enlightenment",
    ],
    "relationship": [
        "relationship",
        "relationships",
        "relationship healing",
        "true relationships",
        "connection",
    ],
    "relationships": [
        "relationships",
        "relationship",
        "relationship healing",
        "true relationships",
        "connection",
    ],
    "hurt": [
        "hurt",
        "emotional hurt",
        "dissolving hurt",
        "healing hurt",
        "wounds",
        "suffering",
    ],
    "healing": [
        "healing",
        "relationship healing",
        "dissolving hurt",
        "healing hurt",
        "forgiveness",
    ],
    "forgiveness": [
        "forgiveness",
        "healing hurt",
        "letting go of hurt",
        "reconciliation",
    ],
    "deeksha": [
        "deeksha",
        "oneness blessing",
        "divine blessing",
        "energy transmission",
        "sacred transfer",
    ],
    "soul sync": [
        "soul sync",
        "soul synchronization",
        "breath meditation",
        "breath awareness meditation",
    ],
    "four sacred secrets": [
        "four sacred secrets",
        "4 sacred secrets",
        "sacred secrets",
        "the four secrets",
    ],
    "sri preethaji": ["sri preethaji", "preethaji", "preetha ji", "sree preethaji"],
    "sri krishnaji": ["sri krishnaji", "krishnaji", "krishna ji", "sree krishnaji"],
    "meditation": ["meditation", "dhyana", "dhyan", "contemplation", "mindfulness practice"],
    "dharma": ["dharma", "righteousness", "righteous path", "duty", "cosmic order"],
    "karma": ["karma", "karmic", "action and consequence", "law of cause and effect"],
    "moksha": ["moksha", "liberation", "enlightenment", "spiritual freedom", "self-realization"],
    "atma": ["atma", "atman", "soul", "inner self", "higher self", "true self"],
    "brahman": ["brahman", "brahman", "universal self", "supreme reality", "absolute reality"],
    "samsara": ["samsara", "cycle of birth", "rebirth", "worldly cycle"],
    "guru": ["guru", "master", "spiritual teacher", "spiritual guide", "enlightened master"],
    "sadhna": [
        "sadhna",
        "sadhana",
        "spiritual practice",
        "spiritual discipline",
        "spiritual sadhana",
    ],
    "sadhak": ["sadhak", "seeker", "spiritual seeker", "practitioner", "devotee"],
    "mahavakya": ["mahavakya", "great saying", "great pronouncement", "vedic statement"],
    "satsang": ["satsang", "spiritual gathering", "spiritual discourse", "divine gathering"],
    "sankalpa": ["sankalpa", "intention", "resolve", "sacred intention", "spiritual resolve"],
    "vairagya": ["vairagya", "dispassion", "detachment", "non-attachment", "renunciation"],
    "bhakti": ["bhakti", "devotion", "divine devotion", "loving devotion", "devotional practice"],
    "jnana": ["jnana", "knowledge", "spiritual knowledge", "divine wisdom", "higher knowledge"],
    "kriya": ["kriya", "action", "spiritual action", "sacred action", "purificatory practice"],
    "mantra": ["mantra", "sacred sound", "sacred syllable", "divine chant", "spiritual chant"],
    "mayic force": ["mayic force", "illusion force", "deluding force", "maya", "illusory power"],
    "dharma prabhu": [
        "dharma prabhu",
        "lord of dharma",
        "lord of righteousness",
        "divine lawkeeper",
    ],
    "jeevan mukta": [
        "jeevan mukta",
        "jeevanmukta",
        "liberated while living",
        "living liberated one",
    ],
    "paramatma": ["paramatma", "paramatman", "supreme soul", "universal soul", "supreme self"],
    "prarabdha": [
        "prarabdha",
        "prarabdha karma",
        "matured karma",
        "destined karma",
        "fruit of past actions",
    ],
    # Mukthi Guru expanded concepts
    "universal intelligence": [
        "universal intelligence",
        "divine field",
        "cosmic consciousness",
        "divine intelligence",
        "universal consciousness field",
    ],
    "inner stillness": [
        "inner stillness",
        "stillness",
        "inner quiet",
        "quiet presence",
        "inner calm",
        "tranquility",
    ],
    "warring self": ["warring self", "divided self", "conflicted self", "inner conflict"],
    "self-centric thinking": [
        "self-centric thinking",
        "self-centered thinking",
        "self-preoccupation",
        "obsessive thinking",
        "ego-centric thinking",
    ],
    "heart awakening": [
        "heart awakening",
        "heart opening",
        "open heart",
        "awakening of the heart",
        "heart center opening",
    ],
    "heart explosion": [
        "heart explosion",
        "explosion of the heart",
        "sudden opening",
        "heart burst",
    ],
    "compassion": ["compassion", "loving kindness", "kindness", "karuna", "empathy"],
    "intuition": [
        "intuition",
        "intuitive knowing",
        "inner knowing",
        "heart knowledge",
        "gut feeling",
    ],
    "awakening": [
        "awakening",
        "spiritual awakening",
        "inner awakening",
        "transformation",
        "consciousness shift",
    ],
    "grace": ["grace", "divine grace", "blessing", "divine favor", "anugraha"],
    "presence": ["presence", "being present", "present moment", "now", "mindfulness"],
    "inner truth": ["inner truth", "truth within", "deep truth", "essential truth", "core truth"],
    "collective meditation": [
        "collective meditation",
        "group meditation",
        "community meditation",
        "satsang meditation",
    ],
    "divine manifest": [
        "divine manifest",
        "manifest divine",
        "creator manifest",
        "god with form",
        "saguna brahman",
    ],
    "divine unmanifest": [
        "divine unmanifest",
        "unmanifest divine",
        "formless divine",
        "god without form",
        "nirguna brahman",
    ],
    "synchronicity": [
        "synchronicity",
        "meaningful coincidence",
        "divine timing",
        "cosmic alignment",
    ],
    "prosperity": [
        "prosperity",
        "abundance",
        "flourishing",
        "well-being",
        "material and spiritual wealth",
    ],
    "karmic clearing": [
        "karmic clearing",
        "karma clearing",
        "karmic release",
        "karmic debt clearing",
        "purification of karma",
    ],
    "spiritual vision": [
        "spiritual vision",
        "divine vision",
        "higher vision",
        "sacred vision",
        "purpose driven living",
    ],
    "science of purification": [
        "science of purification",
        "purification process",
        "inner purification",
        "cleansing practice",
    ],
    "truth of suffering": [
        "truth of suffering",
        "seeing suffering",
        "nature of suffering",
        "understanding suffering",
    ],
    "dissolving into the beautiful state": [
        "dissolving",
        "dissolving into",
        "merging with the beautiful state",
        "dissolving suffering",
    ],
    "serene mind": [
        "serene mind",
        "serene mind practice",
        "calm mind",
        "peaceful mind",
        "tranquil mind",
    ],
    "aham": [
        "aham",
        "ahamkara",
        "ahamkar",
        "ego",
        "i-ness",
        "sense of i",
        "ego-self",
        "self-identity",
    ],
    "three questions": [
        "three questions",
        "three question meditation",
        "what is my state",
        "who am i inquiry",
    ],
    "sadhguru": ["sadhguru", "jaggi vasudev", "isha foundation", "yogi mystic"],
    "amma bhagavan": ["amma bhagavan", "sri amma bhagavan", "oneness movement", "kalki"],
    "iskcon": ["iskcon", "hare krishna", "prabhupada", "krishna consciousness"],
    "oo academy": ["o and o academy", "oo academy", "o&o academy", "oando academy"],
    "mukthi guru": ["mukthi guru", "mukthi guru platform", "mukthiguru", "mukti"],
}


class TokenBudgetExceeded(Exception):
    """Raised when an LLM call would exceed its per-node token budget."""

    def __init__(self, node: str, estimated: int, budget: int):
        self.node = node
        self.estimated = estimated
        self.budget = budget
        super().__init__(
            f"[{node}] Estimated tokens ({estimated:,}) exceed budget ({budget:,}). "
            "Reduce context or increase budget."
        )


def _estimate_tokens(text: str, language: str = "en") -> int:
    """Fast heuristic: language-aware tokens-per-word estimation."""
    from rag.compressor import estimate_tokens as _shared_estimate

    return _shared_estimate(text, language)


def _enforce_token_budget(node_name: str, text: str, budget: int) -> None:
    """Hard enforcement: raises TokenBudgetExceeded if text exceeds budget."""
    estimated = _estimate_tokens(text)
    if estimated > budget:
        raise TokenBudgetExceeded(node_name, estimated, budget)


async def expand_query_with_synonyms(query: str, assistant_slug: str = "default") -> str:
    """Expand user query with doctrinal synonyms for better retrieval coverage."""
    synonyms_map = DOCTRINE_SYNONYMS
    if _services._doctrine_service:
        try:
            doc = await _services._doctrine_service.get_doctrine(assistant_slug)
            synonyms_map = doc.get("synonyms_json") or DOCTRINE_SYNONYMS
        except Exception as e:
            logger.warning(
                f"Failed to get synonyms from DoctrineService for '{assistant_slug}': {e}. Falling back to default."
            )

    query_lower = query.lower()
    expansions: list[str] = []
    for canonical, alternates in synonyms_map.items():
        if canonical in query_lower:
            # Add alternate forms not already in the query
            for alt in alternates:
                if alt not in query_lower and alt != canonical:
                    expansions.append(alt)
    if expansions:
        expanded = f"{query} (also: {', '.join(expansions[:5])})"
        logger.info(f"Query expansion: added {len(expansions)} synonym(s)")
        return expanded
    return query


async def inject_doctrine_keywords(query: str, assistant_slug: str = "default") -> str:
    """Inject known doctrine keywords into a query to improve retrieval coverage.

    First runs database dynamic doctrine synonyms, then delegates to static keyword_injection.
    """
    enhanced = query
    if _services._doctrine_service:
        try:
            enhanced = await _services._doctrine_service.inject_doctrine_keywords(
                query, assistant_slug
            )
        except Exception as e:
            logger.warning(f"Dynamic doctrine injection failed for '{assistant_slug}': {e}")

    from rag.nodes.keyword_injection import inject_doctrine_keywords as _ki

    return _ki(enhanced, top_k=3)


def _remove_repetition_loops(text: str) -> str:
    """Detect and remove generation loops: lines/paragraphs repeating 3+ times."""
    if not text or len(text) < 120:
        return text

    lines = text.split("\n")
    seen_counts: dict[str, int] = {}
    result_lines: list[str] = []
    for line in lines:
        key = line.strip()
        if len(key) >= 20:
            seen_counts[key] = seen_counts.get(key, 0) + 1
            if seen_counts[key] > 2:
                logger.warning(
                    f"Repetition loop detected at line #{len(result_lines)}: '{key[:60]}...' — truncating."
                )
                return "\n".join(result_lines).rstrip()
        result_lines.append(line)

    paragraphs = re.split(r"\n{2,}", "\n".join(result_lines))
    if len(paragraphs) >= 4:
        seen_paras: dict[str, int] = {}
        result_paras: list[str] = []
        for para in paragraphs:
            key = para.strip()[:120]
            if len(key) >= 30:
                seen_paras[key] = seen_paras.get(key, 0) + 1
                if seen_paras[key] > 2:
                    logger.warning("Paragraph repetition loop detected — truncating.")
                    return "\n\n".join(result_paras).rstrip()
            result_paras.append(para)

    return "\n".join(result_lines)


def _grounded_citation_urls(docs: list[dict]) -> list[str]:
    """Extract citable web URLs from retrieved docs."""
    urls = []
    seen = set()
    for doc in docs:
        url = (doc.get("source_url") or "").strip()
        if not url or url.lower() in {"none", "n/a", "knowledge_graph"}:
            continue
        if not url.startswith("http://") and not url.startswith("https://"):
            continue
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def _inject_canonical_citations(
    answer: str, existing_citations: list[dict | str]
) -> list[dict | str]:
    """Scan the LLM answer for known canonical URLs and topic keywords and inject citations."""
    if not answer:
        return existing_citations

    answer_lower = answer.lower()
    enriched = list(existing_citations)

    existing_set = set()
    for c in existing_citations:
        if isinstance(c, dict):
            val = c.get("source") or c.get("doc_id") or c.get("url") or ""
            if val:
                existing_set.add(str(val).lower())
        elif isinstance(c, str):
            existing_set.add(c.lower())

    for keywords, canonical_url in _CANONICAL_URL_MAP:
        if canonical_url.lower() in existing_set:
            continue
        if any(kw.lower() in answer_lower for kw in keywords):
            enriched.append(canonical_url)
            existing_set.add(canonical_url.lower())

    return enriched


def _trace_update(state: GraphState, **updates) -> dict:
    trace = dict(state.get("evaluation_trace") or {})
    if "node_timings" not in updates and state.get("node_timings"):
        trace.setdefault("node_timings", dict(state.get("node_timings") or {}))
    trace.update(updates)
    return trace


def is_stores_unavailable_state(state: GraphState | dict[str, Any]) -> bool:
    """Return True when retrieval reported store/embedding outage with no usable docs."""
    if not isinstance(state, dict) or state.get("general_knowledge_mode"):
        return False
    verification = state.get("verification") or {}
    ver_method = verification.get("method") if isinstance(verification, dict) else None
    trace = state.get("evaluation_trace") or {}
    return bool(
        state.get("stores_unavailable")
        or state.get("route_decision") == "stores_unavailable"
        or state.get("retrieval_abstain_reason") == "stores_unavailable"
        or ver_method == "stores_unavailable"
        or (isinstance(trace, dict) and trace.get("abstain_reason") == "stores_unavailable")
    )


def stores_unavailable_payload(
    state: GraphState | dict[str, Any], *, final: bool = False
) -> dict[str, Any]:
    """Build a canonical non-faithful system_error payload for store outages."""
    from app.constants import PROVIDER_UNAVAILABLE_ANSWER

    degraded = list(state.get("degraded_stores") or [])
    payload: dict[str, Any] = {
        "citations": [],
        "route_decision": "stores_unavailable",
        "is_faithful": False,
        "confidence_score": 0.0,
        "faithfulness_score": 0.0,
        "grounding_state": "system_error",
        "verification": {
            "passed": False,
            "method": "stores_unavailable",
            "abstain_cause": "system_unavailable",
            "citations_verified": False,
            "degraded_stores": degraded,
        },
        "evaluation_trace": _trace_update(
            state,  # type: ignore[arg-type]
            route_decision="stores_unavailable",
            degraded_stores=degraded,
            verification_passed=False,
        ),
    }
    if final:
        payload["final_answer"] = PROVIDER_UNAVAILABLE_ANSWER
        payload["intent"] = state.get("intent") or "QUERY"
        payload["_needs_retry"] = False
        payload["citations_verified"] = False
        payload["orphan_citations_stripped"] = False
    else:
        payload["answer"] = PROVIDER_UNAVAILABLE_ANSWER
        payload["citation_reasoning"] = {}
    return payload


async def _llm_retrieval_expansions(state: GraphState) -> list[str]:
    """Ask SpiritualConceptExpansion to propose dynamic retrieval-only reformulations."""
    if state.get("query_tier") in ("fast", "tier2_simple"):
        return []

    question = state.get("rewritten_query") or state.get("question") or ""
    if not question.strip():
        return []

    from services.spiritual_expansion import get_spiritual_concept_expansion

    llm = _services._llm_gateway or _services._ollama
    expansion_svc = get_spiritual_concept_expansion(llm_gateway=llm)

    try:
        expansions = await expansion_svc.expand_query(question)
        queries = [q for q in expansions if q and q.lower() != question.lower() and len(q) <= 240]
        return list(dict.fromkeys(queries))[:2]
    except Exception as e:
        logger.warning(f"LLM retrieval expansion failed; continuing without expansion: {e}")
        return []


def strip_cot(text: str) -> str:
    """Remove leaked reasoning scaffolding from model output before it reaches users."""
    if not text:
        return text

    cleaned = text
    # Apply CoT patterns iteratively until the text stabilises.  A single pass
    # can leave partial traces (e.g. step-2 after step-1 is removed) because the
    # regex lookahead anchors on adjacent numbered steps that no longer exist.
    for _ in range(4):  # max 4 iterations — prevents infinite loops on edge cases
        prev = cleaned
        for pattern in _COT_PATTERNS:
            cleaned = re.sub(pattern, "", cleaned, flags=re.DOTALL).strip()
        if cleaned == prev:
            break  # stable — no more changes

    # Split into paragraphs and filter out any paragraph that starts with a reasoning marker
    paragraphs = cleaned.split("\n\n")
    filtered_paragraphs = []
    for para in paragraphs:
        para_strip = para.strip()
        if not para_strip:
            continue
        para_lower = para_strip.lower()
        normalized_para = re.sub(r"^[\s\d.*#_()\[\]-]+", "", para_lower)

        is_reasoning = False
        for marker in _SARVAM_REASONING_MARKERS:
            if normalized_para.startswith(marker):
                is_reasoning = True
                break

        if not is_reasoning:
            filtered_paragraphs.append(para_strip)

    cleaned = "\n\n".join(filtered_paragraphs)

    cleaned_lower = cleaned.lower()
    for marker in _SARVAM_REASONING_MARKERS:
        idx = cleaned_lower.find(marker)
        if idx != -1 and idx > 100:
            cleaned = cleaned[:idx].strip()
            cleaned_lower = cleaned.lower()

    for marker in ["Final answer:", "Answer:", "Mukthi Guru:"]:
        idx = cleaned.lower().find(marker.lower())
        if idx != -1:
            cleaned = cleaned[idx + len(marker) :].strip()

    cleaned = _remove_repetition_loops(cleaned)
    # An answer that was only reasoning scaffolding is an EMPTY answer. Return ""
    # so each caller applies its own honest fallback; a canned apology made here
    # was indistinguishable from a real reply downstream (and promised teachings
    # that were never delivered, even for non-teaching questions).
    return cleaned


def is_indic_state(state: GraphState) -> bool:
    """Return whether graph state represents a non-English request."""
    language = str(state.get("detected_language") or "en").strip().lower()
    return bool(language and language.split("-", 1)[0] != "en")


def should_use_hyde(state: GraphState) -> bool:
    """Apply the global HyDE flag plus the conservative Indic override."""
    if not bool(getattr(settings, "rag_use_hyde", False)):
        return False
    if is_indic_state(state) and not bool(getattr(settings, "rag_indic_use_hyde", False)):
        return False
    return True


def max_rewrites_for_state(state: GraphState) -> int:
    """Return the bounded CRAG retry budget for this request state."""
    configured = max(0, int(getattr(settings, "rag_max_rewrites", 1)))
    if not is_indic_state(state):
        return configured
    indic_cap = max(0, int(getattr(settings, "rag_indic_max_rewrites", 1)))
    return min(configured, indic_cap)


def _generation_kwargs(state: GraphState) -> dict:
    """Bound generation length by routing tier while preserving room for distress care."""
    intent = state.get("intent", "FACTUAL")
    query_tier = state.get("query_tier")

    base = {}
    if intent == "DISTRESS":
        base["num_predict"] = 2048
    elif query_tier in ("fast", "tier2_simple"):
        base["num_predict"] = 150  # 1.7: aggressive cap for fast path
    elif query_tier in ("deep", "tier3_complex"):
        base["num_predict"] = 550  # 1.7: cap for deep path
    elif intent in {"FACTUAL", "QUERY"}:
        base["num_predict"] = 400  # 1.7: standard path cap
    elif intent in {"RELATIONAL", "ADVERSARIAL"}:
        base["num_predict"] = 600
    else:
        base["num_predict"] = 400

    base["max_tokens"] = base["num_predict"]

    # Temperature per graph mode (Phase 2.1)
    if query_tier in ("fast", "tier2_simple"):
        base["temperature"] = settings.generation_temp_fast
    elif query_tier in ("deep", "tier3_complex"):
        base["temperature"] = settings.generation_temp_deep
    else:
        base["temperature"] = settings.generation_temp_standard

    # Record generation metrics (Phase 2.1)
    try:
        from app.metrics import GENERATION_TEMPERATURE, GENERATION_TOP_K

        tier_label = (
            "fast"
            if query_tier in ("fast", "tier2_simple")
            else "deep"
            if query_tier in ("deep", "tier3_complex")
            else "standard"
        )
        GENERATION_TEMPERATURE.labels(strategy=tier_label).set(base.get("temperature", 0.7))
        GENERATION_TOP_K.labels(strategy=tier_label).set(base.get("num_predict", 1024))
    except Exception as _e:
        logger.debug("[rag utils] suppressed non-critical error: %s", _e)

    return base


def select_llm_model(query: str, context_len: int) -> str:
    """Determines optimal model routing to balance latency and context capacity.

    Returns model name appropriate for the configured LLM provider.
    """
    provider = getattr(settings, "llm_provider", "sarvam_cloud").lower()
    complex_enabled = getattr(settings, "sarvam_complex_routing_enabled", False)

    if provider == "sarvam_cloud":
        if not complex_enabled:
            return getattr(settings, "sarvam_cloud_model", "sarvam-30b")
        threshold = getattr(settings, "sarvam_complex_context_chars", 20000)
        if context_len >= threshold or len(query) > 2000:
            return getattr(settings, "sarvam_cloud_complex_model", "sarvam-105b")
        return getattr(settings, "sarvam_cloud_model", "sarvam-30b")

    elif provider == "openrouter":
        # Use the configured generation model; deepseek/deepseek-chat is the default.
        return getattr(settings, "openrouter_generation_model", "deepseek/deepseek-chat")

    elif provider == "nim":
        return getattr(settings, "nim_generation_model", "minimaxai/minimax-m2.7")

    # Default fallback
    return getattr(settings, "sarvam_cloud_model", "sarvam-30b")


def stable_document_key(doc: dict[str, Any]) -> str:
    """Return a process-independent identity for fusion and deduplication.

    Retrieval adapters create fresh dictionaries for the same point, so object
    identity is not a valid cross-channel key. Prefer immutable source/chunk
    identifiers when available and otherwise hash a canonical source/text tuple.
    Scores and transient transport fields are intentionally excluded.
    """
    metadata = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    payload = doc.get("payload") if isinstance(doc.get("payload"), dict) else {}

    def _first(*names: str) -> Any:
        for name in names:
            value = doc.get(name)
            if value not in (None, ""):
                return value
            value = metadata.get(name)
            if value not in (None, ""):
                return value
            value = payload.get(name)
            if value not in (None, ""):
                return value
        return None

    identity = {
        "point_id": _first("point_id", "id", "chunk_id", "document_id"),
        "source_id": _first("source_id", "video_id", "source", "source_url", "url"),
        "source_version": _first("source_version", "release_id", "version"),
        "chunk_index": _first("chunk_index", "chunk_number", "offset"),
        "text": str(doc.get("text") or doc.get("content") or ""),
    }
    canonical = json.dumps(identity, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _rrf_docs(ranked_lists: list[list[dict]], k: int = 60) -> list[dict]:
    """Apply Reciprocal Rank Fusion using deterministic document identities."""
    id_to_doc: dict[str, dict] = {}
    id_rankings: list[list[str]] = []

    for ranked_list in ranked_lists:
        id_list: list[str] = []
        for doc in ranked_list:
            key = stable_document_key(doc)
            id_to_doc.setdefault(key, doc)
            id_list.append(key)
        id_rankings.append(id_list)

    sorted_ids = _reciprocal_rank_fusion(id_rankings, k=k)
    return [id_to_doc[key] for key in sorted_ids]


def _dbsf_docs(ranked_lists: list[list[dict]]) -> list[dict]:
    """Apply Distribution-Based Score Fusion (DBSF) over ranked document lists.

    Normalizes scores per list using mean and 3*std spread, then sums normalized
    scores across lists for each document identity.
    """
    id_to_doc: dict[str, dict] = {}
    combined_scores: dict[str, float] = {}

    for ranked_list in ranked_lists:
        if not ranked_list:
            continue
        scores = [float(d.get("score", 0.0) or 0.0) for d in ranked_list]
        n = len(scores)
        mean_score = sum(scores) / n if n > 0 else 0.0
        variance = sum((s - mean_score) ** 2 for s in scores) / n if n > 0 else 0.0
        std_score = variance**0.5

        for doc in ranked_list:
            key = stable_document_key(doc)
            id_to_doc.setdefault(key, doc)
            raw_score = float(doc.get("score", 0.0) or 0.0)
            if std_score > 1e-6:
                norm_score = max(
                    0.0, min(1.0, (raw_score - (mean_score - 3 * std_score)) / (6 * std_score))
                )
            else:
                norm_score = 0.5
            combined_scores[key] = combined_scores.get(key, 0.0) + norm_score

    sorted_keys = sorted(combined_scores.keys(), key=lambda k: combined_scores[k], reverse=True)
    return [id_to_doc[k] for k in sorted_keys]


def _fuse_docs(ranked_lists: list[list[dict]], strategy: str = "rrf", k: int = 60) -> list[dict]:
    """Universal Fusion wrapper supporting RRF (Reciprocal Rank Fusion) and DBSF (Distribution-Based Score Fusion)."""
    if str(strategy).lower() == "dbsf":
        return _dbsf_docs(ranked_lists)
    return _rrf_docs(ranked_lists, k=k)


def _generation_route(state: GraphState, context_chars: int = 0) -> dict:
    """Select generation model via config, not benchmark-answer hardcoding.

    Works with any configured LLM provider (sarvam_cloud, openrouter, ollama).
    """
    kwargs = _generation_kwargs(state)
    provider = getattr(settings, "llm_provider", "unknown")
    decision = state.get("query_tier") or "default"

    question = state.get("rewritten_query") or state.get("question", "")
    model = select_llm_model(question, context_chars)

    complex_enabled = getattr(settings, "sarvam_complex_routing_enabled", False)
    is_complex = state.get("query_tier") in ("deep", "tier3_complex") or bool(
        state.get("is_complex")
    )
    is_high_risk = state.get("intent") in {"ADVERSARIAL", "RELATIONAL"}

    # Provider-specific complex model routing
    if complex_enabled and (is_complex or is_high_risk):
        if provider == "sarvam_cloud":
            complex_model = getattr(settings, "sarvam_cloud_complex_model", "")
        elif provider == "openrouter":
            complex_model = getattr(settings, "openrouter_generation_model", "")
        else:
            complex_model = ""
        if complex_model:
            model = complex_model
            decision = "complex_model"

    # Set model for ALL providers (not just sarvam_cloud)
    if model:
        kwargs["model"] = model

    kwargs["_route_metadata"] = {
        "model_used": model,
        "model_provider": provider,
        "route_decision": decision,
    }
    return kwargs


def _extract_source_id(citation_str: str) -> str | None:
    """Extract a canonical source identifier from a citation URL.
    For YouTube: returns the video ID. For other URLs: returns netloc+path."""
    if not citation_str or not isinstance(citation_str, str):
        return None
    # YouTube ID
    import re

    m = re.search(r"[?&]v=([^&]+)", citation_str)
    if m:
        return m.group(1)
    # Direct timestamp or /watch/ URLs
    m = re.search(r"youtu\.be/([^/?&]+)", citation_str)
    if m:
        return m.group(1)
    # Generic: strip query params, use netloc+path
    from urllib.parse import urlparse

    try:
        parsed = urlparse(citation_str)
        return f"{parsed.netloc}{parsed.path}"
    except Exception:
        return citation_str


def enforce_source_diversity(
    citations: list[dict | str], min_distinct: int = 2
) -> list[dict | str]:
    """Ensure top citations draw from at least min_distinct sources.
    Works with both dict docs (source_id/video_id) and plain URL strings."""
    if not citations or len(citations) < min_distinct:
        return list(citations)

    top = list(citations[:3])
    sources: set[str | None] = set()
    for c in top:
        if isinstance(c, dict):
            sid = c.get("source_id") or c.get("video_id")
            sources.add(sid)
        else:
            sources.add(_extract_source_id(c))

    # Remove None from set
    distinct = {s for s in sources if s}
    if len(distinct) >= min_distinct:
        return list(citations)

    # Promote a citation from a different source into the top-3
    result = list(citations)
    existing: set[str | None] = set()
    for c in top:
        existing.add(
            _extract_source_id(c)
            if not isinstance(c, dict)
            else (c.get("source_id") or c.get("video_id"))
        )

    for i, c in enumerate(result[3:], start=3):
        sid = (
            _extract_source_id(c)
            if not isinstance(c, dict)
            else (c.get("source_id") or c.get("video_id"))
        )
        if sid and sid not in existing:
            result.insert(2, result.pop(i))
            break

    return result


_CITE_MARKER_RE = re.compile(r"\[\[CITE:(\d{1,3})\]\]")


def remap_citation_markers(answer: str, relevant_docs: list[dict], final_citations: list) -> str:
    """Rewrite inline [N] markers so they point at `final_citations` positions.

    [N] markers are generated (by `_cite_sentences` and the [Source: Title]
    conversion in format_final_answer) using 1-based position in the RAW
    `relevant_docs` list. But the `citations` array actually sent to the
    frontend is a DIFFERENT list — `_grounded_citation_urls` drops docs
    without a resolvable URL (shifting positions), and `enforce_source_diversity`
    reorders the top 3 for variety (also shifting positions) — both AFTER the
    markers are already baked into the text. Without this remap, [N] in the
    answer can point at the wrong entry in the citations array the frontend
    indexes into. Call once, after `final_citations` is fully finalized
    (post-injection, post-diversity, post-stringification).
    """
    if not answer or "[" not in answer:
        return answer

    final_urls = [
        (c.get("url") or c.get("source")) if isinstance(c, dict) else c for c in final_citations
    ]

    def _replace(m: re.Match) -> str:
        n = int(m.group(1))
        if n < 1 or n > len(relevant_docs):
            logger.debug("dropping out-of-range citation index [%d]", n)
            return ""
        url = (relevant_docs[n - 1].get("source_url") or "").strip()
        if not url:
            return ""  # this doc never had a citable URL; marker shouldn't exist
        try:
            new_pos = final_urls.index(url) + 1
        except ValueError:
            return ""  # dropped from the final citations list (e.g. deduped)
        return f"[{new_pos}]"

    return _CITE_MARKER_RE.sub(_replace, answer)


def _persist_trace_span(
    request_id: str,
    node_name: str,
    start_time: float,
    duration_ms: float,
    status: str = "ok",
    metadata: dict = None,
) -> None:
    """Persist a trace span to the telemetry DB asynchronously (fire-and-forget)."""
    if not request_id:
        return
    try:
        from datetime import datetime

        from app.telemetry_db import _get_client

        client = _get_client()
        if not client:
            return

        span_id = str(uuid.uuid4())
        end_time = start_time + (duration_ms / 1000.0)

        span_payload = {
            "id": span_id,
            "query_id": request_id,
            "name": node_name,
            "start_ms": round(start_time * 1000),
            "end_ms": round(end_time * 1000),
            "duration_ms": round(duration_ms, 1),
            "status": status,
            "metadata": metadata or {},
            "created_at": datetime.now(UTC).isoformat(),
        }

        import asyncio

        def _insert():
            try:
                client.table("trace_spans").insert(span_payload).execute()
            except Exception as insert_err:
                logger.debug(
                    "trace_spans insert failed for query_id=%s node=%s: %s",
                    request_id,
                    node_name,
                    insert_err,
                )

        try:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, _insert)
        except RuntimeError:
            import threading

            threading.Thread(target=_insert, daemon=True).start()
    except Exception as span_err:
        logger.debug("_persist_trace_span setup failed for node=%s: %s", node_name, span_err)


# Nodes whose job is to decide whether an answer is grounded. When one of them
# raises, the generic fallback below used to return no verdict at all, so the
# graph kept whatever verdict was already in state -- often the fast-tier
# check's pass from generate_answer, or reflection's. A verifier that crashed
# then read as a verifier that passed. Manus hard stop: verification
# exceptions must abstain.
_VERDICT_NODES = frozenset({"reflect_on_answer", "verify_answer", "combined_grade_and_verify"})


def _failclosed_verdict(node_name: str) -> dict:
    if node_name not in _VERDICT_NODES:
        return {}
    return {
        "is_faithful": False,
        "hallucination_flag": True,
        "faithfulness_score": None,
        "confidence_score": 0.0,
        "citations_verified": False,
        "verification": {
            "passed": False,
            "method": f"{node_name}_error_failclosed",
            "citations_verified": False,
        },
    }


def log_metrics(func):
    """Decorator to log execution time of nodes and record into GraphState.node_timings.

    Also implements per-node error boundaries (Phase 2.2): if a node raises,
    the error is caught, logged, and a fallback result is returned instead of
    crashing the entire pipeline.
    """
    import inspect

    if not inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        def sync_wrapper(state: GraphState, *args, **kwargs):
            start = time.time()
            node_name = func.__name__
            request_id = state.get("request_id")
            log_extra = {"request_id": request_id} if request_id else {}

            try:
                result = func(state, *args, **kwargs)
            except Exception as e:
                duration = time.time() - start
                duration_ms = round(duration * 1000, 1)
                logger.error(
                    f"Node '{node_name}' failed after {duration:.4f}s ({duration_ms}ms): {e}",
                    extra=log_extra,
                    exc_info=True,
                )
                from app.metrics import NODE_ERROR_TOTAL, NODE_FALLBACK_TOTAL

                try:
                    NODE_ERROR_TOTAL.labels(node=node_name).inc()
                    NODE_FALLBACK_TOTAL.labels(node=node_name).inc()
                except Exception as _e:
                    logger.debug("[rag utils] suppressed non-critical error: %s", _e)
                fallback = {
                    "error": str(e),
                    "node": node_name,
                    "fallback": True,
                    "node_timings": {node_name: duration_ms},
                }
                result = {
                    "relevant_docs": state.get("relevant_docs") or [],
                    "reranked_docs": state.get("reranked_docs") or [],
                    "documents": state.get("documents") or [],
                    "answer": state.get("answer"),
                    "citations": state.get("citations") or [],
                    "final_answer": state.get("final_answer"),
                }
                result.update(fallback)
                result.update(_failclosed_verdict(node_name))

                _persist_trace_span(
                    request_id, node_name, start, duration_ms, "error", {"error": str(e)}
                )
                return result

            duration = time.time() - start
            duration_ms = round(duration * 1000, 1)

            logger.info(
                f"Node '{node_name}' finished in {duration:.4f}s ({duration_ms}ms)", extra=log_extra
            )

            try:
                PIPELINE_STAGE_LATENCY.labels(stage=node_name).observe(duration)
            except Exception as _e:
                logger.debug("[rag utils] suppressed non-critical error: %s", _e)

            metrics = state.get("metrics") or {}
            metrics[node_name] = duration

            node_timings_update = {node_name: duration_ms}

            if isinstance(result, dict):
                existing_metrics = result.get("metrics", {})
                existing_metrics.update(metrics)
                result["metrics"] = existing_metrics
                existing_timings = result.get("node_timings", {})
                existing_timings.update(node_timings_update)
                result["node_timings"] = existing_timings

            _persist_trace_span(
                request_id,
                node_name,
                start,
                duration_ms,
                "ok",
                {"query_tier": state.get("query_tier")},
            )

            return result

        return sync_wrapper

    @functools.wraps(func)
    async def async_wrapper(state: GraphState, *args, **kwargs):
        start = time.time()
        node_name = func.__name__
        request_id = state.get("request_id")
        log_extra = {"request_id": request_id} if request_id else {}

        try:
            result = await func(state, *args, **kwargs)
        except Exception as e:
            duration = time.time() - start
            duration_ms = round(duration * 1000, 1)
            logger.error(
                f"Node '{node_name}' failed after {duration:.4f}s ({duration_ms}ms): {e}",
                extra=log_extra,
                exc_info=True,
            )
            from app.metrics import NODE_ERROR_TOTAL, NODE_FALLBACK_TOTAL

            try:
                NODE_ERROR_TOTAL.labels(node=node_name).inc()
                NODE_FALLBACK_TOTAL.labels(node=node_name).inc()
            except Exception as _e:
                logger.debug("[rag utils] suppressed non-critical error: %s", _e)
            fallback = {
                "error": str(e),
                "node": node_name,
                "fallback": True,
                "node_timings": {node_name: duration_ms},
            }
            result = {
                "relevant_docs": state.get("relevant_docs") or [],
                "reranked_docs": state.get("reranked_docs") or [],
                "documents": state.get("documents") or [],
                "answer": state.get("answer"),
                "citations": state.get("citations") or [],
                "final_answer": state.get("final_answer"),
            }
            result.update(fallback)
            result.update(_failclosed_verdict(node_name))

            # Persist failed span
            _persist_trace_span(
                request_id, node_name, start, duration_ms, "error", {"error": str(e)}
            )
            return result

        duration = time.time() - start
        duration_ms = round(duration * 1000, 1)

        logger.info(
            f"Node '{node_name}' finished in {duration:.4f}s ({duration_ms}ms)", extra=log_extra
        )

        try:
            PIPELINE_STAGE_LATENCY.labels(stage=node_name).observe(duration)
        except Exception as _e:
            logger.debug("[rag utils] suppressed non-critical error: %s", _e)

        metrics = state.get("metrics") or {}
        metrics[node_name] = duration

        node_timings_update = {node_name: duration_ms}

        if isinstance(result, dict):
            existing_metrics = result.get("metrics", {})
            existing_metrics.update(metrics)
            result["metrics"] = existing_metrics
            existing_timings = result.get("node_timings", {})
            existing_timings.update(node_timings_update)
            result["node_timings"] = existing_timings

        # Persist successful span
        _persist_trace_span(
            request_id, node_name, start, duration_ms, "ok", {"query_tier": state.get("query_tier")}
        )

        return result

    return async_wrapper


def _require_state(state: GraphState, required: list[str]) -> Optional[dict]:
    """Helper to enforce node contracts. Returns an error dict if keys are missing."""
    missing = [k for k in required if k not in state]
    if missing:
        logger.error(f"NodeContractError: missing required keys: {missing}")
        return {"error": f"NodeContractError: missing required keys: {missing}"}
    return None


def _verify_inline_citations(
    answer: str,
    retrieved_docs: list,
    claims_verified_grounded: bool = False,
    faithfulness_score: float | None = None,
    unsupported_count: int | None = None,
) -> tuple[str, bool, int]:
    """Resolve inline citation markers, strip orphans, and verify paragraph grounding.

    Supports both [[CITE:N]] and [N] marker patterns.  Delegates marker
    resolution/grounding to services.citation_service, then strips any
    remaining unresolvable markers from the text.

    Returns (cleaned_answer, citations_verified, orphan_citations_stripped_count).
    """
    if not answer:
        return answer, True, 0
    if (
        "[[CITE:" not in answer
        and "[^" not in answer
        and not re.search(r"(?<!\[)\[\d{1,3}\](?!\[)", answer)
    ):
        # Loophole close: docs were retrieved but the answer cites none of
        # them — never report verified for an uncited grounded-context answer.
        if retrieved_docs:
            return answer, False, 0
        return answer, True, 0

    from services.citation_service import _check_grounding, resolve, strip_orphan_markers

    marker_pattern = r"\[\[CITE:\d{1,3}\]\]|(?<!\[)\[\d{1,3}\](?!\[)"
    orig_markers = len(re.findall(marker_pattern, answer))

    # citation_service functions use [^N] markers, not [[CITE:N]].
    # Normalize bare [N] and [[CITE:N]] → [^N] before delegation, then normalize back.
    def _normalize_in(t):
        return re.sub(
            r"\[\[CITE:(\d{1,3})\]\]", r"[^\1]", re.sub(r"(?<!\[)\[(\d{1,3})\](?!\[)", r"[^\1]", t)
        )

    def _normalize_out(t):
        return re.sub(r"\[\^(\d{1,3})\]", r"[[CITE:\1]]", t)

    normalized = _normalize_in(answer)

    # Phase 1: identify orphan citation indices before stripping
    doc_count = len(retrieved_docs)
    all_cite_nums = set(int(m.group(1)) for m in re.finditer(r"\[\^(\d{1,3})\]", normalized))
    orphan_nums = set()
    for n in all_cite_nums:
        if n < 1 or n > doc_count:
            orphan_nums.add(n)
        elif not (
            retrieved_docs[n - 1].get("source_url") or retrieved_docs[n - 1].get("url") or ""
        ).strip():
            orphan_nums.add(n)

    # Phase 2: split into alternating text/marker segments and rebuild,
    # dropping orphan marker segments together with the text they claim
    # (text preceding the orphan marker).
    segments = re.split(r"(\[\^\d{1,3}\])", normalized)
    rebuilt_normalized_parts = []
    for j, seg in enumerate(segments):
        if j % 2 == 0:
            rebuilt_normalized_parts.append(seg)
        else:
            n = int(re.search(r"\d{1,3}", seg).group())
            if n in orphan_nums:
                if rebuilt_normalized_parts:
                    rebuilt_normalized_parts.pop()
            else:
                rebuilt_normalized_parts.append(seg)

    cleaned_normalized = "".join(rebuilt_normalized_parts)

    # Phase 3: strip any remaining orphan markers from the cleaned text
    stripped = _normalize_out(strip_orphan_markers(cleaned_normalized, retrieved_docs))
    stripped_markers = len(re.findall(marker_pattern, stripped))
    orphan_citations_stripped = max(0, orig_markers - stripped_markers)

    # Phase 4: verify grounding on the remaining text
    resolved = resolve(
        _normalize_in(stripped),
        retrieved_docs,
        claims_verified_grounded=claims_verified_grounded,
        faithfulness_score=faithfulness_score,
        unsupported_count=unsupported_count,
    )
    citations_verified = resolved.grounded

    if citations_verified and not _check_grounding(
        _normalize_in(stripped),
        retrieved_docs,
        claims_verified_grounded=claims_verified_grounded,
        faithfulness_score=faithfulness_score,
        unsupported_count=unsupported_count,
    ):
        citations_verified = False

    return stripped, citations_verified, orphan_citations_stripped

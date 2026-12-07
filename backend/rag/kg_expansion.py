"""KG-RAG query expansion via Neo4j ontology traversal (Task E4.2).

One function — `expand_query_with_ontology(query, neo4j_driver)` — finds
spiritual concepts mentioned in the query and returns their Neo4j
neighbors (sub-concepts, synonyms, related practices) so retrieval can
also surface docs tagged with those neighbors.

Ponytail: one Cypher query + one function. LightRAG already does graph
retrieval (`services/lightrag_service.py`); this is explicit ontology
traversal for sub-concept/hierarchical expansion (e.g. "karma" -> also
retrieve docs tagged with "Dharma", "prarabdha karma").

Wired into the retrieval node's query expansion alongside
`expand_query_with_synonyms`.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# Reuse the canonical synonyms map so we recognize concept aliases in queries.
try:
    from rag.nodes.utils import DOCTRINE_SYNONYMS
except Exception:  # pragma: no cover — defensive at import time
    DOCTRINE_SYNONYMS = {}

# Seeded ontology concepts (from app/db/seed_ontology.py) — used as the
# canonical match list when scanning the query. Kept inline to avoid a
# cross-module import cycle; seed_ontology.py is a runner, not a lib.
_SEEDED_CONCEPTS = [
    "Karma",
    "Dharma",
    "Consciousness",
    "Beautiful State",
    "Suffering",
    "Suffering State",
    "Moksha",
    "Universal Intelligence",
    "Inner Stillness",
    "Self-Centric Thinking",
    "Warring Self",
    "Shrinking Self",
    "Destructive Self",
    "Inert Self",
    "Deeksha",
    "Ekam",
    "Oneness",
    "Four Sacred Secrets",
    "Spiritual Vision",
    "Science of Purification",
    "Truth of Suffering",
    "Dissolving into the Beautiful State",
    "Heart Awakening",
    "Heart Explosion",
    "Compassion",
    "Intuition",
    "Awakening",
    "Grace",
    "Surrender",
    "Presence",
    "Inner Truth",
    "Collective Meditation",
    "Divine Manifest",
    "Divine Unmanifest",
    "Synchronicity",
    "Prosperity",
    "Karmic Clearing",
    "Serene Mind",
    "Soul Sync",
    "Three Questions",
    "Serene Mind Flame",
    "Relationship",
    "Relationships",
    "Relationship Healing",
    "True Relationships",
    "Hurt",
    "Emotional Hurt",
    "Dissolving Hurt",
    "Overcoming Hurt",
    "Forgiveness",
    "Healing",
    "Connection",
]
_SEEDED_PRACTICES = [
    "Meditation",
    "Yoga",
    "Serene Mind",
    "Soul Sync",
    "Three Question Meditation",
    "Inner Stillness Practice",
    "Collective Meditation Practice",
    "Kriya Practice",
    "Heart Awakening Practice",
    "Four Sacred Secrets Practice",
]
_SEEDED_TEACHERS = [
    "Sadhguru",
    "Sri Amma Bhagavan",
    "ISKCON",
    "Sri Preethaji",
    "Sri Krishnaji",
    "Ekam",
    "O&O Academy",
    "Mukthi Guru",
]

# Ponytail: one Cypher query. Traverses any relationship type out of the
# matched concept, covering EXPOUNDS, PRACTICE_FOR, CONTRASTS_WITH,
# SYNONYMOUS_WITH, and LightRAG's generic relationships. Returns neighbor
# entity_ids. `LIMIT 20` bounds the expansion so a hub concept can't
# explode the query.
_NEIGHBOR_CYPHER = """
MATCH (n {entity_id: $concept})-[r]-(neighbor)
WHERE neighbor.entity_id IS NOT NULL
RETURN DISTINCT neighbor.entity_id AS neighbor
LIMIT 20
"""


def _concept_token(name: str) -> str:
    return name.lower()


def resolve_concepts_in_query(query: str) -> list[str]:
    """Synchronous compatibility helper; async request paths use the async resolver below.

    When called from an already-running event loop, the synchronous ontology
    wrapper intentionally degrades to token fallback. Do not use this helper
    from async retrieval code.
    """
    found = list(_find_concepts_in_query(query))
    try:
        from services.ontology_resolver import resolve_query_concepts_llm

        for concept in resolve_query_concepts_llm(query):
            if concept and concept not in found:
                found.append(concept)
    except Exception as exc:
        logger.debug("[KGExpansion] Synchronous concept resolution failed: %s", exc)
    return found


async def resolve_concepts_in_query_async(
    query: str,
    *,
    timeout_s: float = 0.75,
    allow_dynamic: bool = True,
) -> list[str]:
    """Resolve query concepts without blocking or creating a nested event loop.

    Deterministic canonical matches are always retained. Dynamic LLM resolution
    is opt-in because it adds provider latency/cost; its result is bounded and
    additive, never a replacement for the known ontology matches.
    """
    found = list(_find_concepts_in_query(query))
    try:
        from app.config import settings as app_settings

        enabled = bool(getattr(app_settings, "kg_dynamic_concept_resolution_enabled", False))
    except Exception as exc:
        logger.debug(
            "[KGExpansion] Dynamic concept setting unavailable; using token matches: %s",
            exc,
        )
        enabled = False
    if not allow_dynamic or not enabled or not query.strip():
        return found

    try:
        from services.ontology_resolver import resolve_query_concepts_llm_async

        dynamic = await resolve_query_concepts_llm_async(
            query,
            timeout_s=max(0.01, float(timeout_s)),
        )
        for concept in dynamic:
            if isinstance(concept, str) and concept.strip() and concept not in found:
                found.append(concept.strip())
            if len(found) >= 10:
                break
    except Exception as exc:
        logger.debug("[KGExpansion] Async dynamic concept resolution failed: %s", exc)
    return found


def _find_concepts_in_query(query: str) -> list[str]:
    """Find seeded concepts / practices / teachers + synonym aliases in the query.

    Returns canonical names (as stored in Neo4j via seed_ontology) so the
    Cypher lookup hits. Case-insensitive token match.
    """
    if not query:
        return []
    q_lower = query.lower()
    found: list[str] = []
    seen: set[str] = set()

    def _check(canonical: str, aliases: list[str]) -> None:
        if canonical in seen:
            return
        # Match the canonical name or any alias as a substring (word-ish).
        tokens = [canonical.lower()] + [a.lower() for a in aliases]
        for tok in tokens:
            # word-boundary match to avoid false positives like "is" in "this"
            if re.search(rf"\b{re.escape(tok)}\b", q_lower):
                found.append(canonical)
                seen.add(canonical)
                return

    for c in _SEEDED_CONCEPTS:
        _check(c, DOCTRINE_SYNONYMS.get(c.lower(), []))
    for p in _SEEDED_PRACTICES:
        _check(p, DOCTRINE_SYNONYMS.get(p.lower(), []))
    for t in _SEEDED_TEACHERS:
        _check(t, DOCTRINE_SYNONYMS.get(t.lower(), []))
    return found


try:
    from app.config import settings
except Exception:
    settings = None

from services.ontology_exporter import (
    _edge_scope_predicate,
    _is_governed_or_enforced,  # noqa: F401  re-exported: rag/nodes/tools.py imports it from here
    _node_scope_predicate,
    _resolve_graph_scope,
)


async def expand_query_via_kg(
    query: str,
    neo4j_driver: Any,
    *,
    max_hops: int | None = None,
    max_entities: int | None = None,
    timeout: float | None = None,
    allow_dynamic_concepts: bool = True,
    tenant_id: str | None = None,
    corpus_id: str | None = None,
) -> list[str]:
    """Execute Neo4j graph ontology expansion bounded by hops, entity limit, and timeout.

    Concurrently expands concepts mentioned in the query using Neo4j ontology traversal.
    Strict fail-open error handling ensures a degraded or offline Neo4j never blocks retrieval.

    Args:
        query: The user or sub-query string.
        neo4j_driver: A neo4j.Driver (sync). Wrapped in asyncio.to_thread.
            None -> returns [] (fail-open skip when Neo4j offline).
        max_hops: Maximum traversal hops (bounded by kg_max_hops, max 2).
        max_entities: Maximum neighbor entity IDs returned (bounded by kg_max_entities, max 20).
        timeout: Timeout in seconds for graph query execution (defaults to kg_ontology_expansion_timeout, 2.0s).

    Returns:
        List of distinct neighbor entity IDs (e.g. ["Dharma", "Universal Intelligence"]).
        Never raises — logs and returns [] on any timeout or failure (fail-open).
    """
    if not query or neo4j_driver is None:
        return []

    resolved = _resolve_graph_scope(tenant_id=tenant_id, corpus_id=corpus_id)
    if resolved is None:
        logger.debug(
            "[KGExpansion] Missing explicit (tenant_id, corpus_id) scope in governed mode; failing closed"
        )
        return []
    active_tenant_id, active_corpus_id, allow_legacy_null = resolved

    default_hops = getattr(settings, "kg_max_hops", 2) if settings else 2
    default_entities = getattr(settings, "kg_max_entities", 20) if settings else 20
    default_timeout = getattr(settings, "kg_ontology_expansion_timeout", 2.0) if settings else 2.0
    timeout_val = max(0.01, float(timeout if timeout is not None else default_timeout))
    deadline = asyncio.get_running_loop().time() + timeout_val
    concept_timeout = min(
        float(getattr(settings, "kg_dynamic_concept_resolution_timeout_s", 0.75))
        if settings
        else 0.75,
        max(0.01, timeout_val * 0.4),
    )
    try:
        concepts = await resolve_concepts_in_query_async(
            query,
            timeout_s=concept_timeout,
            allow_dynamic=allow_dynamic_concepts,
        )
    except Exception as exc:
        logger.debug("[KGExpansion] Concept resolution failed open: %s", exc)
        concepts = _find_concepts_in_query(query)
    if not concepts:
        return []

    hops_val = max_hops if max_hops is not None else default_hops
    hops_clamped = min(max(1, int(hops_val)), 2)

    limit_val = max_entities if max_entities is not None else default_entities
    limit_clamped = min(max(1, int(limit_val)), 20)

    has_corpus = active_corpus_id is not None
    seed_pred = _node_scope_predicate(
        "n", has_corpus=has_corpus, allow_legacy_null=allow_legacy_null
    )
    edge_pred = _edge_scope_predicate(
        "r", has_corpus=has_corpus, allow_legacy_null=allow_legacy_null
    )
    neighbor_pred = _node_scope_predicate(
        "neighbor", has_corpus=has_corpus, allow_legacy_null=allow_legacy_null
    )
    path_nodes_pred = _node_scope_predicate(
        "node", has_corpus=has_corpus, allow_legacy_null=allow_legacy_null
    )
    path_edges_pred = _edge_scope_predicate(
        "rel", has_corpus=has_corpus, allow_legacy_null=allow_legacy_null
    )

    cypher = (
        (
            "MATCH (n {entity_id: $concept})-[r]-(neighbor) "
            f"WHERE {seed_pred} AND {edge_pred} AND {neighbor_pred} "
            "AND neighbor.entity_id IS NOT NULL AND neighbor.entity_id <> $concept "
            "RETURN DISTINCT neighbor.entity_id AS neighbor "
            "LIMIT $limit"
        )
        if hops_clamped == 1
        else (
            f"MATCH path = (n {{entity_id: $concept}})-[*1..{hops_clamped}]-(neighbor) "
            f"WHERE ALL(node IN nodes(path) WHERE {path_nodes_pred}) "
            f"AND ALL(rel IN relationships(path) WHERE {path_edges_pred}) "
            "AND neighbor.entity_id IS NOT NULL AND neighbor.entity_id <> $concept "
            "RETURN DISTINCT neighbor.entity_id AS neighbor "
            "LIMIT $limit"
        )
    )

    def _run() -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        with neo4j_driver.session() as session:
            for concept in concepts:
                try:
                    result = session.run(
                        cypher,
                        concept=concept,
                        limit=limit_clamped,
                        tenant_id=active_tenant_id,
                        **({"corpus_id": active_corpus_id} if active_corpus_id else {}),
                    )
                    for rec in result:
                        neighbor = rec.get("neighbor")
                        if neighbor and neighbor not in seen and neighbor not in concepts:
                            seen.add(neighbor)
                            out.append(neighbor)
                            if len(out) >= limit_clamped:
                                return out
                except Exception as e:
                    logger.warning(f"expand_query_via_kg: Cypher failed for '{concept}': {e}")
        return out

    try:
        remaining_s = max(0.01, deadline - asyncio.get_running_loop().time())
        return await asyncio.wait_for(asyncio.to_thread(_run), timeout=remaining_s)
    except TimeoutError:
        logger.warning(
            f"expand_query_via_kg timed out after {timeout_val:.2f}s; continuing without neighbor terms"
        )
        return []
    except Exception as e:
        logger.warning(f"expand_query_via_kg failed (non-fatal): {e}")
        return []


async def expand_query_with_ontology(
    query: str,
    neo4j_driver: Any,
    *,
    max_neighbors: int = 10,
    tenant_id: str | None = None,
    corpus_id: str | None = None,
) -> list[str]:
    """Return ontology-neighbor terms to broaden the query (backward compatible)."""
    return await expand_query_via_kg(
        query,
        neo4j_driver,
        max_hops=1,
        max_entities=max_neighbors,
        tenant_id=tenant_id,
        corpus_id=corpus_id,
    )


_orig_expand_query_with_ontology = expand_query_with_ontology


def augment_query(query: str, neighbors: list[str]) -> str:
    """Append neighbor terms to a query string (used by retrieval expansion).

    Ponytail: one-liner helper. Keeps the original query intact and adds
    neighbor terms as extra retrieval keywords so Qdrant hits docs tagged
    with sub-concepts.
    """
    if not neighbors:
        return query
    return f"{query} {' '.join(neighbors)}"


def fetch_doctrine_subgraph(
    concepts: list[str],
    neo4j_driver: Any,
    limit: int = 10,
    *,
    tenant_id: str | None = None,
    corpus_id: str | None = None,
) -> str:
    """Retrieve doctrine context from Memgraph for concepts and format as concise text."""
    if not concepts or neo4j_driver is None:
        return ""
    resolved = _resolve_graph_scope(tenant_id=tenant_id, corpus_id=corpus_id)
    if resolved is None:
        logger.debug(
            "[kg_expansion] fetch_doctrine_subgraph missing explicit scope; failing closed"
        )
        return ""
    active_tenant_id, active_corpus_id, allow_legacy_null = resolved
    default_corpus = (
        getattr(settings, "default_corpus_id", "askmukthiguru") if settings else "askmukthiguru"
    ) or "askmukthiguru"
    eff_corpus = active_corpus_id or default_corpus.strip()
    c_pred = _node_scope_predicate("c", has_corpus=True, allow_legacy_null=allow_legacy_null)
    r_pred = _edge_scope_predicate("r", has_corpus=True, allow_legacy_null=allow_legacy_null)
    m_pred = _node_scope_predicate("m", has_corpus=True, allow_legacy_null=allow_legacy_null)
    try:
        query = (
            f"MATCH (c) WHERE (c.entity_id IN $concepts OR c.name IN $concepts) AND {c_pred} "
            f"OPTIONAL MATCH (c)-[r]-(m) WHERE {r_pred} AND {m_pred} "
            "RETURN coalesce(c.name, c.entity_id) AS concept, c.description AS description, "
            "type(r) AS rel, coalesce(m.name, m.entity_id) AS related "
            "LIMIT $limit"
        )
        with neo4j_driver.session() as session:
            records = session.run(
                query,
                concepts=concepts,
                limit=limit,
                tenant_id=active_tenant_id,
                corpus_id=eff_corpus,
            ).data()
        if not records:
            return ""
        doctrine_lines = []
        seen_concepts = set()
        for r in records:
            c_name = r.get("concept")
            if c_name and c_name not in seen_concepts:
                seen_concepts.add(c_name)
                desc = (r.get("description") or "").strip()
                if desc:
                    first_sentence = desc.split(". ")[0] + "."
                    doctrine_lines.append(f"- **{c_name}**: {first_sentence}")
            rel = r.get("rel")
            target = r.get("related")
            if rel and target and rel != "DIRECTED":
                doctrine_lines.append(f"  * {c_name} {rel.lower().replace('_', ' ')} {target}")
        return "\n".join(doctrine_lines)
    except Exception as exc:
        logger.debug("[kg_expansion] fetch_doctrine_subgraph failed: %s", exc)
        return ""


if __name__ == "__main__":
    # Self-check — no live Neo4j needed. Exercise concept-finding only.
    q = "What does Sadhguru say about karma and the beautiful state?"
    concepts = _find_concepts_in_query(q)
    assert "Sadhguru" in concepts, f"Sadhguru not found: {concepts}"
    assert "Karma" in concepts, f"Karma not found: {concepts}"
    assert "Beautiful State" in concepts, f"Beautiful State not found: {concepts}"
    # No-match case
    assert _find_concepts_in_query("what is the weather") == []
    # None driver -> []
    import asyncio as _a

    out = _a.run(expand_query_with_ontology(q, None))
    assert out == []
    # augment helper
    assert augment_query("karma", ["Dharma"]) == "karma Dharma"
    assert augment_query("karma", []) == "karma"
    print(f"kg_expansion self-check OK — found concepts: {concepts}")

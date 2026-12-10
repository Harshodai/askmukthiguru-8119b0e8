"""Query decomposition and hybrid document retrieval nodes."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Any, Optional, cast

from langchain_core.runnables import RunnableConfig

from app.constants import IntentType
from app.metrics import (
    COVERAGE_GAP_TOTAL,
    GUARDRAILS_BLOCKED,
    RETRIEVAL_SCORE_HISTOGRAM,
)
from app.tracing import rag_span, trace_rag_node
from app.workflow_telemetry import workflow_span
from domain.spiritual_ontology import resolve_teacher_domain
from guardrails.lightweight_handler import contains_prompt_injection
from rag.context_graph import plan_context_graph
from rag.corpus_scope import CorpusScope
from rag.states import GraphState
from rag.timeout_utils import get_node_timeout
from rag.tree_navigator import navigate_tree
from services.embedding_service import EmbeddingService, _apply_query_expansion
from services.lightrag_service import LightRAGService
from services.provenance import ChunkProvenance
from services.provenance_context import build_provenance_context
from services.qdrant.source_policy import filter_blocked_sources, filter_unregistered_sources
from services.qdrant_service import QdrantService
from services.tenant_context import TenantScopeError, resolve_corpus_scope

from . import _services
from .entity_linking import resolve_entity_links
from .utils import (
    _fuse_docs,
    _grounded_citation_urls,
    _llm_retrieval_expansions,
    _trace_update,
    emit_status,
    emit_teaching_preview,
    expand_query_with_synonyms,
    inject_doctrine_keywords,
    log_metrics,
    settings,
    should_use_hyde,
    stable_document_key,
)

logger = logging.getLogger(__name__)


def format_clip_attribution(
    speaker: str | None,
    verified: bool,
    verification_method: str | None = None,
    channel_name: str | None = None,
) -> str:
    """Remediates `FINDING-ATTR-001` & 732-span provenance invariant."""
    valid_methods = {"biometric_embedding", "ecapa_cosine", "human_listen"}
    speaker_clean = (speaker or "").strip()
    channel_clean = (channel_name or "").strip()

    if verified and verification_method in valid_methods and speaker_clean:
        return f"— {speaker_clean}"
    if channel_clean and speaker_clean:
        return f"— {speaker_clean} (shared in {channel_clean}, unverified diarization)"
    if speaker_clean:
        return f"— {speaker_clean} (unverified diarization)"
    return "— Unverified speaker"


def build_tenant_isolated_2hop_cypher() -> str:
    """Remediates `FINDING-MULTI-001` in `backend/rag/nodes/retrieval.py`."""
    return (
        "MATCH (c1:Concept)-[r1:RELATES_TO]->(c2:Concept)-[r2:RELATES_TO]->(c3:Concept) "
        "WHERE c1.name IN $seed_concepts "
        "AND coalesce(c1.tenant_id, 'oneness') = $tenant_id "
        "AND coalesce(r1.tenant_id, 'oneness') = $tenant_id "
        "AND coalesce(c2.tenant_id, 'oneness') = $tenant_id "
        "AND coalesce(r2.tenant_id, 'oneness') = $tenant_id "
        "AND coalesce(c3.tenant_id, 'oneness') = $tenant_id "
        "AND ($allow_legacy_null OR c1.tenant_id = $tenant_id) "
        "AND ($allow_legacy_null OR r1.tenant_id = $tenant_id) "
        "AND ($allow_legacy_null OR c2.tenant_id = $tenant_id) "
        "AND ($allow_legacy_null OR r2.tenant_id = $tenant_id) "
        "AND ($allow_legacy_null OR c3.tenant_id = $tenant_id) "
        "AND (c1.corpus_id = $corpus_id OR ($allow_legacy_null AND c1.corpus_id IS NULL)) "
        "AND (r1.corpus_id = $corpus_id OR ($allow_legacy_null AND r1.corpus_id IS NULL)) "
        "AND (c2.corpus_id = $corpus_id OR ($allow_legacy_null AND c2.corpus_id IS NULL)) "
        "AND (r2.corpus_id = $corpus_id OR ($allow_legacy_null AND r2.corpus_id IS NULL)) "
        "AND (c3.corpus_id = $corpus_id OR ($allow_legacy_null AND c3.corpus_id IS NULL)) "
        "AND (c1.rights_status = 'licensed' OR ($allow_legacy_null AND c1.rights_status IS NULL)) "
        "AND (r1.rights_status = 'licensed' OR ($allow_legacy_null AND r1.rights_status IS NULL)) "
        "AND (c2.rights_status = 'licensed' OR ($allow_legacy_null AND c2.rights_status IS NULL)) "
        "AND (r2.rights_status = 'licensed' OR ($allow_legacy_null AND r2.rights_status IS NULL)) "
        "AND (c3.rights_status = 'licensed' OR ($allow_legacy_null AND c3.rights_status IS NULL)) "
        "AND (c1.review_status = 'approved' OR ($allow_legacy_null AND c1.review_status IS NULL)) "
        "AND (r1.review_status = 'approved' OR ($allow_legacy_null AND r1.review_status IS NULL)) "
        "AND (c2.review_status = 'approved' OR ($allow_legacy_null AND c2.review_status IS NULL)) "
        "AND (r2.review_status = 'approved' OR ($allow_legacy_null AND r2.review_status IS NULL)) "
        "AND (c3.review_status = 'approved' OR ($allow_legacy_null AND c3.review_status IS NULL)) "
        "AND NOT c1:Quarantined AND NOT c2:Quarantined AND NOT c3:Quarantined "
        "RETURN c1.name AS source, r1.type AS rel1, c2.name AS pivot, "
        "r2.type AS rel2, c3.name AS target LIMIT $limit"
    )


# ponytail: lightweight OKF compiled-index loader (Phase 2b).
# Avoids heavy startup — reads disk lazily, cached per-process via module-level cache.
_base_path = __import__("pathlib").Path(__file__).resolve().parent
while _base_path.name and _base_path.name != "backend":
    _base_path = _base_path.parent
_OKF_COMPILED_PATH = (
    (_base_path.parent / "memory" / "okf" / "compiled.json")
    if _base_path.name
    else __import__("pathlib").Path("/app/memory/okf/compiled.json")
)
_OKF_CACHE: list[dict] | None = None
# mtime of the compiled index the cache was built from. Keyed on the file rather
# than reset by its writers: compile_okf() is invoked from the admin endpoint,
# the CLI script and ingestion, and a cache that only one of those knows to
# clear goes stale for the others. Previously nothing cleared it at all, so
# approved doctrine did not reach answers until the process restarted.
_OKF_CACHE_MTIME: float | None = None


def _okf_index_mtime() -> float | None:
    try:
        return _OKF_COMPILED_PATH.stat().st_mtime
    except OSError:
        return None


def _load_okf_entries() -> list[dict]:
    global _OKF_CACHE, _OKF_CACHE_MTIME
    current_mtime = _okf_index_mtime()
    if _OKF_CACHE is not None and current_mtime == _OKF_CACHE_MTIME:
        return _OKF_CACHE
    _OKF_CACHE_MTIME = current_mtime
    if not _OKF_COMPILED_PATH.exists():
        # Loud on purpose: rag_okf_injection_enabled defaults to True, so an absent
        # index silently strips the canonical knowledge layer from every answer.
        logger.warning(
            "OKF compiled index missing at %s — OKF injection will contribute no documents. "
            "In Docker this means memory/ was not copied into the image.",
            _OKF_COMPILED_PATH,
        )
        _OKF_CACHE = []
        return []
    try:
        data = __import__("json").loads(_OKF_COMPILED_PATH.read_text(encoding="utf-8"))
        _OKF_CACHE = data.get("entries", [])
    except Exception as e:
        logger.debug("Failed to load OKF compiled index at %s: %s", _OKF_COMPILED_PATH, e)
        _OKF_CACHE = []
    return _OKF_CACHE


def _cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity between two equal-length float vectors."""
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = (sum(x * x for x in a)) ** 0.5
    norm_b = (sum(x * x for x in b)) ** 0.5
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


# Minimum cosine an OKF entry must reach before it is injected at all. Below
# this the curated bundle has nothing to say about the question and injecting it
# only crowds out genuinely retrieved teachings.
_OKF_MIN_SIMILARITY = settings.okf_min_similarity
# Curated, human-reviewed doctrine outranks a raw chunk of equal similarity —
# but by a margin, not by a floor of 0.9.
_OKF_CURATION_BOOST = settings.okf_curation_boost
# Keyword-fallback gates (used only when EmbeddingService is unavailable):
# fraction of the query's content words an entry must contain, and the ceiling
# its score may reach so lexical overlap never outranks a real embedding match.
_OKF_MIN_KEYWORD_COVERAGE = settings.okf_min_keyword_coverage
_OKF_KEYWORD_SCORE_CEILING = settings.okf_keyword_score_ceiling


def _apply_topic_boost(query: str, topics_of_interest: list[str]) -> str:
    """Append user's topic interests to query for retrieval expansion."""
    if not topics_of_interest:
        return query
    topic_str = " ".join(topics_of_interest[:5])
    return f"{query} {topic_str}"


async def personalize_retrieval_query(
    query: str,
    user_profile: dict | None,
    embedding_service=None,
) -> str:
    """Personalize retrieval query based on user profile signals.

    Appends topic-of-interest keywords and favorite teacher names to
    improve retrieval recall for returning users. Spiritual level
    awareness preserves accessible language for seekers and beginners.
    """
    if not user_profile:
        return query

    personalized = query

    topics = user_profile.get("topics_of_interest") or []
    if topics:
        personalized = _apply_topic_boost(personalized, topics[:3])

    favorites = user_profile.get("favorite_teachings") or []
    if favorites:
        teacher_names = []
        for fav in favorites:
            if isinstance(fav, dict):
                name = fav.get("teacher") or fav.get("name") or ""
            else:
                name = str(fav)
            if name:
                teacher_names.append(name)
        if teacher_names:
            personalized = f"{personalized} {' '.join(teacher_names[:3])}"

    return personalized


def extract_okf_wikilinks(body: str) -> list[str]:
    """Extract Obsidian/Anthropic-style [[concept_id]] targets from OKF markdown."""
    if not body or "[[" not in body:
        return []
    targets: list[str] = []
    for match in re.findall(r"\[\[(.*?)\]\]", body):
        target = match.split("|")[0].strip()
        if target:
            targets.append(target)
    return list(dict.fromkeys(targets))


def _okf_match(query: str, limit: int = 3, teacher: str | None = None) -> list[dict]:
    """Semantic match via cosine similarity on title embeddings; keyword fallback.

    When *teacher* is provided (``sri-preethaji`` | ``sri-krishnaji``), only entries
    whose frontmatter ``teacher`` field matches — or is ``"both"`` — are returned.
    """
    entries = _load_okf_entries()
    if not entries:
        return []

    # Teacher filter — narrow to entries matching the requested guru
    if teacher:
        entries = [e for e in entries if e.get("teacher") in (teacher, "both")]
        if not entries:
            return []

    # Try semantic matching first
    try:
        embedder = _services._embedder
        q_vec = embedder.encode([query])[0]
        scored: list[tuple[float, dict]] = []
        for e in entries:
            emb = e.get("embedding", [])
            if emb and len(emb) > 0:
                sim = _cosine(q_vec, emb)
                # Relevance floor. The score used to be `0.9 + sim * 0.1`, so an
                # entry with cosine 0.0 still scored 0.9 — above essentially every
                # genuine Qdrant hit. With 23 entries in the bundle, top-3 was
                # "the 3 least-irrelevant of 23", prepended to EVERY non-casual
                # query. On the fast graph (no reranker, documents[:5]) that meant
                # 3 of the 5 documents the model saw were unrelated doctrine —
                # the mechanical cause of answers that blend unrelated teachings.
                if sim >= _OKF_MIN_SIMILARITY:
                    scored.append((sim, e))
        if scored:
            scored.sort(key=lambda x: x[0], reverse=True)
            docs = []
            for sim, e in scored[:limit]:
                docs.append(
                    {
                        "text": f"{e['title']}\n\n{e.get('body', '')}",
                        # Honest similarity. Curated doctrine still earns a modest
                        # edge over a raw chunk of equal similarity, but it can no
                        # longer outrank a strongly-matching retrieved teaching.
                        "score": min(1.0, sim * _OKF_CURATION_BOOST),
                        # NOT "content_type" -- that key already holds Qdrant's
                        # own payload field (video_enhanced/summary/contextual,
                        # see services/qdrant/searcher.py:357) and generation.py
                        # separately branches on it; reusing it here would have
                        # silently misreported the lane for every real Qdrant hit.
                        "knowledge_source": "okf",
                        # GURU_DEMO_READINESS F4: root-caused 2026-09-17 -- OKF
                        # entries were the one doc shape citations could resolve a
                        # url/title from (via metadata.source/metadata.title
                        # fallbacks in citation_extractor.py) while never carrying
                        # chunk_provenance, because they never pass through
                        # services/qdrant/searcher.py's Qdrant-hit mapping at all.
                        # OKF is reviewed, approved curated doctrine (never raw
                        # LLM output at answer time) -- POLISHED_SPEECH, not
                        # MACHINE_SUMMARY.
                        "chunk_provenance": "polished_speech",
                        "title": e["title"],
                        "source_url": e.get("resource") or e.get("source", ""),
                        "metadata": {
                            "source": e.get("resource") or e.get("source", "OKF"),
                            "title": e["title"],
                            "type": e.get("type", "okf"),
                            "teacher": e.get("teacher", "both"),
                            "wiki_id": Path(e.get("path", "")).stem if e.get("path") else "",
                            "related_concepts": extract_okf_wikilinks(e.get("body", "")),
                        },
                    }
                )
            return docs
    except Exception as _e:
        logger.debug("[retrieval node] suppressed non-critical error: %s", _e)

    # Keyword fallback — naive word overlap when EmbeddingService unavailable.
    # Requires a meaningful share of the query's content words to match, not a
    # single incidental hit: with a 23-entry bundle, "match >= 1 word" selects an
    # entry for practically any question.
    import re as _re

    words = set(w.lower() for w in _re.findall(r"\w+", query) if len(w) > 2)
    scored_kw: list[tuple[float, dict]] = []
    for e in entries:
        text = f"{e.get('title', '')} {e.get('body', '')}".lower()
        matches = sum(1 for w in words if w in text)
        # Coverage, not raw count — a long entry should not win by being long.
        coverage = matches / len(words) if words else 0.0
        if coverage >= _OKF_MIN_KEYWORD_COVERAGE:
            scored_kw.append((coverage, e))
    scored_kw.sort(key=lambda x: x[0], reverse=True)
    docs = []
    for score, e in scored_kw[:limit]:
        docs.append(
            {
                "text": f"{e['title']}\n\n{e.get('body', '')}",
                # Keyword overlap is a weaker signal than cosine; scored below the
                # semantic path so it never outranks a real embedding match.
                "score": min(1.0, score) * _OKF_KEYWORD_SCORE_CEILING,
                # Same marker as the semantic branch: generation labels OKF as
                # curated notes and never offers it as the teachers' own words.
                "knowledge_source": "okf",
                # GURU_DEMO_READINESS F4: see the semantic branch above for why.
                "chunk_provenance": "polished_speech",
                "title": e["title"],
                "source_url": e.get("resource") or e.get("source", ""),
                "metadata": {
                    "source": e.get("resource") or e.get("source", "OKF"),
                    "title": e["title"],
                    "type": e.get("type", "okf"),
                    "teacher": e.get("teacher", "both"),
                    "wiki_id": Path(e.get("path", "")).stem if e.get("path") else "",
                    "related_concepts": extract_okf_wikilinks(e.get("body", "")),
                },
            }
        )
    return docs


def traverse_okf_wikilinks(
    matched_docs: list[dict],
    query: str,
    max_expanded_docs: int = 2,
) -> list[dict]:
    """Traverse Obsidian/Anthropic [[wikilinks]] in retrieved OKF documents.

    If a query involves multiple concepts or asks about connections between teachings,
    this resolves 1-hop linked OKF concepts directly from the curated knowledge tree,
    mirroring the human-like wiki exploration described in Anthropic's agent memory research.
    """
    if not matched_docs or max_expanded_docs <= 0:
        return []

    entries = _load_okf_entries()
    if not entries:
        return []

    # Map wiki_id / stem / title to entry
    wiki_map: dict[str, dict] = {}
    for e in entries:
        p = e.get("path", "")
        stem = Path(p).stem.lower()
        wiki_map[stem] = e
        if "memory/okf/" in p:
            rel = p.split("memory/okf/")[-1].replace(".md", "").lower()
            wiki_map[rel] = e
        title = e.get("title", "").lower()
        if title:
            wiki_map[title] = e

    q_lower = query.lower()
    expanded_docs: list[dict] = []
    seen_titles = {d.get("title", "").lower() for d in matched_docs}

    for doc in matched_docs:
        meta = doc.get("metadata", {})
        related = meta.get("related_concepts", [])
        for rel in related:
            rel_clean = rel.split("|")[0].strip().lower()
            rel_stem = Path(rel_clean).stem.lower()

            target_entry = wiki_map.get(rel_clean) or wiki_map.get(rel_stem)
            if not target_entry:
                continue

            target_title = target_entry.get("title", "")
            if target_title.lower() in seen_titles:
                continue

            # Prioritize links that are mentioned in the query or relevant to the context
            rel_words = set(re.findall(r"\w+", target_title.lower()))
            is_query_relevant = bool(
                rel_words and any(w in q_lower for w in rel_words if len(w) > 3)
            )
            base_score = float(doc.get("score", 0.8))
            expanded_score = base_score * 0.95 if is_query_relevant else base_score * 0.85

            if is_query_relevant or len(expanded_docs) < max_expanded_docs:
                seen_titles.add(target_title.lower())
                expanded_docs.append(
                    {
                        "text": f"{target_entry['title']}\n\n{target_entry.get('body', '')}",
                        "score": round(expanded_score, 4),
                        "knowledge_source": "okf_wikilink_traversal",
                        "chunk_provenance": "polished_speech",
                        "title": target_entry["title"],
                        "source_url": target_entry.get("resource")
                        or target_entry.get("source", ""),
                        "metadata": {
                            "source": target_entry.get("resource")
                            or target_entry.get("source", "OKF"),
                            "title": target_entry["title"],
                            "type": target_entry.get("type", "okf"),
                            "teacher": target_entry.get("teacher", "both"),
                            "wiki_id": rel_stem,
                            "traversed_from": doc.get("title", ""),
                            "related_concepts": extract_okf_wikilinks(target_entry.get("body", "")),
                        },
                    }
                )
                if len(expanded_docs) >= max_expanded_docs:
                    break
        if len(expanded_docs) >= max_expanded_docs:
            break

    return expanded_docs


# LightRAG's only_need_context=True output is a fixed four-section template
# (lightrag/prompt.py, PROMPTS["kg_query_context"]): Entity JSON, Relationship
# JSON, Document Chunks JSON, then the reference list — always in that order,
# each fenced, one JSON object per line, already emitted in LightRAG's own rank
# order. Sections are matched rather than assumed by name so a LightRAG upgrade
# that renames or reorders them degrades to a line-boundary cut instead of
# silently mis-slicing.
_LR_SECTION_RE = re.compile(r"^([^\n]*:)[^\S\n]*\n+```(?:json)?\n(.*?)\n```", re.S | re.M)


def _truncate_lightrag_context(ctx: str, cap: int) -> tuple[str, int]:
    """Cut a LightRAG context to ``cap`` chars without starving later sections.

    A plain ``ctx[:cap]`` prefix cut spends the entire budget on whichever
    section happens to come first. That is not a hypothetical: LightRAG budgets
    6000 tokens to entities and 8000 to relationships before it ever reaches
    document chunks, so a 1500-*character* cap never got past the entity list.
    The relationships and passages this block exists to supply were dropped on
    every single request, and what survived ended mid-JSON inside an unclosed
    code fence.

    Entries are instead taken round-robin: the top-ranked entry of every
    section, then each section's second, and so on until the budget runs out.
    Because LightRAG already emits each section in rank order, this keeps the
    most relevant entries across the whole block rather than the merely
    earliest, and every section is represented as long as one entry fits. Cuts
    land on line boundaries, so the block stays parseable.

    Returns the truncated text and the number of dropped entry lines.
    """
    ctx = (ctx or "").strip()
    if len(ctx) <= cap:
        return ctx, 0

    sections = _LR_SECTION_RE.findall(ctx)
    if not sections:
        # Unrecognised shape: still cut on a line boundary rather than mid-token.
        head = ctx[:cap]
        nl = head.rfind("\n")
        return (head[:nl] if nl > 0 else head).rstrip(), 0

    pending = [[line for line in body.split("\n") if line.strip()] for _, body in sections]
    total_entries = sum(len(lines) for lines in pending)
    keep: list[list[str]] = [[] for _ in sections]
    # Emitting a section at all costs its header plus the two code fences;
    # every section after the first also costs the blank line joining them.
    fences = len("\n```\n\n```")
    used = 0

    for depth in range(max((len(lines) for lines in pending), default=0)):
        progressed = False
        for index, lines in enumerate(pending):
            if depth >= len(lines):
                continue
            line = lines[depth]
            if keep[index]:
                cost = 1 + len(line)
            else:
                separator = 2 if any(keep) else 0
                cost = len(sections[index][0]) + fences + separator + len(line)
            if used + cost > cap:
                continue
            keep[index].append(line)
            used += cost
            progressed = True
        if not progressed:
            break

    blocks = [
        f"{sections[index][0]}\n```\n" + "\n".join(lines) + "\n```"
        for index, lines in enumerate(keep)
        if lines
    ]
    return "\n\n".join(blocks), total_entries - sum(len(lines) for lines in keep)


def _entity_id_forms(concept: str) -> list[str]:
    """Casing variants of a doctrine tag, for an index-friendly `IN` match."""
    c = (concept or "").strip()
    if not c:
        return []
    forms = {c, c.lower(), c.upper(), c.title(), c.capitalize()}
    return sorted(f for f in forms if f)


async def query_neo4j_subgraph(
    query: str,
    corpus_id: str | None = None,
    *,
    scope: CorpusScope | None = None,
) -> str:
    """
    Directly query Neo4j for connected subgraphs of spiritual concepts found in the user's query.
    """
    from rag.kg_expansion import _is_governed_or_enforced

    if scope is None:
        eff_tenant, eff_corpus = resolve_corpus_scope(corpus_id=corpus_id)
        scope = CorpusScope(tenant_id=eff_tenant, corpus_id=eff_corpus)
    if not scope.tenant_id or not scope.corpus_id:
        return ""
    allow_legacy_null = (
        not _is_governed_or_enforced()
        and scope.tenant_id == settings.default_tenant_id
        and scope.corpus_id == settings.default_corpus_id
    )
    from ingest.pipeline import extract_doctrine_tags

    matched_concepts = extract_doctrine_tags(query)
    if not matched_concepts:
        return ""

    if not settings.neo4j_uri:
        return ""

    try:
        from app.dependencies import get_container

        def _run():
            driver = get_container().neo4j_driver
            if driver is None:
                raise RuntimeError("Neo4j driver unavailable")
            subgraph_context = []
            candidates = set()
            with driver.session() as session:
                # Ontology relationships are now written with a corpus_id. Legacy
                # current-corpus edges have no property and remain visible only
                # through the explicit default-corpus coalesce during non-governed dev mode.
                default_tid = settings.default_tenant_id
                default_cid = settings.default_corpus_id
                cypher = f"""
                MATCH (n1)-[r]->(n2)
                WHERE n1.entity_id IN $concept_forms
                  AND coalesce(r.tenant_id, "{default_tid}") = $tenant_id
                  AND coalesce(r.corpus_id, "{default_cid}") = $corpus_id
                  AND ($allow_legacy_null OR r.tenant_id = $tenant_id)
                  AND ($allow_legacy_null OR r.corpus_id = $corpus_id)
                  AND (n1.tenant_id = $tenant_id OR ($allow_legacy_null AND n1.tenant_id IS NULL))
                  AND (n1.corpus_id = $corpus_id OR ($allow_legacy_null AND n1.corpus_id IS NULL))
                  AND (n2.tenant_id = $tenant_id OR ($allow_legacy_null AND n2.tenant_id IS NULL))
                  AND (n2.corpus_id = $corpus_id OR ($allow_legacy_null AND n2.corpus_id IS NULL))
                  AND (n1.rights_status = 'licensed' OR ($allow_legacy_null AND n1.rights_status IS NULL))
                  AND (r.rights_status = 'licensed' OR ($allow_legacy_null AND r.rights_status IS NULL))
                  AND (n2.rights_status = 'licensed' OR ($allow_legacy_null AND n2.rights_status IS NULL))
                  AND (n1.review_status = 'approved' OR ($allow_legacy_null AND n1.review_status IS NULL))
                  AND (r.review_status = 'approved' OR ($allow_legacy_null AND r.review_status IS NULL))
                  AND (n2.review_status = 'approved' OR ($allow_legacy_null AND n2.review_status IS NULL))
                  AND ($teacher_id IS NULL OR r.teacher_id = $teacher_id)
                  AND NOT n1:Quarantined AND NOT n2:Quarantined
                RETURN n1.entity_id AS source, n1.entity_type AS source_type,
                       type(r) AS rel, r.description AS desc,
                       n2.entity_id AS target, n2.entity_type AS target_type
                ORDER BY CASE WHEN type(r) = "DIRECTED" THEN 1 ELSE 0 END,
                         n1.entity_id, n2.entity_id
                LIMIT 15
                """
                for concept in matched_concepts:
                    # extract_doctrine_tags yields lowercase tags ("soul sync")
                    # while the graph stores Title Case entity_ids ("Soul Sync"),
                    # so the original exact match never hit — which is the whole
                    # reason no Neo4j text had ever reached an answer. Match a
                    # small set of casings instead of lower()-ing in Cypher, so
                    # the entity_id index is still used.
                    result = session.run(
                        cypher,
                        concept_forms=_entity_id_forms(concept),
                        allow_legacy_null=allow_legacy_null,
                        **scope.to_neo4j_params(),
                    )
                    for record in result:
                        # Domain-rights gate: n1/n2 may resolve to a Teacher entity.
                        # Unlicensed teachers (rollout_enabled=False) are recognized
                        # entities but must never be surfaced as citable doctrine.
                        #
                        # This must default-deny, not default-allow: an entity typed
                        # "teacher" that resolve_teacher_domain() doesn't recognize
                        # (unregistered name) previously fell through this check
                        # entirely — confirmed 2026-09-04 against production: 30+
                        # unregistered teacher-typed nodes (Jesus, Buddha, Einstein,
                        # Da Vinci, Sardar Vallabhbhai Patel, ...) had no domain to
                        # resolve to, so `src_domain and not src_domain.rollout_enabled`
                        # was False for them and they passed through ungated.
                        src_domain = resolve_teacher_domain(record["source"] or "")
                        tgt_domain = resolve_teacher_domain(record["target"] or "")
                        src_unregistered_teacher = (
                            src_domain is None
                            and (record.get("source_type") or "").lower() == "teacher"
                        )
                        tgt_unregistered_teacher = (
                            tgt_domain is None
                            and (record.get("target_type") or "").lower() == "teacher"
                        )
                        if (
                            (src_domain and not src_domain.rollout_enabled)
                            or (tgt_domain and not tgt_domain.rollout_enabled)
                            or src_unregistered_teacher
                            or tgt_unregistered_teacher
                        ):
                            continue
                        desc_str = f" - {record['desc']}" if record.get("desc") else ""
                        subgraph_context.append(
                            f"Relationship: {record['source']} -[{record['rel']}]-> {record['target']}{desc_str}"
                        )
                        if record.get("target"):
                            candidates.add(record["target"])
            return subgraph_context, list(candidates)

        timeout = float(getattr(settings, "lightrag_retrieval_timeout", 30))
        res, candidates = await asyncio.wait_for(asyncio.to_thread(_run), timeout=timeout)
        if res:
            # 4,030 of the 4,082 live edges are LightRAG's generic DIRECTED type
            # (measured 2026-09-12) — topological co-occurrence, not doctrine.
            # Typed edges (IS_TAUGHT_BY, SYNONYMOUS_WITH, ...) are what carry
            # interpretable meaning, so they go first and the tail is capped;
            # 5k characters of DIRECTED lines otherwise crowd out the actual
            # teachings in the prompt and drag the faithfulness score down.
            #
            # This sort is stable and therefore preserves the Cypher ORDER BY
            # above — which is what makes it work at all. The query's per-concept
            # `LIMIT 15` runs inside Neo4j, so without that ORDER BY the database
            # returned an arbitrary 15 of a concept's edges and this sort could
            # only reprioritise whatever happened to survive. With generic edges
            # outnumbering typed ones ~78:1, an unordered sample is overwhelmingly
            # likely to contain no typed edge at all, so the typed-first intent
            # was defeated before Python ever saw the rows.
            max_relations = int(getattr(settings, "rag_graph_context_max_relations", 15))
            res = sorted(res, key=lambda line: "-[DIRECTED]->" in line)[:max_relations]
            candidate_str = (
                f"\n[Next-Step Traversal Candidates]: {', '.join(sorted(candidates))}"
                if candidates
                else ""
            )
            return "\n[Targeted Subgraph Context]:\n" + "\n".join(res) + candidate_str
    except TimeoutError:
        logger.warning(
            f"Neo4j targeted subgraph query timed out after {getattr(settings, 'lightrag_retrieval_timeout', 30)}s; falling back to vector retrieval"
        )
    except Exception as e:
        logger.warning(f"Failed to fetch Neo4j targeted subgraph: {e}")
    return ""


async def query_neo4j_guided_tour(
    query: str,
    *,
    scope: CorpusScope | None = None,
    tenant_id: str | None = None,
    corpus_id: str | None = None,
) -> list[dict]:
    """
    Query Neo4j for guided tour/pathway steps.
    Returns list of dicts representing the steps, or [] when the graph
    database is unconfigured, unreachable, or has no matching tour so the
    caller falls through to the honest content-gap refusal path.
    """
    from rag.kg_expansion import _edge_scope_predicate, _node_scope_predicate, _resolve_graph_scope

    tour_name = "meditation journey"
    if not settings.neo4j_uri:
        return []

    resolved = _resolve_graph_scope(
        tenant_id=scope.tenant_id if scope is not None else tenant_id,
        corpus_id=scope.corpus_id if scope is not None else corpus_id,
    )
    if resolved is None:
        return []
    eff_tenant, eff_corpus, allow_legacy_null = resolved
    if eff_corpus is None:
        eff_corpus = (settings.default_corpus_id or "askmukthiguru").strip()

    t_pred = _node_scope_predicate("t", has_corpus=True, allow_legacy_null=allow_legacy_null)
    r_pred = _edge_scope_predicate("r", has_corpus=True, allow_legacy_null=allow_legacy_null)
    s_pred = _node_scope_predicate("s", has_corpus=True, allow_legacy_null=allow_legacy_null)

    try:
        from app.dependencies import get_container

        def _run():
            driver = get_container().neo4j_driver
            if driver is None:
                raise RuntimeError("Neo4j driver unavailable")
            steps = []
            with driver.session() as session:
                cypher = f"""
                MATCH (t:Tour)-[r:HAS_STEP]->(s:Step)
                WHERE (t.name CONTAINS $tour_name OR s.tour_name CONTAINS $tour_name)
                  AND {t_pred}
                  AND {r_pred}
                  AND {s_pred}
                RETURN s.step_number AS step_number, s.title AS title, s.description AS description
                ORDER BY s.step_number ASC
                """
                result = session.run(
                    cypher,
                    tour_name=tour_name,
                    tenant_id=eff_tenant,
                    corpus_id=eff_corpus,
                )
                for record in result:
                    steps.append(
                        {
                            "content": f"Step {record['step_number']}: {record['title']}. {record['description']}",
                            "text": f"Step {record['step_number']}: {record['title']}. {record['description']}",
                            "title": f"Step {record['step_number']}: {record['title']}",
                            "source_url": "",
                            "chunk_index": record["step_number"],
                            "score": 1.0 - (0.05 * record["step_number"]),
                        }
                    )
            return steps

        res = await asyncio.to_thread(_run)
        if res:
            return res
    except Exception as e:
        logger.warning(f"Failed to query Neo4j guided tour: {e}")

    return []


# Module-level semantic cache instance (lazy-initialized)
_semantic_cache: Optional[Any] = None

# Threshold at which parent text gets adaptive excerpting instead of full injection
_ADAPTIVE_PARENT_THRESHOLD = settings.retrieval_adaptive_parent_threshold

# Score-delta cutoff: drop documents whose score is less than this fraction of the top score.
_SCORE_DELTA_RATIO = settings.retrieval_score_delta_ratio


def _apply_score_delta_cutoff(
    docs: list[dict], score_key: str = "score", min_ratio: float = _SCORE_DELTA_RATIO
) -> list[dict]:
    """Drop low-scoring documents that are far below the top score."""
    if not docs:
        return []

    scores = [doc.get(score_key, 0.0) for doc in docs]
    top_score = max(scores)
    if top_score <= 0:
        return docs

    floor = top_score * min_ratio
    filtered = [doc for doc in docs if doc.get(score_key, 0.0) >= floor]
    logger.debug(
        f"Score-delta cutoff: top={top_score:.3f} floor={floor:.3f} {len(docs)} -> {len(filtered)} docs"
    )
    return filtered


def _dedup_newest_by_source(docs: list[dict]) -> list[dict]:
    """Pre-rerank dedup: same source_id + title → keep highest source_version.

    BM25 sparse hits intentionally lack source_id/title, so they must not be
    collapsed with dense results that also lack those fields.  Only dedup when
    at least one identifying field is present.  Documents without any
    identifier are preserved unchanged.
    """
    if not docs:
        return docs
    best: dict[tuple[str, str], dict] = {}
    non_identifiable: list[dict] = []
    for doc in docs:
        source_id = doc.get("source_id") or doc.get("video_id") or doc.get("source_url", "")
        title = doc.get("title", "")
        key = (source_id, title)
        if not source_id and not title:
            non_identifiable.append(doc)
            continue
        current_version = doc.get("source_version", 1)
        existing = best.get(key)
        if existing is None or current_version > existing.get("source_version", 1):
            best[key] = doc
    if not best:
        return docs
    result = list(best.values()) + non_identifiable
    if len(result) == len(docs):
        return docs
    logger.info(
        f"Dedup-newest: {len(docs)} -> {len(result)} docs ({len(non_identifiable)} non-identifiable preserved)"
    )
    return result


def _source_identity(doc: dict) -> str:
    """Canonical per-source key for the diversity quota (URL > id > channel)."""
    meta = doc.get("metadata") or {}
    return (
        doc.get("source_url")
        or doc.get("source_id")
        or doc.get("video_id")
        or meta.get("source")
        or doc.get("channel")
        or "unknown"
    )


def _apply_source_diversity_quota(docs: list[dict], max_per_source: int = 2) -> list[dict]:
    """Cap chunks per source so one YouTube URL cannot monopolize ranks."""
    if not docs or max_per_source <= 0:
        return docs
    counts: dict[str, int] = {}
    kept: list[dict] = []
    for doc in docs:
        src = _source_identity(doc)
        if counts.get(src, 0) >= max_per_source:
            continue
        counts[src] = counts.get(src, 0) + 1
        kept.append(doc)
    if len(kept) != len(docs):
        logger.info(
            "Source diversity quota: %d -> %d docs (cap=%d/source)",
            len(docs),
            len(kept),
            max_per_source,
        )
    return kept


def _max_per_source_for_tier(query_tier: str | None) -> int:
    return 3 if (query_tier or "").lower() in ("deep", "tier3_complex") else 2


def _apply_summary_quota(docs: list[dict], max_summary: int) -> list[dict]:
    """Cap machine-summary chunks (raptor_level=1) in the candidate pool.

    Docs are already ranked (fused/RRF order) when this runs, so this keeps
    the highest-ranked summaries up to the cap and drops the rest — a
    ceiling on the final top-k's summary share, not a floor. Non-summary
    docs are never dropped by this function. See
    app.config.settings.rag_summary_quota_fraction for why a quota (vs.
    hard-exclude or a score penalty) was chosen.
    """
    if not docs or max_summary < 0:
        return docs
    kept: list[dict] = []
    n_summary = 0
    for doc in docs:
        # `chunk_provenance` (not `provenance` — see services/qdrant/searcher.py's
        # name-collision guard) carries the flat classification string; derive
        # the comparison value from the enum rather than re-typing the literal,
        # so a future rename of ChunkProvenance.MACHINE_SUMMARY can't drift here.
        if (
            doc.get("chunk_provenance") == ChunkProvenance.MACHINE_SUMMARY.value
            or doc.get("raptor_level") == 1
        ):
            if n_summary >= max_summary:
                continue
            n_summary += 1
        kept.append(doc)
    if len(kept) != len(docs):
        logger.info(
            "Summary quota: %d -> %d docs (cap=%d machine_summary chunks)",
            len(docs),
            len(kept),
            max_summary,
        )
    return kept


def _summary_quota_for_tier(query_tier: str | None) -> int:
    """Max machine_summary chunks to keep, sized off rag_top_k_retrieval."""
    fraction = getattr(settings, "rag_summary_quota_fraction", 0.25)
    return max(1, round(settings.rag_top_k_retrieval * fraction))


def _apply_retrieval_dedup(docs: list[dict]) -> list[dict]:
    """Drop retrieved docs whose content is nearly identical to an already-selected doc."""
    if not docs or not getattr(settings, "retrieval_deduplication_enabled", False):
        return docs

    try:
        from ingest.deduplication import deduplicate_retrieved_docs

        threshold = getattr(settings, "retrieval_dedup_threshold", 0.85)
        return deduplicate_retrieved_docs(docs, threshold=threshold)
    except Exception as e:
        logger.warning(f"Retrieval deduplication failed (non-fatal): {e}")
        return docs


async def _doc_embeddings_for_mmr(docs: list[dict], doc_texts: list[str], embedder) -> list:
    """Dense embeddings aligned with ``docs`` for MMR selection.

    Reuses the Qdrant-stored vector (``doc["_dense_embedding"]``) when present
    and encodes only the misses, skipping the embedding inference lock for
    the hits. A doc without a stored vector falls back to re-encoding, so
    ranking semantics are unchanged when vectors are absent.
    """
    missing_idx = [i for i, doc in enumerate(docs) if not doc.get("_dense_embedding")]
    if missing_idx:
        missing_enc = await asyncio.to_thread(
            embedder.encode_batch, [doc_texts[i] for i in missing_idx]
        )
        for i, dense_vec in zip(missing_idx, missing_enc["dense"]):
            docs[i]["_dense_embedding"] = dense_vec
    return [doc["_dense_embedding"] for doc in docs]


def _bm25_sparse_search(
    query: str,
    embedder: EmbeddingService,
    qdrant: QdrantService,
    limit: int = 10,
    scope: CorpusScope | None = None,
) -> list[dict]:
    """Native BM25 sparse-vector search via Qdrant's sparse named vector.

    Encodes the query with bge-m3 lexical weights and queries the ``sparse``
    vector in Qdrant, returning Qdrant's own relevance scores instead of a
    local word-overlap approximation.
    """
    query_embedding = embedder.encode_single_full(query)
    sparse_vector = query_embedding.get("sparse")
    if not sparse_vector:
        return []

    hits = qdrant.search(
        query_vector=query_embedding["dense"],
        limit=limit,
        sparse_vector=sparse_vector,
        raptor_level=0,
        scope=scope,
    )

    for hit in hits:
        hit["source"] = "bm25_sparse"
    return hits


def _split_into_sentences(text: str) -> list[str]:
    """Split text into sentences using regex boundary detection."""
    sentence_ends = re.split(r"(?<=[.!?])\s+", text)
    return [s.strip() for s in sentence_ends if s.strip()]


def _adaptive_parent_excerpt(query: str, parent_text: str, max_chars: int = 1500) -> str:
    """
    Extract the most relevant excerpt from a long parent text.

    Scores sentences by keyword overlap with the query, then selects
    a contiguous window around the highest-scoring sentence, respecting
    max_chars. Falls back to head truncation if scoring fails.
    """
    sentences = _split_into_sentences(parent_text)
    if not sentences:
        return parent_text[:max_chars]

    # Extract non-trivial query keywords (length > 2, not common stop-words)
    stop_words = {
        "the",
        "and",
        "for",
        "are",
        "but",
        "not",
        "you",
        "all",
        "can",
        "had",
        "her",
        "was",
        "one",
        "our",
        "out",
        "day",
        "get",
        "has",
        "him",
        "his",
        "how",
        "man",
        "new",
        "now",
        "old",
        "see",
        "two",
        "way",
        "who",
        "boy",
        "did",
        "its",
        "let",
        "put",
        "say",
        "she",
        "too",
        "use",
    }
    query_words = set()
    for word in re.findall(r"\b\w+\b", query.lower()):
        if len(word) > 2 and word not in stop_words:
            query_words.add(word)

    if not query_words:
        return parent_text[:max_chars]

    # Score each sentence by keyword overlap
    scores = []
    for s in sentences:
        s_lower = s.lower()
        score = sum(1 for w in query_words if w in s_lower)
        scores.append(score)

    best_idx = max(range(len(scores)), key=lambda i: scores[i])

    # Build window around best sentence, expanding outward
    selected: list[str] = [sentences[best_idx]]
    current_len = len(selected[0])
    left, right = best_idx - 1, best_idx + 1

    while current_len < max_chars and (left >= 0 or right < len(sentences)):
        candidates = []
        if left >= 0:
            candidates.append((left, sentences[left], "left"))
        if right < len(sentences):
            candidates.append((right, sentences[right], "right"))
        # Prefer higher scoring side, or right for forward reading flow
        candidates.sort(key=lambda x: (scores[x[0]], x[2] == "right"), reverse=True)
        idx, sentence, _ = candidates[0]
        if current_len + len(sentence) + 1 > max_chars:
            break
        if idx < best_idx:
            selected.insert(0, sentence)
            left -= 1
        else:
            selected.append(sentence)
            right += 1
        current_len += len(sentence) + 1

    excerpt = " ".join(selected)
    if len(excerpt) < 200 and len(parent_text) > max_chars:
        # Fallback: head truncation if excerpt is too short
        return parent_text[:max_chars]
    return excerpt


def _trim_chunk_spans(query: str, docs: list[dict]) -> int:
    """Trim over-long chunks to the query-relevant span BEFORE fusion/rerank.

    Vespa/Perplexity teardown steal (Wave R-C): the cross-encoder and RRF
    fusion score signal, not padding, so a chunk longer than
    ``_ADAPTIVE_PARENT_THRESHOLD`` is cut to its query-relevant sentence
    window via the same keyword-overlap excerpting as parent texts.
    Retrieval-side only: short chunks pass through byte-identical (served
    answer text untouched for the common case), and no embedding or LLM
    call is made here — pure heuristics. Returns the number trimmed.
    """
    trimmed = 0
    for doc in docs:
        text = doc.get("text", "")
        if isinstance(text, str) and text and len(text) > _ADAPTIVE_PARENT_THRESHOLD:
            doc["text"] = _adaptive_parent_excerpt(query, text)
            trimmed += 1
    if trimmed:
        logger.debug("Chunk-span trim: %d/%d chunks cut to query span", trimmed, len(docs))
    return trimmed


@trace_rag_node("navigate_and_hyde")
@log_metrics
async def navigate_and_hyde(state: GraphState, config: Optional[RunnableConfig] = None) -> dict:
    """Run ``decompose_query``, ``navigate_knowledge_tree`` and ``generate_hyde``
    concurrently in one node.

    All three read only ``state["question"]``/``state["rewritten_query"]`` and
    the query tier — none reads another's output — so wiring
    ``decompose_query -> navigate_and_hyde`` as sequential graph edges paid for
    two independent LLM round trips back-to-back (B22 latency finding). A true
    LangGraph fan-out/join for three nodes caused an OR-join race in an earlier
    attempt (per the removed comment this replaces), so — the same fix already
    proven below for nav_tree+hyde — decompose_query is merged into this node's
    `asyncio.gather` instead of getting its own graph node. `graph_strategies.py`
    now wires a single `resolve_followup -> navigate_and_hyde -> retrieve_documents`
    edge.

    Uses `asyncio.gather` with error isolation so a failure in one call does not
    block the others. Results are merged into a single state update dict.
    """
    results = await asyncio.gather(
        decompose_query(state, config),
        navigate_knowledge_tree(state, config),
        generate_hyde(state, config),
        return_exceptions=True,
    )
    merged: dict[str, Any] = {}
    for r in results:
        if isinstance(r, BaseException):
            logger.warning(f"Parallel node error (navigate_and_hyde): {r}")
            continue
        if isinstance(r, dict):
            merged.update(r)
    return merged


def _can_skip_llm_decomposition(question: str, query_tier: str | None) -> bool:
    """Return True for a single, explicit comparison that needs no query split.

    A short ``difference between X and Y`` request is already a complete
    retrieval query. Avoiding a planner call here preserves the complex-tier
    grading and verification gates while removing one avoidable provider round
    trip. More open-ended comparisons and multi-part questions remain on the
    existing LLM decomposition path.
    """
    if query_tier != "tier3_complex":
        return False
    normalized = " ".join(str(question or "").split())
    if len(normalized) < 32 or len(normalized) > 180:
        return False
    return bool(
        re.fullmatch(
            r"what(?:'s|\s+is)\s+the\s+difference\s+between\s+[^?]{2,80}\s+and\s+[^?]{2,80}\??",
            normalized,
            flags=re.IGNORECASE,
        )
    )


@trace_rag_node("decompose_query")
@log_metrics
async def decompose_query(state: GraphState, config: Optional[RunnableConfig] = None) -> dict:
    """Decompose complex queries, with a safe single-comparison fast path."""
    question = state["question"]
    llm = _services._llm_gateway or _services._ollama

    if state.get("query_tier") in ("fast", "tier2_simple"):
        return {"sub_queries": [question], "is_complex": False}

    if _can_skip_llm_decomposition(question, state.get("query_tier")):
        logger.info("Decomposition bypass: explicit single comparison query")
        return {"sub_queries": [question], "is_complex": True}

    if llm is None:
        return {"sub_queries": [question], "is_complex": False}

    await emit_status(cast(Any, config), "Breaking the question into deeper parts...")
    t_out = get_node_timeout("decompose_query", 15)
    try:
        sub_queries = await llm.decompose_query(question=question, timeout=t_out)
    except Exception as dec_exc:
        logger.warning("LLM query decomposition failed (fallback to single): %s", dec_exc)
        sub_queries = [question]
    is_complex = len(sub_queries) > 1
    assistant_slug = state.get("assistant_slug") or "default"
    expanded = [await expand_query_with_synonyms(q, assistant_slug) for q in sub_queries]
    logger.info(f"Decomposed into {len(sub_queries)} sub-queries (complex={is_complex})")
    return {"sub_queries": expanded, "is_complex": is_complex}


@log_metrics
async def generate_hyde(state: GraphState, config: Optional[RunnableConfig] = None) -> dict:
    """HyDE (Hypothetical Document Embeddings): Generate a fake answer."""
    llm = _services._llm_gateway or _services._ollama

    if state.get("query_tier") in ("fast", "tier2_simple"):
        return {"hyde_text": None}

    if llm is None:
        return {"hyde_text": None}

    question = state.get("rewritten_query") or state["question"]
    t_out = get_node_timeout("generate_hyde", 30.0)

    from .utils import is_indic_state

    # Gate BEFORE the Indic branch, not after it. `should_use_hyde()` combines
    # the global `rag_use_hyde` flag with the conservative `rag_indic_use_hyde`
    # opt-in, but it used to be checked only in the non-Indic path below -- so
    # an Indic request generated HyDE unconditionally, even with BOTH flags
    # False. That inverted the documented invariant ("non-English/Indic
    # requests require the explicit RAG_INDIC_USE_HYDE=true override", root
    # CLAUDE.md) and made Indic seekers pay the extra provider round-trip the
    # flag exists to prevent -- while the "HyDE bypass: disabled for Indic
    # request" log line below was unreachable for exactly those requests.
    if not should_use_hyde(state):
        if settings.rag_use_hyde and is_indic_state(state):
            logger.info("HyDE bypass: disabled for Indic request by rag_indic_use_hyde policy")
        return {"hyde_text": None}

    # Adaptive HyDE Generator circuit breaker (saves 5.4s of blocking LLM latency)
    try:
        from rag.retrieval.adaptive_hyde import AdaptiveHyDEGenerator

        if not await AdaptiveHyDEGenerator.should_generate_hypothetical_document(
            question, query_type=str(state.get("intent") or "general")
        ):
            logger.info(
                "Adaptive HyDE: bypassed by adaptive circuit breaker (<3 words, distress, or exact quote)"
            )
            return {"hyde_text": None}
    except Exception as _hyde_err:
        logger.debug("Adaptive HyDE check skipped: %s", _hyde_err)

    if is_indic_state(state):
        lang = str(state.get("detected_language") or "indic").strip()
        await emit_status(cast(Any, config), "Imagining the shape of the answer...")
        indic_system = (
            f"Answer in {lang} in 1-2 sentences: write a short hypothetical "
            "passage that could answer the question, no preamble."
        )
        if hasattr(llm, "generate"):
            try:
                hyde_text = await llm.generate(
                    indic_system, question, timeout=t_out, operation="generate_hyde"
                )
            except Exception as ind_exc:
                logger.warning("Indic HyDE generation failed: %s", ind_exc)
                hyde_text = ""
        else:
            try:
                hyde_text = await llm.generate_hyde(question=question, timeout=t_out)
            except Exception as ind_exc:
                logger.warning("Indic HyDE generation failed: %s", ind_exc)
                hyde_text = ""
        logger.info(
            f"Indic HyDE generated hypothetical answer ({len(hyde_text or '')} chars, lang={lang})"
        )
        return {"hyde_text": hyde_text}

    await emit_status(cast(Any, config), "Imagining the shape of the answer...")
    try:
        hyde_text = await llm.generate_hyde(question=question, timeout=t_out)
    except Exception as hyde_exc:
        logger.warning("HyDE generation failed: %s", hyde_exc)
        hyde_text = ""
    logger.info(f"HyDE generated hypothetical answer ({len(hyde_text)} chars)")
    return {"hyde_text": hyde_text}


@log_metrics
async def navigate_knowledge_tree(
    state: GraphState, config: Optional[RunnableConfig] = None
) -> dict:
    """PageIndex-inspired reasoning-based pre-retrieval."""
    question = state["question"]
    ollama = _services._ollama
    embedder = _services._embedder
    qdrant = _services._qdrant

    if state.get("query_tier") in ("fast", "tier2_simple"):
        return {"selected_clusters": []}

    await emit_status(cast(Any, config), "Walking the teaching graph...")
    try:
        raw_tenant = state.get("tenant_id")
        raw_corpus = state.get("corpus_id")
        eff_tenant, eff_corpus = resolve_corpus_scope(
            tenant_id=str(raw_tenant) if isinstance(raw_tenant, str) else None,
            corpus_id=str(raw_corpus) if isinstance(raw_corpus, str) else None,
        )
        query_enc = await asyncio.to_thread(embedder.encode_single_full, question)
        raw_teacher = state.get("teacher_id")
        scope = CorpusScope(
            tenant_id=eff_tenant,
            corpus_id=eff_corpus,
            teacher_id=str(raw_teacher) if isinstance(raw_teacher, str) else None,
            required_rights_status=("licensed" if settings.require_licensed_domain_reads else None),
        )
        summary_nodes = qdrant.get_summary_nodes(
            query_vector=query_enc["dense"], limit=10, scope=scope
        )

        if not summary_nodes:
            logger.info("Tree navigation: No summary nodes in DB, skipping")
            return {"selected_clusters": []}

        t_out = get_node_timeout("navigate_knowledge_tree", 12)
        selected = await navigate_tree(
            question, summary_nodes, ollama, max_clusters=3, timeout=t_out, max_retries=1
        )
        return {"selected_clusters": selected}
    except TenantScopeError:
        raise
    except Exception as e:
        logger.warning(
            f"navigate_knowledge_tree node failed/timed out: {e}. Searching all clusters."
        )
        return {"selected_clusters": []}


def _compute_query_for_embedding(
    query: str,
    chat_history: list,
    hyde_text: Optional[str],
) -> str:
    """Compute the text that gets encoded for a sub-query.

    Mirrors the augmentation + hyde + rule-based expansion logic in
    `retrieve_for_single_query` so the retrieve node can batch-encode
    all primary queries in one `encode_batch` call (collapses 6
    `_inference_lock` acquisitions into 1).
    """
    augmented_query = query
    if chat_history:
        last_user_msgs = [m["content"] for m in chat_history[-4:] if m.get("role") == "user"]
        if last_user_msgs:
            augmented_query = f"{last_user_msgs[-1]} {query}"

    query_for_embedding = hyde_text or augmented_query
    return _apply_query_expansion(query_for_embedding)


async def retrieve_for_single_query(
    query: str,
    chat_history: list,
    hyde_text: Optional[str],
    intent: str,
    selected_clusters: list,
    embedder: EmbeddingService,
    qdrant: QdrantService,
    lightrag: Optional[LightRAGService] = None,
    scope: CorpusScope | None = None,
    knowledge_tags: Optional[list[str]] = None,
    query_tier: str = "standard",
    query_embedding: Optional[dict] = None,
    topics_of_interest: Optional[list[str]] = None,
) -> list[dict]:
    """Retrieve documents for a single sub-query, decoupled from state.

    If `query_embedding` is supplied ({"dense": ..., "sparse": ...}),
    skip the encode step and use it directly — this lets the retrieve
    node batch-encode all primary sub-queries in one `encode_batch`
    call. When None, fall back to `encode_single_full` (backward compat).
    """
    if scope is None:
        eff_tenant, eff_corpus = resolve_corpus_scope()
        scope = CorpusScope(
            tenant_id=eff_tenant,
            corpus_id=eff_corpus,
            required_rights_status=("licensed" if settings.require_licensed_domain_reads else None),
        )
    augmented_query = query
    if chat_history:
        last_user_msgs = [m["content"] for m in chat_history[-4:] if m.get("role") == "user"]
        if last_user_msgs:
            augmented_query = f"{last_user_msgs[-1]} {query}"

    if topics_of_interest:
        augmented_query = _apply_topic_boost(augmented_query, topics_of_interest)

    query_for_embedding = hyde_text or augmented_query
    if query_embedding is None:
        query_embedding = await asyncio.to_thread(embedder.encode_single_full, query_for_embedding)

    # 1.8: Adaptive retrieval depth by tier
    if query_tier in ("fast", "tier2_simple"):
        chunk_limit = 5
    elif query_tier in ("deep", "tier3_complex"):
        chunk_limit = 20
    else:
        chunk_limit = 10

    fusion_strat = getattr(settings, "qdrant_fusion_strategy", "rrf").lower()
    summary_task = asyncio.to_thread(
        qdrant.search,
        query_vector=query_embedding["dense"],
        limit=2,
        sparse_vector=query_embedding["sparse"],
        raptor_level=1,
        query=query_for_embedding,
        knowledge_tags=knowledge_tags,
        scope=scope,
        fusion_strategy=fusion_strat,
    )

    group_by_key = getattr(settings, "qdrant_group_by", "parent_id")
    group_size = int(getattr(settings, "qdrant_group_size", 2))

    if hasattr(qdrant, "search_groups"):
        chunk_task = asyncio.to_thread(
            qdrant.search_groups,
            query_vector=query_embedding["dense"],
            limit=chunk_limit,
            group_by=group_by_key,
            group_size=group_size,
            sparse_vector=query_embedding["sparse"],
            raptor_level=0,
            cluster_ids=selected_clusters if selected_clusters else None,
            query=query_for_embedding,
            knowledge_tags=knowledge_tags,
            scope=scope,
            fusion_strategy=fusion_strat,
        )
    else:
        chunk_task = asyncio.to_thread(
            qdrant.search,
            query_vector=query_embedding["dense"],
            limit=chunk_limit,
            sparse_vector=query_embedding["sparse"],
            raptor_level=0,
            cluster_ids=selected_clusters if selected_clusters else None,
            query=query_for_embedding,
            knowledge_tags=knowledge_tags,
            scope=scope,
            fusion_strategy=fusion_strat,
        )

    tasks = [summary_task, chunk_task]

    async with rag_span(
        "rag.retrieval.qdrant_hybrid",
        query_length=len(query_for_embedding),
        query_tier=query_tier,
        fusion_strategy=fusion_strat,
        grouped_search=hasattr(qdrant, "search_groups"),
        candidate_limit=chunk_limit,
    ) as span:
        # 26.9.3: shared workflow span so chat retrieval joins the same trace/correlation
        # id as the other workflows. Attributes are tier/store only: never query text (PII).
        with workflow_span("chat.retrieve", store="qdrant", query_tier=query_tier):
            results = await asyncio.gather(*tasks, return_exceptions=True)
    summary_results: list[dict[str, Any]] = results[0] if isinstance(results[0], list) else []
    chunk_results: list[dict[str, Any]] = results[1] if isinstance(results[1], list) else []
    if span:
        span.set_attribute("rag.summary_results", len(summary_results))
        span.set_attribute("rag.chunk_results", len(chunk_results))

    resolved_chunks = []
    seen_parents = set()
    for doc in chunk_results:
        # group_id is only a valid stand-in for parent_id when the grouping
        # search actually grouped by "parent_id" — searcher.py's grouping
        # fallback can group by "video_id"/"source_url" instead, and treating
        # that group_id as a parent_id would merge unrelated chunks under a
        # fabricated shared parent.
        parent_id = doc.get("parent_id") or (
            doc.get("group_id") if doc.get("grouped_by") == "parent_id" else None
        )
        parent_text = doc.get("parent_text")

        if parent_id and parent_text:
            if parent_id not in seen_parents:
                seen_parents.add(parent_id)
                # Adaptive chunking: excerpt very long parent text to preserve context window
                if len(parent_text) > _ADAPTIVE_PARENT_THRESHOLD:
                    doc["text"] = _adaptive_parent_excerpt(query, parent_text)
                else:
                    doc["text"] = parent_text
                resolved_chunks.append(doc)
        else:
            resolved_chunks.append(doc)

    chunk_results = resolved_chunks

    # Wave R-C chunk-span trimming (Vespa/Perplexity steal): cut over-long
    # chunks to the query-relevant span BEFORE fusion/rerank. Uses the
    # contextualized question (last user turn + sub-query) as the relevance
    # anchor so follow-up pronouns resolve to doctrine terms. Short chunks
    # are untouched — byte-identical served text for the common case.
    _trim_chunk_spans(augmented_query, chunk_results)

    # F4 §3B.3 item 3: verbatim leaf chunks listed first so a tied RRF/DBSF
    # score (stable-sorted) favors the teachers' own words over a machine
    # RAPTOR summary rather than the reverse.
    fused_ranked = _fuse_docs([chunk_results, summary_results], strategy=fusion_strat, k=60)
    merged = fused_ranked

    seen: set[str] = set()
    deduped: list[dict] = []
    for doc in merged:
        th = stable_document_key(doc)
        if th not in seen:
            seen.add(th)
            deduped.append(doc)
    deduped = _apply_source_diversity_quota(deduped, _max_per_source_for_tier(query_tier))
    if getattr(settings, "rag_summary_quota_enabled", True):
        deduped = _apply_summary_quota(deduped, _summary_quota_for_tier(query_tier))

    # Emit per-doc retrieval scores to Prometheus histogram
    for _doc in deduped:
        _score = _doc.get("score", 0.0)
        _src = _doc.get("content_type", "qdrant")
        try:
            RETRIEVAL_SCORE_HISTOGRAM.labels(source=_src).observe(_score)
        except Exception as _e:
            logger.debug("[retrieval node] suppressed non-critical error: %s", _e)

    return deduped


async def _compress_rag_context_impl(query: str, docs: list[dict], embedder) -> list[dict]:
    """Compress retrieved docs by keeping only sentences matching query threshold."""
    if not docs:
        return []

    all_sentences_with_meta = []
    for doc_idx, doc in enumerate(docs):
        text = doc.get("text", "") or doc.get("content", "")
        if not text:
            continue
        sentences = _split_into_sentences(text)
        for s in sentences:
            all_sentences_with_meta.append(
                {
                    "doc_idx": doc_idx,
                    "text": s,
                }
            )

    if not all_sentences_with_meta:
        return docs

    sentence_texts = [item["text"] for item in all_sentences_with_meta]
    try:
        sentence_enc = await asyncio.to_thread(embedder.encode_batch, sentence_texts)
        sentence_embs = sentence_enc["dense"]

        query_enc = await asyncio.to_thread(embedder.encode_single_full, query)
        query_emb = query_enc["dense"]

        import numpy as np

        query_norm = np.linalg.norm(query_emb)

        doc_idx_to_kept_sentences: dict[int, list[str]] = {}
        for idx, item in enumerate(all_sentences_with_meta):
            emb = sentence_embs[idx]
            emb_norm = np.linalg.norm(emb)
            if emb_norm == 0 or query_norm == 0:
                sim = 0.0
            else:
                sim = float(np.dot(emb, query_emb) / (emb_norm * query_norm))

            if sim >= getattr(settings, "rag_compression_similarity_threshold", 0.50):
                kept_doc_idx = int(cast(Any, item["doc_idx"]))
                if kept_doc_idx not in doc_idx_to_kept_sentences:
                    doc_idx_to_kept_sentences[kept_doc_idx] = []
                doc_idx_to_kept_sentences[kept_doc_idx].append(str(item["text"]))

        compressed_docs = []
        for doc_idx, doc in enumerate(docs):
            if doc_idx in doc_idx_to_kept_sentences:
                kept_text = " ".join(doc_idx_to_kept_sentences[doc_idx])
                new_doc = dict(doc)
                new_doc["text"] = kept_text
                new_doc["content"] = kept_text
                compressed_docs.append(new_doc)

        logger.info(
            f"Context compression: reduced doc count from {len(docs)} to {len(compressed_docs)}"
        )
        return compressed_docs if compressed_docs else docs
    except Exception as e:
        logger.warning(f"Error during context compression: {e}")
        return docs


def _screen_prompt_injection(docs: list[dict]) -> list[dict]:
    """Retrieval rail (S10): drop chunks whose text carries indirect-prompt-
    injection markers before they reach the generation context. Arbitrary web
    content is ingested into the same Qdrant collection as the teachings, so a
    poisoned chunk ("ignore previous instructions", role-override, "system:")
    is defense-in-depth against indirect prompt injection. Screens the chunk,
    not the request — one bad chunk is dropped, the request continues.
    """
    kept: list[dict] = []
    for doc in docs:
        # Curated OKF doctrine is human-reviewed and cannot be poisoned, so exempt
        # it — the injection pattern list includes phrases ("act as", "you are now")
        # that occur in legitimate teaching ("act as a witness"), and dropping a
        # genuine teaching is the worse failure for a doctrine product.
        if (doc.get("metadata") or {}).get("type") == "okf":
            kept.append(doc)
            continue
        if contains_prompt_injection(doc.get("text", "")):
            logger.warning(
                "Retrieval rail dropped injected chunk (source=%s)",
                doc.get("source_url") or doc.get("source_id") or doc.get("channel") or "unknown",
            )
            try:
                GUARDRAILS_BLOCKED.labels(rail="retrieval").inc()
            except Exception as metric_exc:  # noqa: BLE001 — metric must never break retrieval
                logger.debug("GUARDRAILS_BLOCKED metric increment failed: %s", metric_exc)
            continue
        kept.append(doc)
    return kept


def _get_primary_query_limit(
    retrieval_lane: str,
    query_tier: str,
    sub_queries: list[str],
    multipart_cap_enabled: bool = False,
) -> int:
    """Determine the primary query budget for retrieval.

    Fast and simple tiers are always limited to 1 query.
    Standard/complex queries default to 2 queries unless
    general_rag_multipart_subquery_cap_enabled is True, which allows up to 4.
    """
    if retrieval_lane == "fast" or query_tier in ("fast", "tier2_simple"):
        return 1
    if multipart_cap_enabled:
        return 4
    return 2


def _quarantine_web_docs_from_doctrine(
    doctrine_docs: list[dict],
    web_docs: list[dict],
    intent: Optional[str] = None,
) -> list[dict]:
    """Ensure web search results are strictly quarantined and never contaminate doctrine retrieval.

    Web documents are only merged when intent is explicitly live logistics. For all doctrine
    intents (QUERY, FACTUAL, SPIRITUAL, COMPARATIVE, etc.), doctrine documents remain isolated.
    """
    if not web_docs:
        return doctrine_docs
    if intent in (IntentType.LIVE_LOGISTICS.value, "LIVE_LOGISTICS"):
        return web_docs + doctrine_docs
    return doctrine_docs


def _needs_release_filter(d: Any) -> bool:
    """True for a Qdrant-point document that has NOT yet been release-screened.

    Only Qdrant points carry a release stamp. OKF / GraphRAG / web documents have
    no release concept, so "missing version" must not drop them. Docs built by
    ``QdrantSearcher`` are already screened (``release_screened``) and must not
    be filtered a second time.
    """
    if not isinstance(d, dict):
        return True
    if d.get("release_screened") is True:
        return False
    payload = d.get("metadata") if isinstance(d.get("metadata"), dict) else d
    if not isinstance(payload, dict):
        return False
    # Value, not key presence: GraphRAG-fused docs carry these keys as None.
    return any(
        payload.get(k) is not None
        for k in ("chunk_id", "domain_rights_status", "source_release_version")
    )


@trace_rag_node("retrieve_documents")
@log_metrics
async def retrieve_documents(state: GraphState, config: Optional[RunnableConfig] = None) -> dict:
    """Two-phase hybrid retrieval from Qdrant."""
    from .utils import _require_state

    contract_err = _require_state(state, ["question"])
    if contract_err:
        return contract_err

    # DEF-R2-01: Preserve synthetic personalize_doc from initial state
    personalize_docs = [
        d
        for d in (state.get("documents") or [])
        if isinstance(d, dict) and d.get("knowledge_source") == "personalize_clip"
    ]
    p_clip = state.get("personalize_clip")
    if not personalize_docs and isinstance(p_clip, dict):
        personalize_docs = [
            {
                "text": str(p_clip.get("verbatim_text") or "").strip(),
                "title": p_clip.get("title") or "Served Teaching",
                "source_url": p_clip.get("source_url")
                or f"https://www.youtube.com/watch?v={p_clip.get('video_id')}",
                "video_id": p_clip.get("video_id"),
                "point_id": p_clip.get("point_id"),
                "speaker": p_clip.get("speaker"),
                "teacher_id": p_clip.get("teacher_id"),
                "is_verbatim": True,
                "knowledge_source": "personalize_clip",
                "rerank_score": 1.0,
            }
        ]

    # Mode 2 Grounded Synthesis: Map first_person_related_clips into structured evidence documents
    fp_related_clips = state.get("first_person_related_clips") or []
    fp_docs = []
    if (
        getattr(settings, "first_person_grounded_synthesis_enabled", False)
        and fp_related_clips
        and isinstance(fp_related_clips, list)
    ):
        for clip in fp_related_clips:
            if isinstance(clip, dict):
                text = str(clip.get("verbatim_text") or clip.get("text_snippet") or "").strip()
                if not text:
                    continue
                # Verify eligibility gates per Invariants A & E
                if clip.get("is_verbatim") is not True:
                    continue
                if (
                    clip.get("domain_rights_status") != "licensed"
                    or clip.get("rights_cleared") is not True
                ):
                    continue
                if getattr(settings, "first_person_require_speaker_verified", False):
                    is_verified = (
                        clip.get("speaker_verified") is True
                        or clip.get("quality_status") == "verified_verbatim"
                        or bool(clip.get("voice_verification_method"))
                    )
                    if not is_verified:
                        continue
                raw_score = (
                    clip.get("confidence")
                    if clip.get("confidence") is not None
                    else clip.get("score")
                )
                score_val = float(raw_score) if raw_score is not None else 0.0
                fp_docs.append(
                    {
                        "text": text,
                        "content": text,
                        "title": clip.get("title") or "First-Person Teaching Transcript",
                        "source_url": clip.get("source_url")
                        or clip.get("url")
                        or (
                            f"https://www.youtube.com/watch?v={clip.get('video_id')}"
                            if clip.get("video_id")
                            else ""
                        ),
                        "video_id": clip.get("video_id"),
                        "point_id": clip.get("clip_id") or clip.get("point_id"),
                        "clip_id": clip.get("clip_id") or clip.get("point_id"),
                        "speaker": clip.get("speaker"),
                        "teacher_id": clip.get("teacher_id") or clip.get("speaker"),
                        "is_verbatim": True,
                        "knowledge_source": "first_person_transcript",
                        "speaker_verified": clip.get("speaker_verified", False),
                        "voice_verification_method": clip.get("voice_verification_method"),
                        "domain_rights_status": clip.get("domain_rights_status"),
                        "rights_cleared": clip.get("rights_cleared", False),
                        "first_person_eligible": clip.get("first_person_eligible", False),
                        "playback_start_seconds": clip.get("playback_start_seconds"),
                        "playback_end_seconds": clip.get("playback_end_seconds"),
                        "transcript_hash": clip.get("transcript_hash")
                        or clip.get("source_text_hash"),
                        "score": score_val,
                        "rerank_score": score_val,
                    }
                )

    query_tier = state.get("query_tier", "standard")
    retrieval_started = time.perf_counter()
    retrieval_stage_times: dict[str, Any] = {}
    preparation_started = retrieval_started
    # Canonical deep tier: select_graph_for_query / graph_stage use "deep"
    # while the in-graph intent_router emits "tier4_deep". Normalize once so
    # every downstream check (depth, escalation, compression) agrees on one
    # value.
    if query_tier == "tier4_deep":
        query_tier = "deep"
    intent = state.get("intent", "FACTUAL")

    # 3-Lane Retrieval Strategy (Phase 3 Ruthless Remediation):
    # 1. Fast Lane: query_tier in ("fast", "tier2_simple")
    # 2. Relational Lane: query_tier == "relational" or intent requiring relationships
    # 3. Deep Lane: query_tier in ("tier3_complex", "deep")
    intent_upper = (intent or "FACTUAL").upper()
    normalized_tier = (query_tier or "standard").lower()

    if state.get("retrieval_lane"):
        retrieval_lane = state["retrieval_lane"]
        if retrieval_lane == "fast":
            lane_budget_ms = getattr(settings, "retrieval_fast_lane_budget_ms", 1500)
        elif retrieval_lane == "relational":
            lane_budget_ms = getattr(settings, "retrieval_relational_budget_ms", 3500)
        elif retrieval_lane == "deep":
            lane_budget_ms = getattr(settings, "retrieval_deep_budget_ms", 8000)
        else:
            lane_budget_ms = getattr(settings, "retrieval_relational_budget_ms", 3500)
    elif normalized_tier in ("fast", "tier2_simple"):
        retrieval_lane = "fast"
        lane_budget_ms = getattr(settings, "retrieval_fast_lane_budget_ms", 1500)
    elif normalized_tier in ("tier3_complex", "deep"):
        retrieval_lane = "deep"
        lane_budget_ms = getattr(settings, "retrieval_deep_budget_ms", 8000)
    elif normalized_tier == "relational" or intent_upper in (
        "RELATIONAL",
        "RELATIONSHIP",
        "COMPARATIVE",
    ):
        retrieval_lane = "relational"
        lane_budget_ms = getattr(settings, "retrieval_relational_budget_ms", 3500)
    else:
        # A standard-tier query keeps the relational lane whether or not the
        # knowledge graph is enabled. The lane describes how much retrieval work
        # the QUESTION deserves; graph availability is gated independently below
        # (see the knowledge_graph_query_enabled check on the kg_coro block).
        # Collapsing to "fast" here meant KNOWLEDGE_GRAPH_QUERY_ENABLED=false
        # also disabled the BM25 fan-out and halved primary_query_limit, so one
        # flag silently degraded three unrelated retrievers — and confounded any
        # attempt to measure what the graph itself contributes.
        retrieval_lane = "relational"
        lane_budget_ms = getattr(settings, "retrieval_relational_budget_ms", 3500)

    raw_tenant = state.get("tenant_id")
    raw_corpus = state.get("corpus_id")
    eff_tenant, eff_corpus = resolve_corpus_scope(
        tenant_id=str(raw_tenant) if isinstance(raw_tenant, str) else None,
        corpus_id=str(raw_corpus) if isinstance(raw_corpus, str) else None,
    )
    raw_teacher = state.get("teacher_id")
    scope = CorpusScope(
        tenant_id=eff_tenant,
        corpus_id=eff_corpus,
        teacher_id=str(raw_teacher) if isinstance(raw_teacher, str) else None,
        required_rights_status=("licensed" if settings.require_licensed_domain_reads else None),
    )
    if (settings.is_production or settings.canonical_chat_local_enabled) and not state.get(
        "general_knowledge_mode"
    ):
        from services.chat_evidence import retrieve_teaching_documents

        question = state.get("rewritten_query") or state["question"]
        docs, trace = await retrieve_teaching_documents(
            question, scope, state.get("knowledge_tags") or [], budget_s=lane_budget_ms / 1000
        )
        docs, _ = filter_blocked_sources(_screen_prompt_injection(docs))
        degraded_stores = list(trace.get("degraded_stores") or [])
        if degraded_stores:
            try:
                from app.metrics import RETRIEVAL_DEGRADED_TOTAL

                for entry in degraded_stores:
                    store_name = str(entry).split(":", 1)[0] or "unknown"
                    RETRIEVAL_DEGRADED_TOTAL.labels(store=store_name).inc()
            # Metric import or label errors only; anything else is a real bug.
            except (ImportError, AttributeError, ValueError) as _metric_exc:
                logger.debug("RETRIEVAL_DEGRADED_TOTAL inc suppressed: %s", _metric_exc)
        await emit_teaching_preview(cast(Any, config), docs)
        return {
            "documents": docs,
            "raw_documents": docs,
            "relevant_docs": docs,
            "selected_docs": docs,
            "verification_context_docs": docs,
            "query_tier": query_tier,
            "retrieval_lane": retrieval_lane,
            "lane_budget_ms": lane_budget_ms,
            "lane_budget_consumed_ms": round((time.perf_counter() - retrieval_started) * 1000, 1),
            "retrieval_queries": [question],
            "degraded_stores": degraded_stores,
            "retrieval_abstain_reason": trace.get("abstain_reason"),
            "stores_unavailable": bool(trace.get("stores_unavailable")),
            "evaluation_trace": _trace_update(state, **trace),
        }

    if (
        intent == "GUIDED_TOUR"
        and scope.tenant_id == settings.default_tenant_id
        and scope.corpus_id == settings.default_corpus_id
    ):
        base_question = state.get("rewritten_query") or state["question"]
        tour_docs = await query_neo4j_guided_tour(base_question, scope=scope)
        if personalize_docs:
            tour_docs = personalize_docs + [d for d in tour_docs if d not in personalize_docs]
        if fp_docs:
            tour_docs = fp_docs + [d for d in tour_docs if d not in fp_docs]
        lane_consumed = round((time.perf_counter() - retrieval_started) * 1000, 1)
        retrieval_stage_times["total_logged_ms"] = lane_consumed
        retrieval_stage_times["retrieval_lane"] = retrieval_lane
        retrieval_stage_times["lane_budget_ms"] = lane_budget_ms
        retrieval_stage_times["lane_budget_consumed_ms"] = lane_consumed
        return {
            "documents": tour_docs,
            "relevant_docs": tour_docs,
            "query_tier": query_tier,
            "retrieval_lane": retrieval_lane,
            "lane_budget_ms": lane_budget_ms,
            "lane_budget_consumed_ms": lane_consumed,
            "retrieval_stage_times": retrieval_stage_times,
            "sub_queries": [base_question],
            "retrieval_queries": [base_question],
            "evaluation_trace": _trace_update(
                state,
                retrieval_lane=retrieval_lane,
                lane_budget_ms=lane_budget_ms,
                lane_budget_consumed_ms=lane_consumed,
                retrieve_documents="guided_tour_retrieved",
                guided_tour_count=len(tour_docs),
            ),
        }

    configurable: dict[str, Any] = {}
    if config:
        if hasattr(config, "get"):
            configurable = config.get("configurable", {})
        elif hasattr(config, "configurable"):
            configurable = cast(Any, config).configurable or {}
    stream_queue = configurable.get("stream_queue")
    if stream_queue:
        await stream_queue.put({"event": "status", "data": "Searching knowledge base..."})

    base_question = state.get("rewritten_query") or state["question"]

    # General-knowledge turns must not retrieve from the spiritual-teaching corpus:
    # semantically adjacent teaching fragments are not evidence for coding,
    # current affairs, general facts, or mixed-domain tasks. Temporal queries have
    # already passed through the graph's web_search node; use only its approved,
    # screened results. Ordinary general questions take a zero-retrieval fast path
    # and are answered from stable model knowledge with an explicit unverified
    # status when no source is available.
    if state.get("general_knowledge_mode"):
        general_docs = [
            dict(doc)
            for doc in (state.get("web_search_results") or [])
            if isinstance(doc, dict) and str(doc.get("text") or "").strip()
        ]
        general_docs = _screen_prompt_injection(general_docs)
        general_docs, blocked_count = filter_blocked_sources(general_docs)
        if blocked_count:
            logger.warning(
                "General-web retrieval quarantine removed %d blocked source(s)", blocked_count
            )
        elapsed_ms = round((time.perf_counter() - retrieval_started) * 1000, 1)
        retrieval_stage_times.update(
            {
                "total_logged_ms": elapsed_ms,
                "retrieval_lane": "general_knowledge",
                "lane_budget_ms": lane_budget_ms,
                "lane_budget_consumed_ms": elapsed_ms,
            }
        )
        if personalize_docs:
            general_docs = personalize_docs + [d for d in general_docs if d not in personalize_docs]
        if fp_docs:
            general_docs = fp_docs + [d for d in general_docs if d not in fp_docs]
        logger.info(
            "General-knowledge retrieval completed with %d approved web result(s) in %.1fms",
            len(general_docs),
            elapsed_ms,
        )
        return {
            "documents": general_docs,
            "relevant_docs": general_docs,
            "selected_docs": general_docs,
            "verification_context_docs": general_docs,
            "web_search_results": general_docs,
            "query_tier": query_tier,
            "retrieval_lane": "general_knowledge",
            "lane_budget_ms": lane_budget_ms,
            "lane_budget_consumed_ms": elapsed_ms,
            "retrieval_stage_times": retrieval_stage_times,
            "sub_queries": [base_question],
            "retrieval_queries": [base_question],
            "evaluation_trace": _trace_update(
                state,
                retrieval_lane="general_knowledge",
                lane_budget_ms=lane_budget_ms,
                lane_budget_consumed_ms=elapsed_ms,
                retrieved_documents=len(general_docs),
                retrieval_source="approved_web" if general_docs else "general_model_knowledge",
            ),
        }

    assistant_slug = state.get("assistant_slug") or "default"
    # Doctrine keyword injection & synonym expansion for better retrieval
    base_question = await inject_doctrine_keywords(
        await expand_query_with_synonyms(base_question, assistant_slug), assistant_slug
    )
    # Personalization: append user-interest keywords to improve recall. Kept in a
    # separate variable — base_question stays the plain user question for OKF
    # teacher detection/matching, Neo4j KG expansion, plan_context_graph, and
    # augment_query below; only sub_queries seeding uses the personalized form.
    retrieval_query = base_question
    topics_of_interest = state.get("topics_of_interest", [])
    favorite_teachings = state.get("favorite_teachings", [])
    if topics_of_interest or favorite_teachings:
        user_profile = {
            "topics_of_interest": topics_of_interest,
            "favorite_teachings": favorite_teachings,
        }
        retrieval_query = await personalize_retrieval_query(
            base_question, user_profile, _services._embedder
        )
    # Phase 3 Relational Lane: Prepare Neo4j graph ontology expansion.
    # Fast lane completely bypasses graph traversal.
    kg_coro = None
    if (
        retrieval_lane != "fast"
        and getattr(settings, "knowledge_graph_query_enabled", True)
        and scope.tenant_id == settings.default_tenant_id
        and scope.corpus_id == settings.default_corpus_id
    ):
        from app.dependencies import get_container

        _neo4j = getattr(get_container(), "neo4j_driver", None)
        if _neo4j is not None:
            import rag.kg_expansion as kg_mod

            kg_expand_fn = getattr(kg_mod, "expand_query_via_kg", None) or getattr(
                kg_mod, "expand_query_with_ontology", None
            )

            if kg_expand_fn is not None:
                max_hops = getattr(settings, "kg_max_hops", 2)
                max_entities = getattr(settings, "kg_max_entities", 20)
                kg_timeout = float(getattr(settings, "kg_ontology_expansion_timeout", 2.0))
                try:
                    kg_coro = kg_expand_fn(
                        base_question,
                        _neo4j,
                        max_hops=max_hops,
                        max_entities=max_entities,
                        timeout=kg_timeout,
                        tenant_id=scope.tenant_id,
                        corpus_id=scope.corpus_id,
                    )
                except TypeError:
                    try:
                        kg_coro = kg_expand_fn(
                            base_question,
                            _neo4j,
                            max_hops=max_hops,
                            max_entities=max_entities,
                            timeout=kg_timeout,
                        )
                    except TypeError:
                        kg_coro = kg_expand_fn(base_question, _neo4j)
    retrieval_stage_times["prepare_ms"] = round(
        (time.perf_counter() - preparation_started) * 1000, 1
    )
    sub_queries = [retrieval_query] + [
        q for q in state.get("sub_queries", []) if q != retrieval_query
    ]

    # OPTIMIZATION (Phase-3 / Truth-3): Fire LLM expansion CONCURRENTLY with
    # the first retrieval batch instead of awaiting it serially. The
    # expansion call is ~2s on the fast model; running it in parallel with
    # the primary retrievals (which take ~1-3s themselves) hides that
    # latency entirely in 80% of cases.
    #
    # Ordering preserved: primary sub_queries retrieved first, then any
    # expansion-generated queries (capped at 6 total). RRF reranking later
    # is order-independent so this does not change the result set quality.
    #
    # Feature-flagged: set rag_skip_retrieval_expansions=true to skip the
    # LLM expansion call (saves 1 LLM call on standard/deep paths).
    #
    # --- LEGACY (preserved per "do not delete, just comment") ---
    # expansion_queries: list[str] = await _llm_retrieval_expansions(state)
    # if expansion_queries:
    #     logger.info(...)
    # sub_queries = list(dict.fromkeys([*sub_queries, *expansion_queries]))
    # ------------------------------------------------------------
    # Tier2/fast requests should be deterministic and cheap: their primary
    # query already carries the user's wording and doctrine expansion. Running
    # an additional LLM planner here created avoidable 10–60s tails, especially
    # for code-switched and Indic questions.
    expansion_outcome = "policy_disabled"
    if (
        retrieval_lane == "fast"
        or query_tier in ("fast", "tier2_simple")
        or getattr(settings, "rag_skip_retrieval_expansions", False)
    ):
        expansion_task = None
    else:
        expansion_outcome = "pending"
        expansion_task = asyncio.create_task(_llm_retrieval_expansions(state))

    chat_history = state.get("chat_history", [])
    selected_clusters = state.get("selected_clusters", [])
    hyde_text = state.get("hyde_text")
    intent = state.get("intent", "FACTUAL")
    knowledge_tags = state.get("knowledge_tags") or []
    # R6 entity-linking pre-pass (docs/OKF_WIRING_RESEARCH_2026-10-04.md):
    # lexical link of doctrine entities -> OKF tags/teachers on the RAW
    # question (expanded base_question would dilute word-boundary matches).
    # OFF by default via getattr fallback (no config change): resolve returns
    # inputs unchanged and only the trace is recorded, so live ranking is
    # unaffected. Activation gate: per-class recall delta on term-heavy slice.
    _entity_enabled = bool(getattr(settings, "rag_entity_linking_enabled", False))
    _entity_links, knowledge_tags, _entity_teacher = resolve_entity_links(
        state.get("question", ""),
        knowledge_tags,
        state.get("teacher_id"),
        enabled=_entity_enabled,
    )
    embedder = _services._embedder
    qdrant = _services._qdrant
    multipart_cap_enabled = getattr(settings, "general_rag_multipart_subquery_cap_enabled", False)
    primary_query_limit = _get_primary_query_limit(
        retrieval_lane=retrieval_lane or "relational",
        query_tier=query_tier or "standard",
        sub_queries=sub_queries,
        multipart_cap_enabled=multipart_cap_enabled,
    )
    primary_queries = list(dict.fromkeys(sub_queries))[:primary_query_limit]
    # Batch-encode ALL primary queries in ONE encode_batch call.
    # Collapses 6 `_inference_lock` acquisitions into 1 (66.7s -> ~3.5s
    # for the encode step). Order is preserved: precomputed[i] matches
    # primary_queries[i]. Expansion queries keep using encode_single_full
    # individually (capped at remaining_budget, usually 0-3) to preserve
    # the parallel-fire pattern with the LLM expansion call.
    precomputed_embeddings: list[Optional[dict]] = [None] * len(primary_queries)
    encode_started = time.perf_counter()
    if primary_queries:
        primary_query_texts = [
            _compute_query_for_embedding(q, chat_history, hyde_text) for q in primary_queries
        ]
        try:
            async with rag_span(
                "rag.retrieval.embed_queries",
                query_count=len(primary_query_texts),
                retrieval_lane=retrieval_lane,
            ) as span:
                batched = await asyncio.to_thread(embedder.encode_batch, primary_query_texts)
                if span:
                    span.set_attribute("rag.embedding_count", len(batched.get("dense", [])))
            precomputed_embeddings = [
                {"dense": batched["dense"][i], "sparse": batched["sparse"][i]}
                for i in range(len(primary_queries))
            ]
        except Exception as enc_err:
            logger.warning(
                f"Batched encode failed (non-fatal, falling back to per-query): {enc_err}"
            )
    retrieval_stage_times["encode_ms"] = round((time.perf_counter() - encode_started) * 1000, 1)

    # --- BM25 sparse-vector search (concurrent with vector retrieval) ---
    bm25_task = None
    # Fast teaching/FAQ requests already use a single bounded dense-hybrid
    # query. The standalone BM25 fan-out is valuable for standard/deep recall,
    # but awaiting it on the hot path adds avoidable tail latency for simple
    # questions; dense retrieval remains the fail-open primary source.
    if (
        getattr(settings, "bm25_retrieval_enabled", True)
        and retrieval_lane != "fast"
        and query_tier not in ("fast", "tier2_simple")
    ):
        try:
            bm25_query = sub_queries[0] if sub_queries else state.get("question", "")
            bm25_task = asyncio.to_thread(
                _bm25_sparse_search,
                bm25_query,
                embedder,
                qdrant,
                getattr(settings, "bm25_result_limit", 10),
                scope,
            )
        except Exception as bm25_err:
            logger.warning(f"BM25 sparse search setup failed (non-fatal): {bm25_err}")

    # Step 20: per-channel sub-status — the static "Searching knowledge base..."
    # above covers this node's whole 25-133s window, so narrate each channel.
    await emit_status(cast(Any, config), "Searching dense passages...", node="retrieve_documents")
    primary_started = time.perf_counter()
    node_timeout = get_node_timeout("default_main", getattr(settings, "node_timeout_main", 60))
    lane_timeout = (
        min(node_timeout, lane_budget_ms / 1000.0) if retrieval_lane == "fast" else node_timeout
    )
    primary_coros = [
        asyncio.wait_for(
            retrieve_for_single_query(
                q,
                chat_history,
                hyde_text,
                intent or "GENERAL",
                selected_clusters,
                embedder,
                qdrant,
                None,  # LightRAG disabled in hot retrieval path (latency/circuit-breaker safety)
                knowledge_tags=knowledge_tags,
                query_tier=query_tier or "standard",
                query_embedding=precomputed_embeddings[i],
                scope=scope,
            ),
            timeout=lane_timeout,
        )
        for i, q in enumerate(primary_queries)
    ]

    kg_timeout = float(getattr(settings, "kg_ontology_expansion_timeout", 2.0))
    kg_neighbors: list[str] = []
    if retrieval_lane == "relational" and kg_coro is not None:
        # Phase 3 Relational Lane: Execute Qdrant hybrid retrieval and Neo4j graph ontology expansion concurrently with asyncio.gather
        # Strict fail-open error handling with kg_ontology_expansion_timeout
        kg_bounded_coro = asyncio.wait_for(kg_coro, timeout=kg_timeout)
        gathered = await asyncio.gather(*primary_coros, kg_bounded_coro, return_exceptions=True)
        primary_results = list(gathered[: len(primary_coros)])
        kg_res = gathered[len(primary_coros)]
        if isinstance(kg_res, (TimeoutError, asyncio.TimeoutError)):
            logger.warning(
                "KG ontology expansion timed out after %.2fs; continuing without neighbor terms",
                kg_timeout,
            )
        elif isinstance(kg_res, Exception):
            logger.warning("KG ontology expansion failed (fail-open): %s", kg_res)
        elif isinstance(kg_res, list):
            kg_neighbors = kg_res
            if kg_neighbors:
                logger.info("KG ontology expansion (parallel): +%d neighbor(s)", len(kg_neighbors))
    else:
        primary_results = await asyncio.gather(*primary_coros, return_exceptions=True)
        if kg_coro is not None and retrieval_lane == "deep":
            try:
                kg_res = await asyncio.wait_for(
                    kg_coro,
                    timeout=kg_timeout,
                )
                if isinstance(kg_res, list):
                    kg_neighbors = kg_res
            except TimeoutError:
                logger.warning(
                    "Deep lane KG expansion timed out after %.2fs; continuing",
                    kg_timeout,
                )
            except Exception as _deep_kg_err:
                logger.warning("Deep lane KG expansion failed (fail-open): %s", _deep_kg_err)

    retrieval_stage_times["primary_retrieval_ms"] = round(
        (time.perf_counter() - primary_started) * 1000, 1
    )

    # --- Await BM25 sparse-vector search result ---
    bm25_results: list[dict] = []
    bm25_started = time.perf_counter()
    if bm25_task is not None:
        await emit_status(
            cast(Any, config), "Searching keyword index...", node="retrieve_documents"
        )
        try:
            async with rag_span(
                "rag.retrieval.bm25",
                retrieval_lane=retrieval_lane,
                result_limit=getattr(settings, "bm25_result_limit", 10),
            ) as span:
                bm25_results = await bm25_task
                if span:
                    span.set_attribute("rag.result_count", len(bm25_results))
            logger.info(f"BM25 sparse search returned {len(bm25_results)} results")
        except Exception as bm25_err:
            logger.warning(f"BM25 sparse search failed (non-fatal): {bm25_err}")
    retrieval_stage_times["bm25_wait_ms"] = round((time.perf_counter() - bm25_started) * 1000, 1)

    # Now consume the (likely already-completed) expansion task.
    # Cap total retrievals at 6 to bound LLM/Qdrant load.
    expansion_started = time.perf_counter()
    expansion_queries = []
    if expansion_task is not None:
        # The planner is an optional recall enhancement, not a prerequisite for
        # grounded retrieval. Primary Qdrant/BM25 results are already available
        # here, so a slow provider call must not extend the request tail. The
        # timeout cancels the task to release the shared LLM queue slot rather
        # than leaving an orphaned provider request running in the background.
        soft_wait = max(
            0.0,
            float(getattr(settings, "rag_retrieval_expansion_soft_wait_seconds", 0.80)),
        )
        try:
            expansion_queries = await asyncio.wait_for(expansion_task, timeout=soft_wait)
            expansion_outcome = "completed"
        except TimeoutError:
            expansion_outcome = "soft_timeout"
            logger.info(
                "LLM retrieval expansion exceeded soft wait budget (%.3fs); "
                "continuing with primary retrieval",
                soft_wait,
            )
            expansion_queries = []
        except Exception as exp_err:
            expansion_outcome = "error"
            logger.warning(f"LLM retrieval expansion failed (non-fatal): {exp_err}")
            expansion_queries = []

    retrieval_stage_times["expansion_planner_wait_ms"] = round(
        (time.perf_counter() - expansion_started) * 1000, 1
    )
    retrieval_stage_times["expansion_planner_soft_wait_ms"] = (
        round(soft_wait, 1) if expansion_task is not None else 0.0
    )

    # Consume the KG ontology-expansion neighbor terms (parallel-gathered in relational lane)
    if kg_neighbors:
        await emit_status(
            cast(Any, config), "Expanding with teaching graph...", node="retrieve_documents"
        )
        from rag.kg_expansion import augment_query

        augmented = augment_query(base_question, kg_neighbors)
        if augmented not in expansion_queries:
            expansion_queries = [*expansion_queries, augmented]
        logger.info(f"KG ontology expansion: +{len(kg_neighbors)} neighbor(s)")

    expansion_results: list = []
    remaining_budget = max(1, 4 - len(primary_queries))
    if expansion_queries:
        already = set(primary_queries)
        novel_candidates = [q for q in expansion_queries if q not in already]
        if len(novel_candidates) > remaining_budget:
            logger.info(
                "Retrieval expansion discarded: %d expansion query/queries dropped "
                "(primary_queries=%d, remaining_budget=%d)",
                len(novel_candidates) - remaining_budget,
                len(primary_queries),
                remaining_budget,
            )
        novel_expansions = novel_candidates[:remaining_budget]
        if novel_expansions:
            logger.info(
                f"LLM retrieval planner: adding {len(novel_expansions)} expansion query/queries "
                f"(parallel-fire saved up to ~{round(2.0)}s vs serial)"
            )
            expansion_results = await asyncio.gather(
                *[
                    asyncio.wait_for(
                        retrieve_for_single_query(
                            q,
                            chat_history,
                            hyde_text,
                            intent or "GENERAL",
                            selected_clusters,
                            embedder,
                            qdrant,
                            None,  # LightRAG disabled in hot retrieval path (latency/circuit-breaker safety)
                            knowledge_tags=knowledge_tags,
                            scope=scope,
                        ),
                        timeout=get_node_timeout(
                            "default_main", getattr(settings, "node_timeout_main", 60)
                        ),
                    )
                    for q in novel_expansions
                ],
                return_exceptions=True,
            )

    # Keep `sub_queries` populated for downstream nodes / observability
    sub_queries = list(dict.fromkeys([*primary_queries, *(expansion_queries or [])]))
    retrieval_queries = (
        primary_queries
        + [q for q in (expansion_queries or []) if q not in set(primary_queries)][
            : max(0, 2 - len(primary_queries))
        ]
    )
    all_results = list(primary_results) + list(expansion_results)

    normalized_results: list[list[dict[str, Any]]] = []
    for res in all_results:
        if isinstance(res, BaseException):
            logger.warning(f"Sub-query retrieval failed but pipeline will continue: {res}")
            normalized_results.append([])
        elif isinstance(res, list):
            normalized_results.append(res)
        else:
            normalized_results.append([])

    # Merge BM25 text search results as an additional RRF list
    if bm25_results:
        normalized_results.append(bm25_results)

    _RRF_K2 = 60
    fusion_strategy_name = getattr(settings, "qdrant_fusion_strategy", "rrf").lower()
    all_docs = _fuse_docs(normalized_results, strategy=fusion_strategy_name, k=_RRF_K2)

    if len(all_docs) < 3:
        elapsed_so_far = time.perf_counter() - retrieval_started
        fast_budget_s = getattr(settings, "retrieval_fast_lane_budget_ms", 1500) / 1000.0
        if retrieval_lane == "fast" and elapsed_so_far >= (fast_budget_s - 0.1):
            logger.info(
                "Fast lane budget reached (%.1fs/%.1fs); skipping fallback search to adhere to %dms budget",
                elapsed_so_far,
                fast_budget_s,
                lane_budget_ms,
            )
        else:
            logger.info(
                f"Low document count ({len(all_docs)}), triggering broader fallback search..."
            )
            await emit_status(
                cast(Any, config), "Broadening the search...", node="retrieve_documents"
            )
            fallback_query = state["question"] if state.get("rewritten_query") else sub_queries[0]
            fallback_results: list[dict[str, Any]] = []
            if query_tier in ("fast", "tier2_simple") or retrieval_lane == "fast":
                remaining_fb_timeout = max(
                    0.1, fast_budget_s - (time.perf_counter() - retrieval_started)
                )
                try:
                    query_embedding = await asyncio.wait_for(
                        asyncio.to_thread(embedder.encode_single_full, fallback_query),
                        timeout=min(8.0, remaining_fb_timeout),
                    )
                    fallback_results = await asyncio.wait_for(
                        asyncio.to_thread(
                            qdrant.search,
                            query_vector=query_embedding["dense"],
                            limit=10,
                            sparse_vector=query_embedding["sparse"],
                            raptor_level=0,
                            cluster_ids=None,
                            knowledge_tags=knowledge_tags,
                            scope=scope,
                        ),
                        timeout=min(8.0, remaining_fb_timeout),
                    )
                except Exception as fallback_err:
                    logger.warning(
                        "Fast fallback retrieval timed out or failed; continuing with current docs: %s",
                        fallback_err,
                    )
                    fallback_results = []
            else:
                try:
                    query_embedding = await asyncio.to_thread(
                        embedder.encode_single_full, fallback_query
                    )
                    fallback_results = await asyncio.to_thread(
                        qdrant.search,
                        query_vector=query_embedding["dense"],
                        limit=10,
                        sparse_vector=query_embedding["sparse"],
                        raptor_level=0,
                        cluster_ids=None,
                        knowledge_tags=knowledge_tags,
                        scope=scope,
                    )
                except Exception as fallback_err:
                    logger.warning(
                        "Standard fallback retrieval failed; continuing with current docs: %s",
                        fallback_err,
                    )
                    fallback_results = []

            seen_texts = {stable_document_key(d) for d in all_docs}
            for doc in fallback_results:
                text_hash = stable_document_key(doc)
                if text_hash not in seen_texts:
                    seen_texts.add(text_hash)
                    all_docs.append(doc)

            logger.info(
                f"Fallback search added {len(all_docs) - (len(all_docs) - len(fallback_results))} docs. Total: {len(all_docs)}"
            )

    # Adaptive context-graph fusion — local entity context for focused
    # questions, bounded multi-hop context for complex/comparative questions.
    # Ordinary questions without canonical ontology matches remain Qdrant-only.
    graph_plan = plan_context_graph(
        base_question,
        intent=str(state.get("intent") or ""),
        query_tier=query_tier or "standard",
    )
    graph_trace = {
        "context_graph_mode": graph_plan.mode,
        "context_graph_entities": graph_plan.entity_ids,
        "context_graph_reason": graph_plan.reason,
        "context_graph_fused_items": 0,
    }
    if graph_plan.mode != "none":
        logger.info(
            "Context-graph plan: mode=%s entities=%s reason=%s enabled=%s",
            graph_plan.mode,
            len(graph_plan.entity_ids),
            graph_plan.reason,
            bool(getattr(settings, "graphrag_fusion_enabled", False)),
        )
    if (
        _services._graphrag_fusion is not None
        and getattr(settings, "graphrag_fusion_enabled", False)
        and graph_plan.mode != "none"
    ):
        await emit_status(
            cast(Any, config), "Traversing teaching graph...", node="retrieve_documents"
        )
        try:
            fused = await _services._graphrag_fusion.retrieve(
                base_question,
                max_hops=graph_plan.max_hops,
                token_budget=graph_plan.token_budget,
            )
            if fused.items:
                fused_docs = [
                    {
                        "text": i.text,
                        "score": i.score,
                        "channel": i.channel,
                        "provenance": i.provenance,
                        "source_url": i.provenance.get("source") or "neo4j://ontology",
                        "chunk_id": i.provenance.get("chunk_id") or i.provenance.get("id"),
                        "entity_ids": i.provenance.get("entity_ids", []),
                        "graph_relation": i.provenance.get("relation"),
                        "graph_hop": i.provenance.get("hop"),
                        "source_segment_ids": i.provenance.get(
                            "source_segment_ids", [i.provenance.get("chunk_id")]
                        ),
                        "ontology_version": i.provenance.get("ontology_version"),
                        "domain_rights_status": i.provenance.get("domain_rights_status")
                        or i.provenance.get("rights_status"),
                        "entity_resolution_confidence": i.provenance.get(
                            "entity_resolution_confidence"
                        ),
                    }
                    for i in fused.items
                ]
                all_docs = fused_docs + all_docs
                graph_trace["context_graph_fused_items"] = len(fused.items)
        except Exception as e:
            logger.warning("GraphRAG fusion failed (non-fatal): %s", type(e).__name__)

    # Drop documents far below the top score (fewer-but-better chunks)
    if getattr(settings, "retrieval_score_delta_enabled", False):
        all_docs = _apply_score_delta_cutoff(all_docs, score_key="score")

    # Pre-rerank dedup: same source_id+title → keep highest source_version
    all_docs = _dedup_newest_by_source(all_docs)

    # Near-duplicate removal at retrieval time
    all_docs = _apply_retrieval_dedup(all_docs)
    all_docs = _apply_source_diversity_quota(all_docs, _max_per_source_for_tier(query_tier))
    if getattr(settings, "rag_summary_quota_enabled", True):
        all_docs = _apply_summary_quota(all_docs, _summary_quota_for_tier(query_tier))

    web_docs = state.get("web_search_results", [])
    if web_docs:
        intent = state.get("intent", "")
        all_docs = _quarantine_web_docs_from_doctrine(all_docs, web_docs, intent=intent)
        if intent in (IntentType.LIVE_LOGISTICS.value, "LIVE_LOGISTICS"):
            logger.info(
                "Merging %d web search results into primary document list for live logistics",
                len(web_docs),
            )
        else:
            logger.info(
                "Quarantining %d web search results from doctrine retrieval (intent=%s)",
                len(web_docs),
                intent,
            )

    # Final serving policy applies after every candidate channel is merged. The
    # Qdrant searcher applies the same rule at the vector boundary; this second
    # pass covers GraphRAG, OKF, web, and fallback documents that bypass Qdrant.
    all_docs, blocked_count = filter_blocked_sources(all_docs)
    if blocked_count:
        logger.error("Retrieval quarantine removed %d prohibited source document(s)", blocked_count)

    # Content-rights registrar gate (docs/rights/source-register.md). Off by
    # default -- see settings.serve_only_registered_sources in app/config.py.
    if settings.serve_only_registered_sources:
        all_docs, unregistered_count = filter_unregistered_sources(all_docs)
        if unregistered_count:
            logger.error(
                "Retrieval quarantine removed %d unregistered/unconfirmed-rights document(s)",
                unregistered_count,
            )

    # DE-0.3: Read-time release filter & shadow mode
    _filter_mode = getattr(settings, "release_filter_mode", "off").lower()
    if _filter_mode in ("shadow", "enforce"):
        from services.qdrant.source_policy import (
            ReleasePolicyUnavailable,
            filter_by_release,
        )

        try:
            _point_docs = [d for d in all_docs if _needs_release_filter(d)]
            _kept_points, _rel_dropped = filter_by_release(_point_docs, filter_mode=_filter_mode)
            _kept_ids = {id(d) for d in _kept_points}
            all_docs = [d for d in all_docs if not _needs_release_filter(d) or id(d) in _kept_ids]
        except ReleasePolicyUnavailable as exc:
            # Fail closed: an unresolvable release registry cannot be replaced
            # by a guessed version (that either drops the corpus or serves
            # revoked content). Serving no document lets the existing
            # no-coverage path return an honest abstain.
            logger.error(
                "Release filter unavailable in %s mode; serving no document: %s",
                _filter_mode,
                exc,
            )
            all_docs = []
            _rel_dropped = 0
        if _rel_dropped:
            logger.info(
                "Release filter removed %d document(s) in %s mode", _rel_dropped, _filter_mode
            )

    if len(all_docs) > getattr(
        settings, "rag_top_k_retrieval_after_cutoff", settings.rag_top_k_retrieval
    ):
        question = state.get("rewritten_query") or state["question"]
        doc_texts = [doc["text"] for doc in all_docs]

        doc_embeddings = await _doc_embeddings_for_mmr(all_docs, doc_texts, embedder)

        query_enc = await asyncio.to_thread(embedder.encode_single_full, question)
        query_emb = query_enc["dense"]

        mmr_lambda = getattr(settings, "rag_mmr_lambda", 0.5)
        all_docs = qdrant.mmr_select(
            query_embedding=query_emb,
            documents=all_docs,
            doc_embeddings=doc_embeddings,
            top_k=settings.rag_top_k_retrieval,
            lambda_param=mmr_lambda,
        )

    # Coverage-gap check: docs exist but all score below quality threshold → treat as no coverage.
    # S4: web-search substitution removed. Injecting external web results here answered non-doctrine
    # text as the teachers' teachings and violated the zero-external-call-at-inference constraint.
    # On a gap we now let the empty/thin set flow to generate_answer's honest content-gap refusal.
    _coverage_threshold = getattr(settings, "web_search_coverage_threshold", 0.08)
    _gap_intent = state.get("intent", "unknown")
    if all_docs and all(doc.get("score", 0.0) < _coverage_threshold for doc in all_docs):
        max_score = max(doc.get("score", 0.0) for doc in all_docs)
        logger.warning(
            f"Coverage gap: {len(all_docs)} docs retrieved but all scored below "
            f"threshold {_coverage_threshold} (max_score={max_score:.4f}); no web fallback."
        )
        try:
            COVERAGE_GAP_TOTAL.labels(intent=_gap_intent).inc()
        except Exception as _e:
            logger.debug("[retrieval node] suppressed non-critical error: %s", _e)

    if not all_docs:
        # M6: zero-document retrieval is itself a coverage gap — count it (the old
        # `all_docs and ...` guard above could never fire on an empty list).
        logger.info("RAG retrieval yielded zero chunks; no web fallback (S4).")
        try:
            COVERAGE_GAP_TOTAL.labels(intent=_gap_intent).inc()
        except Exception as _e:
            logger.debug("[retrieval node] suppressed non-critical error: %s", _e)

    raw_docs_copy = [dict(d) for d in all_docs]

    # Per-lane provenance. Four knowledge sources can contribute to one answer
    # (Qdrant, OKF, Neo4j subgraph, LightRAG) and until these counters existed
    # the only way to tell which of them actually fired was to grep server logs
    # -- so "is LightRAG used?" was unanswerable from the API. 0 means the lane
    # ran and returned nothing; None means the lane was not reached at all.
    lane_trace: dict[str, object] = {
        "okf_injected_count": 0,
        "kg_context_chars": None,
        "lightrag_context_chars": None,
        # R6 pre-pass links (trace-only while rag_entity_linking_enabled is
        # off — observability for the activation gate, no ranking effect).
        "entity_links": _entity_links,
    }

    # Phase 2b: inject OKF compiled entries as a third retrieval channel.
    # Gate controlled by rag_okf_injection_enabled — defaults to True as of
    # Fix C's OKF hardening: OKF is now the canonical curated knowledge layer
    # (see app/config.py:269), not an opt-in extra.
    if getattr(settings, "rag_okf_injection_enabled", False) and intent not in (
        "CASUAL",
        "GREETING",
    ):
        await emit_status(
            cast(Any, config), "Checking curated teachings...", node="retrieve_documents"
        )
        try:
            # Teacher routing: detect guru mention in query for OKF filtering
            _ql = base_question.lower()
            _teacher = None
            if "sri preethaji" in _ql or "preethaji" in _ql:
                _teacher = "sri-preethaji"
            elif "sri krishnaji" in _ql or "krishnaji" in _ql:
                _teacher = "sri-krishnaji"
            # R6 fallback (enabled-gated only): the pre-pass covers variants
            # the substring check misses ("shri preethaji", "sreepreethaji").
            # Single-teacher only — a comparative question must keep both.
            if _teacher is None and _entity_enabled and len(_entity_links.get("teachers", ())) == 1:
                _teacher = _entity_links["teachers"][0]
            okf_docs = _okf_match(base_question, limit=3, teacher=_teacher)
            if okf_docs:
                # Anthropic Knowledge Wiki pattern: traverse 1-hop [[wikilinks]] for multi-concept queries
                wikilink_docs = traverse_okf_wikilinks(okf_docs, base_question, max_expanded_docs=2)
                if wikilink_docs:
                    logger.info(
                        "OKF wikilink traversal: expanded %d multi-hop concepts", len(wikilink_docs)
                    )
                    lane_trace["okf_wikilinks_traversed"] = len(wikilink_docs)
                    okf_docs.extend(wikilink_docs)

                logger.info("OKF injection: adding %d curated entries", len(okf_docs))
                lane_trace["okf_injected_count"] = len(okf_docs)
                all_docs = okf_docs + all_docs
                raw_docs_copy = okf_docs + raw_docs_copy
        except Exception as e:
            logger.debug("OKF retrieval fallback failed (non-fatal): %s", e)

    # --- Knowledge-graph evidence injection (multi-hop / relational queries) ---
    # Until now the graph contributed only extra query TERMS, appended last and
    # usually truncated away, so no Neo4j-derived text ever reached the prompt
    # and "graph-grounded" was not a true claim. `query_neo4j_subgraph` already
    # returns rights-gated "A -[REL]-> B" lines and had zero production callers.
    # Inject them as an ordinary document so they are visible to generation,
    # scored by the faithfulness gate like any other evidence, and attributable
    # to the graph rather than smuggled in anonymously.
    #
    # Relational/deep lanes only: these are the multi-hop questions the graph can
    # actually help with, and a comparative query is exactly what a seeker asks a
    # guru. The call is bounded and fail-open — a slow or broken graph must never
    # cost an answer.
    # The lane alone is the wrong trigger: "how does the Beautiful State relate
    # to Soul Sync?" is a two-hop question that lands on tier2_simple and so on
    # the FAST lane. What actually predicts a useful subgraph is the query
    # naming two or more doctrine concepts, which is a local, I/O-free check.
    _graph_multi_concept = False
    try:
        from ingest.pipeline import extract_doctrine_tags

        _graph_multi_concept = len(set(extract_doctrine_tags(base_question))) >= 2
    except Exception as _tag_err:  # never let tag extraction break retrieval
        logger.debug("doctrine tag extraction unavailable: %s", _tag_err)

    if (
        getattr(settings, "rag_graph_context_injection_enabled", True)
        and (retrieval_lane in ("relational", "deep") or _graph_multi_concept)
        and getattr(settings, "knowledge_graph_query_enabled", True)
        and intent not in ("CASUAL", "GREETING")
    ):
        try:
            graph_budget = float(getattr(settings, "rag_graph_context_timeout", 3.0))
            lane_trace["kg_context_chars"] = 0
            async with rag_span(
                "rag.retrieval.neo4j_context",
                retrieval_lane=retrieval_lane,
                timeout_seconds=graph_budget,
            ) as span:
                graph_context = await asyncio.wait_for(
                    query_neo4j_subgraph(base_question, scope=scope), timeout=graph_budget
                )
                if span:
                    span.set_attribute("rag.context_chars", len(graph_context or ""))
            if graph_context and graph_context.strip():
                graph_doc = {
                    "text": (
                        "Doctrinal relationships recorded in the teaching graph "
                        "(use these to explain how the concepts connect; cite the "
                        "teachings themselves for the wording):\n" + graph_context
                    ),
                    # Below the curated-OKF band: the graph states that concepts
                    # are related, not what the gurus said about them, so it must
                    # never outrank an actual teaching.
                    "score": float(getattr(settings, "rag_graph_context_score", 0.35)),
                    "knowledge_source": "neo4j_subgraph",
                    "metadata": {
                        "source": "knowledge-graph",
                        "title": "Doctrinal relationship graph",
                        "type": "graph_context",
                    },
                }
                all_docs = all_docs + [graph_doc]
                raw_docs_copy = raw_docs_copy + [graph_doc]
                lane_trace["kg_context_chars"] = len(graph_context)
                logger.info(
                    "KG evidence injection: added subgraph context (%d chars, lane=%s, multi_concept=%s)",
                    len(graph_context),
                    retrieval_lane,
                    _graph_multi_concept,
                )
            else:
                logger.info("KG evidence injection: no subgraph matched (lane=%s)", retrieval_lane)
        except TimeoutError:
            logger.warning(
                "KG evidence injection timed out after %.1fs; answering without graph context",
                float(getattr(settings, "rag_graph_context_timeout", 3.0)),
            )
        except Exception as exc:
            logger.warning("KG evidence injection failed (fail-open): %s", exc)

    # --- LightRAG graph context (multi-hop queries) ---
    # LightRAG has been initialised at startup and then never consulted on the
    # hot path: both `retrieve_for_single_query` call sites pass lightrag=None,
    # so its branch was unreachable from a real request. It is re-enabled here
    # only for the multi-concept queries it can actually help, with
    # only_need_context=True so LightRAG does retrieval, not generation, and a
    # hard timeout — the latency of an unbounded aquery is why it was dropped
    # from the hot path in the first place.
    if (
        getattr(settings, "rag_lightrag_context_injection_enabled", True)
        and _graph_multi_concept
        and intent not in ("CASUAL", "GREETING")
    ):
        try:
            # Import locally: `get_container` is rebound by a later local
            # import inside this function, which makes the module-level name a
            # local variable for the whole scope and unbound at this point.
            from app.dependencies import get_container as _get_container

            _lightrag = getattr(_get_container(), "lightrag", None)
            if _lightrag is not None:
                lane_trace["lightrag_context_chars"] = 0
                lr_budget = float(getattr(settings, "rag_lightrag_context_timeout", 4.0))
                lr_ctx = await asyncio.wait_for(
                    _lightrag.aquery(
                        base_question,
                        mode=getattr(settings, "rag_lightrag_context_mode", "local"),
                        only_need_context=True,
                    ),
                    timeout=lr_budget,
                )
                lr_ctx = (lr_ctx or "").strip()
                # aquery returns this sentinel string when the graph is down.
                if lr_ctx and lr_ctx != "Knowledge graph is currently offline.":
                    lr_cap = int(getattr(settings, "rag_lightrag_context_max_chars", 3000))
                    lr_text, lr_dropped = _truncate_lightrag_context(lr_ctx, lr_cap)
                    lr_doc = {
                        "text": (
                            "Related passages surfaced through the teaching graph "
                            "(supporting context; quote the teachings themselves):\n" + lr_text
                        ),
                        "score": float(getattr(settings, "rag_graph_context_score", 0.35)),
                        "knowledge_source": "lightrag",
                        "metadata": {
                            "source": "lightrag-graph",
                            "title": "Graph-linked teaching context",
                            "type": "graph_context",
                        },
                    }
                    all_docs = all_docs + [lr_doc]
                    raw_docs_copy = raw_docs_copy + [lr_doc]
                    lane_trace["lightrag_context_chars"] = len(lr_text)
                    logger.info(
                        "LightRAG context injection: added %d of %d chars "
                        "(cap %d, %d entries dropped)",
                        len(lr_text),
                        len(lr_ctx),
                        lr_cap,
                        lr_dropped,
                    )
                else:
                    logger.info("LightRAG context injection: graph returned nothing usable")
        except TimeoutError:
            logger.warning(
                "LightRAG context injection timed out after %.1fs; answering without it",
                float(getattr(settings, "rag_lightrag_context_timeout", 4.0)),
            )
        except Exception as exc:
            logger.warning("LightRAG context injection failed (fail-open): %s", exc)

    # RAGFlow Gap 1: adaptive deep-research sufficiency loop.
    # Auto-fires for tier3_complex + deep; opt-in via rag_deep_research_enabled.
    # ponytail: inline call — shortest diff, no new graph node. Non-fatal on failure.
    # Fixed 2026-09-05: every other query_tier gate in this codebase (verification.py,
    # generation.py, utils.py, agentic_graph_traversal.py — 15+ call sites) treats
    # "deep" and "tier3_complex" as the same complexity bucket. This check alone used
    # tier3_complex only, silently excluding "deep" — the tier that comparative
    # queries (HEURISTIC_DEEP_PATTERNS: "difference between", "compare", etc., see
    # app/pipeline/stages/graph_stage.py) actually land on. Confirmed live: a
    # "what is the difference between X and Y" query got query_tier="deep" and never
    # triggered this loop even with the flag on.
    deep_research_done = False
    if getattr(settings, "rag_deep_research_enabled", False) and state.get("query_tier") in (
        "deep",
        "tier3_complex",
    ):
        try:
            from rag.nodes.deep_research import conduct_deep_research

            all_docs = await conduct_deep_research(
                base_question,
                all_docs,
                cast(dict[str, Any], state),
                depth=getattr(settings, "rag_deep_research_max_depth", 2),
            )
            deep_research_done = True
        except Exception as e:
            logger.warning("Deep research failed (non-fatal): %s", e)

    # Task 2: low-confidence escalation for standard/tier3/tier4.
    # If CRAG marked retrieval as low confidence, run deep research and fall back
    # to web search if the context is still thin. Non-fatal on every failure.
    if (
        state.get("low_confidence_retrieval")
        and query_tier in ("standard", "tier3_complex", "deep")
        and not deep_research_done
    ):
        try:
            from rag.nodes.deep_research import conduct_deep_research

            all_docs = await conduct_deep_research(
                base_question,
                all_docs,
                cast(dict[str, Any], state),
                depth=getattr(settings, "rag_deep_research_max_depth", 2),
            )
            deep_research_done = True
        except Exception as e:
            logger.warning("Low-confidence deep research failed (non-fatal): %s", e)

        # S4: low-confidence web-search substitution removed (external text as
        # doctrine + zero-external-call violation). Deep research above already
        # exhausted the local corpus; a thin set flows to the honest refusal.

    if getattr(settings, "rag_context_compression_enabled", False):
        question = state.get("rewritten_query") or state["question"]
        # Tier-aware compression budget: deep/complex queries keep more diversity
        # because they rely on LITM/BM25/deep-research breadth. Fast/simple tiers
        # benefit from a tighter focus. Preserve at least the top 3 and up to a
        # score-threshold fraction of the retrieved set.
        if query_tier in ("deep", "tier3_complex"):
            max_compress_k = max(5, len(all_docs) // 2)
        elif query_tier in ("fast", "tier2_simple"):
            max_compress_k = 3
        else:
            max_compress_k = getattr(settings, "rag_context_compression_top_k", 5)

        if all_docs:
            top_score = max(doc.get("score", 0.0) for doc in all_docs) or 1.0
            score_floor = top_score * getattr(settings, "rag_context_compression_score_ratio", 0.75)
            eligible = [doc for doc in all_docs if doc.get("score", 0.0) >= score_floor]
            allowlisted = eligible[:max_compress_k]
            allowlisted_ids = {id(d) for d in allowlisted}
            compressed = await _compress_rag_context_impl(question, allowlisted, embedder)
            all_docs = compressed + [d for d in all_docs if id(d) not in allowlisted_ids]

    # Retrieval rail (S10): screen assembled chunks for indirect prompt injection
    # just before handoff to context_engineer/generation. Applied here (the single
    # finalization point) so OKF, web, deep-research and compressed docs are all covered.
    all_docs = _screen_prompt_injection(all_docs)
    raw_docs_copy = _screen_prompt_injection(raw_docs_copy)

    provenance_context = build_provenance_context(
        all_docs,
        entities_touched=graph_plan.entity_ids,
        max_tokens=getattr(settings, "graphrag_token_budget", 4000),
    )
    provenance_manifest = provenance_context.to_manifest()
    graph_trace["provenance_bands"] = {
        band: len(values) for band, values in provenance_context.bands.items()
    }
    logger.info(f"Retrieved {len(all_docs)} unique documents (two-phase hybrid, parallel)")
    lane_budget_consumed_ms = round((time.perf_counter() - retrieval_started) * 1000, 1)
    retrieval_stage_times["total_logged_ms"] = lane_budget_consumed_ms
    retrieval_stage_times["retrieval_lane"] = retrieval_lane
    retrieval_stage_times["lane_budget_ms"] = lane_budget_ms
    retrieval_stage_times["lane_budget_consumed_ms"] = lane_budget_consumed_ms

    logger.info(
        "RETRIEVAL_STAGE_TIMING trace_id=%s query_tier=%s lane=%s budget_ms=%s consumed_ms=%s stages=%s",
        state.get("trace_id", "unknown"),
        query_tier,
        retrieval_lane,
        lane_budget_ms,
        lane_budget_consumed_ms,
        retrieval_stage_times,
    )

    try:
        from app.metrics import observe_retrieval_latency

        observe_retrieval_latency(
            source=retrieval_lane or "qdrant",
            seconds=max(0.0, time.perf_counter() - retrieval_started),
        )
    except Exception as _e:
        logger.debug("[retrieval] suppressed metric observation error: %s", _e)

    if getattr(settings, "retrieval_feedback_enabled", False):
        try:
            from services.retrieval_feedback import get_retrieval_feedback_service

            all_docs = get_retrieval_feedback_service().filter_suppressed(
                state.get("question", ""), all_docs
            )
        except Exception as _fb_err:
            logger.warning("[retrieval] retrieval feedback filter error: %s", _fb_err)

    # Invariant X40: Content rights gate enforcement on retrieved corpus candidates.
    # Only documents that declare corpus provenance are judged here: an OKF entry,
    # a web result or a graph node carries no rights claim to verify, and gating
    # them silently deleted those lanes (7 retrieval tests went red on 2026-11-01).
    try:
        from rag.retrieval.rights_gate import ContentRightsGate

        _filtered_docs = []
        for _d in all_docs:
            _meta = dict(getattr(_d, "metadata", None) or (_d if isinstance(_d, dict) else {}))
            if not ContentRightsGate.is_corpus_document(_meta):
                _filtered_docs.append(_d)
            elif ContentRightsGate.validate_rights(_meta):
                _filtered_docs.append(_d)
        all_docs = _filtered_docs
    except Exception as _rg_err:
        logger.warning("[retrieval] Invariant X40 rights gate warning: %s", _rg_err)

    if personalize_docs:
        personalize_docs = _screen_prompt_injection(personalize_docs)
        all_docs = personalize_docs + [d for d in all_docs if d not in personalize_docs]
    if fp_docs:
        all_docs = fp_docs + [d for d in all_docs if d not in fp_docs]

    await emit_teaching_preview(cast(Any, config), all_docs)

    res_dict = {
        "documents": all_docs,
        "raw_documents": raw_docs_copy,
        "query_tier": query_tier,
        "retrieval_lane": retrieval_lane,
        "lane_budget_ms": lane_budget_ms,
        "lane_budget_consumed_ms": lane_budget_consumed_ms,
        "retrieval_stage_times": retrieval_stage_times,
        "provenance_context": provenance_manifest,
        "provenance_evidence_count": provenance_context.evidence_count,
        "provenance_entities_touched": provenance_context.entities_touched,
        "evaluation_trace": _trace_update(
            state,
            retrieval_lane=retrieval_lane,
            lane_budget_ms=lane_budget_ms,
            lane_budget_consumed_ms=lane_budget_consumed_ms,
            retrieval_queries=retrieval_queries,
            retrieved_count=len(all_docs),
            llm_expansion_count=len(expansion_queries),
            retrieval_expansion_outcome=expansion_outcome,
            retrieved_sources=_grounded_citation_urls(all_docs),
            **graph_trace,
            **lane_trace,
        ),
    }
    if personalize_docs:
        existing_rel = [d for d in (state.get("relevant_docs") or []) if d not in personalize_docs]
        res_dict["relevant_docs"] = (
            personalize_docs + [d for d in fp_docs if d not in personalize_docs] + existing_rel
        )
    elif fp_docs:
        raw_rel = res_dict.get("relevant_docs") or state.get("relevant_docs") or []
        rel_list = raw_rel if isinstance(raw_rel, list) else []
        existing_rel = [d for d in rel_list if d not in fp_docs]
        res_dict["relevant_docs"] = fp_docs + existing_rel
    return res_dict

"""Unified Controlled Evidence Harness across Qdrant, Memgraph, OKF, and Canonical Registry.

Implements the Part 5.3 deterministic orchestration flow:
  Question -> Semantic Interpreter -> Retrieval Planner -> Parallel Store Adapters
  -> Normalizer -> RRF Fusion & Deduplication -> Reranker -> Coverage Check &
  Bounded Graph Expansion -> Canonical Verification -> Epistemic Packaging
  -> Claim Validation -> Final Evidence Package or Bounded Abstention.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from threading import BoundedSemaphore
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from domain.evidence_contract import (
    ClaimEvidenceMapping,
    ClaimVerificationReport,
    EvidenceCandidate,
)
from services.canonical_evidence_registry import CanonicalEvidenceRegistry
from services.evidence_adapters import (
    ClaimVerificationService,
    EvidenceFusionEngine,
    MemgraphEvidenceAdapter,
    OKFEvidenceAdapter,
    QdrantEvidenceAdapter,
    RRFConfig,
)
from services.semantic_understanding import (
    RetrievalPlan,
    SemanticUnderstandingEngine,
    plan_retrieval,
)

logger = logging.getLogger(__name__)


# Keep a timed-out blocking driver call charged to the process until it finishes.
# One slow store must not create an unbounded thread pool or submission queue.
_POOL = ThreadPoolExecutor(max_workers=12, thread_name_prefix="evidence")
_CAPACITY = BoundedSemaphore(12)


def _read_lanes(calls: dict[str, Callable], deadline: float, degraded: list[str]) -> dict:
    pending: dict[str, Future] = {}
    for name, call in calls.items():
        if time.monotonic() >= deadline:
            degraded.append(f"{name}:TimeoutError")
            continue
        if not _CAPACITY.acquire(blocking=False):
            degraded.append(f"{name}:capacity")
            continue
        try:
            future = _POOL.submit(copy_context().run, call)
        except RuntimeError:
            _CAPACITY.release()
            degraded.append(f"{name}:unavailable")
            continue
        future.add_done_callback(lambda _: _CAPACITY.release())
        pending[name] = future
    done, _ = wait(pending.values(), timeout=max(0.0, deadline - time.monotonic()))
    results = {}
    for name, future in pending.items():
        if future not in done:
            future.cancel()
            degraded.append(f"{name}:TimeoutError")
            continue
        try:
            results[name] = future.result()
        except Exception as exc:
            degraded.append(f"{name}:{type(exc).__name__}")
    return results


def _resolve_canonical(ids: list[str]) -> dict[str, EvidenceCandidate]:
    from services.evidence_governance import resolve_active_candidates

    return asyncio.run(resolve_active_candidates(ids))


_EXPLICIT_NEGATION = re.compile(r"\b(?:does|do|did)\s+not\s+([a-z]+)\b")
_WORDS = re.compile(r"[a-z]+")


def _explicit_polarity_conflicts(items: list[EvidenceCandidate]) -> list[dict[str, str]]:
    """Flag narrow textual oppositions for review without judging their truth."""
    positive: dict[tuple[str, ...], list[EvidenceCandidate]] = {}
    negative: list[tuple[tuple[str, ...], EvidenceCandidate]] = []
    for item in items:
        text = item.text.casefold()
        negation = _EXPLICIT_NEGATION.search(text)
        if negation is None:
            positive.setdefault(tuple(_WORDS.findall(text)), []).append(item)
            continue
        verb = negation.group(1)
        for replacement in (verb, f"{verb}s"):
            surface = text[: negation.start()] + replacement + text[negation.end() :]
            negative.append((tuple(_WORDS.findall(surface)), item))
    return [
        {
            "evidence_a": left.evidence_id,
            "evidence_b": right.evidence_id,
            "reason": "explicit_polarity_difference",
        }
        for surface, left in negative
        for right in positive.get(surface, [])
        if left.source_id != right.source_id
    ]


class EpistemicResponsePackage(BaseModel):
    """Structured output preserving strict separation between Evidence, Interpretation, Synthesis & Application."""

    model_config = ConfigDict(extra="forbid")

    query: str
    status: LiteralStatus = "answered"
    abstain_reason: str | None = None
    retrieval_strategy: str
    evidence_items: list[EvidenceCandidate] = Field(default_factory=list)
    interpretations: list[dict[str, Any]] = Field(default_factory=list)
    syntheses: list[dict[str, Any]] = Field(default_factory=list)
    source_discovery: dict[str, Any] = Field(default_factory=dict)
    applications: list[dict[str, Any]] = Field(default_factory=list)
    concept_relationships: list[dict[str, Any]] = Field(default_factory=list)
    claim_verification: ClaimVerificationReport | None = None
    degraded_stores: list[str] = Field(default_factory=list)
    rejected_stale_or_revoked: list[str] = Field(default_factory=list)
    replay_provenance: dict[str, Any] = Field(default_factory=dict)
    latency_ms: float = 0.0
    trace: list[str] = Field(default_factory=list)


# Using str literal type alias for clean Pydantic validation without extra imports
LiteralStatus = str


@dataclass(frozen=True)
class HarnessConfig:
    store_timeout_s: float = 5.0
    rrf_k0: int = 60
    qdrant_weight: float = 1.0
    memgraph_weight: float = 0.75
    okf_weight: float = 0.50
    vector_top_k: int = 20
    graph_limit: int = 10
    okf_limit: int = 5
    rerank_depth: int = 15
    min_coverage_candidates: int = 2
    require_licensed: bool = True
    require_speaker_verified: bool = False
    corpus_version: str = "fp-context-resegment-v2"
    ontology_version: str = "v1"
    model_version: str = "retrieval_only"
    prompt_version: str = "v1"


class UnifiedEvidenceHarness:
    """Deterministic multi-store retrieval, fusion, verification, and epistemic packaging harness."""

    def __init__(
        self,
        *,
        qdrant_adapter: QdrantEvidenceAdapter | None = None,
        memgraph_adapter: MemgraphEvidenceAdapter | None = None,
        okf_adapter: OKFEvidenceAdapter | None = None,
        registry: CanonicalEvidenceRegistry | None = None,
        resolve_candidates: Callable[[list[str]], dict[str, EvidenceCandidate]] | None = None,
        semantic_engine: SemanticUnderstandingEngine | None = None,
        claim_verifier: ClaimVerificationService | None = None,
        rerank_fn: Callable[[str, list[EvidenceCandidate]], list[EvidenceCandidate]] | None = None,
        config: HarnessConfig | None = None,
    ) -> None:
        self._qdrant = qdrant_adapter
        self._memgraph = memgraph_adapter
        self._okf = okf_adapter
        self._registry = registry
        self._resolve_candidates = resolve_candidates or _resolve_canonical
        self._semantic = semantic_engine or SemanticUnderstandingEngine()
        self._verifier = claim_verifier or ClaimVerificationService()
        self._rerank_fn = rerank_fn
        self._config = config or HarnessConfig()
        self._fusion = EvidenceFusionEngine(
            RRFConfig(
                k0=self._config.rrf_k0,
                weights={
                    "qdrant": self._config.qdrant_weight,
                    "memgraph": self._config.memgraph_weight,
                    "okf": self._config.okf_weight,
                },
            )
        )

    def retrieve_and_verify(
        self,
        *,
        query: str,
        query_dense: list[float],
        query_sparse: dict[str, Any] | None = None,
        teacher_scope: str | None = None,
        source_types: list[str] | None = None,
        proposed_claims: list[ClaimEvidenceMapping] | None = None,
        research_mode: bool = False,
    ) -> EpistemicResponsePackage:
        t0 = time.perf_counter()
        trace: list[str] = []
        degraded: list[str] = []

        understanding = self._semantic.interpret(query)
        trace.append(f"interpret:{understanding.intent}")

        if understanding.intent == "crisis":
            return EpistemicResponsePackage(
                query=query,
                status="crisis_preempted",
                abstain_reason="acute_crisis",
                retrieval_strategy="crisis_bypass",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                trace=trace,
            )

        plan: RetrievalPlan = plan_retrieval(understanding)
        eff_teacher = teacher_scope or understanding.teacher_scope or plan.teacher_scope
        use_memgraph = research_mode or ("memgraph" in plan.adapters and plan.graph_depth > 0)
        use_okf = research_mode or "okf" in plan.adapters
        effective_top_k = max(self._config.vector_top_k, plan.top_k) if plan.top_k > 0 else 0
        effective_rerank = (
            max(self._config.rerank_depth, plan.rerank_depth) if plan.rerank_depth > 0 else 0
        )
        trace.append(f"plan:{plan.strategy}")

        if effective_top_k <= 0:
            return EpistemicResponsePackage(
                query=query,
                status="abstained",
                abstain_reason="out_of_scope",
                retrieval_strategy=plan.strategy,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                trace=trace,
            )

        ranked_lists: dict[str, list[EvidenceCandidate]] = {}
        concept_edges: list[dict[str, Any]] = []
        concepts_seed = (
            understanding.target_concepts or [w for w in query.split() if len(w) > 3][:5] or [query]
        )

        deadline = time.monotonic() + self._config.store_timeout_s
        # Reserve part of the request budget for checking the successful lanes
        # against the registry when another discovery store times out.
        discovery_deadline = deadline - min(1.0, self._config.store_timeout_s / 3)
        teacher = None if eff_teacher == "both" else eff_teacher
        calls = {}
        if self._qdrant is None or not query_dense:
            degraded.append("qdrant:unavailable")
        else:
            calls["qdrant"] = partial(
                self._qdrant.search,
                query_dense=query_dense,
                query_sparse=query_sparse,
                teacher_id=teacher,
                source_types=source_types,
                limit=effective_top_k,
                require_licensed=self._config.require_licensed,
                require_speaker_verified=self._config.require_speaker_verified,
                raise_on_error=True,
            )
        if use_memgraph:
            if self._memgraph is None:
                degraded.append("memgraph:unavailable")
            else:
                calls["memgraph"] = partial(
                    self._memgraph.discover_by_concepts,
                    concepts_seed,
                    limit=self._config.graph_limit,
                    teacher_id=teacher,
                    raise_on_error=True,
                )
                calls["relationships"] = partial(
                    self._memgraph.get_concept_neighborhood,
                    concepts_seed,
                    limit=10,
                    raise_on_error=True,
                )
        if use_okf:
            if self._okf is None or not query_dense:
                degraded.append("okf:unavailable")
            else:
                calls["okf"] = partial(
                    self._okf.search,
                    query_dense=query_dense,
                    teacher_id=teacher,
                    limit=self._config.okf_limit,
                    include_unverified=False,
                    raise_on_error=True,
                )
        ranked_lists = _read_lanes(calls, discovery_deadline, degraded)
        concept_edges = ranked_lists.pop("relationships", [])

        trace.append("retrieve:" + ",".join(f"{k}={len(v)}" for k, v in ranked_lists.items()))

        # Fuse and deduplicate strictly on canonical evidence_id
        fused = self._fusion.fuse(ranked_lists, limit=max(effective_top_k, effective_rerank))
        trace.append(f"fuse:{len(fused)}")

        # Coverage check -> bounded adjacency graph expansion when thin and Memgraph enabled
        if (
            self._memgraph is not None
            and use_memgraph
            and fused
            and len(fused) < self._config.min_coverage_candidates
        ):
            seed_ids = [c.evidence_id for c in fused[:4]]
            expansion = _read_lanes(
                {
                    "memgraph_adj": partial(
                        self._memgraph.expand_from_evidence_ids,
                        seed_ids,
                        limit=self._config.graph_limit,
                        raise_on_error=True,
                    )
                },
                discovery_deadline,
                degraded,
            )
            adj = expansion.get("memgraph_adj", [])
            if adj:
                ranked_lists.setdefault("memgraph", []).extend(adj)
                fused = self._fusion.fuse(ranked_lists, limit=effective_top_k)
                trace.append(f"expand_adj:{len(adj)}")

        verified_items: list[EvidenceCandidate] = []
        rejected: list[str] = []
        canonical = {}
        if fused and self._registry is None:
            canonical = _read_lanes(
                {"registry": partial(self._resolve_candidates, [c.evidence_id for c in fused])},
                deadline,
                degraded,
            ).get("registry", {})
        for hit in fused:
            if self._registry is not None:
                ok, reason = self._registry.is_candidate_active(hit)
                if not ok:
                    rejected.append(f"{hit.evidence_id}:{reason}")
                    continue
                # Only explicitly injected local registries use this path.
                record = self._registry.get_record(hit.evidence_id)
                if record is None:
                    rejected.append(f"{hit.evidence_id}:unregistered")
                    continue
                item = EvidenceCandidate(
                    evidence_id=record.evidence_id,
                    source_id=record.source_id,
                    source_type=record.source_type.value,
                    source_title=record.source_title,
                    source_url=record.canonical_uri,
                    teacher_id=record.teacher_id,
                    text=record.corrected_text or record.original_text,
                    chapter=record.chapter,
                    page_number=record.page_number,
                    source_version=record.source_version,
                    start_time=record.start_time_ms / 1000
                    if record.start_time_ms is not None
                    else None,
                    end_time=record.end_time_ms / 1000 if record.end_time_ms is not None else None,
                    speaker_verified=record.speaker_verified,
                    verification_status=record.verification_status.value,
                    rights_status=record.rights_status,
                    content_hash=record.content_hash,
                    retrieval_source="canonical_registry",
                )
            else:
                item = canonical.get(hit.evidence_id)
            if (
                item is None
                or item.source_id != hit.source_id
                or item.source_version != hit.source_version
            ):
                rejected.append(f"{hit.evidence_id}:unregistered_or_stale")
                continue
            if (
                item.rights_status != "licensed"
                or (teacher and item.teacher_id != teacher)
                or (self._config.require_speaker_verified and not item.speaker_verified)
                or (source_types and item.source_type not in source_types)
            ):
                rejected.append(f"{hit.evidence_id}:scope_or_rights")
                continue
            verified_items.append(
                item.model_copy(
                    update={
                        "rrf_score": hit.rrf_score,
                        "retrieval_lanes": hit.retrieval_lanes,
                        "corroborating_sources": hit.corroborating_sources,
                    }
                )
            )

        if self._rerank_fn and verified_items and effective_rerank:
            head = verified_items[:effective_rerank]
            result = _read_lanes(
                {"rerank": partial(self._rerank_fn, query, head)}, deadline, degraded
            )
            if "rerank" in result:
                by_id = {item.evidence_id: item for item in head}
                ranked_ids = list(dict.fromkeys(row.evidence_id for row in result["rerank"]))
                if set(ranked_ids) == set(by_id):
                    verified_items = [by_id[eid] for eid in ranked_ids] + verified_items[
                        len(head) :
                    ]
                    trace.append(f"rerank:{len(head)}")
                else:
                    degraded.append("rerank:invalid_order")

        trace.append(f"verify:kept={len(verified_items)},rejected={len(rejected)}")

        if not verified_items:
            unconfigured = set()
            if self._memgraph is None:
                unconfigured.add("memgraph:unavailable")
            if self._okf is None:
                unconfigured.add("okf:unavailable")
            failed = any(lane not in unconfigured for lane in degraded)
            return EpistemicResponsePackage(
                query=query,
                status="abstained",
                abstain_reason="stores_unavailable" if failed else "no_verified_evidence",
                retrieval_strategy=plan.strategy,
                degraded_stores=degraded,
                rejected_stale_or_revoked=rejected,
                replay_provenance=self._build_replay_metadata([], plan.strategy),
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                trace=trace,
            )

        # Projection delivery can lag after withdrawal. An edge is only current
        # when its release matches a passage confirmed by the authoritative read.
        active_releases = {
            (item.source_id, item.source_version, item.provenance.get("release_checksum"))
            for item in verified_items
            if item.source_id and item.source_version and item.provenance.get("release_checksum")
        }
        concept_edges = [
            edge
            for edge in concept_edges
            if (edge.get("source_id"), edge.get("source_version"), edge.get("source_hash"))
            in active_releases
        ]

        # Optional claim validation against retrieved verified evidence pool
        claim_report: ClaimVerificationReport | None = None
        if proposed_claims:
            claim_report = self._verifier.verify_claims(proposed_claims, verified_items)
            trace.append(f"claim_check:{claim_report.passed}")
            if not claim_report.passed:
                return EpistemicResponsePackage(
                    query=query,
                    status="claim_rejected",
                    abstain_reason=claim_report.summary,
                    retrieval_strategy=plan.strategy,
                    evidence_items=verified_items,
                    claim_verification=claim_report,
                    concept_relationships=concept_edges,
                    degraded_stores=degraded,
                    rejected_stale_or_revoked=rejected,
                    replay_provenance=self._build_replay_metadata(verified_items, plan.strategy),
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    trace=trace,
                )

        # Discovery records distinct source identities without inferring consensus.
        distinct_sources = {ev.source_id for ev in verified_items if ev.source_id}
        discovery: dict[str, Any] = {}
        if len(distinct_sources) >= 2:
            discovery = {
                "label": "MULTIPLE_SOURCES_FOUND",
                "evidence_ids": [ev.evidence_id for ev in verified_items],
                "distinct_source_count": len(distinct_sources),
            }
            conflicts = _explicit_polarity_conflicts(verified_items)
            if conflicts:
                discovery["potential_conflicts"] = conflicts

        return EpistemicResponsePackage(
            query=query,
            status="answered",
            retrieval_strategy=plan.strategy,
            evidence_items=verified_items,
            source_discovery=discovery,
            concept_relationships=concept_edges,
            claim_verification=claim_report,
            degraded_stores=degraded,
            rejected_stale_or_revoked=rejected,
            replay_provenance=self._build_replay_metadata(verified_items, plan.strategy),
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            trace=trace,
        )

    def _build_replay_metadata(
        self,
        items: list[EvidenceCandidate],
        strategy: str,
    ) -> dict[str, Any]:
        return {
            "evidence_ids": [ev.evidence_id for ev in items],
            "source_versions": {ev.evidence_id: ev.source_version for ev in items},
            "corpus_version": self._config.corpus_version,
            "ontology_version": self._config.ontology_version,
            "retrieval_config": {
                "strategy": strategy,
                "rrf_k0": self._config.rrf_k0,
                "vector_top_k": self._config.vector_top_k,
                "rerank_depth": self._config.rerank_depth,
            },
            "model_version": self._config.model_version,
            "prompt_version": self._config.prompt_version,
        }

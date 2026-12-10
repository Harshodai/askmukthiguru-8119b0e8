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
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from threading import BoundedSemaphore
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from app.workflow_telemetry import workflow_span
from domain.evidence_contract import (
    ClaimEvidenceMapping,
    ClaimVerificationReport,
    EvidenceCandidate,
)

if TYPE_CHECKING:
    from services.canonical_evidence_registry import CanonicalEvidenceRegistry
from services.evidence_adapters import (
    ClaimVerificationService,
    EvidenceFusionEngine,
    MemgraphEvidenceAdapter,
    OKFEvidenceAdapter,
    QdrantEvidenceAdapter,
    RRFConfig,
)
from services.evidence_adapters.okf_projection import GovernedOKFEvidenceAdapter
from services.governed_evidence_policy import verify_candidate_governance
from services.semantic_understanding import (
    RetrievalPlan,
    SemanticUnderstandingEngine,
    get_shared_semantic_engine,
    plan_retrieval,
)

logger = logging.getLogger(__name__)


# Keep a timed-out blocking driver call charged to the process until it finishes.
# One slow store must not create an unbounded thread pool or submission queue.
_POOL = ThreadPoolExecutor(max_workers=12, thread_name_prefix="evidence")
_CAPACITY = BoundedSemaphore(12)


def _store_call(store: str, call: Callable, *args: Any, **kwargs: Any) -> Any:
    """Trace an actual store call without recording its inputs or error message."""
    with workflow_span("evidence.retrieve", store=store) as span:
        try:
            result = call(*args, **kwargs)
        except BaseException:
            span.set_attribute("workflow.outcome", "error")
            raise
        span.set_attribute("workflow.outcome", "ok")
        return result


def _read_lanes(
    calls: Mapping[str, Callable],
    deadline: float,
    degraded: list[str],
    cancel_event: threading.Event | None = None,
) -> dict:
    pending: dict[str, Future] = {}
    for name, call in calls.items():
        if cancel_event is not None and cancel_event.is_set():
            degraded.append(f"{name}:cancelled")
            continue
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
    done: set[Future] = set()
    pending_values = set(pending.values())
    while pending_values and len(done) < len(pending_values):
        if cancel_event is not None and cancel_event.is_set():
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        slice_timeout = min(0.05, remaining) if cancel_event is not None else remaining
        step_done, _ = wait(pending_values - done, timeout=slice_timeout)
        done.update(step_done)
    cancelled = cancel_event is not None and cancel_event.is_set()
    results = {}
    for name, future in pending.items():
        if future not in done:
            future.cancel()
            degraded.append(f"{name}:{'cancelled' if cancelled else 'TimeoutError'}")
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
    qdrant_configured: bool = True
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
    vector_only: bool = False
    graph_enabled: bool = True
    okf_enabled: bool = True
    allowed_teachers: tuple[str, ...] = ()
    allow_unattributed: bool = False
    strict_teacher_registry: bool = False
    # Why: for a non-default (non-P&K) tenant the tenant+corpus filter is the isolation
    # boundary. Bounding an unscoped query to the P&K registry (gurus.yaml) would hide
    # every span of such a tenant, so the caller opts out of that P&K bound explicitly.
    tenant_scoped_teachers: bool = False


class UnifiedEvidenceHarness:
    """Deterministic multi-store retrieval, fusion, verification, and epistemic packaging harness."""

    def __init__(
        self,
        *,
        qdrant_adapter: QdrantEvidenceAdapter | None = None,
        memgraph_adapter: MemgraphEvidenceAdapter | None = None,
        okf_adapter: OKFEvidenceAdapter | GovernedOKFEvidenceAdapter | None = None,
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
        cancel_event: threading.Event | None = None,
    ) -> EpistemicResponsePackage:
        t0 = time.perf_counter()
        trace: list[str] = []
        degraded: list[str] = []

        def _cancelled_package(strategy: str) -> EpistemicResponsePackage:
            if "harness:cancelled" not in degraded:
                degraded.append("harness:cancelled")
            return EpistemicResponsePackage(
                query=query,
                status="abstained",
                abstain_reason="cancelled",
                retrieval_strategy=strategy,
                degraded_stores=degraded,
                replay_provenance=self._build_replay_metadata([], strategy),
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                trace=[*trace, "abstain:cancelled"],
            )

        if cancel_event is not None and cancel_event.is_set():
            return _cancelled_package("cancelled")

        understanding = self._semantic.interpret(query, query_dense=query_dense or None)
        trace.append(f"interpret:{understanding.intent}")
        trace.append(f"semantic_method:{understanding.method}")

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
        use_memgraph = (
            not self._config.vector_only
            and self._config.graph_enabled
            and (research_mode or ("memgraph" in plan.adapters and plan.graph_depth > 0))
        )
        use_okf = (
            not self._config.vector_only
            and self._config.okf_enabled
            and (research_mode or "okf" in plan.adapters)
        )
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

        concepts_seed = (
            understanding.target_concepts or [w for w in query.split() if len(w) > 3][:5] or [query]
        )

        deadline = time.monotonic() + self._config.store_timeout_s
        # Reserve part of the request budget for checking the successful lanes
        # against the registry when another discovery store times out.
        discovery_deadline = deadline - min(1.0, self._config.store_timeout_s / 3)
        raw_teacher = (eff_teacher or "").strip().lower()
        allowed_list = [
            t.strip().lower()
            for t in self._config.allowed_teachers
            if isinstance(t, str)
            and t.strip()
            and t.strip().lower() not in {"both", "all", "shared", "unattributed"}
        ]
        teacher: str | None = None
        teacher_ids: list[str] | None = None
        if raw_teacher in {"both", "all", ""}:
            if allowed_list:
                teacher_ids = list(dict.fromkeys(allowed_list))
            elif (
                teacher_scope is not None and teacher_scope.strip().lower() in {"both", "all"}
            ) or self._config.strict_teacher_registry:
                # ADR G2 / G13: never silently drop explicit wildcard teacher filters
                # into unfiltered cross-guru retrieval.
                return EpistemicResponsePackage(
                    query=query,
                    status="abstained",
                    abstain_reason="ambiguous_teacher_scope",
                    retrieval_strategy="refused_wildcard_teacher_scope",
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    trace=[*trace, "abstain:ambiguous_teacher_scope"],
                )
            elif not self._config.tenant_scoped_teachers:
                from services.guru_registry import registered_teacher_ids, shared_attribution

                primary_shared, _ = shared_attribution()
                bounded = [*registered_teacher_ids(), *([primary_shared] if primary_shared else [])]
                teacher_ids = list(dict.fromkeys(t.strip().lower() for t in bounded if t))
                if not teacher_ids:
                    return EpistemicResponsePackage(
                        query=query,
                        status="abstained",
                        abstain_reason="ambiguous_teacher_scope",
                        retrieval_strategy="refused_wildcard_teacher_scope",
                        latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                        trace=[*trace, "abstain:ambiguous_teacher_scope"],
                    )
        else:
            from services.guru_registry import canonical_guru_id

            resolved_teacher = canonical_guru_id(raw_teacher)
            if self._config.strict_teacher_registry and resolved_teacher is None:
                return EpistemicResponsePackage(
                    query=query,
                    status="abstained",
                    abstain_reason="unknown_teacher_scope",
                    retrieval_strategy="refused_unknown_teacher_scope",
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    trace=[*trace, "abstain:unknown_teacher_scope"],
                )
            teacher = resolved_teacher or raw_teacher
            if allowed_list and teacher not in set(allowed_list):
                return EpistemicResponsePackage(
                    query=query,
                    status="abstained",
                    abstain_reason="teacher_outside_allowed_scope",
                    retrieval_strategy="refused_disallowed_teacher_scope",
                    latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    trace=[*trace, "abstain:teacher_outside_allowed_scope"],
                )

        calls: dict[str, Callable[[], list[EvidenceCandidate]]] = {}
        if not self._config.qdrant_configured:
            degraded.append("qdrant:unconfigured")
        elif self._qdrant is None or not query_dense:
            degraded.append("qdrant:unavailable")
        else:
            calls["qdrant"] = partial(
                _store_call,
                "qdrant",
                self._qdrant.search,
                query_dense=query_dense,
                query_sparse=query_sparse,
                teacher_id=teacher,
                teacher_ids=teacher_ids,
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
                    _store_call,
                    "memgraph",
                    self._memgraph.discover_by_concepts,
                    concepts_seed,
                    limit=self._config.graph_limit,
                    teacher_id=teacher,
                    teacher_ids=teacher_ids,
                    raise_on_error=True,
                )
                # A concept edge can lose its review while its release stays active.
                # Projected relationships need an independently checkable review ID
                # before they can be returned as current dossier connections.
        if use_okf:
            if self._okf is None or not query_dense:
                degraded.append("okf:unavailable")
            elif teacher_ids and len(teacher_ids) > 1:

                def _search_okf_multi(
                    tids: list[str] | None = None,
                ) -> list[EvidenceCandidate]:
                    if tids is None:
                        tids = list(teacher_ids)
                    merged: list[EvidenceCandidate] = []
                    for tid in tids:
                        merged.extend(
                            _store_call(
                                "okf",
                                self._okf.search,  # type: ignore[union-attr]
                                query_dense=query_dense,
                                teacher_id=tid,
                                limit=self._config.okf_limit,
                                include_unverified=False,
                                raise_on_error=True,
                            )
                        )
                    merged.sort(key=lambda c: c.retrieval_score or 0.0, reverse=True)
                    return merged[: self._config.okf_limit]

                calls["okf"] = _search_okf_multi
            else:
                calls["okf"] = partial(
                    _store_call,
                    "okf",
                    self._okf.search,
                    query_dense=query_dense,
                    teacher_id=teacher or (teacher_ids[0] if teacher_ids else None),
                    limit=self._config.okf_limit,
                    include_unverified=False,
                    raise_on_error=True,
                )
        ranked_lists: dict[str, list[EvidenceCandidate]] = _read_lanes(
            calls, discovery_deadline, degraded, cancel_event=cancel_event
        )
        if cancel_event is not None and cancel_event.is_set():
            return _cancelled_package(plan.strategy)

        qdrant_mode = getattr(self._qdrant, "last_retrieval_mode", None)
        if isinstance(qdrant_mode, str) and qdrant_mode and qdrant_mode != "unqueried":
            trace.append(f"qdrant_mode:{qdrant_mode}")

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
                        _store_call,
                        "memgraph",
                        self._memgraph.expand_from_evidence_ids,
                        seed_ids,
                        limit=self._config.graph_limit,
                        teacher_id=teacher,
                        teacher_ids=teacher_ids,
                        raise_on_error=True,
                    )
                },
                discovery_deadline,
                degraded,
                cancel_event=cancel_event,
            )
            if cancel_event is not None and cancel_event.is_set():
                return _cancelled_package(plan.strategy)
            adj = expansion.get("memgraph_adj", [])
            if adj:
                ranked_lists.setdefault("memgraph", []).extend(adj)
                fused = self._fusion.fuse(ranked_lists, limit=effective_top_k)
                trace.append(f"expand_adj:{len(adj)}")

        verified_items: list[EvidenceCandidate] = []
        rejected: list[str] = []
        canonical: dict[str, EvidenceCandidate] = {}
        if fused and self._registry is None:
            canonical = _read_lanes(
                {"registry": partial(self._resolve_candidates, [c.evidence_id for c in fused])},
                deadline,
                degraded,
                cancel_event=cancel_event,
            ).get("registry", {})
        if cancel_event is not None and cancel_event.is_set():
            return _cancelled_package(plan.strategy)
        for hit in fused:
            item: EvidenceCandidate | None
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
            ok, reason = verify_candidate_governance(
                hit,
                item,
                require_licensed=True,
                require_speaker_verified=self._config.require_speaker_verified,
                allow_unattributed=self._config.allow_unattributed,
                teacher=teacher,
                teacher_ids=teacher_ids,
                source_types=source_types,
            )
            if not ok or item is None:
                rejected.append(f"{hit.evidence_id}:{reason or 'scope_or_rights'}")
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
            if cancel_event is not None and cancel_event.is_set():
                return _cancelled_package(plan.strategy)
            head = verified_items[:effective_rerank]
            result = _read_lanes(
                {"rerank": partial(self._rerank_fn, query, head)},
                deadline,
                degraded,
                cancel_event=cancel_event,
            )
            if cancel_event is not None and cancel_event.is_set():
                return _cancelled_package(plan.strategy)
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
            if ranked_lists:
                unconfigured.add("qdrant:unconfigured")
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
        qdrant_mode = getattr(self._qdrant, "last_retrieval_mode", None)
        retrieval_cfg: dict[str, Any] = {
            "strategy": strategy,
            "rrf_k0": self._config.rrf_k0,
            "vector_top_k": self._config.vector_top_k,
            "rerank_depth": self._config.rerank_depth,
        }
        if isinstance(qdrant_mode, str) and qdrant_mode:
            retrieval_cfg["qdrant_retrieval_mode"] = qdrant_mode
        return {
            "evidence_ids": [ev.evidence_id for ev in items],
            "source_versions": {ev.evidence_id: ev.source_version for ev in items},
            "corpus_version": self._config.corpus_version,
            "ontology_version": self._config.ontology_version,
            "retrieval_config": retrieval_cfg,
            "model_version": self._config.model_version,
            "prompt_version": self._config.prompt_version,
        }


def build_governed_evidence_harness(
    *,
    qdrant_client: Any,
    memgraph_driver: Any,
    db_client: Any | None = None,
    collection: str,
    tenant_id: str,
    corpus_id: str,
    resolve_candidates: Callable[[list[str]], dict[str, EvidenceCandidate]] | None = None,
    config: HarnessConfig | None = None,
    expected_embedding_model: str | None = None,
    expected_embedding_dimension: int | None = None,
    include_okf_projection: bool = False,
    semantic_engine: SemanticUnderstandingEngine | None = None,
    embed_fn: Callable[[list[str]], list[list[float]]] | None = None,
) -> UnifiedEvidenceHarness:
    """Construct the canonical multi-store UnifiedEvidenceHarness (OPEN-ENG-19).

    Consolidates adapter construction across runtime serving paths so Qdrant,
    Memgraph, and OKF share identical `(tenant_id, corpus_id)` scoping and
    embedding-profile guards.
    """
    eff_collection = (collection or "").strip()
    okf_adapter: GovernedOKFEvidenceAdapter | None = None
    if include_okf_projection and db_client is not None:
        okf_adapter = GovernedOKFEvidenceAdapter(
            db_client,
            tenant_id=tenant_id,
            corpus_id=corpus_id,
            embedding_model=expected_embedding_model,
        )
    qdrant_adapter = (
        QdrantEvidenceAdapter(
            qdrant_client,
            eff_collection,
            tenant_id=tenant_id,
            corpus_id=corpus_id,
            expected_embedding_model=expected_embedding_model,
            expected_embedding_dimension=expected_embedding_dimension,
        )
        if qdrant_client is not None and eff_collection
        else None
    )
    memgraph_adapter = (
        MemgraphEvidenceAdapter(
            memgraph_driver,
            tenant_id=tenant_id,
            corpus_id=corpus_id,
        )
        if memgraph_driver is not None
        else None
    )
    resolved_semantic = semantic_engine
    if resolved_semantic is None and embed_fn is not None:
        resolved_semantic = get_shared_semantic_engine(embed_fn=embed_fn)
    return UnifiedEvidenceHarness(
        qdrant_adapter=qdrant_adapter,
        memgraph_adapter=memgraph_adapter,
        okf_adapter=okf_adapter,
        resolve_candidates=resolve_candidates,
        semantic_engine=resolved_semantic,
        config=config,
    )

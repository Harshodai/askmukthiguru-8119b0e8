"""
Mukthi Guru — First-Person Verbatim Teaching Route

Serves verified teacher clips (Sri Preethaji / Sri Krishnaji) with exact
timestamps, strictly gated behind FIRST_PERSON_MODE and first_person_route_enabled.
"""

from __future__ import annotations

import asyncio
import logging
from functools import lru_cache
from typing import Any, Literal

import redis
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.config import settings
from app.core.limiter import limiter
from app.dependencies import ServiceContainer, get_container_async
from app.language_utils import guardrail_text_for
from services.auth_service import (
    get_optional_user,
    require_aal2,
    require_admin,
    resolve_anon_identity,
)
from services.chat_epistemic import (
    classify_chat_epistemic_category,
    tag_citations_epistemic_category,
)
from services.cost_tracker import TokenAccumulator, get_cost_tracker, token_accumulator_var
from services.crisis_helplines import format_helplines_block
from services.first_person_pipeline import (
    FirstPersonPipeline,
    answer_matches_verbatim_citations,
    serve_first_person,
)
from services.first_person_public_projection import public_editorial_set_metadata
from services.first_person_store import FirstPersonStore
from services.safety_telemetry import log_crisis_referral_shown

logger = logging.getLogger(__name__)

router = APIRouter(tags=["First-Person Verbatim Teachings"])


class FirstPersonQueryRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000, description="The seeker question")
    teacher_id: str | None = Field(
        "both",
        description="Registered teacher ID from backend/config/gurus.yaml; 'both' disables teacher filtering.",
    )
    max_clips: int = Field(
        3, ge=1, le=5, description="Max verified clips to return (max 1 per video)"
    )
    language: str | None = Field(
        None,
        max_length=10,
        description=(
            "Seeker's selected language (e.g. 'hi'). The strict first-person route "
            "always returns the teacher's original verbatim words; it never "
            "translates the teaching body."
        ),
    )
    cache_bypass: bool = Field(
        False,
        description="Evaluation control: skip the exact-answer cache read and write for "
        "this request (same meaning as ChatRequest.cache_bypass).",
    )
    session_id: str | None = Field(
        None,
        max_length=128,
        description="Anonymous session token from POST /api/auth/anon-session. "
        "Required for anonymous callers; authenticated callers may omit it.",
    )


class FirstPersonQueryResponse(BaseModel):
    answer_text: str
    citations: list[dict[str, Any]]
    status: str
    is_direct_answer: bool
    latency_ms: float
    cached: bool = False
    error: str | None = None
    # Phase 2 answerability gate verdict: 'yes' | 'no' | 'indeterminate';
    # None when the gate did not run (flag off, weak match, zero-clip abstention).
    answerability: str | None = None
    audio_playback_clip: dict[str, Any] | None = None
    audio_playback_clips: list[dict[str, Any]] = Field(default_factory=list)
    detected_concepts: list[str] = Field(default_factory=list)
    atma_vichara_inquiry: str | None = None
    # Invariant 1: the "related clips" pointer is a UI affordance carried beside
    # the answer, never prepended to the verbatim quote.
    related_clips_heading: str | None = None
    related_clips: list[dict[str, Any]] = Field(default_factory=list)
    practice_recommendation: dict[str, Any] | None = None
    stage_timings: dict[str, float] = Field(default_factory=dict)
    editorial_set: dict[str, Any] | None = None
    epistemic_category: str | None = None


def _build_redis_client() -> redis.Redis | None:
    """Build the exact-cache Redis client from the same settings.redis_url the
    rest of the backend uses (see services/cache/redis_adapter.py).

    redis.from_url() connects lazily -- no socket I/O happens here, so this
    never blocks the event loop. A bad URL (the only way construction itself
    can fail) degrades to no cache rather than a 500; a reachable-but-down
    server surfaces on the first real .get()/.set() call inside
    FirstPersonPipeline, which already catches and logs (Redis Degradation
    invariant, root CLAUDE.md SPOF policy).
    """
    try:
        return redis.from_url(
            settings.redis_url,
            socket_connect_timeout=2,
            socket_timeout=2,
            retry_on_timeout=False,
        )
    except Exception as e:
        logger.warning(
            "[FirstPersonRoute] Redis client construction failed; exact cache disabled (%s)",
            type(e).__name__,
        )
        return None


def _make_rerank_fn(embedding: Any, loop: asyncio.AbstractEventLoop, timeout_s: float = 5.0):
    """Sync (query, texts) -> scores adapter over the chat path's async cross-encoder.

    The pipeline runs in a worker thread (asyncio.to_thread), so the coroutine is
    scheduled back onto the request loop rather than a new one."""

    def rerank(query: str, texts: list[str]) -> list[float]:
        docs = [{"text": t} for t in texts]
        asyncio.run_coroutine_threadsafe(
            embedding.rerank(query, docs, top_k=len(docs), min_score=0.0), loop
        ).result(timeout=timeout_s)
        return [float(d["rerank_score"]) for d in docs]  # rerank() scores the dicts in place

    return rerank


@lru_cache(maxsize=4)
def _pipeline(
    collection: str,
    serene_mind: Any,
    rerank_embedding: Any = None,
    llm_service: Any = None,
) -> FirstPersonPipeline:
    """One pipeline per process: reuses the container's crisis engine and loads
    the calibration profile once. ponytail: a new profile file needs a restart.
    First call must come from the request loop when a reranker is passed (it
    binds to that loop). The gate's loop capture below degrades to its
    persistent fallback when constructed outside any loop (tests, sync tooling)
    — D1 §6.2: `asyncio.get_running_loop()` at construction time made the
    factory uncallable without a running loop, breaking 2 first-person-route
    tests, while `_answerability_check` already accepts `request_loop=None`
    (persistent gate loop)."""
    rerank_fn = (
        _make_rerank_fn(rerank_embedding, asyncio.get_running_loop())
        if rerank_embedding is not None
        else None
    )
    # Prod path (async route): loop captured — the answerability gate schedules
    # its LLM call here from the worker thread, keeping the shared Redis
    # limiter/budget-ledger clients on their birth loop. No running loop →
    # None → _answerability_check's documented persistent-loop fallback.
    try:
        gate_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        gate_loop = None
    return FirstPersonPipeline(
        store=FirstPersonStore(collection=collection),
        redis_client=_build_redis_client(),
        serene_mind_engine=serene_mind,
        rerank_fn=rerank_fn,
        llm_service=llm_service,
        llm_loop=gate_loop,
    )


@lru_cache(maxsize=2)
def _context_shadow_store(qdrant_url: str, collection: str):
    """Reuse a bounded read-only context store for opted-in shadow requests."""
    from qdrant_client import QdrantClient

    from services.first_person_context_store import FirstPersonContextStore

    client = QdrantClient(url=qdrant_url, timeout=1)
    return FirstPersonContextStore(client=client, collection=collection)


def _evaluate_context_shadow(query_dense_vector: list[float], teacher_id: str | None) -> str:
    """Evaluate one candidate only; discard all answer/citation text."""
    collection = str(settings.first_person_context_collection or "").strip()
    active_collection = str(settings.first_person_collection or "").strip()
    if not collection or collection in {active_collection, "first_person"}:
        return "not_configured"

    from services.first_person_context_harness import (
        FirstPersonContextHarness,
        policy_from_settings,
    )

    max_spans = min(3, max(1, int(settings.first_person_context_max_spans)))
    contexts = _context_shadow_store(str(settings.qdrant_url), collection).retrieve(
        list(query_dense_vector),
        guru_id=teacher_id,
        limit_parents=1,
        spans_per_parent=max_spans,
    )
    if not contexts:
        return "no_candidate"

    # Indeterminate answerability keeps a passing shadow candidate non-direct.
    # The decision is observed only; its text and citations never leave this function.
    FirstPersonContextHarness(policy_from_settings()).decide(
        contexts[0],
        requested_teacher=teacher_id,
        answerability="indeterminate",
    )
    return "evaluated"


# Strong refs to in-flight observers: without this, a task can be garbage
# collected before it runs. The done callback drops each task on completion.
_SHADOW_TASKS: set[asyncio.Task[None]] = set()


def _schedule_context_shadow(
    query_dense_vector: list[float], teacher_id: str | None, status: str
) -> None:
    """Start the observer without delaying the response.

    The vector is copied so a caller reusing its buffer cannot mutate the
    evaluation input after this returns.
    """
    if not settings.first_person_context_shadow_enabled:
        return
    task = asyncio.create_task(
        _maybe_run_context_shadow(list(query_dense_vector), teacher_id, status)
    )
    _SHADOW_TASKS.add(task)
    task.add_done_callback(_SHADOW_TASKS.discard)


async def _maybe_run_context_shadow(
    query_dense_vector: list[float], teacher_id: str | None, status: str
) -> None:
    if not settings.first_person_context_shadow_enabled:
        return
    if status not in {"success", "weak_match", "related"}:
        return

    from services.first_person_context_harness import record_shadow_outcome

    try:
        outcome = await asyncio.wait_for(
            asyncio.to_thread(_evaluate_context_shadow, query_dense_vector, teacher_id),
            timeout=2.0,
        )
    except TimeoutError:
        outcome = "timeout"
    except Exception:  # noqa: BLE001 - shadow failures cannot affect the response
        outcome = "error"
    record_shadow_outcome(outcome)


async def _english_query(query: str, container: ServiceContainer) -> str:
    """The question in English, for embedding against English transcripts.

    Reuses the chat path's translate-to-English helper (detection + cache). On a
    translation timeout the raw text is used: BGE-M3 is multilingual, so this
    degrades ranking quality, not safety (safety checks see the raw text too)."""
    try:
        return await asyncio.wait_for(
            guardrail_text_for(query, getattr(container, "translation", None), "en"),
            timeout=settings.first_person_translation_timeout_s,
        )
    except TimeoutError:
        logger.warning(
            "[FirstPersonRoute] Query translation timed out; embedding the raw question."
        )
        return query


@router.post("/first-person/query", response_model=FirstPersonQueryResponse)
@limiter.limit(getattr(settings, "first_person_rate_limit", "120/minute"))
async def query_first_person_teaching(
    req: FirstPersonQueryRequest,
    request: Request,
    user: dict | None = Depends(get_optional_user),
    container: ServiceContainer = Depends(get_container_async),
) -> FirstPersonQueryResponse | JSONResponse:
    """
    Query first-person verbatim recordings of Sri Preethaji and Sri Krishnaji.
    Returns exact timestamped pointers to authentic teacher discourse.
    """
    if (
        not getattr(settings, "first_person_route_enabled", False)
        or getattr(settings, "first_person_mode", "disabled") == "disabled"
    ):
        raise HTTPException(
            status_code=404,
            detail="First-person verbatim mode is currently disabled.",
        )

    # Auth & anonymous quota protection (SEC-001 / D-07 / T1-08)
    session_id = req.session_id or request.headers.get("X-Session-Id")
    if not user or user.get("is_anonymous"):
        if not session_id:
            raise HTTPException(
                status_code=401,
                detail="Authentication token or anonymous session token required.",
            )
        user = resolve_anon_identity(user or {"id": "anonymous", "is_anonymous": True}, session_id)

        # Enforce anonymous turn quota
        anon_quota_service = getattr(container, "anon_quota_service", None)
        if anon_quota_service is not None:
            quota = await anon_quota_service.check_and_record(user)
            if quota.quota_exceeded:
                headers = {}
                if quota.retry_after_seconds:
                    headers["Retry-After"] = str(quota.retry_after_seconds)
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": "Anonymous quota exceeded",
                        "detail": "Sign in to continue the conversation.",
                        "quota_exceeded": True,
                        "remaining": quota.remaining,
                        "total_limit": quota.total_limit,
                        "retry_after_seconds": quota.retry_after_seconds,
                    },
                    headers=headers,
                )

    # Per-user daily spend cap
    check_user_id = user.get("id", "anonymous") if user else "anonymous"
    if get_cost_tracker().is_user_over_budget(check_user_id):
        return JSONResponse(
            status_code=429,
            content={
                "error": "User daily budget exceeded",
                "detail": "You have reached your daily usage limit. Please try again tomorrow.",
            },
        )

    # No cache read here: execute() reads the exact cache only AFTER its crisis
    # pre-check and topic rail. A read here, before them, served a cached clip
    # to a question a newer safety pattern would now redirect (2026-10-05).
    req_lang = (req.language or "en").strip().lower().split("-")[0]

    from services.chat_evidence import (
        citations_current,
        filter_current_verbatim_clips,
        serve_first_person_with_current_evidence,
    )
    from services.tenant_context import (
        TenantContext,
        TenantScopeError,
        get_corpus_id_from_user,
        get_tenant_id_from_user,
        resolve_corpus_scope,
    )

    guard_mode = (getattr(settings, "multitenancy_guard_mode", "log") or "log").strip().lower()
    require_explicit = guard_mode == "enforce"
    try:
        ctx_tenant = TenantContext.get().strip().lower() if TenantContext.is_explicit() else None
        ctx_corpus = (
            TenantContext.get_corpus().strip() if TenantContext.is_corpus_explicit() else None
        )
        has_user_tenant = isinstance(user, dict) and bool(
            (isinstance(user.get("tenant_id"), str) and user["tenant_id"].strip())
            or (
                isinstance(user.get("app_metadata"), dict)
                and isinstance(user["app_metadata"].get("tenant_id"), str)
                and user["app_metadata"]["tenant_id"].strip()
            )
        )
        has_user_corpus = isinstance(user, dict) and bool(
            (isinstance(user.get("corpus_id"), str) and user["corpus_id"].strip())
            or (
                isinstance(user.get("app_metadata"), dict)
                and isinstance(user["app_metadata"].get("corpus_id"), str)
                and user["app_metadata"]["corpus_id"].strip()
            )
        )
        eff_tenant_cand = (
            get_tenant_id_from_user(user, require_explicit=True) if has_user_tenant else ctx_tenant
        )
        if has_user_tenant and ctx_tenant and eff_tenant_cand.strip().lower() != ctx_tenant:
            raise TenantScopeError("User tenant_id contradicts active TenantContext")
        eff_corpus_cand = (
            get_corpus_id_from_user(user, require_explicit=True) if has_user_corpus else ctx_corpus
        )
        if has_user_corpus and ctx_corpus and eff_corpus_cand.strip() != ctx_corpus:
            raise TenantScopeError("User corpus_id contradicts active TenantContext")
        fp_tenant_id, fp_corpus_id = resolve_corpus_scope(
            tenant_id=eff_tenant_cand,
            corpus_id=eff_corpus_cand,
            require_explicit=require_explicit,
        )
    except TenantScopeError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None

    default_tenant = (settings.default_tenant_id or "oneness").strip().lower()
    default_corpus = (settings.default_corpus_id or "askmukthiguru").strip()
    non_frozen_context = (
        getattr(settings, "first_person_canonical_adapter_enabled", False) is True
        and bool((getattr(settings, "first_person_context_collection", "") or "").strip())
        and not str(getattr(settings, "first_person_context_collection", "") or "")
        .strip()
        .startswith("first_person")
    )
    if (
        (fp_tenant_id.strip().lower() != default_tenant or fp_corpus_id.strip() != default_corpus)
        and not (settings.canonical_evidence_collection or "").strip()
        and not non_frozen_context
    ):
        raise HTTPException(
            status_code=403,
            detail="Frozen legacy first-person collection is restricted to default tenant",
        )

    fp_acc = TokenAccumulator()
    fp_acc_token = token_accumulator_var.set(fp_acc)
    try:
        retrieval_query = await _english_query(req.query, container)

        # Before embedding/retrieval: a crisis must not wait on, or 503 with, them.
        crisis_level = await _crisis_redirect_level(req.query, retrieval_query, container)
        if crisis_level:
            log_crisis_referral_shown(trace_id="", level=crisis_level, region=None)
            return FirstPersonQueryResponse(
                answer_text=format_helplines_block(verified_only=True),
                citations=[],
                status="crisis_redirect",
                is_direct_answer=False,
                latency_ms=0.0,
            )

        # Resolved AFTER the crisis check: a misconfigured provider (first_person_llm_provider)
        # must never turn a crisis message into a 5xx instead of the helplines above.
        from services.first_person_llm_provider import (
            FirstPersonLLMProviderUnavailable,
            resolve_first_person_llm,
        )

        try:
            llm_service = resolve_first_person_llm(container)
        except FirstPersonLLMProviderUnavailable as e:
            logger.error("[FirstPersonRoute] %s", e)
            raise HTTPException(
                status_code=503, detail="First-person retrieval unavailable"
            ) from None
        pipeline = _pipeline(
            settings.first_person_collection,
            getattr(container, "serene_mind", None),
            container.embedding if settings.first_person_rerank_enabled else None,
            llm_service,
        )

        try:
            encoded = await container.embedding.encode_single_full_async(retrieval_query)
        except (OSError, RuntimeError, ValueError, TypeError, TimeoutError) as e:
            logger.error("[FirstPersonRoute] Failed to embed query (%s)", type(e).__name__)
            raise HTTPException(status_code=503, detail="Embedding service unavailable") from None

        dense_vec = encoded["dense"]
        raw_sparse = encoded.get("sparse") or {}
        sparse_vec = (
            {
                "indices": [int(k) for k in raw_sparse.keys()],
                "values": [float(v) for v in raw_sparse.values()],
            }
            if raw_sparse
            else None
        )

        try:
            with TenantContext.scope(fp_tenant_id, corpus_id=fp_corpus_id):
                result = await serve_first_person_with_current_evidence(
                    serve_first_person,
                    pipeline,
                    query=req.query,
                    query_dense_vector=dense_vec,
                    query_sparse_vector=sparse_vec,
                    teacher_id=req.teacher_id,
                    max_clips=req.max_clips,
                    retrieval_query=retrieval_query,
                    language=req_lang,
                    cache_bypass=req.cache_bypass,
                    tenant_id=fp_tenant_id,
                    corpus_id=fp_corpus_id,
                )
        except Exception as e:
            # Anything that escapes the pipeline's own try/except (e.g. a
            # missing/unbuilt Qdrant collection) never leaks exception text.
            logger.error("[FirstPersonRoute] Pipeline execution failed (%s)", type(e).__name__)
            raise HTTPException(
                status_code=503, detail="First-person retrieval unavailable"
            ) from None

        if result.status == "error":
            # The pipeline already logged the real cause (e.g. Qdrant collection
            # not found) internally; the client only sees an honest 503.
            raise HTTPException(status_code=503, detail="First-person retrieval unavailable")

        payload = result.to_dict()
        if payload.get("editorial_set") is not None:
            payload["editorial_set"] = public_editorial_set_metadata(payload["editorial_set"])

        citations = payload.get("citations")
        if citations:
            reconstructible = answer_matches_verbatim_citations(
                payload.get("answer_text"), citations
            )
            if not reconstructible:
                logger.error(
                    "[FirstPersonRoute] Refusing non-reconstructible first-person answer body"
                )
            with TenantContext.scope(fp_tenant_id, corpus_id=fp_corpus_id):
                current = reconstructible and await citations_current(
                    citations,
                    verbatim=True,
                    tenant_id=fp_tenant_id,
                    corpus_id=fp_corpus_id,
                )
            # The rail still fails closed for a current and reconstructible clip.
            if not current or not await _output_rail_passes(container, result.answer_text):
                payload = FirstPersonQueryResponse(
                    answer_text=_UNVERIFIED_ABSTAIN_TEXT,
                    citations=[],
                    status="abstained",
                    is_direct_answer=False,
                    latency_ms=result.latency_ms,
                    cached=result.cached,
                ).model_dump()
        elif payload.get("status") in {"success", "weak_match"}:
            payload = FirstPersonQueryResponse(
                answer_text=_UNVERIFIED_ABSTAIN_TEXT,
                citations=[],
                status="abstained",
                is_direct_answer=False,
                latency_ms=result.latency_ms,
                cached=result.cached,
            ).model_dump()
    finally:
        if fp_acc.tokens_in > 0 or fp_acc.tokens_out > 0:
            try:
                tracked_cost = fp_acc.cost_usd + fp_acc.estimated_cost_usd
                await asyncio.to_thread(
                    get_cost_tracker().record,
                    tenant_id=fp_tenant_id,
                    user_id=str(check_user_id),
                    session_id="",
                    model=fp_acc.model,
                    provider=fp_acc.provider,
                    tokens_in=fp_acc.tokens_in,
                    tokens_out=fp_acc.tokens_out,
                    endpoint="/api/first-person/query",
                    cost_override=tracked_cost if tracked_cost > 0 else None,
                )
            except (OSError, RuntimeError, ValueError, TypeError, TimeoutError) as e:
                logger.warning("[FirstPersonRoute] Failed to record token usage: %s", e)
        token_accumulator_var.reset(fp_acc_token)

    # Screen the exact source excerpt used for the related card, never a separate
    # unverified snippet. A failed or unavailable rail suppresses that card.
    safe_related = []
    for clip in payload.get("related_clips") or []:
        if not isinstance(clip, dict):
            continue
        excerpt = clip.get("verbatim_text") or clip.get("text_snippet")
        if isinstance(excerpt, str) and excerpt and await _output_rail_passes(container, excerpt):
            safe_related.append({**clip, "text_snippet": excerpt})
    with TenantContext.scope(fp_tenant_id, corpus_id=fp_corpus_id):
        payload["related_clips"] = await filter_current_verbatim_clips(
            safe_related, tenant_id=fp_tenant_id, corpus_id=fp_corpus_id
        )

    # The output rail and usage recording can yield after the first evidence read.
    final_citations = payload.get("citations") or []
    final_related = payload.get("related_clips") or []
    with TenantContext.scope(fp_tenant_id, corpus_id=fp_corpus_id):
        current = await citations_current(
            final_citations + final_related,
            verbatim=True,
            tenant_id=fp_tenant_id,
            corpus_id=fp_corpus_id,
        )
        if not current and final_related:
            payload["related_clips"] = None
            payload["related_clips_heading"] = None
            current = await citations_current(
                final_citations,
                verbatim=True,
                tenant_id=fp_tenant_id,
                corpus_id=fp_corpus_id,
            )
        if not current:
            payload = FirstPersonQueryResponse(
                answer_text=_UNVERIFIED_ABSTAIN_TEXT,
                citations=[],
                status="abstained",
                is_direct_answer=False,
                latency_ms=result.latency_ms,
                cached=result.cached,
            ).model_dump()
    # Reuse the chat citation projection rather than exposing raw retrieval payloads.
    from app.orchestrator import _coerce_citations

    payload["related_clips"] = _coerce_citations(
        [
            {**clip, "text_snippet": clip.get("verbatim_text") or clip.get("text_snippet")}
            for clip in (payload.get("related_clips") or [])
            if isinstance(clip, dict)
        ]
    )
    if not payload["related_clips"]:
        payload["related_clips_heading"] = None
    if payload.get("citations"):
        payload["citations"] = tag_citations_epistemic_category(payload["citations"])
    if payload.get("status") not in {"abstained", "crisis_redirect", "error"} and payload.get(
        "citations"
    ):
        payload["epistemic_category"] = classify_chat_epistemic_category(
            grounding_state="grounded",
            route_decision="first_person",
            route_metadata={"fp_served": True},
            citations=payload["citations"],
            citations_verified=True,
        )
    else:
        payload["epistemic_category"] = None
    _schedule_context_shadow(
        dense_vec,
        req.teacher_id,
        status=str(payload.get("status") or ""),
    )
    return FirstPersonQueryResponse(**payload)


_UNVERIFIED_ABSTAIN_TEXT = "No verified first-person discourse found for this question."


async def _crisis_redirect_level(query: str, retrieval_query: str, container: Any) -> str | None:
    """The chat route's crisis checks, minus anything that can lower a level.

    Intake kernel, then assess_distress (seeker's words and English), then the
    escalate-only LLM second opinion from DistressStage. Returns the reason to
    redirect ("KERNEL", "SEVERE", "CRISIS", "CHECK_FAILED") or None.
    Fails closed: if the check itself raises, show the helplines.
    A provider timeout/error inside the escalation keeps the regex level (same
    as /api/chat). The pipeline's own regex pre-check stays as a second layer.
    """
    from types import SimpleNamespace

    from app.intake.safety_kernel import get_safety_kernel
    from app.pipeline.stages.distress_stage import DistressStage
    from services.serene_mind_engine import DistressLevel, SereneMindEngine

    texts = [query] + ([retrieval_query] if retrieval_query != query else [])
    try:
        kernel = get_safety_kernel()
        if any(kernel.evaluate(t).is_crisis for t in texts):
            return "KERNEL"
        engine = SereneMindEngine()
        assessment = max((engine.assess_distress(t) for t in texts), key=lambda a: a.level.value)
        escalated = await DistressStage()._maybe_llm_escalate_below_crisis(
            SimpleNamespace(container=container), retrieval_query, assessment, {}
        )
        if escalated is not None:
            assessment = escalated
        if assessment.level.value >= DistressLevel.SEVERE.value:
            return assessment.level.name
        return None
    except Exception as e:  # noqa: BLE001 -- a crashed crisis check is not a pass
        logger.error(
            "[FirstPersonRoute] Crisis check failed; showing helplines (%s)", type(e).__name__
        )
        return "CHECK_FAILED"


async def _output_rail_passes(container: Any, text: str) -> bool:
    """True only when the output rail ran and did not block. Fails closed."""
    rail = getattr(container, "guardrails", None)
    if rail is None:
        logger.warning("[FirstPersonRoute] No output rail available; abstaining.")
        return False
    try:
        verdict = await rail.check_output(text or "")
    except Exception as e:  # noqa: BLE001 -- a crashed rail is not a passed rail
        logger.warning("[FirstPersonRoute] Output rail failed; abstaining (%s)", type(e).__name__)
        return False
    if not isinstance(verdict, dict) or verdict.get("blocked") is not False:
        logger.info(
            "[FirstPersonRoute] Output rail blocked a clip answer (reason=%s).",
            verdict.get("reason") if isinstance(verdict, dict) else "malformed verdict",
        )
        return False
    return True


async def _require_admin(user: dict = Depends(require_aal2)) -> dict:
    """Ingest enqueues work that writes to Qdrant and asserts rights clearance, so
    it is admin-only (same contract as app/api/admin.py), never anonymous."""
    return await require_admin(user)


class FirstPersonIngestRequest(BaseModel):
    video_url: str = Field(
        ..., min_length=5, max_length=500, description="YouTube URL or direct video ID"
    )
    teacher_id: Literal["preethaji", "krishnaji", "both"] = Field(
        "both", description="Registered teacher ID; both disables filtering"
    )
    rights_cleared: bool = Field(
        ..., description="Explicit confirmation that this source is rights-cleared"
    )
    collection: str | None = Field(None, description="Target Qdrant collection")


class FirstPersonIngestStatusResponse(BaseModel):
    job_id: str
    video_url: str | None = None
    status: str
    stage: str | None = None
    progress_pct: int = 0
    clips_indexed: int = 0
    error_message: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


@router.post(
    "/first-person/ingest/video",
    status_code=202,
    response_model=FirstPersonIngestStatusResponse,
    summary="Enqueue distributed first-person video ingestion",
)
@limiter.limit("10/minute")
async def enqueue_first_person_video_ingest(
    request: Request,
    req: FirstPersonIngestRequest,
    _admin: dict = Depends(_require_admin),
) -> FirstPersonIngestStatusResponse:
    """Enqueue asynchronous first-person video ingestion via Celery."""
    import uuid

    from services.first_person_ingest_service import (
        FPJobStage,
        FPJobStatus,
        extract_youtube_video_id,
        record_fp_job_progress,
    )
    from tasks.ingest_tasks import ingest_first_person_video_task

    if req.rights_cleared is not True:
        raise HTTPException(status_code=403, detail="Explicit rights clearance is required")
    if settings.canonical_evidence_timed_caption_intake_enabled:
        raise HTTPException(
            status_code=503,
            detail="First-person video upload is unavailable while governed video intake is enabled",
        )
    video_id = extract_youtube_video_id(req.video_url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Invalid YouTube URL or video ID")
    if req.collection and req.collection != settings.first_person_collection:
        raise HTTPException(
            status_code=403,
            detail="Only the configured first-person collection is permitted",
        )

    # The request does not select an archive-only source and the worker may run
    # on another host, so the API cannot establish that a local archive exists.
    from ingest.youtube_loader import _require_untrusted_ingest_worker
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable, _require_isolated_egress

    try:
        _require_isolated_egress()
        # ingest_first_person_video_task routes to ingest_untrusted (OPEN-ENG-37): refuse when
        # no isolated worker consumes that queue rather than leave the job queued forever.
        _require_untrusted_ingest_worker()
    except WebFetchEgressUnavailable as exc:
        raise HTTPException(
            status_code=503, detail="Source fetching is temporarily unavailable"
        ) from exc

    job_id = str(uuid.uuid4())
    redis_client = _build_redis_client()
    target_coll = req.collection or settings.first_person_collection

    record_fp_job_progress(
        redis_client=redis_client,
        job_id=job_id,
        status=FPJobStatus.QUEUED,
        progress_pct=0,
        stage=FPJobStage.QUEUED,
        video_url=req.video_url,
        metadata={
            "video_id": video_id,
            "collection": target_coll,
            "teacher_id": req.teacher_id,
            "rights_cleared": True,
        },
    )

    try:
        ingest_first_person_video_task.apply_async(
            kwargs={
                "video_url": req.video_url,
                "job_id": job_id,
                "teacher_id": req.teacher_id,
                "collection": target_coll,
                "rights_cleared": True,
            }
        )
    except Exception as exc:
        logger.error("Failed to enqueue first-person ingest task: %s", exc)
        record_fp_job_progress(
            redis_client=redis_client,
            job_id=job_id,
            status=FPJobStatus.FAILED,
            progress_pct=0,
            stage=FPJobStage.FAILED,
            error_message=str(exc)[:300],
            video_url=req.video_url,
        )
        raise HTTPException(status_code=500, detail=f"Failed to queue ingestion job: {exc}")

    return FirstPersonIngestStatusResponse(
        job_id=job_id,
        video_url=req.video_url,
        status=FPJobStatus.QUEUED.value,
        stage=FPJobStage.QUEUED.value,
        progress_pct=0,
        clips_indexed=0,
    )


@router.get(
    "/first-person/ingest/status/{job_id}",
    response_model=FirstPersonIngestStatusResponse,
    summary="Poll distributed ingestion job status",
)
async def get_first_person_ingest_status(
    job_id: str,
    _admin: dict = Depends(_require_admin),
) -> FirstPersonIngestStatusResponse:
    """Poll progress of a background first-person video ingestion task."""
    from services.first_person_ingest_service import get_fp_job_progress

    redis_client = _build_redis_client()
    data = get_fp_job_progress(redis_client, job_id)
    if not data:
        raise HTTPException(status_code=404, detail=f"Ingestion job '{job_id}' not found")

    return FirstPersonIngestStatusResponse(
        job_id=data.get("job_id", job_id),
        video_url=data.get("video_url"),
        status=data.get("status", "unknown"),
        stage=data.get("stage"),
        progress_pct=data.get("progress_pct", 0),
        clips_indexed=data.get("clips_indexed", 0),
        error_message=data.get("error_message") or None,
        created_at=data.get("created_at"),
        updated_at=data.get("updated_at"),
    )

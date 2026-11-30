"""
Mukthi Guru — OpenRouter Service

Gateway to all LLM operations via OpenRouter API.
Uses direct httpx HTTP calls for reliability and standard SSE streaming.
Configurable to use free tier Llama models.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import AsyncIterator, Mapping
from typing import TYPE_CHECKING, Any, ClassVar, Optional

import httpx

from services.resilience import call_with_full_jitter


class _CallTiming:
    """Where one provider call spends its time (measurement only, changes no behaviour).

    ``trace`` is httpx's per-request ``extensions["trace"]`` hook; httpcore 1.0.9 calls it with
    ``connection.connect_tcp.*``, ``connection.start_tls.*``, ``http11.send_request_*`` and
    ``http11.receive_response_*`` events (HTTP/2 is not enabled on our client). It exposes NO
    pool-wait event, so ``pool_wait_ms`` is derived: request entered the client -> first
    connection/send event (a wait for a free connection shows up there).
    """

    __slots__ = ("limiter_ms", "status", "t", "t0")

    def __init__(self) -> None:
        self.limiter_ms = 0.0
        self.status: int | str = "none"
        self.t: dict[str, float] = {}
        self.t0 = time.perf_counter()

    def new_attempt(self) -> None:
        self.t = {}
        self.t0 = time.perf_counter()

    async def trace(self, event: str, info: dict) -> None:
        # httpcore awaits this for async clients. Bookkeeping only, and it must never raise.
        try:
            self.t[event] = time.perf_counter()
        except Exception:  # noqa: BLE001 - tracing must not fail a request
            pass

    def _span_ms(self, name: str) -> float:
        a, b = self.t.get(f"{name}.started"), self.t.get(f"{name}.complete")
        return (b - a) * 1000 if a is not None and b is not None else 0.0

    @staticmethod
    def _gap_ms(a: float | None, b: float | None) -> float:
        return (b - a) * 1000 if a is not None and b is not None else 0.0

    def fields(self, attempt: int) -> str:
        """Per-attempt timing fields for the OPENROUTER_CALL_TIMING line (last attempt)."""
        t = self.t
        starts = [
            t[k]
            for k in ("connection.connect_tcp.started", "http11.send_request_headers.started")
            if k in t
        ]
        sent = t.get("http11.send_request_body.complete") or t.get(
            "http11.send_request_headers.complete"
        )
        headers_done = t.get("http11.receive_response_headers.complete")
        return (
            f"limiter_wait_ms={self.limiter_ms:.1f} "
            f"pool_wait_ms={self._gap_ms(self.t0, min(starts) if starts else None):.1f} "
            f"connect_ms={self._span_ms('connection.connect_tcp') + self._span_ms('connection.start_tls'):.1f} "
            f"ttfb_ms={self._gap_ms(sent, headers_done):.1f} "
            f"read_ms={self._gap_ms(headers_done, t.get('http11.receive_response_body.complete')):.1f} "
            f"conn_reused={bool(t) and 'connection.connect_tcp.started' not in t} "
            f"attempt={attempt} status={self.status}"
        )


def _is_retryable_openrouter_error(exc: BaseException) -> bool:
    """429 can't be fixed by retrying the same model within seconds — the
    quota that's exhausted doesn't refill that fast. Retrying just adds
    latency before the inevitable graceful-degradation fallback. Other
    transient httpx/timeout errors are still worth a retry.
    401/403/404 are never fixed by retrying the identical request: bad
    credentials stay bad, and a 404 means the model id is gone from
    OpenRouter (de-listed) or the route is wrong — the same payload will
    404 again. 404s are handled one level up by failing over to
    fallback_model, not by retrying in place.
    """
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (
        401,
        402,
        403,
        404,
        429,
    ):
        return False
    return isinstance(exc, (httpx.HTTPError, asyncio.TimeoutError))


from app.config import settings
from app.constants import CircuitBreakerProvider
from app.llm_tracing import (
    current_llm_span,
    llm_span,
    record_llm_error,
    record_llm_result,
    set_llm_request,
    traced_llm_call,
)
from app.model_policy import OpenRouterModelPolicy
from app.openrouter_budget import OpenRouterBudgetGuard
from app.turn_trace import trace_active
from rag.prompts import (
    BATCH_GRADE_PROMPT,
    COMBINED_VERIFICATION_PROMPT,
    COMPRESS_CONTEXT_PROMPT,
    DECOMPOSE_QUERY_PROMPT,
    FAITHFULNESS_CHECK_PROMPT,
    HINT_EXTRACTION_PROMPT,
    HYDE_PROMPT,
    INTENT_CLASSIFICATION_PROMPT,
    IS_COMPLEX_QUERY_PROMPT,
    QUERY_REWRITE_PROMPT,
    SUMMARIZE_PROMPT,
    VERIFICATION_PROMPT,
)
from services.circuit_breaker import (
    CircuitBreakerConfig,
    CircuitOpenException,
    DefaultCircuitBreaker,
)

logger = logging.getLogger(__name__)


class ProviderConnectionError(RuntimeError):
    """Transient provider failure (HTTP 5xx / timeout) on the gateway path.

    Mirrors services.llm_gateway.ProviderConnectionError (same contract; kept
    local so this module never imports the gateway). Raised only when
    ``strict_gateway=True`` so the gateway circuit breaker can trip. The
    standalone path keeps returning the canned graceful-degradation string.
    """


class ProviderAuthError(ProviderConnectionError):
    """Key/credit failure (HTTP 401/402/403): every call fails until the owner fixes
    the key or limit. Subclass of ProviderConnectionError so existing handlers still
    catch it; callers that retry transient errors must not retry this one."""


class ProviderRateLimitedError(ProviderConnectionError):
    """Throttling (an OpenRouter 429, or our own RPM limiter's backoff) on the
    gateway path. The provider is up, so this must never count as a
    circuit-breaker failure; ``rate_limited`` lets the gateway tell it apart
    without importing this module."""

    rate_limited = True


class ProviderRefusalError(RuntimeError):
    """Deterministic provider/policy refusal (stop_reason=refusal/content_filter).

    The model declined to produce output — retrying the identical request
    cannot help, so this must never count as a circuit-breaker failure and
    must never be served as answer text. Callers fail closed (for the
    first-person relevance scorer: ``_RELEVANCE_INDETERMINATE``). Deliberately
    NOT a ProviderConnectionError: the gateway must not treat it as transient.
    """


# OpenRouter normally reports the actual charged amount in ``usage.cost``.
# These model-specific prices are an accounting fallback only: they are used
# when that field is absent, never when a provider-reported value is present.
# Keep this table synchronized with the production model configuration and
# OpenRouter's model pages; the fallback must not influence generation.
#
# 2026-11-28 refresh: the three rows marked "2026-11-27" below were re-read on
# 2026-11-27 from GET https://openrouter.ai/api/v1/models (USD per million
# input/output tokens) after the old values had drifted. The two DeepSeek
# aliases below were NOT re-read and keep their older numbers; the cached-input
# table further down is also unchanged (DeepSeek cache-read price not re-read).
# Fallback-only: a provider-reported usage.cost always wins.
_OPENROUTER_FALLBACK_RATES_PER_MILLION: dict[str, tuple[float, float]] = {
    "deepseek/deepseek-chat": (0.2574, 1.0287),  # 2026-11-27 (was 0.14/0.28)
    "deepseek/deepseek-chat-v3": (0.14, 0.28),  # not re-read 2026-11-27
    "deepseek/deepseek-v3": (0.14, 0.28),  # not re-read 2026-11-27
    "meta-llama/llama-3.3-70b-instruct": (0.59, 0.79),  # 2026-11-27 (was 0.12/0.30)
    "google/gemini-2.0-flash-001": (0.10, 0.40),
    "qwen/qwen3-30b-a3b-instruct-2507": (0.04815, 0.1931),
    # 2026-11-27 model listing: 0.05/0.08 (was 0.02/0.04). The cheapest endpoint
    # (DeepInfra) is still 0.02/0.04; the listing price is the conservative estimate.
    "meta-llama/llama-3.1-8b-instruct": (0.05, 0.08),
    "qwen/qwen-2.5-1.5b-instruct": (0.02, 0.04),
    # DELISTED: sarvamai/sarvam-m was no longer on OpenRouter's model list on
    # 2026-11-27. Kept because the "sarvam-m" preset and tests still reference it.
    "sarvamai/sarvam-m": (0.10, 0.20),
    # OpenRouter pricing pages verified 2026-08-22. Provider-reported
    # usage.cost always takes precedence over these accounting fallbacks.
    "google/gemini-2.5-flash": (0.30, 2.50),
    "google/gemini-3.6-flash": (0.75, 3.75),
    # D-16 (owner decision 2026-11-07): first-person relevance scorer and the
    # evidence judge. Read 2026-11-07 from OpenRouter's public model list
    # (GET https://openrouter.ai/api/v1/models): prompt $0.0000001/token,
    # completion $0.0000005/token, cache read $0.00000001/token. Prompts above
    # 100k tokens cost 5x; not modelled here (scorer prompts are far smaller).
    "anthropic/claude-haiku-5.5": (0.10, 0.50),
    # Grader second pass (owner choice 2026-11-12). Read 2026-11-12 from the public model list.
    "anthropic/claude-sonnet-5.5": (2.00, 10.00),
}

# OpenRouter Prompt Caching discount rates for prompt prefixes ($/1M tokens).
# DeepSeek prefix caching: $0.028 cached input (read when the regular input rate was
# $0.14; NOT re-read 2026-11-27 when the regular rate was refreshed to $0.2574).
_OPENROUTER_CACHED_INPUT_RATES_PER_MILLION: dict[str, float] = {
    "deepseek/deepseek-chat": 0.028,
    "deepseek/deepseek-chat-v3": 0.028,
    "deepseek/deepseek-v3": 0.028,
    "google/gemini-2.0-flash-001": 0.025,
    "google/gemini-2.5-flash": 0.075,
    "google/gemini-3.6-flash": 0.1875,
    "sarvamai/sarvam-m": 0.02,
    "anthropic/claude-haiku-5.5": 0.01,  # D-16, read 2026-11-07 (see above)
}

# provider-selection fields a per-call pin may set (openrouter.ai/docs/guides/routing/provider-selection).
_PROVIDER_PIN_FIELDS = frozenset(
    {"only", "quantizations", "require_parameters", "zdr", "allow_fallbacks"}
)

_UNPRICED_MODELS_WARNED: set[str] = set()


def _warn_unpriced_model_once(model: str) -> None:
    """Loudly flag, once per model id, a fallback estimate that is priced at $0.

    Accounting only: the estimate still returns 0.0 so served behaviour is unchanged,
    but a $0 estimate for a model that reports no usage.cost under-counts spend.
    """
    if model in _UNPRICED_MODELS_WARNED:
        return
    _UNPRICED_MODELS_WARNED.add(model)
    logger.warning(
        "OpenRouter fallback cost: model %r has no entry in "
        "_OPENROUTER_FALLBACK_RATES_PER_MILLION and the reply carried no usage.cost; "
        "pricing it at $0 (spend under-counted). Add a dated price.",
        model,
    )


if TYPE_CHECKING:
    from app.security_utils import RedisBackedRateLimiter


class OpenRouterService:
    @property
    def provider_name(self) -> str:
        return "openrouter"

    @property
    def model(self) -> str:
        return getattr(self, "_gen_model", getattr(settings, "openrouter_generation_model", ""))

    """Gateway to all LLM operations via OpenRouter Cloud API."""

    # 2026-10-15: windows and 429 backoff are keyed PER MODEL (`_rate_limit_key`),
    # still shared by every instance and process. The single global key below
    # let one model's 429 put every other model to sleep. Read the rest of this
    # comment as describing the sharing across instances, not a single window.
    #
    # Rate-limit state is intentionally CLASS-level (shared by every
    # instance), not instance-level. Ingestion creates one fresh
    # OpenRouterService per component -- quality-gate scoring, contextual
    # chunking, LightRAG, OKF extraction -- ~53 instances in a single run.
    # With instance-level state each one enforced settings.openrouter_rpm_limit
    # independently, so real aggregate traffic to the OpenRouter API ran far
    # above the configured limit and tripped the circuit breaker within
    # minutes even at a "safe" RPM value (live-confirmed 2026-08-27). One
    # shared counter enforces the real process-wide limit.
    #
    # 2026-09-16: that class-level counter was still per-PROCESS, so
    # WEB_CONCURRENCY>1 or >1 Railway replica multiplies the real provider
    # limit by worker count (the documented reason WEB_CONCURRENCY is pinned
    # at 1). Backed by RedisBackedRateLimiter (app/security_utils.py) instead
    # -- the same Redis ZADD sliding-window mechanism already used for
    # auth/admin/speech rate limits and anon quota -- so the RPM budget is
    # enforced across every process/worker/replica, not just this one. It
    # falls back to its own in-process limiter when Redis is unreachable, so
    # this degrades exactly like every other rate limiter in the app.
    _shared_rate_limiter: ClassVar[Optional[RedisBackedRateLimiter]] = None
    _RATE_LIMIT_KEY = "openrouter:rpm"
    # ponytail: bounded wait-and-retry loop, not an unbounded blocking sleep --
    # a wedged/slow Redis round-trip must not stall a chat request forever.
    # The limiter itself already fails open on Redis errors; this is the
    # second layer of that same guarantee.
    _MAX_RATE_LIMIT_WAIT_ROUNDS = 5
    # On the gateway path never sleep past this: a longer backoff would outlive
    # the gateway's task timeout and read as a provider failure.
    _MAX_GATEWAY_THROTTLE_WAIT_S = 10.0

    def __init__(self) -> None:
        self._policy = OpenRouterModelPolicy.from_settings(settings)
        self._budget_guard = OpenRouterBudgetGuard.from_settings(settings, self._policy)

        """Initialize the OpenRouter API client."""
        self._api_key = settings.openrouter_api_key
        # Free models can be queried without key occasionally, but key is highly recommended
        self._base_url = getattr(settings, "openrouter_base_url", "https://openrouter.ai/api/v1")
        # Preset roles ("deepseek-v3", "gemini-flash", "sarvam-m") override the
        # individual per-role settings. Without this the preset only changed
        # config's model_for_* properties, so the adapter kept calling the
        # stale individual defaults and a gemini-flash/sarvam-m selection never
        # reached generate()/_generate_fast().
        _preset_name = (getattr(settings, "openrouter_model_preset", "") or "").lower()
        _preset = settings.OPENROUTER_PRESETS.get(_preset_name, {})
        self._gen_model = _preset.get("generation") or settings.openrouter_generation_model
        self._gen_model_fallback = (
            _preset.get("fallback") or settings.openrouter_generation_model_fallback
        )
        self._cls_model = _preset.get("classification") or settings.openrouter_classify_model
        self._prompt_caching_enabled = bool(
            getattr(settings, "openrouter_prompt_caching_enabled", True)
        )
        self._timeout = getattr(settings, "llm_timeout", 60)
        self._max_retries = getattr(settings, "llm_max_retries", 3)
        self._rpm_limit = max(1, settings.openrouter_rpm_limit)

        # Use provider-specific circuit breaker
        config = CircuitBreakerConfig.from_provider(CircuitBreakerProvider.OPENROUTER.value)
        self._circuit = DefaultCircuitBreaker(config)
        from services.circuit_breaker import get_circuit_breaker_registry

        get_circuit_breaker_registry().register(
            CircuitBreakerProvider.OPENROUTER.value, self._circuit
        )

        # Rate limiting state -- shared across all instances AND, via Redis,
        # across processes/workers/replicas. See the class-level docstring
        # above. Lazily create the shared limiter once; every subsequent
        # instance reuses it instead of getting its own.
        if OpenRouterService._shared_rate_limiter is None:
            from app.security_utils import RedisBackedRateLimiter

            OpenRouterService._shared_rate_limiter = RedisBackedRateLimiter(
                redis_url=settings.redis_url,
                ttl=60.0,
                max_requests=self._rpm_limit,
                backoff_base=2.0,
                backoff_multiplier=2.0,
            )

        # Connection pooling: AsyncClient
        self._http_client: Optional[httpx.AsyncClient] = None
        self._http_client_loop: Optional[asyncio.AbstractEventLoop] = None
        self._http_client_lock = threading.Lock()

        logger.info(
            f"OpenRouter Service initialized: "
            f"gen_model={self._gen_model}, cls_model={self._cls_model}, "
            f"base_url={self._base_url}"
        )

    async def _get_http_client(self) -> httpx.AsyncClient:
        """Get or create the singleton HTTP client with connection pooling, loop-aware."""
        loop = asyncio.get_running_loop()
        with self._http_client_lock:
            if self._http_client is None or getattr(self, "_http_client_loop", None) is not loop:
                limits = httpx.Limits(
                    max_connections=getattr(settings, "http_max_connections", 100),
                    max_keepalive_connections=getattr(
                        settings, "http_max_keepalive_connections", 20
                    ),
                    keepalive_expiry=getattr(settings, "http_keepalive_expiry", 30.0),
                )
                headers = {
                    "Content-Type": "application/json",
                    "HTTP-Referer": getattr(
                        settings, "openrouter_http_referer", "https://askmukthiguru.com"
                    ),
                    "X-Title": getattr(settings, "openrouter_x_title", "AskMukthiGuru"),
                }
                if self._api_key:
                    headers["Authorization"] = f"Bearer {self._api_key}"
                self._http_client = httpx.AsyncClient(
                    base_url=self._base_url,
                    headers=headers,
                    timeout=self._timeout,
                    limits=limits,
                )
                self._http_client_loop = loop
            return self._http_client

    async def close(self) -> None:
        """Close the HTTP client and release resources."""
        with self._http_client_lock:
            if self._http_client is not None:
                try:
                    await self._http_client.aclose()
                except Exception:
                    pass
                self._http_client = None
                self._http_client_loop = None
                logger.info("OpenRouter HTTP client closed")

    @classmethod
    def _rate_limit_key(cls, model: Optional[str] = None) -> str:
        """Limiter key for ``model``. Per-model, so a 429 on one model (an upstream provider
        rate limit is the common case) backs off only that model. A single global key turned one
        DeepSeek 429 into 30-60 s of sleeping for the fast gate and the scorer too, which then
        timed out and abstained (live 2026-10-15)."""
        return f"{cls._RATE_LIMIT_KEY}:{model}" if model else cls._RATE_LIMIT_KEY

    async def _enforce_rate_limit(
        self, strict_gateway: bool = False, model: Optional[str] = None
    ) -> None:
        """Enforce RPM limits before querying OpenRouter API.

        Uses the CLASS-level shared RedisBackedRateLimiter (see class
        docstring) so the limit is enforced against real aggregate traffic
        across every process/worker/replica, not just this one instance.
        """
        limiter = OpenRouterService._shared_rate_limiter
        if limiter is None:
            # ``reset_shared_rate_limiter()`` (the test-isolation hook) and a
            # constructor failure both leave this None. The method's contract is
            # fail-open -- "a stuck rate limiter must never wedge a chat
            # request" -- so a missing limiter must not raise AttributeError out
            # of the chat path either.
            logger.debug("OpenRouter rate limiter not initialised — skipping limit check")
            return
        for _ in range(self._MAX_RATE_LIMIT_WAIT_ROUNDS):
            allowed, retry_after = await limiter.is_allowed_async(self._rate_limit_key(model))
            if allowed:
                return
            delay = max(0.0, retry_after)
            if strict_gateway and delay > self._MAX_GATEWAY_THROTTLE_WAIT_S:
                raise ProviderRateLimitedError(f"OpenRouter throttled; retry after {delay:.1f}s")
            logger.warning(f"OpenRouter rate limit hit — sleeping {delay:.1f}s")
            await asyncio.sleep(delay)
        # Fail-open, matching RedisBackedRateLimiter's own Redis-error
        # behavior: a stuck rate limiter must never wedge a chat request.
        logger.warning(
            "OpenRouter rate limiter still blocked after %d rounds — proceeding anyway",
            self._MAX_RATE_LIMIT_WAIT_ROUNDS,
        )

    @staticmethod
    def _rate_limit_backoff_s(exc: BaseException, attempt: int) -> float:
        """Seconds to wait before retrying a 429: Retry-After if sent, else 2**attempt, capped."""
        cap = float(getattr(settings, "openrouter_rate_limit_retry_max_wait_s", 8.0))
        headers = getattr(getattr(exc, "response", None), "headers", None) or {}
        header = headers.get("retry-after")
        try:
            wait = float(header) if header is not None else float(2**attempt)
        except (TypeError, ValueError):
            wait = float(2**attempt)
        return min(max(wait, 0.5), cap)

    async def _record_rate_limit_response(self, model: Optional[str] = None) -> None:
        """Adjust rate limiter after receiving a real 429 from OpenRouter.

        Records a failure on the shared limiter, which drives its built-in
        exponential backoff (backoff_base/backoff_multiplier) for subsequent
        _enforce_rate_limit calls -- across every process, since the limiter
        is Redis-backed.
        """
        limiter = OpenRouterService._shared_rate_limiter
        if limiter is None:
            logger.debug("OpenRouter rate limiter not initialised — 429 backoff not recorded")
            return
        await limiter.record_attempt_async(self._rate_limit_key(model), success=False)
        logger.warning("OpenRouter returned 429 — recorded failure for exponential backoff")

    @classmethod
    def reset_shared_rate_limiter(cls) -> None:
        """Reset the process-wide rate-limit state. Test-isolation hook:
        since the state is class-level (see class docstring), it otherwise
        accumulates across every instance and every test in one pytest run.
        """
        cls._shared_rate_limiter = None

    async def _graceful_degradation(self, messages: list[dict], operation: str = "fallback") -> str:
        """Return a graceful fallback response when OpenRouter is unavailable.

        Standalone/offline path ONLY — gateway callers pass
        strict_gateway=True and receive ProviderConnectionError instead, so
        the gateway circuit breaker can trip. This avoids 500 errors —
        instead the user gets a meaningful message.
        """
        logger.warning(f"Using graceful degradation for {operation}")
        # Check if the last message looks like a question
        last_msg = messages[-1]["content"] if messages else ""
        is_question = any(
            last_msg.lower().startswith(q)
            for q in ["what", "how", "who", "where", "why", "when", "can", "do", "is", "are"]
        )
        if is_question:
            return (
                "I'm currently experiencing a temporary connectivity issue with my knowledge base. "
                "Please try your question again in a few moments. "
                "I'll be happy to help you once I'm fully connected."
            )
        return (
            "I'm here and listening. However, I'm experiencing a temporary connection issue "
            "with my backend services. Please try again shortly."
        )

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        """Language-aware token estimate via shared compressor."""
        from rag.compressor import estimate_tokens

        return estimate_tokens(text)

    @staticmethod
    def _usage_cost(usage: Mapping[str, Any] | None) -> float | None:
        """Read the provider-reported cost; ``None`` means it was omitted."""
        if not isinstance(usage, Mapping) or "cost" not in usage:
            return None
        try:
            value = float(usage.get("cost") or 0.0)
        except (TypeError, ValueError):
            return None
        return value if value >= 0 else 0.0

    @staticmethod
    def _fallback_cost(
        tokens_in: int, tokens_out: int, model: str, cached_tokens: int = 0
    ) -> float:
        """Estimate cost only for configured models with known public rates.

        Includes prompt caching prefix discount (e.g. DeepSeek-V3 / DeepSeek-Chat:
        $0.14 regular input, $0.028 cached input — 80% discount).
        """
        if model not in _OPENROUTER_FALLBACK_RATES_PER_MILLION:
            _warn_unpriced_model_once(model)
        input_rate, output_rate = _OPENROUTER_FALLBACK_RATES_PER_MILLION.get(model, (0.0, 0.0))
        cached_rate = _OPENROUTER_CACHED_INPUT_RATES_PER_MILLION.get(model, input_rate * 0.2)
        uncached_in = max(0, int(tokens_in) - int(cached_tokens))
        cached_in = min(int(tokens_in), max(0, int(cached_tokens)))
        return max(
            0.0,
            (
                uncached_in * input_rate
                + cached_in * cached_rate
                + max(0, int(tokens_out)) * output_rate
            )
            / 1_000_000,
        )

    @staticmethod
    def _record_failed_call(
        *,
        operation: str,
        model: str,
        status: str,
        started: float,
        attempts: int,
        limiter_ms: float,
    ) -> None:
        """Turn trace only: a timed-out, cancelled or refused call still reaches the turn
        record (zero tokens, zero cost, so budget and CHAT_COST math are untouched)."""
        if not trace_active():
            return
        try:
            from services.cost_tracker import token_accumulator_var

            acc = token_accumulator_var.get()
            if acc is not None:
                acc.record_call(
                    prompt_id=operation,
                    model=model,
                    tokens_in=0,
                    tokens_out=0,
                    cost_usd=0.0,
                    duration_ms=(time.perf_counter() - started) * 1000,
                    attempts=attempts,
                    limiter_wait_ms=limiter_ms,
                    status=status,
                )
        except (ImportError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            return

    def _track_token_usage(
        self,
        *,
        tokens_in: int,
        tokens_out: int,
        model: str,
        operation: str = "generate",
        cached_tokens: int = 0,
        cache_write_tokens: int = 0,
        cost_usd: float | None = None,
        duration_ms: float | None = None,
        attempts: int | None = None,
        limiter_wait_ms: float | None = None,
    ) -> None:
        """Push provider cost or an explicit fallback estimate into accounting."""
        try:
            # guru_llm_tokens_total was declared but never incremented by any
            # provider, so per-query token and cost draw had no time series at
            # all — the reason §5 of the audit could not be answered. Count it
            # here, at the one place the provider's own usage numbers arrive.
            from app.metrics import LLM_TOKENS

            LLM_TOKENS.labels(model=model).inc(max(0, tokens_in) + max(0, tokens_out))

            from services.cost_tracker import token_accumulator_var

            acc = token_accumulator_var.get()
            estimated_cost = (
                self._fallback_cost(tokens_in, tokens_out, model, cached_tokens=cached_tokens)
                if cost_usd is None
                else 0.0
            )
            if acc is not None:
                acc.tokens_in += tokens_in
                acc.tokens_out += tokens_out
                if cost_usd is None:
                    acc.estimated_cost_usd += estimated_cost
                    if estimated_cost > 0:
                        logger.info(
                            "OpenRouter usage cost missing; using fallback estimate "
                            "model=%s estimate_usd=%.8f",
                            model,
                            estimated_cost,
                        )
                else:
                    acc.cost_usd += max(0.0, cost_usd)
                acc.provider = "openrouter"
                acc.record_call(
                    prompt_id=operation,
                    model=model,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cost_usd=cost_usd if cost_usd is not None else estimated_cost,
                    duration_ms=duration_ms,
                    attempts=attempts,
                    limiter_wait_ms=limiter_wait_ms,
                    status="ok" if duration_ms is not None else None,
                )
                acc.model = acc.primary_model() or model
            from app.runtime_metrics import (
                observe_openrouter_accounting,
                observe_provider_actual_cost,
            )

            fallback_cost_known = model in _OPENROUTER_FALLBACK_RATES_PER_MILLION
            observe_openrouter_accounting(
                model=model,
                operation=operation,
                cached_tokens=cached_tokens,
                cache_write_tokens=cache_write_tokens,
                estimated_cost_usd=estimated_cost,
                cost_known=cost_usd is not None,
                fallback_cost_known=fallback_cost_known,
            )
            if cost_usd is not None and cost_usd > 0:
                observe_provider_actual_cost("openrouter", cost_usd)
        except Exception as exc:
            logger.warning(f"Failed to record openrouter token usage: {exc}")

    @traced_llm_call("openrouter")
    async def _call_api(
        self,
        messages: list[dict],
        model: str,
        max_tokens: int = 2048,
        temperature: Optional[float] = 0.1,
        operation: str = "generate",
        fallback_model: Optional[str] = None,
        _is_fallback_attempt: bool = False,
        strict_gateway: bool = False,
        _rate_limit_attempt: int = 0,
        **kwargs,
    ) -> str:
        """Call OpenRouter API with circuit breaker, rate limit, retries, and token tracking.

        On a 429/connection-error, retries once against `fallback_model` (a
        different model — a different rate-limit bucket entirely — before
        falling back to graceful degradation). A 404 (model de-listed from
        OpenRouter) also fails over to `fallback_model`: retrying the same
        model id in place can never succeed. Falls back to graceful
        degradation when OpenRouter is unavailable for both.

        Raises ProviderRefusalError on an explicit refusal stop_reason
        (finish_reason refusal/content_filter or a message.refusal) — callers
        must fail closed, never serve it as text or retry it as transient.
        ``response_format`` in kwargs is forwarded to the payload (CA-3).

        The `_enforce_rate_limit`/`_record_rate_limit_response` windows are keyed
        per model (`_rate_limit_key`), so a 429 on one model backs off only that
        model. A fallback attempt is deliberately a different model, so it must
        not inherit the primary model's just-triggered "sleep until window
        resets" state. Each model gets its own `openrouter_rpm_limit` window, so
        the aggregate ceiling is that limit times the number of models in use.
        """
        self._policy.assert_model_allowed(model)
        max_tokens = min(max_tokens, self._policy.output_ceiling(operation))

        timing = _CallTiming()
        if not _is_fallback_attempt:
            _limiter_started = time.perf_counter()
            await self._enforce_rate_limit(strict_gateway=strict_gateway, model=model)
            timing.limiter_ms = (time.perf_counter() - _limiter_started) * 1000

        if not self._circuit.can_execute():
            if strict_gateway:
                raise CircuitOpenException(
                    provider="openrouter",
                    message="Circuit breaker OPEN in _call_api (gateway path)",
                )
            logger.warning(
                f"OpenRouter circuit breaker open — graceful degradation for {operation}"
            )
            return await self._graceful_degradation(messages, operation=operation)

        reservation = await self._budget_guard.reserve()

        # cache_control markup is only emitted when prompt caching is enabled;
        # disabling the switch must actually disable it, not just leave it
        # unused (Anthropic charges a cache-write premium on each marked block).
        is_anthropic = ("anthropic/" in model or "claude" in model) and self._prompt_caching_enabled

        payload_messages = []
        for msg in messages:
            if is_anthropic and msg.get("role") == "system" and msg.get("content"):
                content = msg["content"]
                if isinstance(content, str):
                    payload_messages.append(
                        {
                            "role": "system",
                            "content": [
                                {
                                    "type": "text",
                                    "text": content,
                                    "cache_control": {"type": "ephemeral"},
                                }
                            ],
                        }
                    )
                else:
                    payload_messages.append(msg)
            else:
                payload_messages.append(msg)

        provider_prefs = dict(self._policy.provider_preferences())
        if isinstance(provider_prefs.get("sort"), dict):
            provider_prefs["sort"] = provider_prefs["sort"].get("by") or "throughput"
        # Opt-in per-call pins (first-person gate calls; see scorer_provider_kwargs). Only
        # these fields may be set, so a pin cannot override data_collection or the order.
        _pins = kwargs.get("provider_overrides")
        if _pins:
            _bad = set(_pins) - _PROVIDER_PIN_FIELDS
            if _bad:
                raise ValueError(f"unsupported provider_overrides fields: {sorted(_bad)}")
            # Defence in depth (Settings validates the same at boot): a pin only tightens.
            if (
                _pins.get("allow_fallbacks") is True
                and provider_prefs.get("allow_fallbacks") is False
            ):
                raise ValueError("provider pin allow_fallbacks=true would loosen the global policy")
            _order = provider_prefs.get("order")
            if _order and not {str(x).lower() for x in _pins.get("only", _order)} <= {
                str(x).lower() for x in _order
            }:
                raise ValueError("provider pin 'only' is not a subset of the allowed providers")
            provider_prefs.update(_pins)

        payload = {
            "model": model,
            "messages": payload_messages,
            "max_tokens": max_tokens,
            "provider": provider_prefs,
        }
        reasoning_effort = kwargs.get("reasoning_effort")
        if reasoning_effort in ("low", "medium", "high"):
            payload["reasoning"] = {"effort": reasoning_effort}
        elif kwargs.get("reasoning"):
            payload["reasoning"] = kwargs["reasoning"]
        elif any(k in str(model).lower() for k in ("thinking", "r1", "-r1", "reasoner")):
            if max_tokens > 32:
                payload["reasoning"] = {"max_tokens": max(64, max_tokens // 4)}
        if temperature is not None:
            payload["temperature"] = temperature

        # Handle potential parameters passed in kwargs. response_format is
        # OpenRouter's schema-constrained output request ({"type": "json_object"}
        # or {"type": "json_schema", "json_schema": {...}}); the relevance
        # scorer (CA-3) needs it forwarded, and dropping it silently reverts a
        # constrained call to free text.
        for param in ["top_p", "frequency_penalty", "presence_penalty", "response_format"]:
            if param in kwargs:
                payload[param] = kwargs[param]

        # DeepSeek/Llama cache their prefix automatically -- no cache_control
        # markup exists for them (that's Anthropic/Gemini/Qwen-only syntax).
        # What they DO need is OpenRouter's sticky routing to land repeat
        # turns on the same upstream node; without a stable session_id,
        # OpenRouter's default same-request-hash correlation breaks every
        # turn because our system prompt embeds per-turn personalization, so
        # cached_tokens stays 0 forever. See CLAUDE.md.
        # MEASURED 2026-09-17: this matches OpenRouter's documented sticky-routing
        # mechanism and it still does NOT produce cache hits on this account.
        # Verified end to end -- session_id reaches the payload, is identical
        # across turns, and the system-prompt prefix is byte-stable (same sha256
        # of the first 400 chars every turn; the personalization blocks are
        # APPENDED after the persona, so they do not disturb the prefix). Three
        # same-session turns of an identical question still logged
        # cached_tokens=0 / cache_write_tokens=0 with no speedup
        # (28.1s / 44.7s / 24.6s vs a 29.6s / 29.0s baseline). The remaining
        # cause is upstream -- routing not landing on a warm node, or
        # deepseek-chat not echoing cache stats for this tier -- not anything
        # app code controls. Kept because it is correct per the docs and costs
        # nothing. Do NOT re-derive this: re-measure cached_tokens first.
        session_id = kwargs.get("session_id")
        if session_id:
            payload["session_id"] = session_id
        headers = {}
        if is_anthropic:
            headers["anthropic-beta"] = "prompt-caching-2024-07-31"
        headers["X-OpenRouter-Cache"] = "true"
        if kwargs.get("refresh_response_cache"):
            # A retry of a request whose reply was unusable: without this the cache returns
            # the same body (30 ms, zero usage). Clear also replaces the stored bad reply.
            headers["X-OpenRouter-Cache-Clear"] = "true"

        attempt_count = 0
        call_started = time.perf_counter()
        # What actually happened to the request, for budget settlement in `finally` below.
        request_sent = False
        response_arrived = False
        response_cost_usd: float | None = None

        async def _execute():
            nonlocal attempt_count, request_sent, response_arrived, response_cost_usd
            attempt_count += 1
            attempt_started = time.perf_counter()
            client = await self._get_http_client()
            request_sent = True
            timing.new_attempt()
            try:
                resp = await client.post(
                    "/chat/completions",
                    json=payload,
                    headers=headers or None,
                    extensions={"trace": timing.trace},
                )
            except httpx.ConnectError:
                # Never reached the provider: nothing can be billed, so refund in full.
                request_sent = False
                raise
            response_arrived = True
            timing.status = int(getattr(resp, "status_code", 0) or 0)
            try:
                _body = resp.json()
                _usage = _body.get("usage") if isinstance(_body, dict) else None
                if isinstance(_usage, dict):
                    response_cost_usd = self._usage_cost(_usage)
            except Exception:  # a non-JSON error body simply carries no cost
                response_cost_usd = None
            logger.info(
                "OPENROUTER_HTTP_TIMING operation=%s model=%s status_class=%s response_ms=%.1f",
                operation,
                model,
                f"{int(getattr(resp, 'status_code', 0)) // 100}xx",
                (time.perf_counter() - attempt_started) * 1000,
            )
            resp.raise_for_status()
            return resp.json()

        try:
            data = await call_with_full_jitter(
                _execute,
                max_retries=self._max_retries,
                base_delay_s=1.0,
                max_delay_s=8.0,
                is_retryable=_is_retryable_openrouter_error,
            )

            if not data or "choices" not in data or not data["choices"]:
                raise ValueError("Empty or invalid response from OpenRouter API")

            # CA-4: explicit refusal stop_reason. The model declined to produce
            # output (policy refusal or content filter) — there is no content
            # to serve, and serving None/"" as text would masquerade as a
            # judgement downstream. Raise so callers fail closed; the dedicated
            # except clause below keeps this off the circuit breaker.
            _choice0 = data["choices"][0] or {}
            _stop_reason = str(_choice0.get("finish_reason") or "")
            _message0 = _choice0.get("message") or {}
            _refusal_detail = _message0.get("refusal")
            if _stop_reason in ("refusal", "content_filter") or _refusal_detail:
                raise ProviderRefusalError(
                    f"OpenRouter refusal during {operation} (stop_reason={_stop_reason or 'unknown'})"
                    + (f": {str(_refusal_detail)[:120]}" if _refusal_detail else "")
                )

            self._circuit.record_success()

            content = data["choices"][0]["message"]["content"]

            # Track provider-reported usage. Token estimates remain a fallback
            # only when OpenRouter omits usage metadata.
            usage = data.get("usage", {})
            tokens_in = usage.get("prompt_tokens") or self._estimate_tokens(str(messages))
            tokens_out = usage.get("completion_tokens") or self._estimate_tokens(content)

            prompt_details = usage.get("prompt_tokens_details") or {}
            cached_tokens = (
                prompt_details.get("cached_tokens") or usage.get("cache_read_input_tokens") or 0
            )
            cache_write_tokens = (
                prompt_details.get("cache_write_tokens")
                or usage.get("cache_creation_input_tokens")
                or 0
            )
            if cached_tokens > 0 or cache_write_tokens > 0:
                logger.info(
                    "OpenRouter Cache Hit: cached_tokens=%s cache_write_tokens=%s "
                    "model=%s operation=%s",
                    cached_tokens,
                    cache_write_tokens,
                    model,
                    operation,
                )

            cost_usd = self._usage_cost(usage)
            self._track_token_usage(
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                model=model,
                operation=operation,
                cached_tokens=cached_tokens,
                cache_write_tokens=cache_write_tokens,
                cost_usd=cost_usd,
                **(
                    {
                        "duration_ms": (time.perf_counter() - call_started) * 1000,
                        "attempts": attempt_count,
                        "limiter_wait_ms": timing.limiter_ms,
                    }
                    if trace_active()
                    else {}
                ),
            )
            # Same values the OPENROUTER_CALL_TIMING log line below carries, but
            # as a queryable span (plus prompt/completion when LLM_TRACE_CONTENT
            # is on). See docs/architecture/llm-observability-design.md.
            _span = current_llm_span()
            set_llm_request(_span, model=model, operation=operation)
            record_llm_result(
                _span,
                completion=content,
                prompt=messages,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cached_tokens=cached_tokens,
                cost_usd=cost_usd,
                finish_reason=data.get("choices", [{}])[0].get("finish_reason"),
                response_model=data.get("model"),
            )
            await reservation.settle(cost_usd)
            logger.info(
                "OPENROUTER_CALL_TIMING operation=%s model=%s attempts=%d total_ms=%.1f "
                "prompt_tokens=%s completion_tokens=%s cached_tokens=%s cache_write_tokens=%s "
                "cost=%s finish_reason=%s %s",
                operation,
                model,
                attempt_count,
                (time.perf_counter() - call_started) * 1000,
                tokens_in,
                tokens_out,
                cached_tokens,
                cache_write_tokens,
                f"{cost_usd:.6f}" if cost_usd is not None else "none",
                str(data.get("choices", [{}])[0].get("finish_reason") or "unknown")[:32],
                timing.fields(attempt_count),
            )

            try:
                from app.metrics import observe_llm_latency

                observe_llm_latency(
                    model=model,
                    operation=operation,
                    seconds=max(0.0, time.perf_counter() - call_started),
                )
            except Exception as _e:
                logger.debug("[openrouter] suppressed metric observation error: %s", _e)

            return content

        except asyncio.CancelledError:
            # BaseException, not Exception -- skips the clause below. A caller
            # cancelling us (our own node timeout, not the provider) must
            # release a reserved half-open slot -- without counting a provider
            # failure, which would trip a CLOSED breaker -- or a few caller-side
            # timeouts during recovery wedge the breaker open forever with no
            # natural recovery (see test_cancelled_call_releases_half_open_reservation).
            self._circuit.release_reservation()
            self._record_failed_call(
                operation=operation,
                model=model,
                status="cancelled",
                started=call_started,
                attempts=attempt_count,
                limiter_ms=timing.limiter_ms,
            )
            # A cancelled call (caller's wait_for timeout) used to log nothing, which is how
            # slow verify/judge calls went missing from the timing logs.
            logger.info(
                "OPENROUTER_CALL_TIMING operation=%s model=%s total_ms=%.1f cancelled=True %s",
                operation,
                model,
                (time.perf_counter() - call_started) * 1000,
                timing.fields(attempt_count),
            )
            raise
        except ProviderRefusalError as refusal_exc:
            # CA-4: deterministic refusal, not provider illness. Retrying
            # cannot help, so never record a circuit failure; just free a
            # reserved half-open slot and let the caller fail closed. The
            # trace still records the error for observability.
            # Settle the budget with the provider-reported cost so the
            # reservation does not remain outstanding after a refusal.
            # Review 2026-10-14: settle in try, release in finally — a
            # settlement failure must neither leak the slot nor replace the
            # refusal being propagated.
            try:
                _refusal_usage = locals().get("data") or {}
                _refusal_usage = (
                    _refusal_usage.get("usage") if isinstance(_refusal_usage, dict) else {}
                )
                await reservation.settle(self._usage_cost(_refusal_usage or {}))
            except Exception as settle_exc:
                logger.warning(
                    "Refusal budget settlement failed; releasing reservation anyway: %s",
                    settle_exc,
                )
            finally:
                self._circuit.release_reservation()
            record_llm_error(current_llm_span(), refusal_exc)
            self._record_failed_call(
                operation=operation,
                model=model,
                status="refusal",
                started=call_started,
                attempts=attempt_count,
                limiter_ms=timing.limiter_ms,
            )
            logger.info(
                "OPENROUTER_CALL_TIMING operation=%s model=%s total_ms=%.1f refusal=True %s",
                operation,
                model,
                (time.perf_counter() - call_started) * 1000,
                timing.fields(attempt_count),
            )
            raise
        except Exception as exc:
            record_llm_error(current_llm_span(), exc)
            self._record_failed_call(
                operation=operation,
                model=model,
                status="timeout"
                if isinstance(exc, (httpx.TimeoutException, TimeoutError))
                else "error",
                started=locals().get("call_started", time.perf_counter()),
                attempts=locals().get("attempt_count", 0),
                limiter_ms=timing.limiter_ms,
            )
            logger.warning(
                "OPENROUTER_CALL_ERROR_TIMING operation=%s model=%s attempts=%d elapsed_ms=%.1f "
                "error_type=%s %s",
                operation,
                model,
                locals().get("attempt_count", 0),
                (time.perf_counter() - locals().get("call_started", time.perf_counter())) * 1000,
                type(exc).__name__,
                timing.fields(locals().get("attempt_count", 0)),
            )
            # Do NOT count 429 (rate limit) as a circuit breaker failure.
            # 429 is a transient quota signal — the service is up but throttling.
            # Only count service errors (5xx) and non-HTTP failures.
            is_auth_error = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (
                401,
                402,
                403,
            )
            if is_auth_error:
                # B4: a 401/403 is a key/config error, not provider illness —
                # neutral (neither success nor failure), like a refusal. Free
                # any half-open slot without marking the provider down.
                self._circuit.release_reservation()
                logger.error(
                    f"OpenRouter auth error ({exc.response.status_code}) during {operation} (model={model}) — graceful degradation"
                )
                if strict_gateway:
                    raise ProviderAuthError(
                        f"OpenRouter auth error ({exc.response.status_code}) during {operation}"
                    ) from exc
                return await self._graceful_degradation(messages, operation=operation)

            is_rate_limit = (
                isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429
            )
            is_server_error = (
                isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
            )
            # 404 from OpenRouter means the model id is gone (de-listed) —
            # retrying it in place (excluded from tenacity above) can never
            # succeed, but the fallback model id is a different model and is
            # worth one attempt before degrading.
            is_model_not_found = (
                isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404
            )
            is_connection_error = isinstance(
                exc,
                (
                    httpx.RemoteProtocolError,
                    httpx.ConnectError,
                    httpx.TimeoutException,
                    TimeoutError,
                    asyncio.TimeoutError,
                ),
            )
            is_malformed_payload = isinstance(exc, (ValueError, json.JSONDecodeError))
            if (
                is_rate_limit
                or is_server_error
                or is_model_not_found
                or is_connection_error
                or is_malformed_payload
            ):
                has_fallback = bool(fallback_model and not _is_fallback_attempt)
                if is_rate_limit:
                    await self._record_rate_limit_response(model)
                elif is_server_error or is_connection_error or is_malformed_payload:
                    # B4: only transport errors, 5xx, and empty/invalid
                    # payloads count as provider illness. 429 (quota) and 404
                    # (de-listed model id) are neutral — never trip the
                    # breaker for a signal a retry cannot fix by waiting.
                    if not has_fallback:
                        self._circuit.record_failure()
                else:
                    # Neutral: free any half-open slot without judging the
                    # provider (same treatment as the refusal path above).
                    self._circuit.release_reservation()
                if is_rate_limit:
                    reason = "rate limited (429)"
                elif is_model_not_found:
                    reason = "model not found (404)"
                else:
                    reason = type(exc).__name__
                if has_fallback:
                    logger.warning(
                        f"OpenRouter {reason} during {operation} — retrying against "
                        f"fallback model {fallback_model} (same provider, separate rate-limit bucket)"
                    )
                    return await self._call_api(
                        messages,
                        fallback_model,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        operation=operation,
                        _is_fallback_attempt=True,
                        strict_gateway=strict_gateway,
                        **kwargs,
                    )
                if strict_gateway and is_rate_limit:
                    # Throttled, not down: free any half-open slot without a failure,
                    # and never hand the gateway canned text as if it were an answer.
                    self._circuit.release_reservation()
                    raise ProviderRateLimitedError(f"OpenRouter 429 during {operation}") from exc
                if strict_gateway and (is_server_error or is_connection_error):
                    # Gateway path: raise so the gateway breaker trips instead
                    # of mistaking canned graceful text for a success.
                    raise ProviderConnectionError(
                        f"OpenRouter {reason} during {operation}"
                    ) from exc
                if strict_gateway and is_model_not_found:
                    # Gateway path, model de-listed: fail loud, not canned.
                    # A 404 is a config error (wrong model id), not an outage
                    # — serving graceful-degradation text as the answer would
                    # hide it until someone reads the logs.
                    raise ProviderConnectionError(
                        f"OpenRouter {reason} during {operation} (model={model})"
                    ) from exc
                if is_rate_limit and _rate_limit_attempt < int(
                    getattr(settings, "openrouter_rate_limit_retries", 2)
                ):
                    # L-LLM-429-RETRY-1: a 429 used to degrade at once. Wait (honouring
                    # Retry-After, capped) and retry the same model before giving up.
                    wait = self._rate_limit_backoff_s(exc, _rate_limit_attempt)
                    logger.warning(
                        "OpenRouter 429 during %s — retry %d after %.1fs",
                        operation,
                        _rate_limit_attempt + 1,
                        wait,
                    )
                    await asyncio.sleep(wait)
                    return await self._call_api(
                        messages,
                        model,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        operation=operation,
                        fallback_model=fallback_model,
                        _is_fallback_attempt=_is_fallback_attempt,
                        strict_gateway=strict_gateway,
                        _rate_limit_attempt=_rate_limit_attempt + 1,
                        **kwargs,
                    )
                logger.warning(f"OpenRouter {reason} during {operation} — graceful degradation")
                return await self._graceful_degradation(messages, operation=operation)

            # B4: the catch-all only fires for unclassified errors. A refusal
            # never reaches here (dedicated clause above); anything else is
            # judged by the same taxonomy — transport/5xx/empty is failure,
            # everything else (e.g. other 4xx client errors) is neutral.
            _status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            _is_failure = (
                isinstance(
                    exc,
                    (
                        httpx.RemoteProtocolError,
                        httpx.ConnectError,
                        httpx.TimeoutException,
                        TimeoutError,
                        asyncio.TimeoutError,
                    ),
                )
                or isinstance(exc, (ValueError, json.JSONDecodeError))
                or (_status is not None and _status >= 500)
            )
            if _is_failure:
                self._circuit.record_failure()
            else:
                self._circuit.release_reservation()
            logger.error(f"OpenRouter call failed during {operation} (model={model}): {exc}")
            raise
        finally:
            # Success settled above; every other exit (cancel, timeout, HTTP error, refusal)
            # lands here. A settlement failure must never replace the exception in flight.
            try:
                await reservation.finalize(
                    request_sent=request_sent,
                    response_arrived=response_arrived,
                    response_cost_usd=response_cost_usd,
                )
            except Exception as _settle_exc:
                logger.warning("Budget finalize failed; reservation kept: %s", _settle_exc)

    # -----------------------------------------------------------------------
    # Public Generation Methods
    # -----------------------------------------------------------------------

    async def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        context: str = "",
        **kwargs,
    ) -> str:
        """Core generation method using the main generation model."""
        messages = [{"role": "system", "content": system_prompt}]
        if context:
            full_prompt = f"Context:\n{context}\n\nQuestion: {user_prompt}"
        else:
            full_prompt = user_prompt
        messages.append({"role": "user", "content": full_prompt})

        temperature = kwargs.pop("temperature", 0.1)
        max_tokens = kwargs.pop("max_tokens", 8192)
        model = kwargs.pop("model", self._gen_model)
        operation = kwargs.pop("operation", "generate")
        # CA-1: temperature=None omits the key from the payload (see _call_api).
        # Only auto-fallback when using the default generation model — an
        # explicit model= override means the caller already picked deliberately.
        fallback_model = kwargs.pop(
            "fallback_model", self._gen_model_fallback if model == self._gen_model else None
        )

        return await self._call_api(
            messages=messages,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            operation=operation,
            fallback_model=fallback_model,
            **kwargs,
        )

    async def generate_fast(
        self,
        system_prompt: str,
        user_prompt: str,
        context: str = "",
        **kwargs,
    ) -> str:
        """Fast generation using the fast/classification model (e.g. llama-3.1-8b)."""
        if context:
            user_prompt = f"Context:\n{context}\n\n{user_prompt}"
        return await self._generate_fast(system_prompt, user_prompt, **kwargs)

    async def _generate_fast(
        self,
        system_prompt: str,
        user_prompt: str,
        **kwargs,
    ) -> str:
        """Fast classification/grading using the fast model."""
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})

        temperature = kwargs.pop("temperature", 0.0)
        max_tokens = kwargs.pop("max_tokens", 2048)
        model = kwargs.pop("model", self._cls_model)
        operation = kwargs.pop("operation", "classification")

        return await self._call_api(
            messages=messages,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            operation=operation,
            **kwargs,
        )

    async def generate_raw(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str,
        **kwargs,
    ) -> str:
        """Raw generation without graceful degradation — exceptions propagate.

        Intended for callers (e.g., translation providers) that need failures
        to bubble up for fallback logic, unlike `_generate_fast`/`translate_text`
        which swallow errors.
        """
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})

        temperature = kwargs.pop("temperature", 0.0)
        max_tokens = kwargs.pop("max_tokens", 2048)

        return await self._call_api(
            messages=messages,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            operation="raw_generation",
            **kwargs,
        )

    async def generate_stream(
        self,
        system_prompt: str,
        user_prompt: str,
        context: str = "",
        **kwargs,
    ) -> AsyncIterator[str]:
        """Streaming generation using the main OpenRouter model."""
        model = kwargs.get("model", self._gen_model)
        await self._enforce_rate_limit(model=model)

        self._policy.assert_model_allowed(model)
        operation = kwargs.get("operation", "generate")

        is_anthropic = ("anthropic/" in model or "claude" in model) and self._prompt_caching_enabled

        if is_anthropic and system_prompt:
            messages = [
                {
                    "role": "system",
                    "content": [
                        {
                            "type": "text",
                            "text": system_prompt,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                }
            ]
        else:
            messages = [{"role": "system", "content": system_prompt}]

        if context:
            full_prompt = f"Context:\n{context}\n\nQuestion: {user_prompt}"
        else:
            full_prompt = user_prompt
        messages.append({"role": "user", "content": full_prompt})

        max_tokens = min(
            kwargs.get("max_tokens") or kwargs.get("num_predict") or 8192,
            self._policy.output_ceiling(operation),
        )
        temperature = kwargs.get("temperature", 0.1)

        provider_prefs = dict(self._policy.provider_preferences())
        if isinstance(provider_prefs.get("sort"), dict):
            provider_prefs["sort"] = provider_prefs["sort"].get("by") or "throughput"

        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "provider": provider_prefs,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        # CA-1 review: None omits the key everywhere temperature is legal.
        if temperature is not None:
            payload["temperature"] = temperature
        session_id = kwargs.get("session_id")
        if session_id:
            payload["session_id"] = session_id

        if not self._circuit.can_execute():
            raise CircuitOpenException(
                provider="openrouter",
                message="Circuit breaker OPEN in generate_stream",
            )

        reservation = await self._budget_guard.reserve()
        last_error = None
        stream_usage: dict | None = None
        stream_started = time.perf_counter()
        # GenAI span for the streaming call path — mirrors _call_api's shape
        # (gen_ai.system/request.model/usage.*) but opened manually since the
        # decorator can't wrap an async generator across many yields. See
        # docs/architecture/llm-observability-design.md.
        stream_request_sent = False
        try:
            with llm_span("openrouter") as _span:
                set_llm_request(_span, model=model, operation=operation)
                for attempt in range(self._max_retries):
                    attempt_started = time.perf_counter()
                    try:
                        client = await self._get_http_client()
                        buffer = ""
                        yielded_any = False
                        headers_ready_ms = None
                        first_event_ms = None
                        first_token_ms = None
                        finish_reason = "unknown"

                        headers = {}
                        if is_anthropic:
                            headers["anthropic-beta"] = "prompt-caching-2024-07-31"

                        stream_request_sent = True
                        async with client.stream(
                            "POST",
                            "/chat/completions",
                            json=payload,
                            headers=headers or None,
                        ) as resp:
                            headers_ready_ms = (time.perf_counter() - attempt_started) * 1000
                            resp.raise_for_status()

                            async for line in resp.aiter_lines():
                                if first_event_ms is None:
                                    first_event_ms = (time.perf_counter() - attempt_started) * 1000
                                if not line.startswith("data: "):
                                    continue
                                data_str = line[6:]
                                if data_str.strip() == "[DONE]":
                                    break
                                try:
                                    data = json.loads(data_str)
                                except json.JSONDecodeError:
                                    continue
                                usage = data.get("usage")
                                if isinstance(usage, dict):
                                    stream_usage = usage
                                choice = data.get("choices", [{}])[0] or {}
                                finish_reason = str(choice.get("finish_reason") or finish_reason)[
                                    :32
                                ]
                                delta_msg = choice.get("delta", {})
                                delta = delta_msg.get("content") or ""
                                if delta:
                                    if first_token_ms is None:
                                        first_token_ms = (
                                            time.perf_counter() - attempt_started
                                        ) * 1000
                                    # Incremental yield (Slice A1): restores SSE TTFB.
                                    # Buffer-all broke streaming (TTFB = full latency).
                                    # Double-emit guard below: once any chunk is
                                    # yielded, retry is disabled — a retry after
                                    # partial yield would duplicate tokens.
                                    # Refusal with zero prior deltas (tested CA-4
                                    # case) still raises with nothing emitted.
                                    # A mid-stream refusal after partial deltas
                                    # raises ProviderRefusalError after partial
                                    # emit; callers treat refusal as terminal.
                                    buffer += delta
                                    yielded_any = True
                                    yield delta

                        # Stream refusal: same semantics as the non-stream path.
                        # Check before record_success so the circuit is not marked
                        # healthy on a refusal. Settlement errors are swallowed
                        # (logged) and the reservation releases in finally, so a
                        # budget failure can never replace the refusal or leak
                        # the slot (review 2026-10-14).
                        if finish_reason in ("refusal", "content_filter"):
                            try:
                                await reservation.settle(self._usage_cost(stream_usage or {}))
                            except Exception as settle_exc:
                                logger.warning(
                                    "Stream refusal budget settlement failed; "
                                    "releasing reservation anyway: %s",
                                    settle_exc,
                                )
                            finally:
                                self._circuit.release_reservation()
                            raise ProviderRefusalError(
                                f"Stream refused by provider: finish_reason={finish_reason!r}"
                            )

                        self._circuit.record_success()
                        usage = stream_usage or {}
                        prompt_tokens = usage.get("prompt_tokens") or self._estimate_tokens(
                            str(messages)
                        )
                        completion_tokens = usage.get("completion_tokens") or self._estimate_tokens(
                            buffer
                        )
                        prompt_details = usage.get("prompt_tokens_details") or {}
                        cached_tokens = (
                            prompt_details.get("cached_tokens")
                            or usage.get("cache_read_input_tokens")
                            or 0
                        )
                        cache_write_tokens = (
                            prompt_details.get("cache_write_tokens")
                            or usage.get("cache_creation_input_tokens")
                            or 0
                        )
                        cost_usd = self._usage_cost(usage) if stream_usage is not None else None
                        cost_for_span = (
                            cost_usd
                            if cost_usd is not None
                            else self._fallback_cost(prompt_tokens, completion_tokens, model)
                        )
                        self._track_token_usage(
                            tokens_in=prompt_tokens,
                            tokens_out=completion_tokens,
                            model=model,
                            operation=operation,
                            cached_tokens=cached_tokens,
                            cache_write_tokens=cache_write_tokens,
                            cost_usd=cost_usd,
                        )
                        await reservation.settle(cost_usd)
                        record_llm_result(
                            _span,
                            completion=buffer,
                            prompt=messages,
                            tokens_in=prompt_tokens,
                            tokens_out=completion_tokens,
                            cached_tokens=cached_tokens,
                            cost_usd=cost_for_span,
                            finish_reason=finish_reason,
                            response_model=model,
                        )
                        logger.info(
                            "OPENROUTER_STREAM_TIMING operation=%s model=%s attempt=%d status_class=%s "
                            "headers_ms=%.1f first_event_ms=%s ttft_ms=%s total_ms=%.1f "
                            "prompt_tokens=%s completion_tokens=%s cached_tokens=%s "
                            "cost=%s finish_reason=%s",
                            operation,
                            model,
                            attempt + 1,
                            f"{int(getattr(resp, 'status_code', 0)) // 100}xx",
                            headers_ready_ms or 0.0,
                            f"{first_event_ms:.1f}" if first_event_ms is not None else "none",
                            f"{first_token_ms:.1f}" if first_token_ms is not None else "none",
                            (time.perf_counter() - stream_started) * 1000,
                            prompt_tokens,
                            completion_tokens,
                            cached_tokens,
                            f"{cost_usd:.6f}" if cost_usd is not None else "none",
                            finish_reason,
                        )
                        # Streamed incrementally above; nothing left to emit.
                        # (Buffer retained for usage/span accounting only.)
                        return

                    except asyncio.CancelledError:
                        # See _call_api's identical clause: a caller-cancelled
                        # (our own timeout) call must still release a reserved
                        # half-open slot.
                        self._circuit.release_reservation()
                        raise
                    except ProviderRefusalError:
                        # CA-4, stream leg: deterministic refusal, not provider
                        # illness. The finish_reason branch above already settled
                        # the budget and released the reservation, so re-raise
                        # bare: never record a circuit failure, never retry.
                        raise
                    except Exception as e:
                        # No retry after partial yield: a retry would re-emit
                        # from the start and duplicate tokens already sent.
                        if yielded_any:
                            raise
                        logger.warning(
                            "OPENROUTER_STREAM_ERROR_TIMING operation=%s model=%s attempt=%d elapsed_ms=%.1f "
                            "error_type=%s",
                            operation,
                            model,
                            attempt + 1,
                            (time.perf_counter() - attempt_started) * 1000,
                            type(e).__name__,
                        )
                        last_error = e
                        is_rate_limit = (
                            isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 429
                        )
                        if is_rate_limit:
                            await self._record_rate_limit_response(model)
                            wait = min(2**attempt, 8)
                            logger.warning(
                                f"OpenRouter streaming 429 — retry {attempt + 1}/{self._max_retries} after {wait}s"
                            )
                            await asyncio.sleep(wait)
                        else:
                            # B4: same taxonomy as _call_api — only transport
                            # errors and 5xx count as provider illness; other
                            # 4xx (auth, de-listed model) are neutral.
                            _stream_status = (
                                e.response.status_code
                                if isinstance(e, httpx.HTTPStatusError)
                                else None
                            )
                            if isinstance(
                                e,
                                (
                                    httpx.RemoteProtocolError,
                                    httpx.ConnectError,
                                    httpx.TimeoutException,
                                    TimeoutError,
                                    asyncio.TimeoutError,
                                ),
                            ) or (_stream_status is not None and _stream_status >= 500):
                                self._circuit.record_failure()
                            else:
                                self._circuit.release_reservation()
                            logger.error(f"OpenRouter streaming failed: {e}")
                            record_llm_error(_span, e)
                            raise

                if not self._circuit.can_execute():
                    raise CircuitOpenException(
                        provider="openrouter",
                        message="Circuit breaker OPEN in generate_stream",
                    )
                logger.error(
                    f"OpenRouter streaming exhausted {self._max_retries} retries: {last_error}"
                )
                final_error = last_error or Exception("Streaming failed after all retries")
                record_llm_error(_span, final_error)
                raise final_error
        finally:
            # Same rule as _call_api: success settled in the body; a consumer that stops
            # reading, a cancel or an error lands here and must not keep a full reservation.
            try:
                await reservation.finalize(
                    request_sent=stream_request_sent,
                    response_arrived=bool(stream_usage),
                    response_cost_usd=self._usage_cost(stream_usage) if stream_usage else None,
                )
            except Exception as _settle_exc:
                logger.warning("Stream budget finalize failed; reservation kept: %s", _settle_exc)

    async def _stream_completion(
        self,
        messages: list[dict],
        model: str = None,
        **kwargs,
    ):
        """Low-level streaming helper: yields token strings from OpenRouter.

        Falls back to non-streaming on connection errors so callers never
        see a broken generator. Returns an async generator of token strings.
        """
        model = model or self._gen_model
        self._policy.assert_model_allowed(model)
        operation = kwargs.get("operation", "stream_completion")
        max_tokens = min(kwargs.get("max_tokens", 2048), self._policy.output_ceiling(operation))
        temperature = kwargs.get("temperature", 0.1)

        provider_prefs = dict(self._policy.provider_preferences())
        if isinstance(provider_prefs.get("sort"), dict):
            provider_prefs["sort"] = provider_prefs["sort"].get("by") or "throughput"

        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "provider": provider_prefs,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        # CA-1 review: None omits the key everywhere temperature is legal.
        if temperature is not None:
            payload["temperature"] = temperature
        session_id = kwargs.get("session_id")
        if session_id:
            payload["session_id"] = session_id

        is_anthropic = ("anthropic/" in model or "claude" in model) and self._prompt_caching_enabled
        headers = {}
        if is_anthropic:
            headers["anthropic-beta"] = "prompt-caching-2024-07-31"
        headers["X-OpenRouter-Cache"] = "true"

        if not self._circuit.can_execute():
            # Circuit open means "stop contacting OpenRouter" — a fallback that
            # itself calls client.post() defeats the circuit breaker by hitting
            # the network anyway on every request while it's supposed to be open.
            logger.warning(f"OpenRouter circuit open — graceful degradation for {operation}")
            yield await self._graceful_degradation(messages, operation=operation)
            return

        emitted_any = False
        try:
            client = await self._get_http_client()
            async with client.stream(
                "POST", "/chat/completions", json=payload, headers=headers or None
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data_str = line[6:]
                    if data_str.strip() == "[DONE]":
                        break
                    try:
                        data = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choice = data.get("choices", [{}])[0] or {}
                    delta = (choice.get("delta") or {}).get("content") or ""
                    if delta:
                        emitted_any = True
                        yield delta
            self._circuit.record_success()
        except asyncio.CancelledError:
            # See _call_api's identical clause: a caller-cancelled (our own
            # timeout) call must still release a reserved half-open slot.
            self._circuit.release_reservation()
            raise
        except (TimeoutError, httpx.HTTPError) as exc:
            self._circuit.record_failure()
            if emitted_any:
                # Partial content already reached the caller — a non-streaming
                # replay here would duplicate it (caller sees partial + full
                # answer concatenated). Propagate the failure instead.
                logger.error(f"Streaming failed for {operation} after partial output: {exc}")
                raise
            logger.warning(
                f"Streaming failed for {operation}, falling back to non-streaming: {exc}"
            )
            try:
                non_stream_payload = {
                    k: v for k, v in payload.items() if k not in ("stream", "stream_options")
                }
                client = await self._get_http_client()
                resp = await client.post(
                    "/chat/completions", json=non_stream_payload, headers=headers or None
                )
                resp.raise_for_status()
                data = resp.json()
                content = data["choices"][0]["message"]["content"]
                yield content
            except Exception as fallback_exc:
                logger.error(f"Non-streaming fallback also failed for {operation}: {fallback_exc}")
                yield await self._graceful_degradation(messages, operation=operation)

    # -----------------------------------------------------------------------
    # Classification / RAG Operations
    # -----------------------------------------------------------------------

    async def classify_intent(self, message: str, **kwargs) -> str:
        """Classify intent of the message."""
        kwargs.setdefault("max_tokens", 256)
        result = await self._generate_fast(INTENT_CLASSIFICATION_PROMPT, message, **kwargs)
        result_upper = result.upper().strip()

        if not result_upper:
            return "QUERY"

        for candidate in [
            "DISTRESS",
            "SAFETY_VIOLATION",
            "ADVERSARIAL",
            "MEDITATION",
            "FACTUAL",
            "RELATIONAL",
            "FOLLOW_UP",
            "QUERY",
            "CASUAL",
            "COMPARATIVE",
        ]:
            if candidate in result_upper:
                return candidate
        return "QUERY"

    async def classify_complexity(self, text: str) -> str:
        """Classify question complexity."""
        result = await self._generate_fast(IS_COMPLEX_QUERY_PROMPT, text)
        return "complex" if "complex" in result.lower() else "simple"

    async def classify_intent_and_complexity(self, message: str, **kwargs) -> dict:
        """Classify both intent and complexity in a single call."""
        prompt = (
            "Classify the following user message.\n\n"
            "1. INTENT: Choose exactly one from: DISTRESS, SAFETY_VIOLATION, ADVERSARIAL, "
            "MEDITATION, FACTUAL, RELATIONAL, FOLLOW_UP, CASUAL, COMPARATIVE.\n"
            "2. COMPLEXITY: Is this question 'simple' (single fact) or 'complex' (multi-hop/comparative)?\n\n"
            f"Message: {message}\n\n"
            "Reply in EXACTLY this format (no other text):\n"
            "INTENT: <intent>\nCOMPLEXITY: <simple|complex>"
        )
        kwargs.setdefault("max_tokens", 64)
        result = await self._generate_fast("", prompt, **kwargs)

        result_upper = result.upper().strip()
        lines = result_upper.splitlines()

        intent = "FACTUAL"
        complexity = "complex"

        for line in lines:
            line = line.strip()
            if line.startswith("INTENT:"):
                val = line.split(":", 1)[-1].strip()
                for candidate in [
                    "DISTRESS",
                    "SAFETY_VIOLATION",
                    "ADVERSARIAL",
                    "MEDITATION",
                    "FACTUAL",
                    "RELATIONAL",
                    "FOLLOW_UP",
                    "COMPARATIVE",
                    "CASUAL",
                    "QUERY",
                ]:
                    if candidate in val:
                        intent = candidate
                        break
            elif line.startswith("COMPLEXITY:"):
                val = line.split(":", 1)[-1].strip()
                complexity = "simple" if "SIMPLE" in val else "complex"

        if intent == "QUERY":
            intent = "FACTUAL"

        return {"intent": intent, "complexity": complexity}

    async def classify_distress_structured(self, message: str) -> dict:
        """Assess emotional distress from a message, returning structured data."""
        # OpenRouter free Llama might not support Instructor JSON mode cleanly.
        # Fall back directly to robust JSON prompt formatting.
        prompt = (
            f"Analyze the following message for emotional distress or a cry for help. "
            f"Return ONLY a valid JSON object with fields: is_distress (bool), confidence (float 0-1), reason (string).\n\n"
            f"Message: {message}"
        )
        try:
            resp = await self._generate_fast(
                system_prompt="You are a psychological safety assessor. Return ONLY a valid JSON object with fields: is_distress (bool), confidence (float 0-1), reason (string). No reasoning, no think tags, no extra text.",
                user_prompt=prompt,
                timeout=10.0,
                max_retries=1,
            )
            # Clean up the response in case model returns markdown code block
            if not resp:
                raise ValueError("_generate_fast returned None or empty string")
            resp_clean = resp.strip()
            if resp_clean.startswith("```"):
                # strip markdown blocks if any
                resp_clean = re.sub(
                    r"^```(?:json)?\n(.*?)\n```$", r"\1", resp_clean, flags=re.DOTALL
                ).strip()

            first_brace = resp_clean.find("{")
            last_brace = resp_clean.rfind("}")
            if first_brace != -1 and last_brace != -1:
                resp_clean = resp_clean[first_brace : last_brace + 1]

            data = json.loads(resp_clean)
            return {
                "is_distress": bool(data.get("is_distress", False)),
                "confidence": float(data.get("confidence", 0.5)),
                "reason": str(data.get("reason", "Parsed successfully")),
            }
        except Exception as e:
            # A provider failure is not evidence of distress. Falling back to
            # classify_intent here can turn an unrelated question into a safety
            # redirect when the intent classifier is itself degraded. Deterministic
            # lexical checks (and the optional embedding detector) remain the
            # authoritative safety signals in SereneMindEngine.
            logger.warning(
                "OpenRouter distress JSON classification unavailable: %s; "
                "returning indeterminate non-distress result",
                e,
            )
            return {
                "is_distress": False,
                "confidence": 0.0,
                "reason": "Distress provider unavailable; deterministic safety checks remain authoritative",
                # Honest signal: this is "could not check", not "checked and fine". The engine
                # tags the turn and the bridge adds the support line (2026-10-31 review).
                "indeterminate": True,
            }

    async def batch_grade_relevance(self, query: str, documents: list[str], **kwargs) -> list[dict]:
        """CRAG: Grade documents batch-wise in one call.

        Verdicts are parsed by ``services.llm_verdict`` (strict tokens or JSON
        fields). An unparseable reply keeps the top document — the documented
        contract — but is marked ``indeterminate`` so a caller can tell a real
        grade from a grader failure.
        """
        if not documents:
            return []

        numbered_docs = "\n\n".join(
            f"Document {i + 1}:\n{doc[:1500]}" for i, doc in enumerate(documents)
        )

        prompt = f"Question: {query}\n\n{numbered_docs}"
        result = await self._generate_fast(BATCH_GRADE_PROMPT, prompt, **kwargs)
        from services.llm_verdict import grade_documents

        return grade_documents(result, len(documents))

    async def check_faithfulness(self, answer: str, context: str, **kwargs) -> bool:
        """Self-RAG: Check if answer is faithful to the context.

        Uses the typed parser: "not faithful" / "unfaithful" are negations, not
        a substring hit. An unparseable verdict is not faithfulness.
        """
        from services.llm_verdict import parse_faithfulness

        prompt = f"Context:\n{context}\n\nAnswer:\n{answer}"
        result = await self._generate_fast(FAITHFULNESS_CHECK_PROMPT, prompt, **kwargs)
        return parse_faithfulness(result) is True

    async def extract_hints(self, query: str, documents: list[str]) -> list[str]:
        """Stimulus RAG: Extract evidence hints."""
        combined_docs = "\n---\n".join(documents)
        system = HINT_EXTRACTION_PROMPT
        prompt = f"Question: {query}\n\nDocuments:\n{combined_docs}"

        result = await self.generate(system, prompt)

        hints = []
        for line in result.split("\n"):
            line = line.strip()
            if line.startswith("- ") or line.startswith("• "):
                hints.append(line[2:].strip())
            elif line and not line.startswith("#"):
                hints.append(line)

        return hints[:5]

    async def rewrite_query(
        self,
        original_query: str,
        reasons: list[str] = None,
        grading_reasons: list[str] = None,
        **kwargs,
    ) -> str:
        """CRAG: Rewrite query for retry."""
        prompt = f"Original query: {original_query}"
        actual_reasons = reasons or grading_reasons
        if actual_reasons:
            reasons_text = "\n".join([f"- {r}" for r in actual_reasons if r])
            prompt += f"\n\nReasons for previous retrieval failure:\n{reasons_text}\n\nInstructions: Use these reasons to understand what was missing."

        if getattr(settings, "rag_rewrite_query_fast_model", False):
            return await self._generate_fast(QUERY_REWRITE_PROMPT, prompt, **kwargs)
        return await self.generate(QUERY_REWRITE_PROMPT, prompt, **kwargs)

    async def verify_claims(self, answer: str, context: str) -> dict:
        """CoVe: Generate verification questions and check."""
        prompt = f"Answer:\n{answer}\n\nContext:\n{context}"
        result = await self.generate(VERIFICATION_PROMPT, prompt)

        lines = result.upper().strip().splitlines()
        verdict_line = ""
        for line in reversed(lines):
            if "VERDICT" in line:
                verdict_line = line
                break

        if verdict_line:
            after_verdict = verdict_line.split("VERDICT", 1)[-1]
            passed = "PASS" in after_verdict and "FAIL" not in after_verdict
        else:
            passed = False

        return {
            "passed": passed,
            "details": result,
        }

    async def combined_verify(self, answer: str, context: str) -> dict:
        """Combined Self-RAG + CoVe verification in a single call."""
        system = COMBINED_VERIFICATION_PROMPT
        prompt = f"Answer:\n{answer}\n\nContext:\n{context}"

        result = await self.generate(system, prompt, temperature=0.0)

        result_upper = result.upper().strip()
        lines = result_upper.splitlines()

        is_faithful = False
        for line in lines:
            if "FAITHFULNESS" in line:
                after = line.split("FAITHFULNESS", 1)[-1]
                is_faithful = "FAITHFUL" in after and "HALLUCINATED" not in after
                break

        passed = False
        for line in reversed(lines):
            if "VERDICT" in line:
                after = line.split("VERDICT", 1)[-1]
                passed = "PASS" in after and "FAIL" not in after
                break

        confidence = 5.0
        faithfulness_score = 1.0 if is_faithful else 0.0
        relevancy_score = 1.0 if passed else 0.5

        for line in lines:
            if "CONFIDENCE" in line:
                after = line.split("CONFIDENCE", 1)[-1]
                nums = re.findall(r"\d+", after)
                if nums:
                    try:
                        confidence = float(min(int(nums[0]), 10))
                    except (ValueError, IndexError):
                        pass

        final_passed = is_faithful and passed

        return {
            "is_faithful": is_faithful,
            "passed": final_passed,
            "confidence": confidence,
            "faithfulness_score": faithfulness_score,
            "relevancy_score": relevancy_score,
            "details": result,
        }

    async def summarize(self, texts: list[str]) -> str:
        """Summarize texts (RAPTOR)."""
        combined = "\n\n".join(texts)
        return await self.generate(SUMMARIZE_PROMPT, combined)

    async def decompose_query(self, query: str, **kwargs) -> list[str]:
        """Split complex query into atomic sub-queries."""
        result = await self._generate_fast(DECOMPOSE_QUERY_PROMPT, query, **kwargs)

        sub_queries = []
        for line in result.split("\n"):
            line = line.strip()
            if line.startswith("- ") or line.startswith("• "):
                sub_queries.append(line[2:].strip())
            elif line.startswith(("1.", "2.", "3.")):
                sub_queries.append(line[2:].strip())

        return sub_queries if sub_queries else [query]

    async def generate_hypothetical_answer(self, query: str, **kwargs) -> str:
        """HyDE: Generate hypothetical answer using fast model when enabled for sub-second expansion."""
        if getattr(settings, "rag_rewrite_query_fast_model", True):
            return await self._generate_fast(
                HYDE_PROMPT, query, operation="generate_hyde", **kwargs
            )
        return await self.generate(HYDE_PROMPT, query, operation="generate_hyde", **kwargs)

    async def generate_hyde(self, question: str, **kwargs) -> str:
        """HyDE: Generate hypothetical answer passage (canonical method name)."""
        return await self.generate_hypothetical_answer(query=question, **kwargs)

    async def compress_context(self, question: str, document_text: str, **kwargs) -> str:
        """Compress context chunk."""
        prompt = COMPRESS_CONTEXT_PROMPT.format(question=question, document_text=document_text)
        compressed = await self._generate_fast("", prompt, **kwargs)

        if "NO_RELEVANT_CONTEXT" in compressed:
            return ""
        return compressed.strip()

    async def translate_text(
        self,
        text: str,
        source_language_code: str,
        target_language_code: str,
    ) -> str:
        """Translate text using LLM."""
        if not text.strip():
            return ""

        src_code = source_language_code.lower().split("-")[0]
        tgt_code = target_language_code.lower().split("-")[0]

        if src_code == tgt_code:
            return text

        prompt = (
            f"You are a professional translator. Translate the following text from "
            f"language code '{src_code}' to language code '{tgt_code}'. "
            f"Provide ONLY the final translation. Do not include any notes, explanations, or quotes.\n\n"
            f"Text to translate:\n{text}"
        )
        try:
            translated = await self._generate_fast(
                system_prompt="You are a professional translator. Output only the translated text.",
                user_prompt=prompt,
            )
            return translated.strip()
        except Exception as e:
            logger.error(f"OpenRouter translation failed: {e}")
            return text

    @property
    def is_available(self) -> bool:
        """Return True if OpenRouter is configured."""
        return self._api_key is not None and len(self._api_key.strip()) > 0

    async def health_check(self) -> bool:
        """Ping OpenRouter /models endpoint to verify connectivity."""
        try:
            client = await self._get_http_client()
            resp = await client.get("/models", timeout=5.0)
            return resp.status_code == 200
        except Exception as e:
            logger.debug("OpenRouter health check failed: %s", e)
            return False

"""Unified Observability Aggregator (ponytail principle).

Single source of truth for all operational metrics.
Aggregates: Prometheus, Supabase telemetry, cost tracker, runtime, cache, circuit breaker.
One endpoint: GET /api/admin/observability/summary
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any

import psutil

from app.runtime_metrics import process_snapshot

logger = logging.getLogger(__name__)


@dataclass
class ObservabilitySummary:
    """Single response object for admin observability dashboard."""

    # System health
    timestamp: float = field(default_factory=time.time)
    uptime_s: float = 0.0
    process_rss_mb: float = 0.0
    process_cpu_pct: float = 0.0
    queue_depth: int = 0

    # Request metrics (from telemetry_db KPIs)
    total_queries: int = 0
    queries_last_hour: int = 0
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    p99_latency_ms: float = 0.0
    error_rate_pct: float = 0.0

    # Cost metrics
    total_cost_usd: float = 0.0
    cost_last_hour_usd: float = 0.0
    budget_remaining_usd: float = 0.0
    openrouter_spent_today_usd: float = 0.0
    openrouter_spent_month_usd: float = 0.0

    # Cache metrics
    cache_hit_rate: float = 0.0
    cache_entries: int = 0
    cache_memory_mb: float = 0.0

    # Circuit breaker
    circuit_breaker_state: str = "closed"
    circuit_breaker_failures: int = 0

    # Quality metrics
    avg_faithfulness: float = 0.0
    hallucination_rate_pct: float = 0.0

    # Dependency health
    qdrant_healthy: bool = False
    redis_healthy: bool = False
    memgraph_healthy: bool = False
    neo4j_healthy: bool = False  # Backward-compatible alias

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


async def get_observability_summary(
    cost_tracker: Any | None = None,
    container: Any | None = None,
) -> ObservabilitySummary:
    """Aggregate all observability sources into one summary.

    All sub-queries are fail-open: if a source is unavailable, its fields
    stay at their defaults. This endpoint must never 500.
    """
    proc = psutil.Process()
    rt = process_snapshot()

    summary = ObservabilitySummary(
        uptime_s=time.time() - proc.create_time(),
        process_rss_mb=rt["rss_bytes"] / (1024 * 1024),
        process_cpu_pct=proc.cpu_percent(interval=0.1),
        queue_depth=0,
    )

    # KPIs from Supabase telemetry
    kpi_cost_usd = 0.0
    try:
        from app.telemetry_db import get_kpis, get_recent_hour_stats

        kpis = await get_kpis()
        if kpis:
            summary.total_queries = int(kpis.get("total_queries", 0) or 0)
            summary.p50_latency_ms = float(kpis.get("p50_latency_ms", 0) or 0.0)
            summary.p95_latency_ms = float(kpis.get("p95_latency_ms", 0) or 0.0)
            summary.p99_latency_ms = float(kpis.get("p99_latency_ms", 0) or 0.0)
            summary.error_rate_pct = round(float(kpis.get("error_rate", 0) or 0.0) * 100.0, 2)
            summary.avg_faithfulness = float(kpis.get("faithfulness_p50", 0) or 0.0)
            summary.hallucination_rate_pct = float(kpis.get("hallucination_rate", 0) or 0.0) * 100.0
            kpi_cost_usd = float(kpis.get("estimated_cost_usd", 0) or 0.0)
        recent = await get_recent_hour_stats()
        if recent:
            summary.queries_last_hour = int(recent.get("queries_last_hour", 0) or 0)
            summary.cost_last_hour_usd = round(float(recent.get("cost_last_hour_usd", 0) or 0.0), 6)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        logger.debug("Telemetry KPIs unavailable", exc_info=True)

    # Cost from CostTracker
    if cost_tracker is not None:
        try:
            report = cost_tracker.get_usage_report(days=30)
            summary.total_cost_usd = float(getattr(report, "total_cost_usd", 0.0) or 0.0)
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
            logger.debug("Cost tracker unavailable", exc_info=True)
    if summary.total_cost_usd <= 0.0 and kpi_cost_usd > 0.0:
        summary.total_cost_usd = kpi_cost_usd

    # Runtime OpenRouter budget & spend ledger
    try:
        from app.config import get_settings
        from app.runtime_budget import read_spend_ledger

        cfg = get_settings()
        daily_spent, monthly_spent = await read_spend_ledger(cfg)
        spent_today = float(daily_spent or 0.0)
        spent_month = float(monthly_spent or 0.0)
        summary.openrouter_spent_today_usd = round(spent_today, 6)
        summary.openrouter_spent_month_usd = round(spent_month, 6)

        daily_cap = float(getattr(cfg, "openrouter_daily_budget_usd", 0.0) or 0.0)
        monthly_cap = float(getattr(cfg, "openrouter_monthly_budget_usd", 0.0) or 0.0)
        remaining_candidates: list[float] = []
        if daily_cap > 0.0:
            remaining_candidates.append(max(0.0, daily_cap - spent_today))
        if monthly_cap > 0.0:
            remaining_candidates.append(max(0.0, monthly_cap - spent_month))
        if remaining_candidates:
            summary.budget_remaining_usd = round(min(remaining_candidates), 6)
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        logger.debug("Runtime budget ledger unavailable", exc_info=True)

    # Cache tier stats (fail-open; hit_rate is normalized 0.0..1.0)
    try:
        from services.hot_cache import hot_cache

        tiers: list[Any] = [hot_cache]
        if container is not None:
            for attr in ("exact_cache", "semantic_cache"):
                tier = getattr(container, attr, None)
                if tier is not None:
                    tiers.append(tier)
        total_hits = 0
        total_misses = 0
        total_entries = 0
        for tier in tiers:
            raw_stats = getattr(tier, "stats", None)
            stats_dict = raw_stats() if callable(raw_stats) else raw_stats
            if isinstance(stats_dict, dict):
                total_hits += int(stats_dict.get("hits") or 0)
                total_misses += int(stats_dict.get("misses") or 0)
                if stats_dict.get("size") is not None:
                    total_entries += int(stats_dict.get("size") or 0)
        total_lookups = total_hits + total_misses
        summary.cache_hit_rate = round(total_hits / total_lookups, 4) if total_lookups > 0 else 0.0
        summary.cache_entries = total_entries
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        logger.debug("Cache telemetry unavailable", exc_info=True)

    # Circuit breaker state
    try:
        from services.circuit_breaker import get_circuit_breaker_registry

        registry = get_circuit_breaker_registry()
        all_stats = registry.get_all_stats()
        if all_stats:
            _severity = {"open": 2, "half_open": 1, "closed": 0}
            _worst = _severity[summary.circuit_breaker_state]
            for _name, stats in all_stats.items():
                state_val = stats.get("state", "closed")
                if state_val in ("open", "half_open"):
                    summary.circuit_breaker_failures += stats.get("consecutive_failures", 0)
                if _severity.get(state_val, 0) > _worst:
                    _worst = _severity[state_val]
                    summary.circuit_breaker_state = state_val
    except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        logger.debug("Circuit breaker registry unavailable", exc_info=True)

    # Queue depth + Dependency health (quick checks)
    if container is not None:
        jq = getattr(container, "job_queue", None)
        if jq is not None:
            try:
                if hasattr(jq, "queue_depth") and callable(jq.queue_depth):
                    summary.queue_depth = int(await jq.queue_depth() or 0)
                elif getattr(jq, "_queue", None) is not None:
                    summary.queue_depth = int(jq._queue.qsize())
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError, TimeoutError):
                logger.debug("Queue depth check failed", exc_info=True)
        try:
            summary.qdrant_healthy = await _check_qdrant(container)
            summary.redis_healthy = await _check_redis(container)
            graph_ok = await _check_memgraph(container)
            summary.memgraph_healthy = graph_ok
            summary.neo4j_healthy = graph_ok
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, TimeoutError):
            logger.debug("Dependency health checks failed", exc_info=True)

    return summary


async def _check_qdrant(container: Any) -> bool:
    """Check Qdrant health via the container's qdrant service."""
    import asyncio

    try:
        return await asyncio.wait_for(asyncio.to_thread(container.qdrant.health_check), timeout=3.0)
    except Exception:
        return False


async def _check_redis(container: Any) -> bool:
    """Check Redis health."""
    import asyncio

    from app.config import settings

    try:
        import redis.asyncio as aioredis

        r = aioredis.from_url(settings.redis_url, decode_responses=True)
        await asyncio.wait_for(r.ping(), timeout=2.0)
        await r.close()
        return True
    except Exception:
        return False


async def _check_memgraph(container: Any) -> bool:
    """Check Memgraph (C++ MAGE) health."""
    import asyncio

    def _run_check() -> bool:
        driver = getattr(container, "memgraph_driver", None) or getattr(
            container, "neo4j_driver", None
        )
        if driver is None:
            return False
        with driver.session() as session:
            session.run("RETURN 1")
        return True

    try:
        return await asyncio.wait_for(asyncio.to_thread(_run_check), timeout=3.0)
    except Exception:
        return False


async def _check_neo4j(container: Any) -> bool:
    """Backward-compatible alias checking graph database health."""
    return await _check_memgraph(container)

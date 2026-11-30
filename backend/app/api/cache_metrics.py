"""Cache tier metrics, observability, and invalidation endpoints.

Exposes hit rates, sizes, and health for all cache tiers:
  1. Hot cache (in-memory dict)
  2. Exact cache (Redis key-value)
  3. Semantic cache (Qdrant vector search)
"""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from app.dependencies import ServiceContainer, get_container_async
from services.auth_service import require_aal2
from services.hot_cache import hot_cache

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Metrics"])


def _read_cache_stats(cache_obj: object) -> dict:
    """Read stats safely whether ``stats`` is a property dict or callable."""
    raw = getattr(cache_obj, "stats", None)
    if raw is None:
        return {"available": True}
    val = raw() if callable(raw) else raw
    return dict(val) if isinstance(val, dict) else {"available": True}


@router.get("/metrics/cache")
async def cache_metrics(
    user: dict = Depends(require_aal2),
    container: ServiceContainer = Depends(get_container_async),
) -> JSONResponse:
    """Return cache tier statistics for production monitoring. Admin only."""
    if not user or not user.get("is_superuser"):
        from fastapi import HTTPException

        raise HTTPException(status_code=403, detail="Admin access required")
    # --- Hot cache (in-memory, <1ms) ---
    hot_stats = _read_cache_stats(hot_cache)

    # --- Exact cache (Redis, ~1-5ms) ---
    exact_stats = {"available": False, "size": None}
    try:
        if container.exact_cache:
            if hasattr(container.exact_cache, "stats"):
                exact_stats = _read_cache_stats(container.exact_cache)
                exact_stats.setdefault(
                    "available",
                    bool(getattr(container.exact_cache, "is_available", True)),
                )
            elif hasattr(container.exact_cache, "keys"):
                exact_stats = {
                    "available": True,
                    "size": len(container.exact_cache.keys())
                    if callable(container.exact_cache.keys)
                    else None,
                }
            else:
                exact_stats = {"available": True}
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        exact_stats = {"available": False, "error": "unavailable"}

    # --- Semantic cache (Qdrant, ~20-50ms) ---
    semantic_stats = {"available": False, "size": None}
    try:
        if container.semantic_cache and container.semantic_cache.is_available:
            if hasattr(container.semantic_cache, "stats"):
                semantic_stats = _read_cache_stats(container.semantic_cache)
                semantic_stats.setdefault("available", True)
            else:
                semantic_stats = {"available": True}
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        semantic_stats = {"available": False, "error": "unavailable"}

    return JSONResponse(
        {
            "timestamp": int(time.time()),
            "tiers": {
                "hot": hot_stats,
                "exact": exact_stats,
                "semantic": semantic_stats,
            },
        }
    )


@router.post("/admin/clear-cache")
async def clear_cache(
    user: dict = Depends(require_aal2),
    container: ServiceContainer = Depends(get_container_async),
) -> JSONResponse:
    """Flush all cache tiers. Admin only.

    Invalidates:
      - Hot cache (in-memory LRU)
      - Exact cache (Redis key-value)
      - Semantic cache (Qdrant vector-search collection)
    """
    if not user or not user.get("is_superuser"):
        raise HTTPException(status_code=403, detail="Admin access required")

    results: dict[str, str] = {}

    # 1. Hot cache
    try:
        hot_cache.clear()
        results["hot"] = "cleared"
    except Exception as e:
        results["hot"] = "error"
        logger.exception("hot cache clear failed: %s", e)

    # 2. Exact cache (Redis)
    try:
        if container.exact_cache:
            container.exact_cache.invalidate_all()
            results["exact"] = "cleared"
        else:
            results["exact"] = "not available"
    except Exception as e:
        results["exact"] = "error"
        logger.exception("exact cache clear failed: %s", e)

    # 3. Semantic cache (Qdrant)
    try:
        if container.semantic_cache and container.semantic_cache.is_available:
            container.semantic_cache.invalidate_all()
            results["semantic"] = "cleared"
        else:
            results["semantic"] = "not available"
    except Exception as e:
        results["semantic"] = "error"
        logger.exception("semantic cache clear failed: %s", e)

    return JSONResponse(
        {
            "status": "ok",
            "tiers": results,
        }
    )

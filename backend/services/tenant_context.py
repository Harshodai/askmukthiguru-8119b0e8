"""
Unit 19 — Multi-Tenant Auth & Collection Namespacing

Provides a ContextVar-based tenant context so the request tenant ID
flows through the entire async call chain without thread-local leakage.

Design:
  - TenantContext: holds the active tenant_id for the current asyncio task
  - set_tenant_context(): FastAPI dependency that extracts tenant_id from JWT claims
  - get_tenant_collection(): maps tenant_id → Qdrant collection name
  - tenant_aware_search(): wraps QdrantService.search() with per-tenant collection routing

Soft migration mode (default):
  - Existing data on the "default" (legacy) collection is preserved.
  - New tenants get their own namespaced collection.
  - The legacy tenant uses QDRANT_COLLECTION as-is.

Collection naming: ``{base_collection}__tenant_{tenant_id}``
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar

from fastapi import Request

from app.config import settings

logger = logging.getLogger(__name__)

# -----------------------------------------------------------------------
# ContextVar: active tenant for the current asyncio task
# -----------------------------------------------------------------------
_tenant_id_var: ContextVar[str] = ContextVar("tenant_id", default=settings.default_tenant_id)
_tenant_explicit_var: ContextVar[bool] = ContextVar("tenant_explicit", default=False)
_corpus_id_var: ContextVar[str] = ContextVar("corpus_id", default=settings.default_corpus_id)
_corpus_explicit_var: ContextVar[bool] = ContextVar("corpus_explicit", default=False)
_tenant_email_var: ContextVar[str] = ContextVar("tenant_email", default="")
_tenant_user_id_var: ContextVar[str] = ContextVar("tenant_user_id", default="")

_LEGACY_TENANT = settings.default_tenant_id
_LEGACY_CORPUS = settings.default_corpus_id
_COLLECTION_SEPARATOR = "__tenant_"


class TenantScopeError(ValueError):
    """Raised when a governed or tenant-scoped operation lacks explicit tenant/corpus scope."""


class TenantContext:
    """Accessor for the current request's tenant identity."""

    @staticmethod
    def get() -> str:
        """Return the tenant ID for the currently executing asyncio task."""
        return _tenant_id_var.get()

    @staticmethod
    def is_explicit() -> bool:
        """True when a caller or request claim explicitly bound the active tenant."""
        return bool(_tenant_explicit_var.get() and _tenant_id_var.get().strip())

    @staticmethod
    def require() -> str:
        """Return the active tenant ID, failing closed if no explicit tenant was bound."""
        if not TenantContext.is_explicit():
            raise TenantScopeError("Explicit tenant_id is required; unscoped fallback is forbidden")
        return _tenant_id_var.get().strip()

    @staticmethod
    def get_corpus() -> str:
        """Return the corpus ID for the currently executing asyncio task."""
        return _corpus_id_var.get()

    @staticmethod
    def is_corpus_explicit() -> bool:
        """True when a caller or request claim explicitly bound the active corpus."""
        return bool(_corpus_explicit_var.get() and _corpus_id_var.get().strip())

    @staticmethod
    def require_corpus() -> str:
        """Return the active corpus ID, failing closed if no explicit corpus was bound."""
        if not TenantContext.is_corpus_explicit():
            raise TenantScopeError(
                "Explicit corpus_id is required; default corpus fallback is forbidden"
            )
        return _corpus_id_var.get().strip()

    @staticmethod
    def get_email() -> str:
        """Return the email of the authenticated user for the current task."""
        return _tenant_email_var.get()

    @staticmethod
    def get_user_id() -> str:
        """Return the user ID of the authenticated user for the current task."""
        return _tenant_user_id_var.get()

    @staticmethod
    def set(
        tenant_id: str,
        email: str = "",
        user_id: str = "",
        *,
        explicit: bool = True,
        corpus_id: str | None = None,
        corpus_explicit: bool | None = None,
    ) -> None:
        """Set the tenant (and optional corpus) context for the current asyncio task."""
        clean_tid = tenant_id.strip() if isinstance(tenant_id, str) else ""
        _tenant_id_var.set(clean_tid)
        _tenant_explicit_var.set(bool(explicit and clean_tid))
        if corpus_id is not None:
            clean_cid = corpus_id.strip() if isinstance(corpus_id, str) else ""
            _corpus_id_var.set(clean_cid)
            is_c_exp = True if corpus_explicit is None else corpus_explicit
            _corpus_explicit_var.set(bool(is_c_exp and clean_cid))
        else:
            _corpus_id_var.set(_LEGACY_CORPUS)
            _corpus_explicit_var.set(False)
        _tenant_email_var.set(email)
        _tenant_user_id_var.set(user_id)

    @staticmethod
    def reset() -> None:
        """Reset the current task to the uninitialized legacy context."""
        _tenant_id_var.set(_LEGACY_TENANT)
        _tenant_explicit_var.set(False)
        _corpus_id_var.set(_LEGACY_CORPUS)
        _corpus_explicit_var.set(False)
        _tenant_email_var.set("")
        _tenant_user_id_var.set("")

    @staticmethod
    def is_legacy() -> bool:
        """True if the current tenant is the legacy (single-tenant) default."""
        return _tenant_id_var.get() == _LEGACY_TENANT

    @staticmethod
    def clear() -> None:
        """Clear the tenant and corpus context for the current task (empty string)."""
        _tenant_id_var.set("")
        _tenant_explicit_var.set(False)
        _corpus_id_var.set("")
        _corpus_explicit_var.set(False)
        _tenant_email_var.set("")
        _tenant_user_id_var.set("")

    @classmethod
    @contextmanager
    def scope(
        cls,
        tenant_id: str,
        email: str = "",
        user_id: str = "",
        *,
        corpus_id: str | None = None,
    ):
        """Context manager to run a code block with a scoped tenant (and optional corpus) identity."""
        clean_tid = tenant_id.strip() if isinstance(tenant_id, str) else ""
        if not clean_tid:
            raise TenantScopeError("TenantContext.scope requires a non-empty tenant_id")
        if corpus_id is not None:
            clean_cid = corpus_id.strip() if isinstance(corpus_id, str) else ""
            if not clean_cid:
                raise TenantScopeError("TenantContext.scope requires a non-empty corpus_id")
            next_corpus = clean_cid
            next_corpus_explicit = True
        else:
            next_corpus = settings.default_corpus_id
            next_corpus_explicit = False
        t_tok = _tenant_id_var.set(clean_tid)
        x_tok = _tenant_explicit_var.set(True)
        c_tok = _corpus_id_var.set(next_corpus)
        cx_tok = _corpus_explicit_var.set(next_corpus_explicit)
        e_tok = _tenant_email_var.set(email)
        u_tok = _tenant_user_id_var.set(user_id)
        try:
            yield
        finally:
            _tenant_id_var.reset(t_tok)
            _tenant_explicit_var.reset(x_tok)
            _corpus_id_var.reset(c_tok)
            _corpus_explicit_var.reset(cx_tok)
            _tenant_email_var.reset(e_tok)
            _tenant_user_id_var.reset(u_tok)


def require_governed_scope(
    tenant_id: str | None = None,
    corpus_id: str | None = None,
) -> tuple[str, str]:
    """Resolve explicit (tenant_id, corpus_id) or raise TenantScopeError (ADR G6)."""
    eff_tenant = tenant_id.strip() if isinstance(tenant_id, str) else ""
    if not eff_tenant:
        eff_tenant = TenantContext.require()
    eff_corpus = corpus_id.strip() if isinstance(corpus_id, str) else ""
    if not eff_corpus:
        eff_corpus = TenantContext.require_corpus()
    return eff_tenant, eff_corpus


def resolve_corpus_scope(
    tenant_id: str | None = None,
    corpus_id: str | None = None,
    *,
    require_explicit: bool = False,
) -> tuple[str, str]:
    """Resolve (tenant_id, corpus_id), failing closed in enforce mode or governed calls (ADR G6)."""
    guard_mode = (getattr(settings, "multitenancy_guard_mode", "log") or "log").strip().lower()
    if require_explicit or guard_mode == "enforce":
        return require_governed_scope(tenant_id=tenant_id, corpus_id=corpus_id)
    eff_tenant = (
        tenant_id.strip()
        if isinstance(tenant_id, str) and tenant_id.strip()
        else (TenantContext.get().strip() or settings.default_tenant_id)
    )
    eff_corpus = (
        corpus_id.strip()
        if isinstance(corpus_id, str) and corpus_id.strip()
        else (
            TenantContext.get_corpus().strip()
            if TenantContext.is_corpus_explicit()
            else settings.default_corpus_id
        )
    )
    return eff_tenant, eff_corpus


def get_tenant_collection(base_collection: str, tenant_id: str | None = None) -> str:
    """Map the frozen legacy P&K chat collection strictly for the legacy tenant (ADR G12).

    Governed evidence collections use payload partitioning and must never be
    routed here; non-legacy tenants are refused against frozen legacy collections.
    """
    base = (base_collection or "").strip()
    governed_col = (settings.canonical_evidence_collection or "").strip()
    if base.startswith("governed_evidence_") or (governed_col and base == governed_col):
        raise TenantScopeError(
            f"Collection {base!r} is governed and uses payload partitioning, not get_tenant_collection"
        )
    tid = (
        tenant_id.strip()
        if isinstance(tenant_id, str) and tenant_id.strip()
        else TenantContext.get()
    )
    if not tid:
        raise TenantScopeError("Explicit tenant_id is required for collection routing")
    if tid != _LEGACY_TENANT:
        raise TenantScopeError(
            f"Legacy collection {base!r} is frozen to tenant {_LEGACY_TENANT!r} and cannot serve tenant {tid!r}"
        )
    return base


# -----------------------------------------------------------------------
# FastAPI dependency: extract tenant_id from the resolved user dict
# -----------------------------------------------------------------------


def get_tenant_id_from_user(user: dict | None, *, require_explicit: bool = False) -> str:
    """Extract the tenant ID from an authenticated user dict.

    Priority (first non-empty wins):
      1. ``user["tenant_id"]`` or ``user["app_metadata"]["tenant_id"]``
      2. When ``require_explicit=False``, ``_LEGACY_TENANT``; when ``True``, raise
         ``TenantScopeError`` (ADR G6 / OPEN-ENG-07).

    CRIT-P0: Do NOT fall back to user["id"] (Supabase user UUID).
    """
    if isinstance(user, dict):
        tenant_id = user.get("tenant_id") or user.get("app_metadata", {}).get("tenant_id")
        if isinstance(tenant_id, str) and tenant_id.strip():
            return tenant_id.strip()
    if require_explicit:
        raise TenantScopeError("Authenticated user carries no explicit tenant_id claim")
    return settings.default_tenant_id


def require_tenant_id_from_user(user: dict | None) -> str:
    """Fail closed when an authenticated user/admin lacks an explicit tenant_id claim."""
    return get_tenant_id_from_user(user, require_explicit=True)


def get_corpus_id_from_user(user: dict | None, *, require_explicit: bool = False) -> str:
    """Extract the corpus ID from an authenticated user dict or fall back to default when allowed."""
    if isinstance(user, dict):
        app_meta = user.get("app_metadata")
        corpus_id = user.get("corpus_id") or (
            app_meta.get("corpus_id") if isinstance(app_meta, dict) else None
        )
        if isinstance(corpus_id, str) and corpus_id.strip():
            return corpus_id.strip()
    if require_explicit:
        raise TenantScopeError("Authenticated user carries no explicit corpus_id claim")
    return settings.default_corpus_id


def explicit_corpus_id_from_user(user: dict | None) -> str | None:
    """The user's corpus claim, or None when it carries none (same rule as the request binder).

    Why: ``TenantContext.scope(tenant)`` without a corpus resets the corpus to the default, so a
    final evidence check that re-enters a scope must pass this claim or it checks a non-default
    corpus user against the default corpus (Astra finding 1 review, 2026-12-08).
    """
    try:
        return get_corpus_id_from_user(user, require_explicit=True)
    except TenantScopeError:
        return None


def require_corpus_id_from_user(user: dict | None) -> str:
    """Fail closed when an authenticated user/admin lacks an explicit corpus_id claim."""
    return get_corpus_id_from_user(user, require_explicit=True)


async def set_tenant_from_request(request: Request) -> None:
    """FastAPI dependency: populate the TenantContext for the current request."""
    user: dict = getattr(request.state, "user", {}) or {}
    has_explicit = isinstance(user, dict) and bool(
        (isinstance(user.get("tenant_id"), str) and user.get("tenant_id", "").strip())
        or (
            isinstance(user.get("app_metadata"), dict)
            and isinstance(user["app_metadata"].get("tenant_id"), str)
            and user["app_metadata"].get("tenant_id", "").strip()
        )
    )
    has_explicit_corpus = isinstance(user, dict) and bool(
        (isinstance(user.get("corpus_id"), str) and user.get("corpus_id", "").strip())
        or (
            isinstance(user.get("app_metadata"), dict)
            and isinstance(user["app_metadata"].get("corpus_id"), str)
            and user["app_metadata"].get("corpus_id", "").strip()
        )
    )
    guard_mode = (getattr(settings, "multitenancy_guard_mode", "log") or "log").strip().lower()
    tenant_id = get_tenant_id_from_user(user) if (has_explicit or guard_mode != "enforce") else ""
    corpus_id = (
        get_corpus_id_from_user(user) if (has_explicit_corpus or guard_mode != "enforce") else ""
    )
    email = user.get("email", "")
    user_id = user.get("id", "")
    TenantContext.set(
        tenant_id,
        email,
        user_id,
        explicit=has_explicit,
        corpus_id=corpus_id,
        corpus_explicit=has_explicit_corpus,
    )
    logger.debug(
        "TenantContext set: tenant_id=%s explicit=%s corpus_id=%s corpus_explicit=%s",
        tenant_id,
        has_explicit,
        corpus_id,
        has_explicit_corpus,
    )

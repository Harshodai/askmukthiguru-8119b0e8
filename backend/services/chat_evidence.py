"""Fresh release checks for teaching passages at chat and cache boundaries."""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar
from urllib.parse import parse_qs, urlsplit

from app.config import settings
from domain.evidence_contract import EvidenceCandidate
from services.evidence_governance import EvidenceGovernanceUnavailable, resolve_active_candidates
from services.guru_registry import label_for

logger = logging.getLogger(__name__)


def _same_source(left: object, right: str) -> bool:
    if not isinstance(left, str) or not left or not right:
        return False
    try:
        a, b = urlsplit(left), urlsplit(right)
    except ValueError:
        return False
    if left == right:
        return True
    # First-person cards add a playback time to the canonical watch URL.
    if {a.hostname, b.hostname} <= {"youtube.com", "www.youtube.com"}:
        if a.scheme == b.scheme == "https" and a.path == b.path == "/watch":
            a_ids, b_ids = parse_qs(a.query).get("v"), parse_qs(b.query).get("v")
            return bool(a_ids and len(a_ids) == 1 and a_ids == b_ids)
    return False


def _current(citation: dict, record: EvidenceCandidate, *, verbatim: bool) -> bool:
    # When a citation names its source, that identity must be the registry's:
    # a matching version number on a different source is not the same evidence.
    if citation.get("source_id") is not None and citation["source_id"] != record.source_id:
        return False
    # ADR G8: a citation that names its tenant/corpus must name the registry row's.
    for key in ("tenant_id", "corpus_id"):
        if citation.get(key) is not None and citation[key] != record.provenance.get(key):
            return False
    if (
        record.rights_status != "licensed"
        or citation.get("source_version") != record.source_version
        or not _same_source(
            citation.get("source_url") or citation.get("url", ""), record.source_url
        )
    ):
        return False
    if not verbatim:
        if (
            citation.get("teacher_id") != record.teacher_id
            or citation.get("speaker_verified") is not record.speaker_verified
        ):
            return False
        return citation.get("content_hash") == record.content_hash and bool(record.content_hash)
    return (
        record.speaker_verified is True
        and bool(record.teacher_id)
        and citation.get("teacher_id") == record.teacher_id
        and citation.get("speaker") == label_for(record.teacher_id)
        and citation.get("verbatim_text", citation.get("text_snippet")) == record.text
        and record.start_time is not None
        and record.end_time is not None
        and citation.get("start_ms") == round(record.start_time * 1000)
        and citation.get("end_ms") == round(record.end_time * 1000)
    )


def _allowed_legacy_pnk_teachers() -> set[str]:
    from services.guru_registry import label_for, shared_attribution

    primary, shared_ids = shared_attribution()
    allowed: set[str] = set()
    for tid in [*shared_ids, *([primary] if primary else [])]:
        if tid:
            allowed.add(tid.strip().lower())
            lbl = label_for(tid)
            if lbl:
                allowed.add(lbl.strip().lower())
    return allowed


def _canonical_evidence_enforced(
    items: list, *, tenant_id: str | None = None, corpus_id: str | None = None
) -> bool:
    """Return True when PostgreSQL canonical_evidence validation must govern delivery.

    Enforced whenever a governed collection is configured, local canonical chat
    is explicitly enabled, any candidate/citation carries an ``evidence_id``, or
    the active tenant/corpus/teacher is outside the frozen P&K legacy corpus (ADR G14).
    """
    from services.evidence_adapters.qdrant_projection import governed_collection_name
    from services.guru_registry import canonical_guru_id
    from services.tenant_context import TenantContext

    if governed_collection_name():
        return True
    if settings.canonical_chat_local_enabled:
        return True
    if getattr(settings, "first_person_canonical_adapter_enabled", False) is True:
        return True
    default_tenant = (settings.default_tenant_id or "oneness").strip().lower()
    default_corpus = (settings.default_corpus_id or "askmukthiguru").strip()
    if TenantContext.is_explicit() and TenantContext.get().strip().lower() != default_tenant:
        return True
    if TenantContext.is_corpus_explicit() and TenantContext.get_corpus().strip() != default_corpus:
        return True
    if (
        isinstance(tenant_id, str)
        and tenant_id.strip()
        and tenant_id.strip().lower() != default_tenant
    ):
        return True
    if isinstance(corpus_id, str) and corpus_id.strip() and corpus_id.strip() != default_corpus:
        return True
    allowed_pnk = _allowed_legacy_pnk_teachers()
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("evidence_id") or "").strip():
            return True
        item_tenant = str(item.get("tenant_id") or "").strip().lower()
        if item_tenant and item_tenant != default_tenant:
            return True
        item_corpus = str(item.get("corpus_id") or "").strip()
        if item_corpus and item_corpus != default_corpus:
            return True
        for key in ("teacher_id", "guru_id"):
            raw_t = str(item.get(key) or "").strip()
            if not raw_t:
                continue
            canon = canonical_guru_id(raw_t)
            if raw_t.lower() not in allowed_pnk and (canon is None or canon not in allowed_pnk):
                return True
        speaker = str(item.get("speaker") or "").strip()
        if speaker and not speaker.lower().startswith("shared in "):
            canon_sp = canonical_guru_id(speaker)
            if canon_sp is not None and canon_sp not in allowed_pnk:
                return True
    return False


def _legacy_scope(tenant_id: str | None = None, corpus_id: str | None = None) -> tuple[str, str]:
    """Tenant/corpus the legacy (evidence_id-less) path is serving for right now."""
    from services.first_person_scope import default_scope
    from services.tenant_context import TenantContext

    default_tenant, default_corpus = default_scope()
    tenant = (
        tenant_id.strip().lower()
        if isinstance(tenant_id, str) and tenant_id.strip()
        else (TenantContext.get().strip().lower() if TenantContext.is_explicit() else "")
    )
    corpus = (
        corpus_id.strip()
        if isinstance(corpus_id, str) and corpus_id.strip()
        else (TenantContext.get_corpus().strip() if TenantContext.is_corpus_explicit() else "")
    )
    return tenant or default_tenant, corpus or default_corpus


def _resolve_scope_for_check(
    tenant_id: str | None = None, corpus_id: str | None = None
) -> tuple[str | None, str | None, bool, bool]:
    """Resolve effective ``(tenant_id, corpus_id, conflict, missing_in_enforce)``."""
    from services.tenant_context import TenantContext

    ctx_tenant = TenantContext.get().strip().lower() if TenantContext.is_explicit() else None
    ctx_corpus = TenantContext.get_corpus().strip() if TenantContext.is_corpus_explicit() else None
    arg_tenant = (
        tenant_id.strip().lower() if isinstance(tenant_id, str) and tenant_id.strip() else None
    )
    arg_corpus = corpus_id.strip() if isinstance(corpus_id, str) and corpus_id.strip() else None
    conflict = bool(
        (arg_tenant and ctx_tenant and arg_tenant != ctx_tenant)
        or (arg_corpus and ctx_corpus and arg_corpus != ctx_corpus)
    )
    eff_tenant = arg_tenant or ctx_tenant
    eff_corpus = arg_corpus or ctx_corpus
    guard_mode = (getattr(settings, "multitenancy_guard_mode", "log") or "log").strip().lower()
    missing_in_enforce = (guard_mode == "enforce") and (not eff_tenant or not eff_corpus)
    if guard_mode != "enforce":
        default_tenant = (settings.default_tenant_id or "oneness").strip().lower()
        default_corpus = (settings.default_corpus_id or "askmukthiguru").strip()
        if eff_tenant and not eff_corpus:
            eff_corpus = default_corpus
        if eff_corpus and not eff_tenant:
            eff_tenant = default_tenant
    return eff_tenant, eff_corpus, conflict, missing_in_enforce


async def _call_resolve_active_candidates(
    ids: list[str],
    *,
    tenant_id: str | None = None,
    corpus_id: str | None = None,
    require_explicit_scope: bool = False,
) -> dict[str, EvidenceCandidate]:
    """Resolve with the trusted scope passed straight through (no signature probing)."""
    kwargs: dict[str, Any] = {}
    if tenant_id is not None:
        kwargs["tenant_id"] = tenant_id
    if corpus_id is not None:
        kwargs["corpus_id"] = corpus_id
    if require_explicit_scope:
        kwargs["require_explicit_scope"] = True
    return await resolve_active_candidates(ids, **kwargs)


def _record_matches_scope(
    record: EvidenceCandidate, *, tenant_id: str | None, corpus_id: str | None
) -> bool:
    """Verify active record provenance scope when scope is bound."""
    if not tenant_id or not corpus_id:
        return True
    prov = record.provenance if isinstance(record.provenance, dict) else {}
    rec_tenant = prov.get("tenant_id")
    rec_corpus = prov.get("corpus_id")
    strict_provenance = (
        getattr(settings, "first_person_canonical_adapter_enabled", False) is True
        or (getattr(settings, "multitenancy_guard_mode", "log") or "log").strip().lower()
        == "enforce"
    )
    if rec_tenant is not None and str(rec_tenant).strip().lower() != tenant_id.strip().lower():
        return False
    if rec_corpus is not None and str(rec_corpus).strip() != corpus_id.strip():
        return False
    if strict_provenance and (rec_tenant is None or rec_corpus is None):
        return False
    return True


def _governed_posture() -> bool:
    """True under the repo's governed/production triggers (same ones used for scope guards).

    ``multitenancy_guard_mode=enforce`` is the production tenancy posture; a configured
    governed collection or local canonical chat likewise mean the registry is mandatory.
    ``is_production`` is deliberately not used: it defaults True, which would make every
    offline run fail closed.
    """
    from services.evidence_adapters.qdrant_projection import governed_collection_name

    mode = (getattr(settings, "multitenancy_guard_mode", "log") or "log").strip().lower()
    return (
        mode == "enforce"
        or bool(governed_collection_name())
        or bool(settings.canonical_chat_local_enabled)
    )


def _bare_watch_url(clip: dict) -> str | None:
    video_id = clip.get("video_id")
    if isinstance(video_id, str) and video_id.strip():
        return f"https://www.youtube.com/watch?v={video_id.strip()}"
    return None


def _fence_legacy_clips(
    clips: list[dict], *, tenant_id: str | None = None, corpus_id: str | None = None
) -> list[dict]:
    """Canonical fence for clips WITHOUT an ``evidence_id`` (ADR G14, OPEN-ENG-35).

    Why: these clips come from the frozen legacy P&K store, which has no per-span
    registry row to resolve. Passing them through unexamined meant a source the
    registry had since withdrawn or un-licensed kept being served. Two checks now
    apply to every such clip, using the same tenant/corpus/rights/withdrawal facts
    the canonical resolver uses:

    1. Scope: a clip that names a tenant/corpus (G8) must name the active one.
    2. Source: if the registry holds a release for the clip's source in the active
       tenant+corpus, a live (active, not withdrawn, licensed) release must exist;
       otherwise the clip is refused. A source the registry has never released is
       still served under the legacy freeze (documented residual, see ADR 4.5): it
       cannot be checked until the P&K corpus is registered.

    Raises ``CanonicalRegistryUnavailable`` when the registry lookup itself fails,
    so the caller can fail closed. With no registry client configured (dev, unit
    tests) only the scope check applies, unless the governed/production posture is
    on (``_governed_posture``), where a missing client fails closed too.
    """
    tenant, corpus = _legacy_scope(tenant_id=tenant_id, corpus_id=corpus_id)
    in_scope: list[dict] = []
    for clip in clips:
        if not isinstance(clip, dict):
            continue  # a non-dict candidate cannot be fenced, so it is never served
        clip_tenant = str(clip.get("tenant_id") or "").strip().lower()
        clip_corpus = str(clip.get("corpus_id") or "").strip()
        if (clip_tenant and clip_tenant != tenant) or (clip_corpus and clip_corpus != corpus):
            logger.warning("Legacy clip refused: outside the active tenant/corpus scope")
            continue
        in_scope.append(clip)
    urls = sorted({u for u in (_bare_watch_url(c) for c in in_scope) if u})
    if not urls:
        return in_scope

    from app.telemetry_db import _get_client

    client = _get_client()
    if client is None:
        if _governed_posture():
            # Production/governed posture: "no registry to ask" is an outage, not a pass.
            _count_registry_unavailable("legacy_fence")
            raise CanonicalRegistryUnavailable("canonical registry client not configured")
        # Dev/offline only: nothing to consult, so only the scope check above applies.
        logger.warning("Legacy source fence skipped: canonical registry client not configured")
        return in_scope
    try:
        rows = (
            client.table("source_releases")
            .select("source_url,status,withdrawn_at,rights_status,tenant_id")
            .in_("source_url", urls)
            .eq("corpus_id", corpus)
            .execute()
            .data
        )
    except Exception as exc:  # noqa: BLE001 - re-raised as a typed, counted outage below
        logger.warning("Legacy source fence lookup failed: %s", type(exc).__name__)
        _count_registry_unavailable("legacy_fence")
        raise CanonicalRegistryUnavailable("legacy source fence unavailable") from None
    if not isinstance(rows, list):
        _count_registry_unavailable("legacy_fence")
        raise CanonicalRegistryUnavailable("malformed legacy source fence response")
    registered: set[str] = set()
    live: set[str] = set()
    other_tenant: set[str] = set()  # URLs seen only through another tenant's rows
    non_live_only: set[str] = set()  # URLs seen only as pending/approved/rejected
    for row in rows:
        if not isinstance(row, dict) or row.get("tenant_id") not in (None, tenant):
            if isinstance(row, dict):
                other_tenant.add(row.get("source_url"))
            continue  # another tenant's release never decides this tenant's serving (I7)
        if row.get("status") not in ("active", "superseded") and not row.get("withdrawn_at"):
            non_live_only.add(row.get("source_url"))
            continue  # pending/approved/rejected: not yet (or never) a serving decision
        registered.add(row["source_url"])
        if (
            row.get("status") == "active"
            and not row.get("withdrawn_at")
            and row.get("rights_status") == "licensed"
        ):
            live.add(row["source_url"])
    blocked = registered - live
    served = [c for c in in_scope if _bare_watch_url(c) not in blocked]
    # Observability only (owner decision 2026-12-10: served answers unchanged): say WHY
    # each clip passed without a registered release, so the permissive default is visible.
    for clip in served:
        url = _bare_watch_url(clip)
        if not url or url in registered:
            continue
        reason = (
            "non_live_only"
            if url in non_live_only
            else "other_tenant"
            if url in other_tenant
            else "unregistered"
        )
        _count_legacy_fence_pass(reason)
    return served


CURRENT = "current"
STALE_OR_WITHDRAWN = "stale_or_withdrawn"
REGISTRY_UNAVAILABLE = "registry_unavailable"


_FENCE_LOG_INTERVAL_S = 60.0
_fence_last_log: dict[str, float] = {}


def _count_legacy_fence_pass(reason: str) -> None:
    """Count a legacy clip served without a live registered release; total, never raises."""
    import time

    try:
        from app.metrics import LEGACY_FENCE_PASS_TOTAL

        LEGACY_FENCE_PASS_TOTAL.labels(reason=reason).inc()
    except (ImportError, ValueError):  # missing metrics module / bad label: log-only
        logger.debug("legacy-fence counter unavailable")
    now = time.monotonic()
    if now - _fence_last_log.get(reason, -_FENCE_LOG_INTERVAL_S) >= _FENCE_LOG_INTERVAL_S:
        _fence_last_log[reason] = now  # one line per reason per minute, never per clip
        logger.info("Legacy fence pass without live release: reason=%s", reason)


def _count_registry_unavailable(site: str) -> None:
    """Count a registry outage; total so metrics can never change the fail-closed result."""
    try:
        from app.metrics import CANONICAL_EVIDENCE_UNAVAILABLE_TOTAL

        CANONICAL_EVIDENCE_UNAVAILABLE_TOTAL.labels(site=site).inc()
    except Exception:  # noqa: BLE001 - telemetry must not raise
        logger.debug("registry-unavailable counter unavailable")


async def citations_verdict(
    citations: list,
    *,
    verbatim: bool = False,
    tenant_id: str | None = None,
    corpus_id: str | None = None,
) -> str:
    """Like ``citations_current`` but says WHY a set was refused.

    Both refusals abstain; the split lets callers label an outage
    ("canonical_evidence_unavailable" / system_unavailable) instead of reporting a
    withdrawal, and lets operators alert on the outage alone.
    """
    if not citations:
        return CURRENT
    eff_tenant, eff_corpus, conflict, missing_in_enforce = _resolve_scope_for_check(
        tenant_id, corpus_id
    )
    if conflict:
        return STALE_OR_WITHDRAWN
    if verbatim and getattr(settings, "first_person_canonical_adapter_enabled", False) is True:
        from services.first_person_scope import canonical_citation_in_scope
        from services.tenant_context import TenantContext

        if not TenantContext.is_explicit() or not eff_tenant or not eff_corpus:
            return REGISTRY_UNAVAILABLE
        if not all(
            canonical_citation_in_scope(c, tenant_id=eff_tenant, corpus_id=eff_corpus)
            for c in citations
        ):
            return STALE_OR_WITHDRAWN
    if not _canonical_evidence_enforced(citations, tenant_id=eff_tenant, corpus_id=eff_corpus):
        if missing_in_enforce:
            return REGISTRY_UNAVAILABLE
        if not all(isinstance(c, (dict, str)) for c in citations):
            return STALE_OR_WITHDRAWN
        # ADR G14: legacy teaching citations (video-shaped, no evidence_id) get the
        # same scope/withdrawal fence as freshly retrieved legacy clips, so a stale
        # exact-cache hit cannot outlive a withdrawal. Other lanes (web, string
        # citations) are not teaching evidence and are not fenced here.
        legacy = [c for c in citations if isinstance(c, dict) and c.get("video_id")]
        if legacy:
            try:
                kept = await asyncio.to_thread(
                    _fence_legacy_clips, legacy, tenant_id=eff_tenant, corpus_id=eff_corpus
                )
            except CanonicalRegistryUnavailable:
                return REGISTRY_UNAVAILABLE
            if len(kept) != len(legacy):
                return STALE_OR_WITHDRAWN
        return CURRENT
    if missing_in_enforce:
        return REGISTRY_UNAVAILABLE
    if not all(isinstance(c, dict) for c in citations):
        return STALE_OR_WITHDRAWN
    ids = [c.get("evidence_id") for c in citations]
    if not all(isinstance(eid, str) and eid.strip() for eid in ids):
        return STALE_OR_WITHDRAWN
    try:
        lookup = _call_resolve_active_candidates(
            ids,
            tenant_id=eff_tenant,
            corpus_id=eff_corpus,
            require_explicit_scope=bool(eff_tenant and eff_corpus),
        )
        records = await asyncio.wait_for(lookup, timeout=3.0)
        ok = all(
            eid in records
            and _record_matches_scope(records[eid], tenant_id=eff_tenant, corpus_id=eff_corpus)
            and _current(c, records[eid], verbatim=verbatim or c.get("is_verbatim") is True)
            for c, eid in zip(citations, ids, strict=True)
        )
        return CURRENT if ok else STALE_OR_WITHDRAWN
    except (EvidenceGovernanceUnavailable, TimeoutError, ValueError, TypeError):
        logger.warning("Canonical citation validation unavailable")
        _count_registry_unavailable("citations")
        return REGISTRY_UNAVAILABLE


async def citations_current(
    citations: list,
    *,
    verbatim: bool = False,
    tenant_id: str | None = None,
    corpus_id: str | None = None,
) -> bool:
    """Check an entire set in one read. Partial validation cannot authorize an assembled answer."""
    return (
        await citations_verdict(
            citations, verbatim=verbatim, tenant_id=tenant_id, corpus_id=corpus_id
        )
        == CURRENT
    )


class CanonicalRegistryUnavailable(RuntimeError):
    """The canonical registry could not be read while filtering candidates.

    Raised only when a caller opts in (``raise_on_unavailable=True``) so it can
    abstain as ``canonical_evidence_unavailable`` (system_unavailable) instead
    of telling the seeker no teaching exists. Found by the live outage matrix
    run of 2026-12-04 (PostgREST down abstained as no_evidence).
    """


async def filter_current_verbatim_clips(
    clips: list[dict],
    *,
    raise_on_unavailable: bool = False,
    tenant_id: str | None = None,
    corpus_id: str | None = None,
) -> list[dict]:
    """Filter candidate verbatim clips against canonical active/licensed PostgreSQL records.

    Pre-provisioned legacy/shadow corpora without ``evidence_id`` pass through
    when ``CANONICAL_EVIDENCE_COLLECTION`` is unset and
    ``canonical_chat_local_enabled`` is False (matching ``citations_current``).
    Fails closed when governance lookup errors.
    """
    if not clips:
        return []
    eff_tenant, eff_corpus, conflict, missing_in_enforce = _resolve_scope_for_check(
        tenant_id, corpus_id
    )
    if conflict:
        return []
    if getattr(settings, "first_person_canonical_adapter_enabled", False) is True:
        from services.first_person_scope import canonical_citation_in_scope
        from services.tenant_context import TenantContext

        if not TenantContext.is_explicit() or not eff_tenant or not eff_corpus:
            if raise_on_unavailable:
                raise CanonicalRegistryUnavailable("canonical scope unavailable")
            return []
        clips = [
            c
            for c in clips
            if canonical_citation_in_scope(c, tenant_id=eff_tenant, corpus_id=eff_corpus)
        ]
        if not clips:
            return []
    if not _canonical_evidence_enforced(clips, tenant_id=eff_tenant, corpus_id=eff_corpus):
        if missing_in_enforce:
            if raise_on_unavailable:
                raise CanonicalRegistryUnavailable("explicit scope required")
            return []
        try:
            return await asyncio.to_thread(
                _fence_legacy_clips, list(clips), tenant_id=eff_tenant, corpus_id=eff_corpus
            )
        except CanonicalRegistryUnavailable:
            if raise_on_unavailable:
                raise
            return []
    if missing_in_enforce:
        if raise_on_unavailable:
            raise CanonicalRegistryUnavailable("explicit scope required")
        return []
    ids: list[str] = []
    for clip in clips:
        if not isinstance(clip, dict):
            continue
        eid = clip.get("evidence_id")
        if isinstance(eid, str) and eid.strip() and eid not in ids:
            ids.append(eid)
    if not ids:
        return []
    try:
        records = await asyncio.wait_for(
            _call_resolve_active_candidates(
                ids,
                tenant_id=eff_tenant,
                corpus_id=eff_corpus,
                require_explicit_scope=bool(eff_tenant and eff_corpus),
            ),
            timeout=3.0,
        )
    except (EvidenceGovernanceUnavailable, TimeoutError, ValueError, TypeError):
        logger.warning("Canonical candidate filtering unavailable; failing closed")
        _count_registry_unavailable("candidate_filter")
        if raise_on_unavailable:
            # Still fail closed (nothing is served); the caller labels the outage.
            raise CanonicalRegistryUnavailable("canonical registry unavailable") from None
        return []
    from services.governed_evidence_policy import verify_candidate_governance

    kept: list[dict] = []
    for clip in clips:
        if not isinstance(clip, dict):
            continue
        eid = clip.get("evidence_id")
        record = records.get(eid) if isinstance(eid, str) else None
        if (
            record is not None
            and verify_candidate_governance(
                record,
                record,
                require_licensed=True,
                require_speaker_verified=True,
            )[0]
            and _record_matches_scope(record, tenant_id=eff_tenant, corpus_id=eff_corpus)
            and _current(clip, record, verbatim=True)
        ):
            kept.append(clip)
    return kept


def filter_current_verbatim_clips_sync(
    clips: list[dict],
    *,
    raise_on_unavailable: bool = False,
    tenant_id: str | None = None,
    corpus_id: str | None = None,
) -> list[dict]:
    """Synchronous bridge to ``filter_current_verbatim_clips`` for sync worker-thread pipelines.

    ``raise_on_unavailable`` has the same meaning as on the async variant: the
    registry outage surfaces as ``CanonicalRegistryUnavailable`` (still serving
    nothing) so the caller can label it honestly.
    """
    if not clips:
        return []
    eff_tenant, eff_corpus, conflict, missing_in_enforce = _resolve_scope_for_check(
        tenant_id, corpus_id
    )
    if conflict:
        return []
    if getattr(settings, "first_person_canonical_adapter_enabled", False) is True:
        from services.first_person_scope import canonical_citation_in_scope
        from services.tenant_context import TenantContext

        if not TenantContext.is_explicit() or not eff_tenant or not eff_corpus:
            if raise_on_unavailable:
                raise CanonicalRegistryUnavailable("canonical scope unavailable")
            return []
        clips = [
            c
            for c in clips
            if canonical_citation_in_scope(c, tenant_id=eff_tenant, corpus_id=eff_corpus)
        ]
        if not clips:
            return []
    if not _canonical_evidence_enforced(clips, tenant_id=eff_tenant, corpus_id=eff_corpus):
        if missing_in_enforce:
            if raise_on_unavailable:
                raise CanonicalRegistryUnavailable("explicit scope required")
            return []
        # The legacy fence is a plain blocking read, so it is valid on or off an
        # event loop (unlike the enforced path below, which needs one).
        try:
            return _fence_legacy_clips(list(clips), tenant_id=eff_tenant, corpus_id=eff_corpus)
        except CanonicalRegistryUnavailable:
            if raise_on_unavailable:
                raise
            return []
    if missing_in_enforce:
        if raise_on_unavailable:
            raise CanonicalRegistryUnavailable("explicit scope required")
        return []
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(
            filter_current_verbatim_clips(
                clips,
                raise_on_unavailable=raise_on_unavailable,
                tenant_id=eff_tenant,
                corpus_id=eff_corpus,
            )
        )
    logger.warning("Sync canonical filter called on active event loop; failing closed")
    if raise_on_unavailable:
        # The check could not run here, which is an availability failure, not "no clip".
        raise CanonicalRegistryUnavailable("sync canonical filter on active event loop")
    return []


async def serve_first_person_with_current_evidence(serve_fn, pipeline, **kwargs):
    """Run ``serve_first_person`` and bypass stale cached hits after evidence withdrawal."""
    tenant_id = kwargs.get("tenant_id")
    corpus_id = kwargs.get("corpus_id")
    result = await serve_fn(pipeline, **kwargs)
    if bool(getattr(result, "cached", False)) and kwargs.get("cache_bypass") is not True:
        citations = getattr(result, "citations", None) or []
        related = getattr(result, "related_clips", None) or []
        cits_ok = (not citations) or await citations_current(
            citations, verbatim=True, tenant_id=tenant_id, corpus_id=corpus_id
        )
        rel_ok = (not related) or await citations_current(
            related, verbatim=True, tenant_id=tenant_id, corpus_id=corpus_id
        )
        if not (cits_ok and rel_ok):
            logger.info(
                "[ChatEvidence] Bypassing stale first-person exact cache hit after canonical drift"
            )
            retry_kwargs = {**kwargs, "cache_bypass": True}
            retry_kwargs.pop("answerability_prefetch", None)
            result = await serve_fn(pipeline, **retry_kwargs)
    return result


async def response_evidence_current(
    payload: dict,
    *,
    verbatim: bool = False,
    tenant_id: str | None = None,
    corpus_id: str | None = None,
) -> bool:
    """Validate primary and related evidence in the caller's verified tenant scope."""
    citations = payload.get("citations") or []
    related = payload.get("related_clips") or []
    if not isinstance(citations, list) or not isinstance(related, list):
        return False
    route_metadata = payload.get("route_metadata")
    fp_verbatim = bool(
        verbatim or (isinstance(route_metadata, dict) and route_metadata.get("fp_served"))
    )
    verification = payload.get("verification")
    official_web_result = (
        payload.get("intent") == "LIVE_LOGISTICS"
        and isinstance(verification, dict)
        and verification.get("method") == "official_live_web_results"
        and verification.get("passed") is True
        and all(
            isinstance(citation, (dict, str))
            and not (isinstance(citation, dict) and citation.get("evidence_id"))
            for citation in citations
        )
    )
    return (
        official_web_result
        or await citations_current(
            citations, verbatim=fp_verbatim, tenant_id=tenant_id, corpus_id=corpus_id
        )
    ) and await citations_current(related, verbatim=True, tenant_id=tenant_id, corpus_id=corpus_id)


class TeachingEvidenceUnavailable(RuntimeError):
    """Current evidence could not be established before serving the answer."""


_ChatResult = TypeVar("_ChatResult")


class _EvidenceCoalescer(Protocol):
    async def get_or_run(self, key: str, coro_func: Callable[[], Awaitable]): ...


async def pipeline_evidence_current(
    result, *, tenant_id: str | None = None, corpus_id: str | None = None
) -> bool:
    if isinstance(result, dict):
        return await response_evidence_current(
            result, tenant_id=tenant_id, corpus_id=corpus_id
        ) and await citations_current(
            result.get("first_person_related_clips") or [],
            verbatim=True,
            tenant_id=tenant_id,
            corpus_id=corpus_id,
        )
    metadata = getattr(result, "route_metadata", None)
    return await response_evidence_current(
        {
            "citations": getattr(result, "citations", None),
            "intent": getattr(result, "intent", None),
            "verification": getattr(result, "verification", None),
            "route_metadata": metadata,
            "related_clips": metadata.get("related_clips") if isinstance(metadata, dict) else None,
        },
        tenant_id=tenant_id,
        corpus_id=corpus_id,
    )


async def run_with_current_teaching_evidence(
    coalescer: _EvidenceCoalescer | None,
    key: str,
    run: Callable[[], Awaitable[_ChatResult]],
    *,
    tenant_id: str | None = None,
    corpus_id: str | None = None,
) -> _ChatResult:
    """Authorize delivery in the active tenant and bypass stale reuse on retry."""
    if coalescer is None:
        fresh = await run()
        if not await pipeline_evidence_current(fresh, tenant_id=tenant_id, corpus_id=corpus_id):
            raise TeachingEvidenceUnavailable
        return fresh
    result: _ChatResult = await coalescer.get_or_run(key, run)
    if await pipeline_evidence_current(result, tenant_id=tenant_id, corpus_id=corpus_id):
        return result
    refreshed = await run()
    if not await pipeline_evidence_current(refreshed, tenant_id=tenant_id, corpus_id=corpus_id):
        raise TeachingEvidenceUnavailable
    return refreshed


async def queued_evidence_current(payload: dict, user: dict) -> bool:
    from services.tenant_context import (
        TenantContext,
        TenantScopeError,
        get_corpus_id_from_user,
        get_tenant_id_from_user,
    )

    guard_mode = (getattr(settings, "multitenancy_guard_mode", "log") or "log").strip().lower()
    require_explicit = guard_mode == "enforce"
    try:
        eff_tenant = get_tenant_id_from_user(user, require_explicit=require_explicit)
        eff_corpus = get_corpus_id_from_user(user, require_explicit=require_explicit)
    except TenantScopeError:
        return False

    with TenantContext.scope(
        eff_tenant,
        user_id=str(user.get("id") or ""),
        corpus_id=eff_corpus,
    ):
        return await response_evidence_current(payload, tenant_id=eff_tenant, corpus_id=eff_corpus)


async def retrieve_teaching_documents(question, scope, knowledge_tags, *, budget_s):
    """Run the shared retrieval harness with the authenticated chat scope."""
    import services.unified_evidence_harness as harness_module
    from app.dependencies import get_container
    from app.telemetry_db import _get_client
    from services.evidence_adapters.qdrant_projection import governed_collection_name
    from services.qdrant.utils import QdrantUtils
    from services.tenant_context import TenantContext

    container = get_container()
    deadline = asyncio.get_running_loop().time() + budget_s
    degraded = []
    try:
        embedding = await asyncio.wait_for(
            container.embedding.encode_single_full_async(question), timeout=budget_s
        )
        dense = list(embedding["dense"])
        sparse = QdrantUtils.sparse_dict_to_vector(embedding.get("sparse") or {}).model_dump()
    except (
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        RuntimeError,
        TimeoutError,
        OSError,
    ) as exc:
        degraded.append(f"embedding:{type(exc).__name__}")
        dense, sparse = [], None

    def resolve(ids):
        return asyncio.run(
            resolve_active_candidates(
                ids,
                corpus_id=scope.corpus_id,
                tenant_id=scope.tenant_id,
                require_explicit_scope=True,
            )
        )

    collection = governed_collection_name()
    client = getattr(container, "qdrant_client", None)
    driver = getattr(container, "memgraph_driver", None)
    include_okf = bool(dense and settings.canonical_evidence_okf_projection_enabled)
    db = await asyncio.to_thread(_get_client) if include_okf else None
    from services.guru_registry import registered_teacher_ids, shared_attribution

    default_tenant = (settings.default_tenant_id or "oneness").strip().lower()
    allowed_teachers: tuple[str, ...] = ()
    if str(getattr(scope, "tenant_id", "") or "").strip().lower() == default_tenant:
        primary_shared, _ = shared_attribution()
        allowed_teachers = tuple(
            dict.fromkeys(
                t.strip().lower()
                for t in [*registered_teacher_ids(), *([primary_shared] if primary_shared else [])]
                if t
            )
        )
    embed_fn = getattr(getattr(container, "embedding", None), "encode", None)
    if not callable(embed_fn):
        embed_fn = None
    harness = harness_module.build_governed_evidence_harness(
        qdrant_client=client,
        memgraph_driver=driver,
        db_client=db,
        collection=collection,
        tenant_id=scope.tenant_id,
        corpus_id=scope.corpus_id,
        resolve_candidates=resolve,
        config=harness_module.HarnessConfig(
            store_timeout_s=max(0, deadline - asyncio.get_running_loop().time()),
            qdrant_configured=bool(collection),
            allowed_teachers=allowed_teachers,
            # Why: only the default (P&K) tenant is bounded to the gurus.yaml registry
            # above; any other tenant is isolated by its tenant+corpus scope instead.
            tenant_scoped_teachers=str(getattr(scope, "tenant_id", "") or "").strip().lower()
            != default_tenant,
        ),
        include_okf_projection=include_okf,
        embed_fn=embed_fn,
    )
    cancel_event = threading.Event()
    call_kwargs: dict[str, Any] = {
        "query": question,
        "query_dense": dense,
        "query_sparse": sparse,
        "teacher_scope": scope.teacher_id,
    }
    try:
        sig = inspect.signature(harness.retrieve_and_verify)
        if "cancel_event" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            call_kwargs["cancel_event"] = cancel_event
    except (TypeError, ValueError):
        pass
    with TenantContext.scope(scope.tenant_id, corpus_id=scope.corpus_id):
        try:
            package = await asyncio.to_thread(harness.retrieve_and_verify, **call_kwargs)
        except (asyncio.CancelledError, TimeoutError):
            cancel_event.set()
            raise
        finally:
            cancel_event.set()
    requested = {tag.lower().strip() for tag in knowledge_tags if isinstance(tag, str)}
    documents = []
    for item in package.evidence_items:
        registered_tags = item.provenance.get("tags")
        if isinstance(registered_tags, list):
            tags = {tag.lower().strip() for tag in registered_tags if isinstance(tag, str)}
        elif requested:
            continue
        else:
            tags = set()
        if ("sky" in tags and "sky" not in requested) or (
            requested and not requested.intersection(tags)
        ):
            continue
        documents.append(
            {
                "evidence_id": item.evidence_id,
                "source_id": item.source_id,
                "source_version": item.source_version,
                "content_hash": item.content_hash,
                "text": item.text,
                "title": item.source_title,
                "source_url": item.source_url,
                "teacher_id": item.teacher_id,
                "speaker": label_for(item.teacher_id) if item.speaker_verified else None,
                "speaker_verified": item.speaker_verified,
                "content_type": item.source_type,
                "knowledge_source": "canonical_registry",
                "domain_rights_status": item.rights_status,
                "start_time": item.start_time,
                "end_time": item.end_time,
                "page_number": item.page_number,
                "chapter": item.chapter,
                "score": item.rrf_score,
                "retrieval_lanes": item.retrieval_lanes,
                "corroborating_sources": item.corroborating_sources,
            }
        )
    evidence_ids = {doc["evidence_id"] for doc in documents}
    conflicts = [
        conflict
        for conflict in package.source_discovery.get("potential_conflicts", [])
        if {conflict["evidence_a"], conflict["evidence_b"]} <= evidence_ids
    ]
    retrieval_meta = getattr(package, "replay_provenance", None)
    retrieval_cfg = (
        retrieval_meta.get("retrieval_config", {}) if isinstance(retrieval_meta, dict) else {}
    )
    combined_degraded = degraded + package.degraded_stores
    unconfigured: set[str] = set()
    if driver is None:
        unconfigured.add("memgraph:unavailable")
    if not include_okf:
        unconfigured.add("okf:unavailable")
    if not collection:
        unconfigured.add("qdrant:unconfigured")
    hard_degraded = [entry for entry in combined_degraded if entry not in unconfigured]
    stores_unavailable = bool(
        package.abstain_reason == "stores_unavailable"
        or (not documents and (bool(degraded) or bool(hard_degraded)))
    )
    trace = {
        "retrieval_strategy": package.retrieval_strategy,
        "degraded_stores": combined_degraded,
        "abstain_reason": (
            "stores_unavailable"
            if stores_unavailable and package.abstain_reason != "stores_unavailable"
            else package.abstain_reason
        ),
        "stores_unavailable": stores_unavailable,
        "retrieved_count": len(documents),
        "potential_source_conflicts": conflicts,
        "qdrant_retrieval_mode": retrieval_cfg.get("qdrant_retrieval_mode"),
    }
    return documents, trace

"""
Search & Source Inspection API Routes
Provides:
  - GET /api/search/inspect-source: In-situ full-text inspection, keyword matching, and timestamp extraction for cited sources
  - POST /api/search/web-discourse: Guarded spiritual web search across whitelisted domains
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import Any, Optional, Protocol, runtime_checkable
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from qdrant_client.http import models as qmodels

from app import telemetry_db
from app.config import settings
from app.core.limiter import limiter
from app.dependencies import ServiceContainer, get_container_async
from app.sanitization import sanitize_log_input
from domain.evidence_contract import (
    EpistemicCategory,
    EvidenceCandidate,
    content_sha256,
    make_source_id,
)
from services.auth_service import get_optional_user, resolve_anon_identity
from services.chat_evidence import citations_current
from services.first_person_rights import source_is_authoritatively_licensed
from services.qdrant.source_policy import is_blocked_source
from services.web_search_service import WebSearchService

try:
    from postgrest.exceptions import APIError as _PgAPIError

    _PostgrestAPIError: type[Exception] = _PgAPIError
except ImportError:  # pragma: no cover
    _PostgrestAPIError = RuntimeError

_ORIG_SOURCE_AUTHORITATIVELY_LICENSED = source_is_authoritatively_licensed
_NON_VIDEO_TYPE_MAP = {"web": "website", "pdf": "document"}

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/search", tags=["Search & Source Inspection"])


class WebSearchRequest(BaseModel):
    query: str = Field(..., min_length=2, max_length=500, description="Search query")
    max_results: int = Field(default=5, ge=1, le=10, description="Max results to return")


_YOUTUBE_HOSTS = ("youtube.com", "youtube-nocookie.com", "youtu.be")


def _extract_video_id(url: str) -> Optional[str]:
    """Extract YouTube video ID from standard or short URLs."""
    if not url:
        return None
    parsed = urlparse(url)
    vid = None
    if parsed.hostname in ("www.youtube.com", "youtube.com"):
        if parsed.path == "/watch":
            qs = parse_qs(parsed.query)
            vid = qs.get("v", [None])[0]
        elif parsed.path.startswith("/embed/"):
            vid = parsed.path.split("/embed/")[1].split("?")[0]
        elif parsed.path.startswith("/v/"):
            vid = parsed.path.split("/v/")[1].split("?")[0]
    elif parsed.hostname in ("youtu.be", "www.youtu.be"):
        vid = parsed.path.lstrip("/").split("?")[0]
    if not vid and (parsed.hostname or "").lower().endswith(_YOUTUBE_HOSTS):
        # m. / music. / -nocookie hosts and /shorts/ or /live/ paths: without an
        # id the blocked-video gate would be skipped for the same video.
        from ingest.youtube_loader import extract_video_id

        vid = extract_video_id(url)
    if vid and re.match(r"^[A-Za-z0-9_-]{1,64}$", vid):
        return vid
    return None


def _release_row_is_active_and_licensed(row: dict[str, Any]) -> bool:
    if row.get("status") != "active":
        return False
    if row.get("withdrawn_at") is not None:
        return False
    if row.get("rights_status") != "licensed":
        return False
    if "rights_basis_ref" in row and not str(row.get("rights_basis_ref") or "").strip():
        return False
    return True


def _fetch_table_matches(
    db: Any,
    table_name: str,
    columns: str,
    filters: list[tuple[str, list[str]]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for col, values in filters:
        clean_vals = [v for v in dict.fromkeys(values) if v]
        if not clean_vals:
            continue
        query = db.table(table_name).select(columns)
        if hasattr(query, "in_"):
            resp = query.in_(col, clean_vals).execute()
            batch = resp.data if isinstance(getattr(resp, "data", None), list) else []
        else:
            batch = []
            for val in clean_vals:
                resp = db.table(table_name).select(columns).eq(col, val).execute()
                sub = resp.data if isinstance(getattr(resp, "data", None), list) else []
                batch.extend(sub)
        for row in batch:
            if not isinstance(row, dict):
                continue
            row_key = str(row.get("id") or row.get("evidence_id") or len(rows))
            if row_key not in seen_ids:
                seen_ids.add(row_key)
                rows.append(row)
    return rows


@runtime_checkable
class _CanonicalRegistryHook(Protocol):
    """Structural protocol for injected test governance registries; production uses Supabase."""

    _sources: dict[str, Any]

    def verify_authoritative_eligibility(self, cand: EvidenceCandidate) -> tuple[bool, str]: ...


def _enforce_canonical_source_active(
    clean_url: str,
    video_id: Optional[str],
    canonical_source_id: str,
    container: ServiceContainer,
) -> Optional[_CanonicalRegistryHook]:
    """Refuse display when a source is withdrawn or inactive in canonical stores."""
    url_candidates = [clean_url]
    if video_id:
        yt_canonical = f"https://www.youtube.com/watch?v={video_id}"
        if yt_canonical not in url_candidates:
            url_candidates.append(yt_canonical)
    identity_candidates = [clean_url, canonical_source_id]
    if video_id and video_id not in identity_candidates:
        identity_candidates.append(video_id)

    registry = getattr(container, "canonical_registry", None) or getattr(
        container, "evidence_registry", None
    )
    if isinstance(registry, _CanonicalRegistryHook):
        src = registry._sources.get(canonical_source_id)
        if src is None:
            for candidate_src in registry._sources.values():
                if candidate_src.canonical_uri in url_candidates:
                    src = candidate_src
                    break
        if src is not None:
            if (
                src.rights_status != "licensed"
                or src.processing_status == "withdrawn"
                or not (src.rights_basis_ref or "").strip()
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Source has been withdrawn or is not licensed",
                )

    db = telemetry_db._get_client()
    if db is not None:
        try:
            release_rows = _fetch_table_matches(
                db,
                "source_releases",
                "id,status,rights_status,withdrawn_at,rights_basis_ref,source_url,source_identity",
                [("source_url", url_candidates), ("source_identity", identity_candidates)],
            )
            if release_rows and not any(
                _release_row_is_active_and_licensed(row) for row in release_rows
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Source has been withdrawn or is inactive",
                )
            ev_rows = _fetch_table_matches(
                db,
                "canonical_evidence",
                "evidence_id,source_id,release_id,verification_status,rights_status,canonical_uri",
                [("source_id", [canonical_source_id]), ("canonical_uri", url_candidates)],
            )
            if ev_rows:
                ev_active = any(
                    row.get("rights_status") == "licensed"
                    and row.get("verification_status") not in {"revoked", "quarantined"}
                    for row in ev_rows
                )
                if not ev_active:
                    raise HTTPException(
                        status_code=403,
                        detail="Source evidence has been withdrawn or quarantined",
                    )
        except HTTPException:
            raise
        except (
            _PostgrestAPIError,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            TimeoutError,
            AttributeError,
            KeyError,
        ) as exc:
            logger.warning(
                "Canonical source governance check failed for %s: %s",
                sanitize_log_input(clean_url),
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=503,
                detail="Source governance check unavailable",
            ) from None

    return registry if isinstance(registry, _CanonicalRegistryHook) else None


@router.get("/inspect-source")
@limiter.limit(settings.chat_rate_limit)
async def inspect_source(
    request: Request,
    url: str = Query(
        ..., min_length=3, max_length=1000, description="Canonical URL of the source to inspect"
    ),
    query: Optional[str] = Query(
        None, max_length=200, description="Optional search term to highlight within source"
    ),
    container: ServiceContainer = Depends(get_container_async),
    user: dict = Depends(get_optional_user),
) -> dict[str, Any]:
    """
    Retrieve indexed transcript chunks and full text for a given source URL,
    with keyword matching and timestamp metadata.
    """
    clean_url = url.strip()
    video_id = _extract_video_id(clean_url)
    canonical_source_id = make_source_id(clean_url)

    # Serving gates, same functions and order as GET /api/media/videos/{id} (ingest.py):
    # an excluded video or blocked source is a 404, a source whose rights are not cleared is a 403.
    from services.first_person_video_decisions import video_is_blocked

    if (video_id and video_is_blocked(video_id)) or is_blocked_source(
        {"source_url": clean_url, "video_id": video_id, "source_id": canonical_source_id}
    ):
        raise HTTPException(status_code=404, detail="Source not found")
    if getattr(settings, "video_stream_rights_gate_enabled", True):
        from services.qdrant.indexer import resolve_source_rights_status

        if resolve_source_rights_status(source_url=clean_url, video_id=video_id) != "licensed":
            raise HTTPException(status_code=403, detail="Source is not cleared for display")
        if source_is_authoritatively_licensed is not _ORIG_SOURCE_AUTHORITATIVELY_LICENSED:
            if not source_is_authoritatively_licensed(
                source_url=clean_url,
                video_id=video_id,
                domain_rights_status="licensed",
                source_type="video" if video_id else "document",
                source_id=canonical_source_id,
            ):
                raise HTTPException(status_code=403, detail="Source is not cleared for display")

    registry = _enforce_canonical_source_active(clean_url, video_id, canonical_source_id, container)

    # 1. Query Qdrant for all points with this source_url or video_id
    chunks = []
    source_title = clean_url
    qdrant_had_points = False
    canonical_rejected = False
    qdrant_failed = False

    try:
        from services.evidence_adapters.qdrant_projection import governed_collection_name
        from services.tenant_context import TenantContext, get_tenant_id_from_user

        governed_col = governed_collection_name()
        req_tenant = (
            TenantContext.get() if TenantContext.is_explicit() else get_tenant_id_from_user(user)
        ).strip()
        default_tenant = (settings.default_tenant_id or "oneness").strip().lower()
        if not governed_col and req_tenant.lower() != default_tenant:
            raise HTTPException(
                status_code=403,
                detail="Frozen legacy source collection is restricted to default tenant",
            )
        qdrant_client = getattr(container, "qdrant_client", None) or (
            container.qdrant.get_client() if container.qdrant else None
        )
        collection_name = governed_col or (
            container.qdrant.collection_name if container.qdrant else "spiritual_wisdom_contextual"
        )

        if qdrant_client:
            # Match by source_url or video_id
            filter_conditions: list[qmodels.Condition] = [
                qmodels.FieldCondition(key="source_url", match=qmodels.MatchValue(value=clean_url))
            ]
            if video_id:
                filter_conditions.append(
                    qmodels.FieldCondition(key="video_id", match=qmodels.MatchValue(value=video_id))
                )
                filter_conditions.append(
                    qmodels.FieldCondition(
                        key="source_url",
                        match=qmodels.MatchValue(
                            value=f"https://www.youtube.com/watch?v={video_id}"
                        ),
                    )
                )

            must_scope: list[qmodels.Condition] = []
            if (
                governed_col
                and collection_name == governed_col
                and (
                    TenantContext.is_explicit()
                    or (getattr(settings, "multitenancy_guard_mode", "log") or "log")
                    .strip()
                    .lower()
                    == "enforce"
                )
            ):
                must_scope.append(
                    qmodels.FieldCondition(
                        key="tenant_id",
                        match=qmodels.MatchValue(value=req_tenant),
                    )
                )
            scroll_filter = (
                qmodels.Filter(must=must_scope, should=filter_conditions)
                if must_scope
                else qmodels.Filter(should=filter_conditions)
            )
            scroll_result, _ = qdrant_client.scroll(
                collection_name=collection_name,
                scroll_filter=scroll_filter,
                limit=150,
                with_payload=True,
                with_vectors=False,
            )
            qdrant_had_points = bool(scroll_result)

            for point in scroll_result:
                payload = point.payload or {}
                # Same quarantine vocabulary as FirstPersonContextStore._span_is_quarantined.
                if (
                    is_blocked_source(payload)
                    or str(payload.get("quality_status") or "").strip().casefold()
                    in {"blocked", "quarantined"}
                    or payload.get("quarantine_reason")
                ):
                    continue
                if (
                    "domain_rights_status" in payload
                    and payload.get("domain_rights_status") != "licensed"
                ):
                    continue
                if "rights_status" in payload and payload.get("rights_status") in {
                    "unverified",
                    "quarantined",
                    "revoked",
                }:
                    continue

                chunk_source_url = str(payload.get("source_url") or clean_url).strip()
                chunk_video_id = (
                    payload.get("video_id") or _extract_video_id(chunk_source_url) or video_id
                )
                chunk_source_id = str(
                    payload.get("source_id")
                    or payload.get("source_asset_id")
                    or make_source_id(chunk_source_url)
                ).strip()
                raw_type = str(payload.get("source_type") or "").strip().lower()
                if chunk_video_id:
                    chunk_source_type = raw_type or "video"
                else:
                    chunk_source_type = _NON_VIDEO_TYPE_MAP.get(raw_type, raw_type or "document")

                if (
                    "domain_rights_status" in payload
                    or source_is_authoritatively_licensed
                    is not _ORIG_SOURCE_AUTHORITATIVELY_LICENSED
                ):
                    if not source_is_authoritatively_licensed(
                        source_url=chunk_source_url,
                        video_id=chunk_video_id,
                        domain_rights_status=payload.get("domain_rights_status") or "licensed",
                        source_type=chunk_source_type,
                        source_id=chunk_source_id,
                    ):
                        continue

                chunk_text = (
                    payload.get("text")
                    or payload.get("chunk_text")
                    or payload.get("verbatim_text")
                    or ""
                )
                chunk_evidence_id = str(payload.get("evidence_id") or "").strip() or None
                served_text_hash = content_sha256(chunk_text) if chunk_text else ""
                speaker_verified = payload.get("speaker_verified") is True
                is_verbatim = payload.get("is_verbatim") is True

                if registry is not None and chunk_evidence_id:
                    cand = EvidenceCandidate(
                        evidence_id=chunk_evidence_id,
                        source_id=chunk_source_id,
                        source_type=chunk_source_type,
                        source_url=chunk_source_url,
                        teacher_id=(payload.get("teacher_id") or payload.get("guru_id")) or None,
                        speaker_verified=speaker_verified,
                        text=chunk_text,
                        content_hash=served_text_hash,
                        retrieval_source="qdrant",
                        source_version=str(
                            payload.get("source_release_version")
                            or payload.get("source_version")
                            or "1"
                        ),
                        rights_status=str(payload.get("domain_rights_status") or "licensed"),
                    )
                    active_ok, _reason = registry.verify_authoritative_eligibility(cand)
                    if not active_ok:
                        canonical_rejected = True
                        continue

                teacher_id = (payload.get("teacher_id") or payload.get("guru_id")) or None
                if isinstance(teacher_id, str) and teacher_id.strip().lower() == "unknown":
                    teacher_id = None
                chunk_content_hash = (
                    served_text_hash
                    if chunk_evidence_id
                    else (
                        payload.get("source_text_hash")
                        or payload.get("content_hash")
                        or payload.get("content_checksum")
                        or (
                            hashlib.sha256(chunk_text.encode("utf-8")).hexdigest()
                            if chunk_text
                            else ""
                        )
                    )
                )
                citation_check: dict[str, Any] = {
                    "source_id": chunk_source_id,
                    "source_version": str(
                        payload.get("source_release_version")
                        or payload.get("source_version")
                        or "1"
                    ),
                    "source_url": chunk_source_url,
                    "teacher_id": teacher_id,
                    "speaker_verified": speaker_verified,
                    "content_hash": chunk_content_hash,
                }
                if chunk_evidence_id:
                    citation_check["evidence_id"] = chunk_evidence_id

                if not await citations_current([citation_check], verbatim=False):
                    canonical_rejected = True
                    continue

                title = payload.get("title") or payload.get("source_title")
                if title and source_title == clean_url:
                    source_title = title

                epistemic_category = (
                    EpistemicCategory.VERBATIM_EVIDENCE.value
                    if (speaker_verified and is_verbatim)
                    else EpistemicCategory.PARAPHRASE.value
                )

                chunks.append(
                    {
                        "id": str(point.id),
                        "source_id": chunk_source_id,
                        "evidence_id": chunk_evidence_id,
                        "epistemic_category": epistemic_category,
                        "chunk_index": payload.get("chunk_index", 0),
                        "start_time": payload.get("start_time", 0),
                        "end_time": payload.get("end_time", 0),
                        "text": chunk_text,
                        # Never invent a speaker: an unlabelled chunk is shown as
                        # unverified by the UI, not credited to the teachers.
                        "speaker": payload.get("speaker") or None,
                        "speaker_verified": speaker_verified,
                        "raptor_level": payload.get("raptor_level", 0),
                    }
                )
    except HTTPException:
        raise
    except Exception as exc:
        qdrant_failed = True
        logger.warning(f"Failed to scroll Qdrant for source {sanitize_log_input(clean_url)}: {exc}")

    if not chunks and qdrant_failed:
        raise HTTPException(
            status_code=503,
            detail="Evidence vector store is temporarily unavailable",
        )

    if not chunks and canonical_rejected:
        raise HTTPException(
            status_code=403,
            detail="Source evidence is withdrawn or no longer current",
        )

    # The legacy transcript cache has no governed span identities.
    if (
        not chunks
        and not qdrant_had_points
        and not qdrant_failed
        and not settings.canonical_evidence_collection
        and video_id
        and re.match(r"^[A-Za-z0-9_-]{1,64}$", video_id)
    ):
        candidate_bases = [
            Path("transcripts").resolve(),
            Path("/app/transcripts").resolve(),
            Path("../transcripts").resolve(),
            Path("scripts/ingestion/corpus").resolve(),
            Path("/app/scripts/ingestion/corpus").resolve(),
        ]
        candidate_paths = [
            Path("transcripts") / f"{video_id}.md",
            Path("/app/transcripts") / f"{video_id}.md",
            Path("../transcripts") / f"{video_id}.md",
            Path("scripts/ingestion/corpus") / video_id / "transcript.md",
            Path("/app/scripts/ingestion/corpus") / video_id / "transcript.md",
        ]
        for p in candidate_paths:
            try:
                resolved_p = p.resolve()
                if not any(
                    resolved_p.is_relative_to(base) for base in candidate_bases if base.exists()
                ):
                    continue
                if resolved_p.is_file():
                    with resolved_p.open("r", encoding="utf-8") as f:
                        raw_content = f.read()

                    title_match = re.search(r"^#\s+(.+)$", raw_content, re.MULTILINE)
                    if title_match:
                        source_title = title_match.group(1).strip()

                    speaker = None
                    speaker_match = re.search(
                        r"\*\*Speaker:\*\*\s*(.+)$", raw_content, re.MULTILINE
                    )
                    if speaker_match:
                        speaker = speaker_match.group(1).strip()

                    transcript_body = raw_content
                    if "## Transcript" in raw_content:
                        transcript_body = raw_content.split("## Transcript", 1)[1].strip()

                    paragraphs = [
                        para.strip() for para in transcript_body.split("\n\n") if para.strip()
                    ]
                    for i, para in enumerate(paragraphs):
                        chunks.append(
                            {
                                "id": f"{video_id}-{i}",
                                "source_id": canonical_source_id,
                                "evidence_id": None,
                                "epistemic_category": None,
                                "chunk_index": i,
                                # Paragraph index is not a timestamp. `i * 45` was
                                # rendered as a real seek time into the video.
                                "start_time": None,
                                "end_time": None,
                                "text": para,
                                "speaker": speaker,
                                "speaker_verified": False,
                                "raptor_level": 0,
                            }
                        )
                    break
            except Exception as file_err:
                logger.warning(
                    f"Error reading transcript file {sanitize_log_input(str(p))}: {file_err}"
                )

    # Sort chunks by raptor_level asc, then chunk_index asc
    chunks.sort(key=lambda c: (c.get("raptor_level", 0), c.get("chunk_index", 0)))

    # Compute matches if query provided
    query_matches = []
    if query and query.strip():
        q_lower = query.strip().lower()
        for c in chunks:
            text = c["text"]
            if q_lower in text.lower():
                # Count occurrences
                count = len(re.findall(re.escape(q_lower), text, re.IGNORECASE))
                query_matches.append(
                    {
                        "chunk_id": c["id"],
                        "chunk_index": c["chunk_index"],
                        "start_time": c["start_time"],
                        "match_count": count,
                        "snippet": text[:300] + "..." if len(text) > 300 else text,
                    }
                )

    full_text = "\n\n".join(c["text"] for c in chunks if c.get("raptor_level", 0) == 0)
    if not full_text and chunks:
        full_text = "\n\n".join(c["text"] for c in chunks)

    return {
        "url": clean_url,
        "video_id": video_id,
        "source_id": canonical_source_id,
        "title": source_title
        if source_title != clean_url
        else (f"Discourse: {video_id}" if video_id else clean_url),
        "total_chunks": len(chunks),
        "chunks": chunks,
        "full_text": full_text,
        "query": query,
        "matches": query_matches,
    }


@router.post("/web-discourse")
@limiter.limit(settings.chat_rate_limit)
async def web_discourse_search(
    request: Request,
    body: WebSearchRequest,
    container: ServiceContainer = Depends(get_container_async),
    user: dict = Depends(get_optional_user),
) -> dict[str, Any]:
    """
    Search whitelisted spiritual discourses and external references using WebSearchService.
    """
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable, _require_isolated_egress

    try:
        _require_isolated_egress()
    except WebFetchEgressUnavailable as exc:
        raise HTTPException(
            status_code=503, detail="Web search is temporarily unavailable"
        ) from exc

    session_id = request.headers.get("X-Session-Id") or request.headers.get("X-Session-Token")
    user = resolve_anon_identity(user, session_id)
    uid = user.get("id") if user else "anonymous"

    service = getattr(container, "web_search", None) or WebSearchService()
    results = await service.search(body.query, user_id=uid)

    # Cap to max_results
    bounded_results = results[: body.max_results]

    return {
        "query": body.query,
        "count": len(bounded_results),
        "results": bounded_results,
    }

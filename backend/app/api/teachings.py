"""Wisdom tips API — short teachings shown to users while an answer generates.

GET  /api/teachings/tips              — public; served from Redis (7-day TTL)
POST /api/admin/teachings/regenerate  — superuser only; rebuilds the cache now

Tips are harvested from the ingested corpus (Qdrant full-text scroll over a
set of doctrine topics), quality-filtered, and cached. If Qdrant or Redis is
unavailable the endpoint degrades to a curated static list — it never 500s.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from qdrant_client.http import models as qmodels
from qdrant_client.http.exceptions import ApiException

from app.config import settings
from app.dependencies import ServiceContainer, get_container_async
from app.sanitization import sanitize_log_input
from domain.evidence_contract import make_source_id
from services.auth_service import require_aal2
from services.chat_epistemic import classify_citation_epistemic_category
from services.chat_evidence import citations_current
from services.first_person_content_assessment import blocks_serving
from services.first_person_rights import source_is_authoritatively_licensed
from services.first_person_video_decisions import video_is_blocked
from services.guru_registry import canonical_guru_id, get_gurus, label_for, voice_teacher_labels
from services.okf_quality_filter import _LEAKAGE_RE
from services.qdrant.source_policy import is_blocked_source

logger = logging.getLogger(__name__)

router = APIRouter(tags=["teachings"])

TIPS_CACHE_KEY = "teachings:tips:v4"  # v4: curated best teachings of Sri Preethaji & Sri Krishnaji + narrative filtering
CURATED_TEACHINGS_KEY = "teachings:curated_library:v1"
TIPS_TTL_SECONDS = int(getattr(settings, "teachings_tips_ttl_seconds", 604_800))  # 7 days
TIP_MIN_CHARS = 50
TIP_MAX_CHARS = 400
TIP_COUNT = 15
SEED_TOPICS = [
    "beautiful state",
    "suffering",
    "inner truth",
    "meditation",
    "consciousness",
    "love",
    "presence",
    "gratitude",
    "oneness",
    "stillness",
]

DEFAULT_TEACHER = "Sri Preethaji & Sri Krishnaji"

# GURU-012 (H27): a tip credits a teacher only when it carries a locator that
# points back to the recording: a span/point id, or a YouTube video id plus a
# start time. Without one the tip is served with teacher "" (no credit).
_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _has_locator(tip: dict) -> bool:
    for key in ("span_id", "point_id"):
        value = tip.get(key)
        if isinstance(value, str) and value.strip():
            return True
    video_id = tip.get("video_id")
    start_ms = tip.get("start_ms")
    return (
        isinstance(video_id, str)
        and bool(_YOUTUBE_ID_RE.match(video_id))
        and isinstance(start_ms, int)
        and not isinstance(start_ms, bool)
        and start_ms >= 0
    )


# Invariant 3: no calibration profile exists, so nothing is ever claimed as a direct answer.
# Teachings are browse items, never an answer to a question: always "related, not direct".
DIRECTNESS = {"directness": "related_not_direct", "is_direct_answer": False}


def _credited(tip: dict) -> dict:
    """The tip as served: teacher credit kept only with a locator (GURU-012).

    Also stamps ``epistemic_category`` (row 26.3.6) via the shared chat classifier
    and explicit directness metadata (``is_direct_answer: False`` for waiting/curated tips).
    """
    if tip.get("teacher") and not _has_locator(tip):
        tip = {**tip, "teacher": ""}
    return {
        **tip,
        "epistemic_category": classify_citation_epistemic_category(tip),
        **DIRECTNESS,
    }


_NARRATIVE_STORY_RE = re.compile(
    r"\b(CEO|company|corporation|firm|business executive|colleague|coworker|"
    r"he said|she said|they said|one day|at work|boardroom|office|client|manager)\b",
    re.IGNORECASE,
)

# T1-03: these are assistant paraphrases, NOT recorded teacher words. They carry no
# teacher credit and no video id/timestamp locator, so a renderer must never present
# them as a quotation. Any text attributed to a teacher needs a verifiable locator.
CURATED_FALLBACK_TIPS = [
    {
        "id": "tip-1",
        "text": "For every day spent in suffering is a wasted day; every day lived in a beautiful state is life truly lived.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Beautiful State",
    },
    {
        "id": "tip-2",
        "text": "Let us have a spiritual vision for our inner state of being that becomes the very foundation on which you can build a beautiful life.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Vision & Purpose",
    },
    {
        "id": "tip-3",
        "text": "Every moment you are either in a beautiful state or a suffering state. Awareness of which state you are in is the first step of your awakening.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Awareness",
    },
    {
        "id": "tip-4",
        "text": "Suffering is born from division — division from oneself, from others, and from the universe. Healing and abundance are born from oneness.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Oneness",
    },
    {
        "id": "tip-5",
        "text": "Recognize that you are not just an isolated individual, but connected to a universal intelligence. When you live from that connection, life flows with grace and ease.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Universal Intelligence",
    },
    {
        "id": "tip-6",
        "text": "Do not fight your inner state. When you observe your feelings without judgment, suffering begins to dissolve on its own.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Inner Truth",
    },
    {
        "id": "tip-7",
        "text": "Suffering is not caused by what happens around you, but by your obsessive preoccupation with yourself. Shift attention from the self to connection, and your state shifts instantly.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Dissolving Suffering",
    },
    {
        "id": "tip-8",
        "text": "You do not need external circumstances to change before you can be happy. You have the power within you to meet every situation from a beautiful state.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Inner Freedom",
    },
    {
        "id": "tip-9",
        "text": "True leadership and love do not arise from a frantic, stressed mind, but flow naturally when you lead from deep connection with all life.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Connection",
    },
    {
        "id": "tip-10",
        "text": "With gentle attention to your breath and a softening of your heart, you can shift your entire inner experience in a single moment.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Meditation",
    },
    {
        "id": "tip-11",
        "text": "We often carry past grievances, hurts, and anxieties for decades. True freedom is the wisdom to drop the burden and arrive fully in the present.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Presence",
    },
    {
        "id": "tip-12",
        "text": "Our journey is to move from a suffering state to a beautiful state, from disconnection to connection, and from separation to Oneness.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Transformation",
    },
    {
        "id": "tip-13",
        "text": "The enlightened trust universal intelligence, knowing that all storms pass. Instead of reacting with panic, they remain anchored in stillness.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Stillness & Peace",
    },
    {
        "id": "tip-14",
        "text": "Like gold that mends broken pottery to make it even more precious, when you embrace your heartbreak with courage and compassion, your heart opens to even greater love.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Compassion",
    },
    {
        "id": "tip-15",
        "text": "A calm mind is not a silent mind; it is a mind that is no longer at war with what is.",
        "source": "paraphrase",
        "teacher": "",
        "category": "Calm Mind",
    },
]

_redis_client = None


def _get_redis():
    """Lazily create a small dedicated Redis client; None when unavailable."""
    global _redis_client
    if _redis_client is None:
        try:
            import redis

            client = redis.Redis.from_url(
                settings.redis_url, decode_responses=True, socket_timeout=2
            )
            client.ping()
            _redis_client = client
        except Exception as exc:  # cache is optional — tips still work without it
            logger.warning("Tips cache unavailable (redis): %s", exc)
            _redis_client = False
    return _redis_client or None


def _clean_tip_text(raw: str) -> str:
    from rag.nodes.generation import _clean_inline_citations

    text = _clean_inline_citations(raw or "")
    text = re.sub(r"\[Context:[^\]]*\]\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\[Potential Questions:[^\]]*\]\s*", "", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()


def _first_sentences(text: str, max_chars: int) -> str:
    """Trim an over-long chunk to its leading complete sentences.

    Corpus chunks are ~500 chars (rag_chunk_size), so most exceed a quote-sized
    tip — keep whole sentences up to the cap instead of discarding the chunk.
    """
    if len(text) <= max_chars:
        return text
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    kept = ""
    for sentence in sentences:
        if len(kept) + len(sentence) + 1 > max_chars:
            break
        kept = f"{kept} {sentence}".strip()
    return kept


def _looks_like_complete_thought(text: str) -> bool:
    # Reject LLM commentary, reasoning traces, or prompt artifacts
    if _LEAKAGE_RE.search(text):
        return False
    # Reject third-person narrative anecdotes (e.g. stories about corporate CEOs, coworkers)
    if _NARRATIVE_STORY_RE.search(text):
        return False
    return len(text) >= TIP_MIN_CHARS and text[-1] in ".!?…\"'”"


def _get_curated_library() -> list[dict]:
    """Retrieve the curated guru teachings library from Redis or fall back to defaults."""
    redis_client = _get_redis()
    if redis_client is not None:
        try:
            cached = redis_client.get(CURATED_TEACHINGS_KEY)
            if cached:
                return json.loads(cached)
        except Exception as exc:
            logger.warning("Curated teachings library read failed: %s", exc)
    return list(CURATED_FALLBACK_TIPS)


def _save_curated_library(teachings: list[dict]) -> None:
    redis_client = _get_redis()
    if redis_client is not None:
        try:
            redis_client.set(CURATED_TEACHINGS_KEY, json.dumps(teachings))
        except Exception as exc:
            logger.warning("Failed to save curated teachings library: %s", exc)


def _harvest_tip_pool(qdrant) -> list[dict]:
    """Scroll the corpus per doctrine topic and keep governed, quality sentences."""
    import concurrent.futures
    import hashlib

    from app import telemetry_db
    from services.qdrant.source_policy import VIDEO_ID_IN_SOURCE

    def _run_async_sync(coro):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(asyncio.run, coro).result(timeout=5.0)

    def _release_is_active(client: Any, source_url: str, video_id: str) -> bool:
        url_candidates = [
            u
            for u in (source_url, f"https://www.youtube.com/watch?v={video_id}" if video_id else "")
            if u
        ]
        id_candidates = [
            v for v in (source_url, video_id, make_source_id(source_url) if source_url else "") if v
        ]
        rows: list[dict[str, Any]] = []
        for col, vals in (("source_url", url_candidates), ("source_identity", id_candidates)):
            clean_vals = list(dict.fromkeys(vals))
            if not clean_vals:
                continue
            q = client.table("source_releases").select(
                "id,status,rights_status,withdrawn_at,rights_basis_ref"
            )
            resp = q.in_(col, clean_vals).execute() if hasattr(q, "in_") else None
            if resp is None:
                for val in clean_vals:
                    sub = (
                        client.table("source_releases")
                        .select("id,status,rights_status,withdrawn_at,rights_basis_ref")
                        .eq(col, val)
                        .execute()
                    )
                    if isinstance(getattr(sub, "data", None), list):
                        rows.extend(sub.data)
            elif isinstance(getattr(resp, "data", None), list):
                rows.extend(resp.data)
        if not rows:
            return True
        return any(
            isinstance(r, dict)
            and r.get("status") == "active"
            and r.get("withdrawn_at") is None
            and r.get("rights_status") == "licensed"
            and ("rights_basis_ref" not in r or bool(str(r.get("rights_basis_ref") or "").strip()))
            for r in rows
        )

    db_client = telemetry_db._get_client()
    release_cache: dict[tuple[str, str], bool] = {}

    pool: list[dict] = []
    seen: set[str] = set()
    for topic in SEED_TOPICS:
        try:
            rows = qdrant.scroll_content(topic, limit=25)
        except (
            ApiException,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            TimeoutError,
            AttributeError,
        ) as exc:
            logger.debug(
                "Tip harvest for topic '%s' failed: %s", sanitize_log_input(str(topic)), exc
            )
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw_meta = row.get("metadata")
            meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
            raw_content = row.get("content") or row.get("text") or meta.get("verbatim_text") or ""
            text = _first_sentences(_clean_tip_text(str(raw_content)), TIP_MAX_CHARS)
            fingerprint = text[:80].lower()
            if not _looks_like_complete_thought(text) or fingerprint in seen:
                continue

            source_url = str(row.get("source_url") or meta.get("source_url") or "").strip()
            video_id = str(meta.get("video_id") or row.get("video_id") or "").strip()
            if not video_id and source_url:
                match = VIDEO_ID_IN_SOURCE.search(source_url)
                if match:
                    video_id = match.group(1)

            combined_meta = {
                **meta,
                **({"source_url": source_url} if source_url else {}),
                **({"video_id": video_id} if video_id else {}),
            }
            if is_blocked_source(combined_meta) or (video_id and video_is_blocked(video_id)):
                continue

            qstatus = (
                str(meta.get("quality_status") or row.get("quality_status") or "")
                .strip()
                .casefold()
            )
            qreason = str(
                meta.get("quarantine_reason") or row.get("quarantine_reason") or ""
            ).strip()
            if qstatus in {"blocked", "quarantined"} or bool(qreason):
                continue

            has_domain_rights = "domain_rights_status" in meta or "domain_rights_status" in row
            domain_rights_status = (
                meta.get("domain_rights_status")
                if "domain_rights_status" in meta
                else row.get("domain_rights_status")
            )
            if has_domain_rights and domain_rights_status != "licensed":
                continue

            raw_rights = (
                meta.get("rights_status") if "rights_status" in meta else row.get("rights_status")
            )
            if raw_rights is not None and raw_rights in {"unverified", "quarantined", "revoked"}:
                continue

            eff_url = source_url or (
                f"https://www.youtube.com/watch?v={video_id}" if video_id else ""
            )
            raw_stype = str(meta.get("source_type") or row.get("source_type") or "").strip().lower()
            if video_id:
                eff_type = raw_stype or "video"
            else:
                eff_type = {"web": "website", "pdf": "document"}.get(
                    raw_stype, raw_stype or "document"
                )
            eff_sid = str(
                meta.get("source_id") or row.get("source_id") or meta.get("source_asset_id") or ""
            ).strip() or (make_source_id(eff_url) if eff_url else "")

            if video_id or source_url:
                if not source_is_authoritatively_licensed(
                    source_url=eff_url,
                    video_id=video_id or None,
                    domain_rights_status=domain_rights_status,
                    source_type=eff_type,
                    source_id=eff_sid or None,
                ):
                    continue

            if db_client is not None and (eff_url or video_id):
                cache_key = (eff_url, video_id)
                if cache_key not in release_cache:
                    try:
                        release_cache[cache_key] = _release_is_active(db_client, eff_url, video_id)
                    except (
                        OSError,
                        RuntimeError,
                        ValueError,
                        TypeError,
                        TimeoutError,
                        AttributeError,
                    ):
                        release_cache[cache_key] = False
                if not release_cache[cache_key]:
                    continue

            evidence_id = str(meta.get("evidence_id") or row.get("evidence_id") or "").strip()
            speaker_verified = (
                meta.get("speaker_verified") is True or row.get("speaker_verified") is True
            )
            if (
                evidence_id
                or (settings.canonical_evidence_collection or "").strip()
                or getattr(settings, "canonical_chat_local_enabled", False)
                or getattr(citations_current, "__module__", "") != "services.chat_evidence"
            ):
                raw_tid = (
                    meta.get("teacher_id")
                    or meta.get("guru_id")
                    or row.get("teacher_id")
                    or row.get("guru_id")
                    or None
                )
                if isinstance(raw_tid, str) and raw_tid.strip().lower() in {"", "unknown"}:
                    raw_tid = None
                content_hash = (
                    meta.get("source_text_hash")
                    or meta.get("content_hash")
                    or meta.get("content_checksum")
                    or hashlib.sha256(str(raw_content).encode("utf-8")).hexdigest()
                )
                citation_check: dict[str, Any] = {
                    "source_id": eff_sid,
                    "source_version": str(
                        meta.get("source_release_version") or meta.get("source_version") or "1"
                    ),
                    "source_url": eff_url,
                    "teacher_id": raw_tid,
                    "speaker_verified": speaker_verified,
                    "content_hash": content_hash,
                }
                if evidence_id:
                    citation_check["evidence_id"] = evidence_id
                try:
                    if not _run_async_sync(citations_current([citation_check], verbatim=False)):
                        continue
                except (OSError, RuntimeError, ValueError, TypeError, TimeoutError):
                    continue

            seen.add(fingerprint)
            tip = {
                "text": text,
                "source": source_url
                or row.get("title")
                or meta.get("title")
                or meta.get("source_title")
                or "the teachings",
                "category": topic.title(),
            }
            locator = {
                k: (meta[k] if k in meta else row[k])
                for k in ("span_id", "point_id", "video_id", "start_ms")
                if k in meta or k in row
            }
            tip.update(locator)
            # GURU-012 + speaker verification: credit teacher only when BOTH locator and speaker_verified are true.
            if _has_locator(locator) and speaker_verified:
                raw_teacher = meta.get("teacher") or row.get("teacher") or ""
                if not raw_teacher:
                    gid = canonical_guru_id(
                        str(meta.get("guru_id") or meta.get("teacher_id") or "")
                    )
                    raw_teacher = (label_for(gid) if gid else "") or DEFAULT_TEACHER
                tip["teacher"] = raw_teacher
            else:
                tip["teacher"] = ""
            if not _has_locator(locator):
                for key in locator:
                    tip.pop(key, None)
            pool.append(tip)
    return pool


def _build_payload(tips: list[dict]) -> dict:
    now = datetime.now(UTC)
    return {
        "tips": [{"id": tip.get("id") or str(uuid.uuid4()), **_credited(tip)} for tip in tips],
        "generated_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=TIPS_TTL_SECONDS)).isoformat(),
    }


async def _generate_tips(container: ServiceContainer) -> dict:
    curated = _get_curated_library()
    pool = await asyncio.to_thread(_harvest_tip_pool, container.qdrant)

    # Prioritize curated authentic teachings from Sri Preethaji & Sri Krishnaji
    combined_pool = list(curated)
    if pool:
        # Sample clean harvested quotes that don't duplicate curated ones
        curated_texts = {c["text"][:60].lower() for c in curated}
        clean_harvested = [p for p in pool if p["text"][:60].lower() not in curated_texts]
        if clean_harvested:
            combined_pool.extend(random.sample(clean_harvested, min(5, len(clean_harvested))))

    if combined_pool:
        # Sample up to TIP_COUNT (15) teachings
        tips = random.sample(combined_pool, min(TIP_COUNT, len(combined_pool)))
    else:
        logger.warning("Tip harvest empty — serving curated fallback tips")
        tips = CURATED_FALLBACK_TIPS

    payload = _build_payload(tips)
    redis_client = _get_redis()
    if redis_client is not None:
        try:
            redis_client.setex(TIPS_CACHE_KEY, TIPS_TTL_SECONDS, json.dumps(payload))
        except Exception as exc:
            logger.warning("Failed to cache tips: %s", exc)
    return payload


@router.get("/teachings/tips")
async def get_wisdom_tips(container: ServiceContainer = Depends(get_container_async)) -> dict:
    """Public: current wisdom tips (cached for 7 days, regenerated on miss)."""
    redis_client = _get_redis()
    if redis_client is not None:
        try:
            cached = redis_client.get(TIPS_CACHE_KEY)
            if cached:
                payload = json.loads(cached)
                # GURU-012: a cache written before the locator rule is re-checked.
                payload["tips"] = [_credited(tip) for tip in payload.get("tips") or []]
                return payload
        except Exception as exc:
            logger.warning("Tips cache read failed: %s", exc)
    return await _generate_tips(container)


@router.get("/admin/teachings/curated")
async def get_curated_teachings(
    user: dict = Depends(require_aal2),
) -> list[dict]:
    """Admin: view all curated guru teachings in the library."""
    if not user.get("is_superuser", False):
        raise HTTPException(status_code=403, detail="Admin access required")
    return [_credited(tip) for tip in _get_curated_library()]


@router.post("/admin/teachings/curated")
async def add_curated_teaching(
    item: dict,
    user: dict = Depends(require_aal2),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Admin: add an authentic guru teaching to the curated library."""
    if not user.get("is_superuser", False):
        raise HTTPException(status_code=403, detail="Admin access required")
    text = (item.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Teaching text is required")
    source = (item.get("source") or "Master Discourse").strip()
    category = (item.get("category") or "Wisdom").strip()
    locator = {k: item[k] for k in ("span_id", "point_id", "video_id", "start_ms") if k in item}
    if "start_ms" in locator and isinstance(locator["start_ms"], str):
        raw_ms = locator["start_ms"].strip()
        if raw_ms.isdigit():
            locator["start_ms"] = int(raw_ms)
    if not _has_locator(locator):
        locator = {}
    # GURU-012: an admin tip credits a teacher only with a locator.
    raw_teacher = item.get("teacher")
    teacher_str = raw_teacher.strip() if isinstance(raw_teacher, str) else ""
    teacher = (teacher_str or DEFAULT_TEACHER) if locator else ""

    library = _get_curated_library()
    new_entry = {
        "id": f"tip-{uuid.uuid4().hex[:8]}",
        "text": text,
        "teacher": teacher,
        "source": source,
        "category": category,
        **locator,
    }
    library.insert(0, new_entry)
    _save_curated_library(library)

    # Invalidate tips cache so the new teaching appears immediately
    redis_client = _get_redis()
    if redis_client is not None:
        try:
            redis_client.delete(TIPS_CACHE_KEY)  # fp-write-ok: Redis key
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.warning("Tips cache delete failed: %s", exc)

    await _generate_tips(container)
    return _credited(new_entry)


@router.delete("/admin/teachings/curated/{item_id}")
async def delete_curated_teaching(
    item_id: str,
    user: dict = Depends(require_aal2),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Admin: delete a teaching from the curated library."""
    if not user.get("is_superuser", False):
        raise HTTPException(status_code=403, detail="Admin access required")
    library = _get_curated_library()
    updated = [t for t in library if t.get("id") != item_id]
    if len(updated) == len(library):
        raise HTTPException(status_code=404, detail="Teaching not found")
    _save_curated_library(updated)

    # Invalidate cache
    redis_client = _get_redis()
    if redis_client is not None:
        try:
            redis_client.delete(TIPS_CACHE_KEY)  # fp-write-ok: Redis key
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.warning("Tips cache delete failed: %s", exc)

    await _generate_tips(container)
    return {"ok": True, "deleted": item_id}


@router.post("/admin/teachings/regenerate")
async def regenerate_wisdom_tips(
    user: dict = Depends(require_aal2),
    container: ServiceContainer = Depends(get_container_async),
) -> dict:
    """Admin: drop the cached tips and rebuild them immediately."""
    if not user.get("is_superuser", False):
        raise HTTPException(status_code=403, detail="Admin access required")
    redis_client = _get_redis()
    if redis_client is not None:
        try:
            redis_client.delete(TIPS_CACHE_KEY)  # fp-write-ok: Redis key
        except Exception as exc:
            logger.warning("Tips cache delete failed: %s", exc)
    payload = await _generate_tips(container)
    logger.info(
        "Wisdom tips regenerated by admin %s (%d tips)",
        sanitize_log_input(str(user.get("id", "unknown"))[:8]),
        len(payload["tips"]),
    )
    return payload


# ---------------------------------------------------------------------------
# Expansion H — Teaching Media Library & Clip Discovery
# ---------------------------------------------------------------------------


def _library_collection_name() -> str:
    from services.evidence_adapters.qdrant_projection import governed_collection_name

    return (
        governed_collection_name()
        or (
            (getattr(settings, "first_person_context_collection", None) or "").strip()
            if getattr(settings, "first_person_context_harness_enabled", False)
            else ""
        )
        or (getattr(settings, "first_person_collection", None) or "").strip()
    )


def _resolve_qdrant_client(container: ServiceContainer) -> Any:
    direct = getattr(container, "qdrant_client", None)
    if direct is not None:
        return direct
    qdrant_svc = getattr(container, "qdrant", None)
    if qdrant_svc is None:
        return None
    if hasattr(qdrant_svc, "get_client"):
        try:
            client = qdrant_svc.get_client()
            if client is not None:
                return client
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
            pass
    return getattr(qdrant_svc, "_client", None)


def _extract_concepts(payload: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    for key in ("concepts", "topic_ids", "entity_ids", "tags"):
        vals = payload.get(key)
        if not isinstance(vals, list):
            continue
        for val in vals:
            clean = str(val).strip() if isinstance(val, str) else ""
            if clean and clean not in seen:
                seen.append(clean)
    return seen


def _payloads_from_context_results(contexts: list[Any]) -> list[tuple[str, dict[str, Any]]]:
    rows: list[tuple[str, dict[str, Any]]] = []
    for ctx in contexts:
        parent = getattr(ctx, "parent", None)
        parent_title = str(getattr(parent, "title", "") or "") if parent is not None else ""
        parent_topics = list(getattr(parent, "topic_ids", ()) or ()) if parent is not None else []
        for span in getattr(ctx, "spans", ()) or ():
            pl = span.to_payload() if hasattr(span, "to_payload") else dict(span)
            if parent_title and not pl.get("title") and not pl.get("source_title"):
                pl["title"] = parent_title
            if parent_topics and not pl.get("topic_ids"):
                pl["topic_ids"] = parent_topics
            pid = str(pl.get("source_span_id") or pl.get("evidence_id") or "")
            rows.append((pid, pl))
    return rows


def _teacher_filter_variants(teacher: str) -> list[str]:
    raw = teacher.strip()
    if not raw:
        return []
    lower = raw.lower()
    stripped = lower[4:].strip() if lower.startswith("sri ") else lower
    variants: list[str] = []
    for candidate in (raw, lower, stripped, stripped.title(), f"Sri {stripped.title()}"):
        if candidate and candidate not in variants:
            variants.append(candidate)
    return variants


async def _fetch_library_candidates(
    *,
    container: ServiceContainer,
    qdrant_client: Any,
    fp_store: Any,
    fp_ctx_store: Any,
    collection_name: str,
    q_str: Optional[str],
    topic_str: Optional[str],
    teacher_str: Optional[str],
    fetch_limit: int,
) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
    """Fetch raw candidate (point_id, payload) pairs from governed stores.

    Returns (rows, used_vector_search).
    """
    search_query = " ".join(part for part in (q_str, topic_str) if part).strip()
    embedding = getattr(container, "embedding", None)
    dense: list[float] = []
    sparse: Optional[dict[str, Any]] = None

    if search_query and embedding is not None:
        if hasattr(embedding, "encode_single_full_async"):
            emb = await embedding.encode_single_full_async(search_query)
            if isinstance(emb, dict):
                dense = list(emb.get("dense") or [])
                raw_sparse = emb.get("sparse")
                if isinstance(raw_sparse, dict) and raw_sparse:
                    if "indices" in raw_sparse and "values" in raw_sparse:
                        sparse = raw_sparse
                    else:
                        sparse = {
                            "indices": [int(k) for k in raw_sparse.keys()],
                            "values": [float(v) for v in raw_sparse.values()],
                        }
        elif hasattr(embedding, "encode"):
            encoded = await asyncio.to_thread(embedding.encode, [search_query])
            if encoded and isinstance(encoded[0], (list, tuple)):
                dense = list(encoded[0])

    canonical_col = (getattr(settings, "canonical_evidence_collection", None) or "").strip()
    prefer_canonical_scroll = bool(canonical_col and collection_name == canonical_col)

    from services.tenant_context import TenantContext

    default_tenant = (settings.default_tenant_id or "oneness").strip().lower()
    if (
        not prefer_canonical_scroll
        and TenantContext.is_explicit()
        and TenantContext.get().strip().lower() != default_tenant
    ):
        raise PermissionError("Frozen legacy library collections are restricted to default tenant")

    if (
        dense
        and not prefer_canonical_scroll
        and fp_ctx_store is not None
        and hasattr(fp_ctx_store, "retrieve")
    ):
        contexts = await asyncio.to_thread(
            fp_ctx_store.retrieve,
            dense,
            guru_id=teacher_str,
            limit_parents=max(1, min(fetch_limit, 25)),
        )
        return _payloads_from_context_results(list(contexts or [])), True

    if (
        dense
        and not prefer_canonical_scroll
        and fp_store is not None
        and hasattr(fp_store, "search_hybrid")
    ):
        hits = await asyncio.to_thread(
            fp_store.search_hybrid,
            dense,
            query_sparse_vector=sparse,
            teacher_id=teacher_str,
            limit=fetch_limit,
            deduplicate=False,
        )
        return [(str(h.get("point_id") or h.get("id") or ""), dict(h)) for h in (hits or [])], True

    if prefer_canonical_scroll:
        client = (
            qdrant_client
            or getattr(fp_ctx_store, "_client", None)
            or getattr(fp_store, "_client", None)
        )
        target_collection = collection_name
    else:
        client = (
            qdrant_client
            or getattr(fp_ctx_store, "_client", None)
            or getattr(fp_store, "_client", None)
        )
        target_collection = (
            getattr(fp_ctx_store, "_collection", None)
            or getattr(fp_store, "_collection", None)
            or collection_name
        )
    if client is None or not target_collection:
        raise RuntimeError("vector_store_unavailable")

    must_conditions: list[Any] = [
        qmodels.FieldCondition(
            key="domain_rights_status", match=qmodels.MatchValue(value="licensed")
        ),
        qmodels.FieldCondition(key="speaker_verified", match=qmodels.MatchValue(value=True)),
    ]
    if prefer_canonical_scroll and (
        TenantContext.is_explicit()
        or (getattr(settings, "multitenancy_guard_mode", "log") or "log").strip().lower()
        == "enforce"
    ):
        must_conditions.append(
            qmodels.FieldCondition(
                key="tenant_id",
                match=qmodels.MatchValue(value=TenantContext.require()),
            )
        )
    if teacher_str and teacher_str.lower() not in ("all", "both") and hasattr(qmodels, "MatchAny"):
        teacher_variants = _teacher_filter_variants(teacher_str)
        if teacher_variants:
            must_conditions.append(
                qmodels.Filter(
                    should=[
                        qmodels.FieldCondition(
                            key=key, match=qmodels.MatchAny(any=teacher_variants)
                        )
                        for key in ("guru_id", "teacher_id", "speaker")
                    ]
                )
            )
    qfilter = qmodels.Filter(must=must_conditions)

    if dense and hasattr(client, "query_points"):
        if (
            prefer_canonical_scroll
            and sparse
            and sparse.get("indices")
            and sparse.get("values")
            and hasattr(qmodels, "Prefetch")
            and hasattr(qmodels, "FusionQuery")
            and hasattr(qmodels, "SparseVector")
        ):
            try:
                sp = qmodels.SparseVector(
                    indices=[int(i) for i in sparse["indices"]],
                    values=[float(v) for v in sparse["values"]],
                )
                res = await asyncio.to_thread(
                    client.query_points,
                    collection_name=target_collection,
                    prefetch=[
                        qmodels.Prefetch(
                            query=dense,
                            using="passage_dense",
                            filter=qfilter,
                            limit=fetch_limit * 2,
                        ),
                        qmodels.Prefetch(
                            query=sp,
                            using="passage_sparse",
                            filter=qfilter,
                            limit=fetch_limit * 2,
                        ),
                    ],
                    query=qmodels.FusionQuery(fusion=qmodels.Fusion.RRF),
                    limit=fetch_limit,
                    with_payload=True,
                )
                points = list(getattr(res, "points", None) or [])
                return [
                    (str(getattr(p, "id", "")), dict(getattr(p, "payload", None) or {}))
                    for p in points
                ], True
            except (ApiException, ValueError, TypeError):
                pass
        try:
            res = await asyncio.to_thread(
                client.query_points,
                collection_name=target_collection,
                query=dense,
                using="passage_dense",
                query_filter=qfilter,
                limit=fetch_limit,
                with_payload=True,
            )
        except (ApiException, ValueError, TypeError):
            res = await asyncio.to_thread(
                client.query_points,
                collection_name=target_collection,
                query=dense,
                query_filter=qfilter,
                limit=fetch_limit,
                with_payload=True,
            )
        points = list(getattr(res, "points", None) or [])
        return [
            (str(getattr(p, "id", "")), dict(getattr(p, "payload", None) or {})) for p in points
        ], True

    points, _ = await asyncio.to_thread(
        client.scroll,
        collection_name=target_collection,
        scroll_filter=qfilter,
        limit=fetch_limit,
        with_payload=True,
        with_vectors=False,
    )
    return [
        (str(getattr(p, "id", "")), dict(getattr(p, "payload", None) or {})) for p in (points or [])
    ], False


@router.get("/teachings/library")
async def get_teachings_library(
    q: Optional[str] = Query(None, max_length=200),
    topic: Optional[str] = Query(None, max_length=120),
    teacher: Optional[str] = Query(None, max_length=80),
    pedagogical_role: Optional[str] = Query(None, max_length=80),
    limit: int = Query(12, ge=1, le=25),
    container: ServiceContainer = Depends(get_container_async),
) -> dict[str, Any]:
    """Discover rights-cleared, speaker-verified, canonical-current teaching clips.

    Never returns unverified, unlicensed, or withdrawn clips and never falls back to
    paraphrases or fabricated clips.
    """
    q_str = q.strip() if isinstance(q, str) and q.strip() else None
    topic_str = topic.strip() if isinstance(topic, str) and topic.strip() else None
    teacher_str = teacher.strip() if isinstance(teacher, str) and teacher.strip() else None
    role_str = (
        pedagogical_role.strip()
        if isinstance(pedagogical_role, str) and pedagogical_role.strip()
        else None
    )
    limit_val = max(
        1, min(25, limit if isinstance(limit, int) and not isinstance(limit, bool) else 12)
    )

    qdrant_client = _resolve_qdrant_client(container)
    fp_store = getattr(container, "first_person_store", None)
    fp_ctx_store = getattr(container, "first_person_context_store", None)
    collection_name = _library_collection_name()

    available_teachers = [{"id": g.id, "label": g.label} for g in get_gurus()]

    if qdrant_client is None and fp_store is None and fp_ctx_store is None:
        return {
            "items": [],
            "total": 0,
            "available": False,
            "degraded_reason": "vector_store_unavailable",
            "available_teachers": available_teachers,
        }
    if not collection_name and fp_store is None and fp_ctx_store is None:
        return {
            "items": [],
            "total": 0,
            "available": False,
            "degraded_reason": "collection_not_configured",
            "available_teachers": available_teachers,
        }

    fetch_limit = min(100, max(limit_val * 4, 25))
    try:
        raw_rows, used_vector_search = await _fetch_library_candidates(
            container=container,
            qdrant_client=qdrant_client,
            fp_store=fp_store,
            fp_ctx_store=fp_ctx_store,
            collection_name=collection_name,
            q_str=q_str,
            topic_str=topic_str,
            teacher_str=teacher_str,
            fetch_limit=fetch_limit,
        )
    except (
        ApiException,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        TimeoutError,
        AttributeError,
        KeyError,
        PermissionError,
    ) as exc:
        logger.warning("Teachings library store query unavailable: %s", type(exc).__name__)
        return {
            "items": [],
            "total": 0,
            "available": False,
            "degraded_reason": f"store_unavailable:{type(exc).__name__}",
            "available_teachers": available_teachers,
            "retrieval_mode": "unavailable",
        }

    canonical_active = bool(
        (getattr(settings, "canonical_evidence_collection", None) or "").strip()
        or getattr(settings, "canonical_chat_local_enabled", False)
    )
    requested_teacher_id = (
        canonical_guru_id(teacher_str) or teacher_str.lower()
        if teacher_str and teacher_str.lower() not in {"all", "both"}
        else None
    )

    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for point_id, pl in raw_rows:
        if len(items) >= limit_val:
            break
        if pl.get("record_type") == "parent_unit":
            continue
        if is_blocked_source(pl):
            continue
        if str(pl.get("quality_status") or "").strip().casefold() in {
            "blocked",
            "quarantined",
        } or bool(str(pl.get("quarantine_reason") or "").strip()):
            continue
        if pl.get("domain_rights_status") != "licensed":
            continue
        if pl.get("rights_cleared") is False or pl.get("is_verbatim") is False:
            continue
        is_canonical_payload = bool(
            canonical_active
            or pl.get("evidence_id")
            or pl.get("source_release_version")
            or collection_name.startswith("governed_evidence_")
        )
        if not is_canonical_payload and (
            pl.get("rights_cleared") is not True or pl.get("is_verbatim") is not True
        ):
            continue
        if pl.get("speaker_verified") is not True:
            continue

        excerpt = str(pl.get("verbatim_text") or pl.get("text") or "").strip()
        if not excerpt or blocks_serving(excerpt):
            continue

        source_url = str(pl.get("source_url") or "").strip()
        video_id = str(pl.get("video_id") or "").strip()
        if not video_id and source_url:
            from services.qdrant.source_policy import VIDEO_ID_IN_SOURCE

            vid_match = VIDEO_ID_IN_SOURCE.search(source_url)
            if vid_match:
                video_id = vid_match.group(1)
        if video_id and video_is_blocked(video_id):
            continue
        if not source_url and video_id:
            source_url = f"https://www.youtube.com/watch?v={video_id}"
        source_type = str(pl.get("source_type") or ("video" if video_id else "document")).strip()
        source_id = str(pl.get("source_id") or pl.get("source_asset_id") or "").strip() or (
            make_source_id(source_url) if source_url else ""
        )

        if not source_is_authoritatively_licensed(
            source_url=source_url,
            video_id=video_id or None,
            domain_rights_status=pl.get("domain_rights_status"),
            source_type=source_type,
            source_id=source_id or None,
        ):
            continue

        raw_teacher = str(
            pl.get("guru_id")
            or pl.get("teacher_id")
            or pl.get("speaker_id")
            or pl.get("speaker")
            or ""
        ).strip()
        norm_teacher = canonical_guru_id(raw_teacher) or raw_teacher.lower()
        if not norm_teacher:
            continue
        if requested_teacher_id and norm_teacher != requested_teacher_id:
            continue

        role_val = str(pl.get("pedagogical_role") or pl.get("answer_role") or "direct").strip()
        if role_str and role_val.casefold() != role_str.casefold():
            continue

        concepts = _extract_concepts(pl)
        title = str(pl.get("source_title") or pl.get("title") or "").strip()
        if topic_str:
            needle = topic_str.casefold()
            if not (
                any(needle in c.casefold() for c in concepts)
                or needle in title.casefold()
                or needle in excerpt.casefold()
            ):
                continue

        if q_str and not used_vector_search:
            q_needle = q_str.casefold()
            if not (
                q_needle in excerpt.casefold()
                or q_needle in title.casefold()
                or any(q_needle in c.casefold() for c in concepts)
            ):
                continue

        raw_start = (
            pl.get("start_ms") if pl.get("start_ms") is not None else pl.get("audio_start_ms")
        )
        raw_end = pl.get("end_ms") if pl.get("end_ms") is not None else pl.get("audio_end_ms")
        start_ms = (
            int(raw_start)
            if isinstance(raw_start, (int, float)) and not isinstance(raw_start, bool)
            else None
        )
        end_ms = (
            int(raw_end)
            if isinstance(raw_end, (int, float)) and not isinstance(raw_end, bool)
            else None
        )
        duration_ms = (
            end_ms - start_ms
            if start_ms is not None and end_ms is not None and end_ms >= start_ms
            else None
        )

        evidence_id = str(
            pl.get("evidence_id")
            or pl.get("source_span_id")
            or pl.get("point_id")
            or point_id
            or ""
        ).strip()
        if not evidence_id or evidence_id in seen_ids:
            continue

        teacher_label = (
            label_for(norm_teacher) or voice_teacher_labels().get(norm_teacher) or raw_teacher
        )
        citation_check: dict[str, Any] = {
            "source_id": source_id,
            "source_version": str(
                pl.get("source_release_version") or pl.get("source_version") or "1"
            ),
            "source_url": source_url,
            "teacher_id": norm_teacher,
            "speaker": teacher_label,
            "speaker_verified": True,
            "verbatim_text": excerpt,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "is_verbatim": True,
        }
        canonical_eid = str(pl.get("evidence_id") or "").strip()
        if canonical_eid:
            citation_check["evidence_id"] = canonical_eid
        elif canonical_active:
            citation_check["evidence_id"] = evidence_id

        if not await citations_current([citation_check], verbatim=True):
            continue

        seen_ids.add(evidence_id)
        items.append(
            {
                "evidence_id": evidence_id,
                "source_id": source_id,
                "source_url": source_url,
                "title": title,
                "teacher": teacher_label,
                "speaker_verified": True,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "duration_ms": duration_ms,
                "excerpt": excerpt,
                "pedagogical_role": role_val,
                "concepts": concepts,
                "rights_status": "licensed",
                "epistemic_category": classify_citation_epistemic_category(citation_check),
                **DIRECTNESS,
            }
        )

    return {
        "items": items,
        "total": len(items),
        "available": True,
        "degraded_reason": None,
        "available_teachers": available_teachers,
        "retrieval_mode": (
            "hybrid_rrf"
            if (
                used_vector_search and getattr(settings, "canonical_evidence_sparse_enabled", False)
            )
            else ("dense_only" if used_vector_search else "scroll")
        ),
    }

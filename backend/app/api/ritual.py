"""Daily ritual API — Today's Teaching + streak check-in (retention MVP).

GET  /api/ritual/today    public; deterministic date-seeded teaching, plus the
                          caller's streak when a session is present.
POST /api/ritual/checkin  auth'd; record today's check-in (Redis only, no SQL).

Teaching source: ``memory/okf/verbatim_clusters.json`` — verbatim discourse
quotes with per-quote provenance (speaker, video id, start offset) compiled
from the first-person clip index. No LLM call, no generated text: the endpoint
only selects an existing repo artifact. When that artifact is absent (packaging
drift) the endpoint falls back to product-approved practice copy and labels it
``kind=practice_prompt`` — never as a teacher quotation.

Streak state is best-effort: if Redis is unavailable the endpoint still returns
today's teaching with ``streak: null`` rather than failing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, HTTPException

from app.config import settings
from app.sanitization import sanitize_log_input
from services.auth_service import get_current_user_from_supabase, get_optional_user
from services.chat_evidence import _canonical_evidence_enforced, filter_current_verbatim_clips
from services.okf_quality_filter import _LEAKAGE_RE

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ritual", tags=["ritual"])

STREAK_KEY_PREFIX = "mukthiguru:ritual:streak:"
STREAK_TTL_SECONDS = 400 * 24 * 60 * 60  # 400 days
REDIS_RETRY_SECONDS = 60.0  # a brief outage must not degrade streaks until redeploy

DEFAULT_TEACHERS = "Sri Preethaji & Sri Krishnaji"
MIN_QUOTE_CHARS = 30
MAX_QUOTE_CHARS = 400
_SENTENCE_END = ".!?…\"'”"


# Curation denylist (2026-10-04 audit): verbatim quotes excluded from the
# Today's Teaching pool. Each entry is (normalized quote text, reason).
# Matching is exact on the loader-normalized text (collapsed whitespace,
# lowercased), so future artifact regenerations can only re-admit one of these
# by changing its wording — index shifts alone cannot sneak them back in.
_CURATED_DENYLIST: tuple[tuple[str, str], ...] = (
    # --- Lockdown-era confinement framing (video cHAJiF2byzg) ---
    # Covid-lockdown discourse: dated "inside the house" framing, off-topic
    # as an everyday teaching.
    (
        "whether you are inside the house or outside the house, we as human "
        "beings have always felt that we do not have freedom.",
        "lockdown confinement framing",
    ),
    # Lockdown "pleasures of life has stopped" framing — same dated context.
    (
        "so, this is just a big excuse that we are coming up with that, you "
        "know, this is basically physical movement and all the pleasures of "
        "life has basically stopped.",
        "lockdown confinement framing",
    ),
    # Lockdown-era "escape from suffering has stopped" — same dated context.
    (
        "and you know, to put it in spiritual terms, escape from suffering has basically stopped.",
        "lockdown confinement framing",
    ),
    # Explicit coronavirus reference — dated, not an everyday teaching.
    (
        "so, you are facing your worst problem, which is more than coronavirus itself.",
        "covid-lockdown reference",
    ),
    # Covid joke ("let me have corona...") — served LIVE as Today's Teaching
    # before this gate; never suitable as a daily teaching.
    (
        "i think many people in the world will be saying to themselves, you "
        "know what, let me have corona rather than staying with my wife and "
        "my children and all these people around.",
        "covid joke served live as teaching",
    ),
    # --- Event promo (video 1imcyoNUO-A, Love cluster) ---
    # Youth-festival promo copy — marketing, not a teaching.
    (
        "it is to create this new generation leaders that preethaji and i "
        "host the annual youth leadership festival at acom and the happy "
        "hearts fest for youth to build entire villages.",
        "event promo, not a teaching",
    ),
    # Same promo context — event marketing.
    (
        "these are events that will open your heart to deeper connection and "
        "your mind to a greater intelligence.",
        "event promo, not a teaching",
    ),
    # Same promo context — participation pitch.
    (
        "i would say that every young person who is aspiring to be a leader "
        "must participate in these life transforming events.",
        "event promo, not a teaching",
    ),
)
_DENYLIST_TEXTS: frozenset[str] = frozenset(text for text, _ in _CURATED_DENYLIST)


def _is_denylisted(fingerprint: str) -> bool:
    """True when the loader-normalized lowercase quote text is curated out."""
    return fingerprint in _DENYLIST_TEXTS


# Product-approved practice copy (src/lib/practicesContent.ts) — used only when
# the OKF verbatim artifact is missing. Deliberately NOT attributed to the
# teachers: it is guide copy, not a quotation.
_FALLBACK_PROMPTS: tuple[dict, ...] = (
    {
        "text": "Read today's teaching, sit with it, and notice what shifts.",
        "speaker": "",
        "attribution": "AskMukthiGuru practice guide",
        "source_label": "Practice guide — Wisdom Reflection",
        "url": "/practices/wisdom-reflection",
        "kind": "practice_prompt",
    },
    {
        "text": "Close the day with awareness and gratitude.",
        "speaker": "",
        "attribution": "AskMukthiGuru practice guide",
        "source_label": "Practice guide — Daily Reflection",
        "url": "/practices/daily-reflection",
        "kind": "practice_prompt",
    },
    {
        "text": "Reconnect with the deeper intelligence within.",
        "speaker": "",
        "attribution": "AskMukthiGuru practice guide",
        "source_label": "Practice guide — Soul Sync",
        "url": "/practices/soul-sync",
        "kind": "practice_prompt",
    },
)


def _okf_dir() -> Path:
    """Repo ``memory/okf`` on a checkout, ``/app/memory/okf`` in the image.

    Mirrors rag/nodes/retrieval.py: walk up to the ``backend`` directory; if the
    code is not under a ``backend`` parent (Docker ``/app/app/...``), use the
    image path declared in app/runtime_artifacts.py.
    """
    for parent in Path(__file__).resolve().parents:
        if parent.name == "backend":
            return parent.parent / "memory" / "okf"
    return Path("/app/memory/okf")


def _quote_is_safe(text: str) -> bool:
    """Same quality gate teachings.py applies to harvested corpus text."""
    if len(text) < MIN_QUOTE_CHARS or len(text) > MAX_QUOTE_CHARS:
        return False
    if _LEAKAGE_RE.search(text):
        return False  # CoT / provider-degradation / ASR-loop artifacts
    # A quote long enough to be a teaching must end on a terminator — a
    # truncated sentence would misrepresent the speaker mid-thought.
    if len(text) >= 40 and text[-1] not in _SENTENCE_END:
        return False
    return True


def _load_verbatim_quotes() -> list[dict]:
    path = _okf_dir() / "verbatim_clusters.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("OKF verbatim clusters unavailable (%s): %s", path, exc)
        return []

    pool: list[dict] = []
    seen: set[str] = set()
    for cluster in data.get("clusters") or []:
        if not isinstance(cluster, dict):
            continue
        title = str(cluster.get("title") or "").strip()
        teacher = str(cluster.get("teacher") or DEFAULT_TEACHERS).strip()
        for quote in cluster.get("quotes_with_provenance") or []:
            if not isinstance(quote, dict):
                continue
            text = " ".join(str(quote.get("quote") or "").split())
            fingerprint = text.lower()
            if not text or fingerprint in seen or not _quote_is_safe(text):
                continue
            if _is_denylisted(fingerprint):
                continue  # curated out: lockdown/promo/off-topic, see _CURATED_DENYLIST
            seen.add(fingerprint)
            url = str(quote.get("source_url") or "").strip()
            start = quote.get("start_seconds")
            if url and isinstance(start, int) and not isinstance(start, bool) and start > 0:
                url = f"{url}{'&' if '?' in url else '?'}t={start}s"
            speaker = str(quote.get("speaker") or "").strip()
            if not speaker:
                # A quote with no recorded speaker is not served as a teacher's
                # words: falling back to the cluster's teacher (or the
                # DEFAULT_TEACHERS pair) credited it to someone who may not
                # have said it.
                continue
            pool.append(
                {
                    "text": text,
                    "speaker": speaker,
                    "attribution": teacher,
                    "source_label": title or "Discourse transcript",
                    "url": url,
                    "kind": "verbatim_quote",
                }
            )
    if not pool:
        logger.warning("OKF verbatim clusters present but yielded no usable quotes")
    return pool


@lru_cache(maxsize=1)
def _teaching_pool() -> tuple[dict, ...]:
    """Immutable per-process pool; empty artifact → product-approved fallback.

    The fallback also covers curation emptying the pool: if the denylist ever
    filters every quote (e.g. a trimmed future artifact), serving degrades to
    honestly-labelled practice prompts rather than an empty teaching.
    """
    quotes = _load_verbatim_quotes()
    if quotes:
        return tuple(quotes)
    logger.warning("Serving practice-guide fallback prompts for /api/ritual/today")
    return _FALLBACK_PROMPTS


def _utc_today() -> str:
    return datetime.now(UTC).date().isoformat()


def _yesterday(day: str) -> str:
    try:
        return (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    except ValueError:
        return ""


def _teaching_for(day: str) -> dict:
    """Deterministic same-day pick: same UTC date → same teaching, every call."""
    pool = _teaching_pool()
    digest = hashlib.sha256(day.encode("utf-8")).digest()
    index = int.from_bytes(digest[:8], "big") % len(pool)
    return dict(pool[index])


# Bound on registry lookups per request: each probe is one DB read, and a pool
# where this many consecutive quotes are withdrawn is a corpus incident, not a
# day to keep scanning.
_MAX_WITHDRAWAL_PROBES = 20


async def _quote_is_current(quote: dict) -> bool:
    """Withdrawal fence for one verbatim quote (row 26.1.7).

    Why: the pool is a static artifact compiled before any takedown, so without
    this a withdrawn source kept being served as today's teaching. Reuses the
    shared chat guard (legacy clip fence: scope + source_releases withdrawal).
    Fails closed: a quote with no resolvable video id, or any guard error,
    is treated as not servable.
    """
    video_id = (parse_qs(urlsplit(quote.get("url") or "").query).get("v") or [""])[0]
    if not video_id:
        return False
    clip = {"video_id": video_id, "source_url": quote["url"], "speaker": quote.get("speaker")}
    try:
        return bool(await filter_current_verbatim_clips([clip]))
    # why: the guard fails closed by raising RuntimeError (registry/governance outage),
    # TimeoutError, ValueError or TypeError; narrowed from a broad catch for the exception
    # ratchet (ceiling 759). Any of these means: serve nothing.
    except (RuntimeError, TimeoutError, ValueError, TypeError):
        logger.warning("Ritual withdrawal guard errored; treating quote as unservable")
        return False


# why: anonymous callers hit /today unauthenticated and each call probes up to 20 registry
# reads. The pick is the same all UTC day, so cache it per day. A full-day TTL would keep
# serving a quote withdrawn mid-day, so entries also expire after 5 minutes (bounds the
# stale-withdrawal window). Process-local; the dict only ever holds the current day.
_SAFE_TEACHING_TTL_S = 300.0
_safe_teaching_cache: dict[str, tuple[float, dict]] = {}


async def _safe_teaching_for(day: str) -> dict:
    hit = _safe_teaching_cache.get(day)
    if hit is not None and time.monotonic() - hit[0] < _SAFE_TEACHING_TTL_S:
        return dict(hit[1])
    result = await _safe_teaching_uncached(day)
    _safe_teaching_cache.clear()  # day rolled over (or entry expired): drop old days
    _safe_teaching_cache[day] = (time.monotonic(), result)
    return dict(result)


def _practice_prompt_for(day: str) -> dict:
    day_hash = int.from_bytes(hashlib.sha256(day.encode("utf-8")).digest()[:8], "big")
    return dict(_FALLBACK_PROMPTS[day_hash % len(_FALLBACK_PROMPTS)])


# Governed library read size; /api/teachings/library caps at 25 per call.
_CANONICAL_POOL_LIMIT = 25


async def _canonical_teaching_for(day: str) -> dict:
    """Today's quote from governed canonical evidence (used only when it is enforced).

    Why: verbatim_clusters.json holds legacy Qdrant point ids with no canonical
    ``evidence_id`` and no registry row, so under enforcement the withdrawal guard
    refuses every one (CLAUDE.md invariants 1, 2, 12). We never invent an id. Instead
    we read the same governed store and per-item guard /api/teachings/library uses
    (licensed, speaker-verified, active, citations_current) and render the stored span
    exactly: no LLM, no rewriting. Any store/guard failure, or an empty pool, falls
    back to the labelled practice prompt (fail closed, never an unfenced quote).
    """
    # Lazy imports: teachings.py is a heavy module and the legacy path never needs it.
    from app.api.teachings import get_teachings_library
    from app.dependencies import get_container_async

    try:
        library = await get_teachings_library(
            q=None,
            topic=None,
            teacher=None,
            pedagogical_role=None,
            limit=_CANONICAL_POOL_LIMIT,
            container=await get_container_async(),
        )
    except (RuntimeError, OSError, TimeoutError, ValueError, TypeError, AttributeError):
        logger.warning("Ritual: governed evidence read failed; serving practice prompt")
        return _practice_prompt_for(day)

    pool: list[dict] = []
    for item in library.get("items") or []:
        excerpt = item.get("excerpt")
        url = str(item.get("source_url") or "").strip()
        start_ms = item.get("start_ms")
        if (
            not isinstance(excerpt, str)
            or not item.get("evidence_id")
            or item.get("speaker_verified") is not True
            or item.get("rights_status") != "licensed"
            or not (item.get("teacher") and url)
            or not isinstance(start_ms, int)
            or isinstance(start_ms, bool)
            or not _quote_is_safe(excerpt)
            or _is_denylisted(" ".join(excerpt.split()).lower())
        ):
            continue
        start_s = start_ms // 1000
        if start_s > 0:
            url = f"{url}{'&' if '?' in url else '?'}t={start_s}s"
        pool.append(
            {
                # Byte-for-byte the stored span: never normalized or trimmed here.
                "text": excerpt,
                "speaker": item["teacher"],
                "attribution": item["teacher"],
                "source_label": str(item.get("title") or "") or "Discourse transcript",
                "url": url,
                "kind": "verbatim_quote",
                "evidence_id": item["evidence_id"],
                "start_ms": start_ms,
                "end_ms": item.get("end_ms"),
            }
        )
    if not pool:
        logger.warning("Ritual: no governed verbatim evidence available; serving practice prompt")
        return _practice_prompt_for(day)
    # Sorted by id so the day-seeded pick does not depend on store scroll order.
    pool.sort(key=lambda q: q["evidence_id"])
    index = int.from_bytes(hashlib.sha256(day.encode("utf-8")).digest()[:8], "big") % len(pool)
    return pool[index]


async def _safe_teaching_uncached(day: str) -> dict:
    """``_teaching_for`` plus the withdrawal fence.

    Starts at the deterministic pick and advances to the next pool entry until
    one is current, so the same day still maps to the same quote while nothing
    is withdrawn. If none passes, serve the labelled practice prompt (never a
    teacher quotation) rather than an unfenced quote.
    """
    if _canonical_evidence_enforced([]):
        return await _canonical_teaching_for(day)
    pool = _teaching_pool()
    first = _teaching_for(day)
    if first.get("kind") != "verbatim_quote":
        return first  # practice prompts are product copy, not source evidence
    start = pool.index(next(q for q in pool if q["text"] == first["text"]))
    for step in range(min(len(pool), _MAX_WITHDRAWAL_PROBES)):
        candidate = pool[(start + step) % len(pool)]
        if await _quote_is_current(candidate):
            return dict(candidate)
    logger.warning("Ritual: no current verbatim quote; serving practice prompt")
    return _practice_prompt_for(day)


# --- Redis: teachings.py lazy-client pattern + bounded failure backoff -------

_redis_client: Any = None
_redis_retry_at = 0.0


def _get_redis():
    """Sync Redis client, or None while Redis is unreachable (never raises)."""
    global _redis_client, _redis_retry_at
    if _redis_client is not None:
        return _redis_client
    if time.monotonic() < _redis_retry_at:
        return None
    try:
        import redis

        client = redis.Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=2)
        client.ping()
    except Exception as exc:  # Redis is optional — teaching must still serve
        logger.warning("Ritual streak store unavailable (redis): %s", exc)
        _redis_retry_at = time.monotonic() + REDIS_RETRY_SECONDS
        return None
    _redis_client = client
    return client


def _read_streak(uid: str) -> Optional[dict]:
    client = _get_redis()
    if client is None:
        return None
    try:
        raw = client.get(f"{STREAK_KEY_PREFIX}{uid}")
    except Exception as exc:
        logger.warning("Ritual streak read failed: %s", exc)
        return None
    if not raw:
        return None
    try:
        state = json.loads(raw)
    except ValueError:
        logger.warning("Ritual streak state unreadable for user %s", sanitize_log_input(uid[:8]))
        return None
    if not isinstance(state, dict):
        return None
    count, last_date = state.get("count"), state.get("last_date")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return None
    if not isinstance(last_date, str):
        return None
    return {"count": count, "last_date": last_date}


def _write_streak(uid: str, state: dict) -> bool:
    client = _get_redis()
    if client is None:
        return False
    try:
        client.setex(
            f"{STREAK_KEY_PREFIX}{uid}",
            STREAK_TTL_SECONDS,
            json.dumps(state, separators=(",", ":")),
        )
        return True
    except Exception as exc:
        logger.warning("Ritual streak write failed: %s", exc)
        return False


def _advance_streak(state: Optional[dict], today: str) -> dict:
    """same day → no-op, yesterday → +1, gap (or first day) → reset to 1."""
    if state and state["last_date"] == today:
        return dict(state)
    if state and state["last_date"] == _yesterday(today):
        return {"count": state["count"] + 1, "last_date": today}
    return {"count": 1, "last_date": today}


def _effective_streak(state: Optional[dict], today: str) -> Optional[int]:
    """null = unknown (no session / Redis down); 0 = known, no active streak."""
    if state is None:
        return None
    if state["last_date"] in (today, _yesterday(today)):
        return state["count"]
    return 0


def _user_id(user: Optional[dict]) -> Optional[str]:
    """Real authenticated identity only — anonymous/dev fallbacks never streak."""
    if not user or not isinstance(user, dict):
        return None
    if user.get("is_anonymous"):
        return None
    uid = user.get("sub") or user.get("id")
    if not uid or not isinstance(uid, str) or uid == "anonymous":
        return None
    return uid


@router.get("/today")
async def today_teaching(user: dict = Depends(get_optional_user)) -> dict:
    """Public: today's deterministic teaching + caller streak (null when unknown)."""
    today = _utc_today()
    uid = _user_id(user)
    state = _read_streak(uid) if uid else None
    return {
        "date": today,
        "teaching": await _safe_teaching_for(today),
        "streak": _effective_streak(state, today),
        "last_date": state["last_date"] if state else None,
        "checked_in_today": bool(state and state["last_date"] == today),
    }


@router.post("/checkin")
async def checkin(user: dict = Depends(get_current_user_from_supabase)) -> dict:
    """Auth'd: record today's check-in. Redis outage degrades to streak=null."""
    uid = _user_id(user)
    if not uid:
        raise HTTPException(status_code=401, detail="Sign in to keep a streak")

    today = _utc_today()
    # why: _teaching_for is the unfenced legacy pick; under canonical enforcement it would
    # hand back an evidence_id-less quote the guard refuses on /today.
    teaching = await _safe_teaching_for(today)
    state = _read_streak(uid)
    new_state = _advance_streak(state, today)
    stored = True if new_state == state else _write_streak(uid, new_state)
    return {
        "date": today,
        "streak": new_state["count"] if stored else None,
        "last_date": new_state["last_date"] if stored else None,
        "checked_in_today": stored,
        "teaching": teaching,
    }

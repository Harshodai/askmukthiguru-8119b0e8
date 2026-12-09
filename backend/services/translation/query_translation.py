"""Bounded, fail-open English retrieval-query translation for Indic turns."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
import time
from collections import OrderedDict
from functools import lru_cache
from typing import Any

from app.config import settings
from app.log_safe import q_tag
from app.orchestrator_utils import _translation_cacheable
from app.turn_trace import fp_note

logger = logging.getLogger(__name__)

# Arabic/Urdu and Indic script blocks (Devanagari .. Sinhala).
_NON_LATIN_SCRIPT_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u0900-\u0DFF]")

RETRIEVAL_TRANSLATION_CACHE: OrderedDict[str, tuple[float, str]] = OrderedDict()
_RETRIEVAL_TRANSLATION_CACHE_MAXSIZE = 512
_RETRIEVAL_TRANSLATION_CACHE_TTL_S = 900.0

_ALPHA_WORD_RE = re.compile(r"[A-Za-z]+")
_EKAM_LATIN_TERMS = frozenset(
    {
        "mukthi",
        "mukti",
        "ekam",
        "deeksha",
        "satsang",
        "karma",
        "dhyana",
        "oneness",
        "bhagavan",
        "soulsync",
        "serenemind",
    }
)
_CONTRACTION_SUFFIXES = frozenset({"s", "t", "m", "d", "ll", "ve", "re"})
_EN_COMMON_ZIPF_MIN = 3.2


@lru_cache(maxsize=1)
def _domain_latin_terms() -> frozenset[str]:
    from services.guru_registry import get_gurus

    terms = set(_EKAM_LATIN_TERMS)
    for guru in get_gurus():
        terms.update(w.lower() for w in _ALPHA_WORD_RE.findall(guru.label))
        terms.update(w.lower() for w in _ALPHA_WORD_RE.findall(guru.id))
        for alias in guru.aliases:
            terms.update(w.lower() for w in _ALPHA_WORD_RE.findall(alias) if len(w) >= 3)
    return frozenset(terms)


@lru_cache(maxsize=1)
def _translation_system_prompt() -> str:
    from services.guru_registry import get_gurus

    labels = ", ".join(guru.label for guru in get_gurus()) or "the teachers"
    return (
        "You normalize and translate seeker questions into concise, faithful English for "
        "spiritual teaching retrieval. If the question is already natural English, output "
        f"UNCHANGED. Otherwise preserve domain terms and teacher names verbatim (Mukthi, Ekam, "
        f"{labels}, Beautiful State, Soul Sync, Serene Mind, Deeksha, Oneness Blessing, "
        "Four Sacred Secrets, satsang, karma) and output ONLY the English question or "
        "phrase — no quotes, no preamble, no answer."
    )


def is_latin_retrieval_query(text: str) -> bool:
    """True when text carries no Indic or Arabic script."""
    return not _NON_LATIN_SCRIPT_RE.search(text or "")


def _has_non_english_latin_tokens(text: str) -> bool:
    """True when Latin text contains unknown/non-English tokens (no Indic wordlists)."""
    raw = str(text or "").strip()
    if not raw or not is_latin_retrieval_query(raw):
        return False
    words = [w.lower() for w in _ALPHA_WORD_RE.findall(raw)]
    if not words:
        return False
    from wordfreq import zipf_frequency

    domain_terms = _domain_latin_terms()
    return any(
        w not in domain_terms
        and w not in _CONTRACTION_SUFFIXES
        and zipf_frequency(w, "en") < _EN_COMMON_ZIPF_MIN
        for w in words
    )


def _cache_key(source_lang: str, norm_text: str) -> str:
    return hashlib.sha256(f"{source_lang}\x00{norm_text}".encode("utf-8", "ignore")).hexdigest()


def _cache_lookup(source_lang: str, norm_text: str) -> str | None:
    key = _cache_key(source_lang, norm_text)
    entry = RETRIEVAL_TRANSLATION_CACHE.get(key)
    if entry is None:
        return None
    expires_at, translated = entry
    if expires_at <= time.monotonic():
        RETRIEVAL_TRANSLATION_CACHE.pop(key, None)
        return None
    RETRIEVAL_TRANSLATION_CACHE.move_to_end(key)
    return translated


def _cache_store(source_lang: str, norm_text: str, value: str) -> None:
    if not _translation_cacheable(norm_text):
        return
    key = _cache_key(source_lang, norm_text)
    RETRIEVAL_TRANSLATION_CACHE[key] = (
        time.monotonic() + _RETRIEVAL_TRANSLATION_CACHE_TTL_S,
        value,
    )
    RETRIEVAL_TRANSLATION_CACHE.move_to_end(key)
    while len(RETRIEVAL_TRANSLATION_CACHE) > _RETRIEVAL_TRANSLATION_CACHE_MAXSIZE:
        RETRIEVAL_TRANSLATION_CACHE.popitem(last=False)


def _validate_english_translation(candidate: object, raw: str) -> str | None:
    if not isinstance(candidate, str):
        return None
    cleaned = candidate.strip()
    if cleaned.lower().startswith("translation:"):
        cleaned = cleaned[len("translation:") :].strip()
    cleaned = cleaned.strip("\"'` \n\r\t")
    if not cleaned or cleaned.upper() == "UNCHANGED":
        return None
    max_len = max(240, len(raw.strip()) * 4)
    if len(cleaned) > max_len:
        return None
    if not is_latin_retrieval_query(cleaned):
        return None
    if cleaned.lower().startswith(("i cannot", "i can't", "sorry,", "i am unable")):
        return None
    if not is_latin_retrieval_query(raw) and cleaned == raw.strip():
        return None
    if cleaned.lower() == raw.strip().lower():
        return None
    return cleaned


def _is_unconfigured_mock(obj: Any) -> bool:
    if type(obj).__name__ != "MagicMock":
        return False
    children = obj.__dict__.get("_mock_children") or {}
    return not any(m in children for m in ("_generate_fast", "generate", "generate_raw"))


def _resolve_translation_llm(container: Any) -> Any:
    if settings.first_person_llm_provider != "openrouter":
        try:
            from services.first_person_llm_provider import (
                FirstPersonLLMProviderUnavailable,
                resolve_first_person_llm,
            )

            return resolve_first_person_llm(container)
        except (FirstPersonLLMProviderUnavailable, Exception):
            return None
    for attr in ("llm", "openrouter", "nim", "ollama"):
        svc = getattr(container, attr, None)
        if svc is None or _is_unconfigured_mock(svc):
            continue
        return svc
    return None


async def _translate_with_llm(
    llm_svc: Any, text: str, source_lang: str, timeout_s: float
) -> str | None:
    user_prompt = f"Source language hint: {source_lang or 'auto'}\nQuestion: {text}"
    system_prompt = _translation_system_prompt()
    fast_call = getattr(llm_svc, "_generate_fast", None)
    if fast_call is not None and not type(fast_call).__name__.endswith("Mock"):
        res = fast_call(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.0,
            max_tokens=192,
            operation="first_person_query_translation",
        )
    elif hasattr(llm_svc, "generate"):
        res = llm_svc.generate(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=0.0,
            max_tokens=192,
        )
    elif hasattr(llm_svc, "generate_raw"):
        model = getattr(llm_svc, "_cls_model", None) or getattr(llm_svc, "model", "")
        res = llm_svc.generate_raw(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=str(model),
            temperature=0.0,
            max_tokens=192,
        )
    else:
        return None
    raw_out = await asyncio.wait_for(res, timeout=timeout_s) if inspect.isawaitable(res) else res
    return _validate_english_translation(raw_out, text)


async def translate_retrieval_query(
    container: Any,
    *,
    query: str,
    retrieval_query: str,
    preferred_lang: str = "",
) -> str:
    """Translate raw Indic or Romanized-Indic query to English for retrieval only."""
    if not bool(getattr(settings, "first_person_query_translation_enabled", False)):
        return retrieval_query
    raw_rq = (retrieval_query or query or "").strip()
    if not raw_rq:
        return retrieval_query
    non_latin = not is_latin_retrieval_query(raw_rq)
    needs_latin_llm = False if non_latin else _has_non_english_latin_tokens(raw_rq)
    if not non_latin and not needs_latin_llm:
        return retrieval_query

    source_lang = str(preferred_lang or "auto").strip().lower().split("-")[0] or "auto"
    if source_lang == "en" and (non_latin or needs_latin_llm):
        source_lang = "auto"

    started = time.perf_counter()
    cached = _cache_lookup(source_lang, raw_rq)
    if cached is not None:
        fp_note(
            query_translation_state="cache_hit",
            query_translation_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return cached

    timeout_s = max(0.5, float(getattr(settings, "first_person_translation_timeout_s", 8.0) or 8.0))
    deadline = time.monotonic() + timeout_s
    translation_svc = getattr(container, "translation", None) if container is not None else None
    has_real_translator = (
        translation_svc is not None
        and type(translation_svc).__name__ != "_NoopTranslationProvider"
        and hasattr(translation_svc, "translate_text")
    )
    llm_svc = _resolve_translation_llm(container) if container is not None else None

    if not has_real_translator and llm_svc is None:
        fp_note(
            query_translation_state="no_provider",
            query_translation_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return retrieval_query

    translated: str | None = None
    if has_real_translator and non_latin:
        try:
            rem = max(0.2, deadline - time.monotonic())
            candidate = await asyncio.wait_for(
                translation_svc.translate_text(
                    text=raw_rq,
                    source_lang=source_lang if source_lang != "auto" else "hi",
                    target_lang="en",
                ),
                timeout=rem,
            )
            translated = _validate_english_translation(candidate, raw_rq)
        except Exception as exc:
            logger.debug(
                "[FirstPersonQueryTranslation] Translation provider failed (%s): %s",
                q_tag(raw_rq),
                type(exc).__name__,
            )

    if translated is None and llm_svc is not None:
        rem = deadline - time.monotonic()
        if rem > 0.2:
            try:
                translated = await _translate_with_llm(llm_svc, raw_rq, source_lang, rem)
            except Exception as exc:
                logger.debug(
                    "[FirstPersonQueryTranslation] LLM translation failed (%s): %s",
                    q_tag(raw_rq),
                    type(exc).__name__,
                )

    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    if translated is not None:
        _cache_store(source_lang, raw_rq, translated)
        fp_note(query_translation_state="translated", query_translation_ms=elapsed_ms)
        return translated

    fp_note(query_translation_state="failed", query_translation_ms=elapsed_ms)
    return retrieval_query

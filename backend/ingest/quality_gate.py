"""
Data Quality Gate — Apache Iceberg-Style Staged Validation

Design:
  Tier 1 (Free, instant):  deterministic checks — length, repetition, HTML ratio
  Tier 2 (LLM-powered):    spiritual relevance scoring with structured JSON output
  Tier 3 (On reject):      writes to Supabase staging_quality_queue for human review

Like Apache Iceberg:
  - Content sits in "staging" until it passes quality checks
  - Only PASS content is committed to Qdrant/Neo4j/LightRAG
  - Full audit trail in Supabase with reviewer assignment

ponytail: use lru_cache for doctrine term set, avoid re-reading DOCTRINE_SYNONYMS per call.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Optional
from urllib.parse import urlparse

from services.provenance import is_junk_text, is_third_party_channel

logger = logging.getLogger(__name__)


# ── Doctrine keywords (inlined to avoid ContainerBuilder OOM) ──────────────


@lru_cache(maxsize=1)
def _spiritual_keywords() -> frozenset[str]:
    """Cached set of all spiritual doctrine synonyms for keyword scanning."""
    return frozenset(
        [
            "beautiful state",
            "suffering state",
            "surrender",
            "oneness",
            "consciousness",
            "ekam",
            "deeksha",
            "soul sync",
            "four sacred secrets",
            "preethaji",
            "krishnaji",
            "sri preethaji",
            "sri krishnaji",
            "sri bhagavan",
            "sri amma",
            "sri amma bhagavan",
            "anandagiri",
            "sparsha deeksha",
            "smarana deeksha",
            "prana deeksha",
            "netra deeksha",
            "ojas",
            "hiranyagarbha",
            "brahmarandhra",
            "namaskara mudra",
            "saptapadi",
            "hamsa soham ekam",
            "vastu purusha mandala",
            "matra shastra",
            "neelakantha",
            "nagabharana",
            "ajna chakra",
            "sat-chit-ananda",
            "shivaratri",
            "antaryamin",
            "sthitha pragna",
            "ekam tapas",
            "ekam sattva",
            "ekam mithra",
            "ekam dhyana",
            "ekam mukthi",
            "ekam siddha",
            "ekam arogya",
            "ekam abhyasa",
            "moola mantra",
            "meditation",
            "dharma",
            "karma",
            "moksha",
            "atma",
            "brahman",
            "samsara",
            "guru",
            "sadhna",
            "sadhana",
            "mahavakya",
            "satsang",
            "sankalpa",
            "vairagya",
            "bhakti",
            "jnana",
            "kriya",
            "mantra",
            "maya",
            "jeevan mukta",
            "paramatma",
            "enlightenment",
            "liberation",
            "spiritual",
            "awakening",
            "mindfulness",
            "inner peace",
            "divine",
            "sacred",
            "soul",
            "awareness",
            "presence",
            "stillness",
            "silence",
            "transformation",
            "healing",
            "devotion",
            "bliss",
            "gratitude",
            "compassion",
            "love",
            "peace",
            "unity",
        ]
    )


# ── Result dataclass ──────────────────────────────────────────────────────────


@dataclass
class QualityResult:
    """Result of the data quality gate for a piece of content."""

    passed: bool
    score: int  # 0–100
    tier_reached: int  # 1, 2, or 3 (highest tier that ran before pass/fail)
    reasons: list[str] = field(default_factory=list)
    staging_id: Optional[str] = None  # Supabase UUID if sent to staging
    source_url: str = ""
    content_hash: str = ""

    def __str__(self) -> str:
        status = "✅ PASS" if self.passed else "❌ FAIL"
        return f"{status} score={self.score}/100 tier={self.tier_reached} reasons={self.reasons}"


class RejectionLedgerPersistenceError(RuntimeError):
    """Raised when a rejected chunk cannot be recorded in the durable X40 ledger."""


# ── Tier 1: Deterministic checks ─────────────────────────────────────────────


class DeterministicChecker:
    """Fast, zero-cost deterministic content validation."""

    MIN_LENGTH = 100  # characters
    MAX_HTML_RATIO = 0.15  # >15% HTML tags = likely scraped junk
    MAX_REPEAT_RATIO = 0.15  # top n-gram >15% of words = repetitive noise
    MIN_WORD_COUNT = 20
    NGRAM_SIZE = 3

    def _is_short_video(self, url: str) -> bool:
        """Detect if the URL points to a short video format (Reel/Short/TikTok)."""
        if not url:
            return False
        try:
            parsed = urlparse(url.strip())
            host = (parsed.hostname or "").lower()
            path = parsed.path.lower()
            if (
                host == "youtube.com"
                or host.endswith(".youtube.com")
                or host == "youtu.be"
                or host.endswith(".youtu.be")
            ):
                return "shorts/" in path
            if host == "instagram.com" or host.endswith(".instagram.com"):
                return "reel/" in path or "reels/" in path
            if host == "tiktok.com" or host.endswith(".tiktok.com"):
                return True
        except Exception:
            pass
        return False

    def check(
        self, text: str, source_url: str = "", speaker: str = ""
    ) -> tuple[bool, int, list[str]]:
        """
        Returns (passed, score_penalty, fail_reasons).
        score_penalty is subtracted from 100 by the gate orchestrator.

        `speaker` (channel/speaker attribution, when the caller has it yet —
        many ingest paths resolve it after this runs) gates third-party
        coverage of the gurus (e.g. news channels) the same way the junk-text
        check below gates LLM-refusal artifacts: reject at the door instead
        of indexing it and relying on a later serving-time filter.
        """
        reasons: list[str] = []
        penalty = 0

        stripped = text.strip()

        # Junk artifact check — deterministic, cheap, text-only. Catches LLM
        # refusal/meta-commentary that leaked into a chunk instead of being
        # filtered at ingest time (see backend/CLAUDE.md's documented example:
        # "...cannot be situated within the document's context..."). Shares
        # its pattern list with services/provenance.py so retrieval-time
        # classification and ingest-time rejection agree on what "junk" is.
        if is_junk_text(stripped):
            return False, 100, ["Junk extraction artifact detected (LLM refusal/meta-commentary)"]

        # Third-party channel check — coverage/commentary ABOUT the gurus
        # (e.g. a news channel's segment) is not their teaching and must not
        # be indexed as doctrine, however well-formed the prose is.
        if is_third_party_channel(speaker=speaker):
            return False, 100, [f"Third-party channel content rejected (speaker={speaker!r})"]

        # Apply Reel min-length grace: if URL matches short video formats,
        # lower the minimum bounds.
        is_short = self._is_short_video(source_url)
        min_len = 30 if is_short else self.MIN_LENGTH
        min_words = 5 if is_short else self.MIN_WORD_COUNT

        # Length check
        if len(stripped) < min_len:
            return False, 100, [f"Text too short ({len(stripped)} chars, min={min_len})"]

        words = stripped.lower().split()
        if len(words) < min_words:
            return False, 100, [f"Too few words ({len(words)}, min={min_words})"]

        # HTML pollution check
        html_tags = re.findall(r"<[^>]+>", stripped)
        html_ratio = len(html_tags) * 10 / max(len(stripped), 1)  # avg tag ~10 chars
        if html_ratio > self.MAX_HTML_RATIO:
            reasons.append(f"High HTML pollution ratio ({html_ratio:.1%})")
            penalty += 30

        # Repetition check — detect "thank you thank you thank you" patterns
        # Only run on length >= 40 words to avoid false positives on short greetings
        if len(words) >= 40:
            repeat_ratio = self._check_repetition(words)
            if repeat_ratio > self.MAX_REPEAT_RATIO:
                if repeat_ratio > 0.25:
                    reasons.append(
                        f"Severe repetitive noise detected (n-gram density={repeat_ratio:.1%})"
                    )
                    penalty += 60
                else:
                    reasons.append(
                        f"Repetitive content detected (n-gram density={repeat_ratio:.1%})"
                    )
                    penalty += 25

        # Spiritual relevance keyword hit (bonus — reduces penalty)
        kw_hits = sum(1 for kw in _spiritual_keywords() if kw in stripped.lower())
        if kw_hits == 0:
            reasons.append("No spiritual doctrine keywords detected")
            penalty += 15

        # Information density (Task E2.5) — thin content penalty
        from app.config import settings

        density_min = float(getattr(settings, "quality_min_information_density", 0.35))
        density = information_density(stripped)
        if density < density_min:
            reasons.append(f"Low information density ({density:.2f}, min={density_min:.2f})")
            penalty += 20

        # Bias / loaded-language stub (Task E2.5) — flag but don't hard-fail alone
        bias_terms = detect_bias(stripped, getattr(settings, "quality_bias_blocklist", ""))
        if bias_terms:
            reasons.append(f"Loaded/bias terms detected: {bias_terms}")
            penalty += 25

        passed = penalty < 50
        return passed, penalty, reasons

    def _check_repetition(self, words: list[str]) -> float:
        """Return the highest n-gram frequency ratio. >MAX_REPEAT_RATIO = repetitive."""
        if len(words) < self.NGRAM_SIZE + 1:
            return 0.0
        ngrams: dict[tuple, int] = {}
        total = len(words) - self.NGRAM_SIZE + 1
        for i in range(total):
            gram = tuple(words[i : i + self.NGRAM_SIZE])
            ngrams[gram] = ngrams.get(gram, 0) + 1
        if not ngrams:
            return 0.0
        max_count = max(ngrams.values())
        return max_count / total


# ── Tier 1+: Information density / fact-check / bias stubs (Task E2.5) ────────

# Minimal stopword set so density scoring ignores filler words.
_DENSITY_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "and",
        "or",
        "but",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "of",
        "to",
        "in",
        "on",
        "for",
        "with",
        "as",
        "by",
        "at",
        "from",
        "it",
        "this",
        "that",
        "these",
        "those",
        "i",
        "you",
        "we",
        "they",
        "he",
        "she",
        "his",
        "her",
        "not",
        "so",
        "if",
        "then",
        "than",
        "do",
        "does",
        "did",
        "have",
        "has",
        "had",
    }
)


def information_density(text: str) -> float:
    """
    Ratio of unique meaningful (non-stopword) tokens to total tokens.
    Higher = denser. Low density → thin/gibberish content.
    Ponytail: one function, no class.
    """
    words = [w.strip(".,!?;:\"'()[]").lower() for w in text.split()]
    words = [w for w in words if w]
    if not words:
        return 0.0
    meaningful = [w for w in words if w not in _DENSITY_STOPWORDS and len(w) > 2]
    if not meaningful:
        return 0.0
    return len(set(meaningful)) / len(meaningful)


# Tiny built-in blocklist for the bias-detection stub. Extend via
# settings.quality_bias_blocklist (comma-separated) for production use.
_BIAS_BLOCKLIST_STUB = frozenset(
    {
        "heretic",
        "infidel",
        "blasphemy",
        "cultist",
        "heathen",
    }
)


def detect_bias(text: str, extra_blocklist: str = "") -> list[str]:
    """
    Stub bias/loaded-language detector. Returns list of flagged terms found.
    Ponytail: blocklist scan, no NLP. Returns [] when clean.
    """
    terms = set(_BIAS_BLOCKLIST_STUB)
    if extra_blocklist:
        terms.update(t.strip().lower() for t in extra_blocklist.split(",") if t.strip())
    lower = text.lower()
    return [t for t in terms if t in lower]


from app.config import settings


def gate_summary_faithfulness(
    summary: str,
    source_chunks: list[str],
    scorer: Any,
    floor: float | None = None,
) -> tuple[bool, float]:
    """
    Faithfulness gate for a generated summary against its own source chunks.

    RAPTOR has an LLM summarise each cluster and writes that text straight into
    the retrieval index as ground truth, later quoted to a seeker as doctrine.
    Every other ingest filter is a FORMAT check, so a fluent fabrication in
    devotional register sails through. This is the missing content check: score
    the summary (the "answer") against the source chunks (the "context") with the
    already-loaded embedder, and reject a summary the sources don't support.

    scorer: LettuceDetectService, or anything exposing
        score_faithfulness(query, context, answer) -> {"score": float}.
    Returns (passed, score). Fails closed (False, 0.0) on empty input or scorer
    error — re-opening the hole this closes is the worse failure for a doctrine
    index, and the leaf chunks survive regardless.
    """
    if not summary.strip() or not source_chunks:
        return False, 0.0
    context = "\n\n".join(c for c in source_chunks if c and c.strip())
    if not context:
        return False, 0.0
    effective_floor = floor if floor is not None else settings.raptor_summary_faithfulness_floor
    try:
        result = scorer.score_faithfulness("", context, summary)
        score = float(result.get("score", 0.0))
    except Exception as e:  # noqa: BLE001 — fail closed, summary is dropped not crashed
        logger.warning("Summary faithfulness scoring failed, gating out: %s", e)
        return False, 0.0
    return score >= effective_floor, score


# ── Tier 2: LLM quality scoring ───────────────────────────────────────────────

QUALITY_PROMPT = """You are a Data Quality Auditor for the AskMukthiGuru spiritual AI knowledge base.

Evaluate the following text and return a JSON quality assessment.

Rules for spiritual content quality:
- PASS (score 70-100): coherent spiritual teaching, discourse, Q&A, or practice guidance
- BORDERLINE (score 40-69): tangentially related, partially coherent, or low-density teaching
- FAIL (score 0-39): gibberish, unrelated content, repetitive noise, or promotional material

IMPORTANT: This is a spiritual platform. Be strict about relevance. A cooking video transcript should FAIL.
A Q&A about life, consciousness, or meditation should PASS even if informal.

Respond ONLY with valid JSON, no markdown:
{
  "score": <0-100>,
  "verdict": "PASS" | "BORDERLINE" | "FAIL",
  "is_spiritual": true | false,
  "coherence": "high" | "medium" | "low",
  "reasons": ["reason1", "reason2"]
}"""


# openrouter_service.py:_graceful_degradation and nim_service.py's mirrored
# fallback both emit one of exactly these two fixed strings when the circuit
# breaker is open or a call is exhausted-retry, with no metadata crossing the
# call boundary to distinguish that from a genuine LLM answer. Without this
# check, LLMQualityScorer treats every degraded response as a permanent
# "not valid JSON" quality failure and quarantines otherwise-good content —
# observed live: 370 of 428 ingestion rejections in one run traced to exactly
# this (2026-08-27).
_DEGRADED_FALLBACK_PREFIXES = (
    "I'm currently experiencing a temporary connectivity issue with my knowledge base.",
    "I'm here and listening. However, I'm experiencing a temporary connection issue",
)


def _is_degraded_fallback(raw: str) -> bool:
    """True if `raw` is a canned provider-degradation string, not a real answer."""
    stripped = raw.strip()
    return any(stripped.startswith(prefix) for prefix in _DEGRADED_FALLBACK_PREFIXES)


class LLMQualityScorer:
    """LLM-powered quality scoring with structured JSON output."""

    def __init__(self, llm_service: Any):
        self._llm = llm_service
        self._timeout = 30  # seconds per LLM call
        self._max_attempts = 3  # bounded retry on provider degradation only

    async def score(self, text: str, source_url: str = "") -> tuple[int, list[str]]:
        """
        Returns (score 0-100, reasons).
        Samples 3 strategic positions (start, middle, end) to avoid blowing context.
        Retries (with backoff) when the provider returns a degraded-fallback
        string instead of a real answer -- circuit breakers self-recover on a
        timer, so a transient open state should not permanently quarantine
        genuinely good content.
        """
        sample = self._sample_text(text, sample_size=800, positions=3)
        prompt = f"Text to evaluate (sampled from: {source_url or 'unknown'}):\n---\n{sample}\n---"

        for attempt in range(1, self._max_attempts + 1):
            try:
                raw = await asyncio.wait_for(
                    self._llm.generate(
                        system_prompt=QUALITY_PROMPT,
                        user_prompt=prompt,
                        temperature=0.0,
                    ),
                    timeout=self._timeout,
                )
            except TimeoutError:
                logger.warning("LLM quality score timed out — quarantining as UNKNOWN")
                return 0, ["QUALITY_UNKNOWN: LLM timeout; manual review required"]
            except Exception as e:
                logger.warning("LLM quality scoring failed — quarantining as UNKNOWN: %s", e)
                return 0, [f"QUALITY_UNKNOWN: LLM scoring unavailable: {e}"]

            if _is_degraded_fallback(raw):
                if attempt < self._max_attempts:
                    logger.warning(
                        "LLM quality scorer got a degraded-provider fallback "
                        "(circuit breaker likely open) — retrying (%d/%d)",
                        attempt,
                        self._max_attempts,
                    )
                    await asyncio.sleep(2.0 * attempt)
                    continue
                logger.warning(
                    "LLM quality scorer still degraded after %d attempts — quarantining as UNKNOWN",
                    self._max_attempts,
                )
                return 0, [
                    "QUALITY_UNKNOWN: provider degraded (circuit breaker open) after retries"
                ]

            return self._parse_json_response(raw)

        return 0, ["QUALITY_UNKNOWN: exhausted retries"]  # unreachable

    def _parse_json_response(self, raw: str) -> tuple[int, list[str]]:
        import json

        # Strip any markdown code fences
        clean = re.sub(r"```(?:json)?", "", raw).strip().strip("`")
        # Find the JSON object
        match = re.search(r"\{.*\}", clean, re.DOTALL)
        if not match:
            # Fallback: check if score was outputted directly without enclosing object
            score_match = re.search(r'"?score"?\s*[:=]\s*(\d+)', raw, re.IGNORECASE)
            if score_match:
                score = int(score_match.group(1))
                is_spiritual = True
                spiritual_match = re.search(
                    r'"?is_spiritual"?\s*[:=]\s*(true|false)', raw, re.IGNORECASE
                )
                if spiritual_match and spiritual_match.group(1).lower() == "false":
                    is_spiritual = False
                reasons = ["Extracted score via direct regex fallback"]
                if not is_spiritual:
                    reasons.insert(0, "Content not identified as spiritual/philosophical")
                    score = min(score, 39)
                return max(0, min(100, score)), reasons
            logger.warning(f"LLM quality response not JSON: {raw[:200]}")
            return 0, ["QUALITY_UNKNOWN: LLM response was not valid JSON"]

        json_str = match.group()
        try:
            data = json.loads(json_str)
            score = int(data.get("score", 50))
            reasons = data.get("reasons", [])
            if not data.get("is_spiritual", True):
                reasons.insert(0, "Content not identified as spiritual/philosophical")
                score = min(score, 39)
            return max(0, min(100, score)), reasons
        except (json.JSONDecodeError, ValueError, TypeError) as e:
            # Resilient JSON repair: remove trailing commas, unescaped chars
            try:
                repaired = re.sub(r",\s*([\]}])", r"\1", json_str)
                data = json.loads(repaired)
                score = int(data.get("score", 50))
                reasons = data.get("reasons", [])
                if not data.get("is_spiritual", True):
                    reasons.insert(0, "Content not identified as spiritual/philosophical")
                    score = min(score, 39)
                logger.info(
                    f"Successfully repaired malformed LLM JSON in quality gate (score={score})"
                )
                return max(0, min(100, score)), reasons
            except Exception:
                pass

            # Regex field extraction fallback
            score_match = re.search(r'"?score"?\s*[:=]\s*(\d+)', json_str, re.IGNORECASE)
            if score_match:
                score = int(score_match.group(1))
                is_spiritual = True
                spiritual_match = re.search(
                    r'"?is_spiritual"?\s*[:=]\s*(true|false)', json_str, re.IGNORECASE
                )
                if spiritual_match and spiritual_match.group(1).lower() == "false":
                    is_spiritual = False

                reasons = ["Extracted score via regex recovery from malformed JSON"]
                if not is_spiritual:
                    reasons.insert(0, "Content not identified as spiritual/philosophical")
                    score = min(score, 39)
                logger.info(
                    f"Recovered quality score via regex extractor from malformed JSON (score={score})"
                )
                return max(0, min(100, score)), reasons

            logger.warning(f"JSON parse error in quality response: {e}")
            return 0, [f"QUALITY_UNKNOWN: JSON parse error: {e}"]

    def _sample_text(self, text: str, sample_size: int, positions: int) -> str:
        """Sample text from start, middle, and end positions."""
        if len(text) <= sample_size * positions:
            return text[: sample_size * positions]

        step = len(text) // positions
        samples = []
        for i in range(positions):
            start = i * step
            samples.append(text[start : start + sample_size])
        return "\n\n[...]\n\n".join(samples)


# ── Tier 3: Supabase staging queue ────────────────────────────────────────────


class StagingQueue:
    """Writes rejected/borderline content to Supabase for human review."""

    def __init__(self, supabase_client: Optional[Any] = None):
        self._client = supabase_client
        self._disabled = False

    async def submit(
        self,
        source_url: str,
        content_preview: str,
        quality_score: int,
        fail_reasons: list[str],
        content_hash: str = "",
    ) -> Optional[str]:
        """
        Write to staging_quality_queue. Returns staging ID or None on failure.
        Non-blocking — failure here never blocks ingestion flow.
        """
        if not self._client or self._disabled:
            logger.debug("No Supabase client or staging disabled — staging queue write skipped")
            return None

        try:
            result = await asyncio.to_thread(
                lambda: (
                    self._client.table("staging_quality_queue")
                    .insert(
                        {
                            "source_url": source_url,
                            "content_preview": content_preview[:2000],
                            "quality_score": quality_score,
                            "fail_reasons": fail_reasons,
                            "content_hash": content_hash,
                            "status": "pending",
                        }
                    )
                    .execute()
                )
            )
            staging_id = result.data[0]["id"] if result.data else None
            logger.info(
                f"Staged for review: {source_url} (score={quality_score}) → id={staging_id}"
            )
            return staging_id
        except Exception as e:
            err_str = str(e)
            if (
                "401" in err_str
                or "unauthorized" in err_str.lower()
                or "credentials" in err_str.lower()
            ):
                logger.debug(
                    "Staging queue write skipped (Supabase unauthenticated/401): %s. Disabling staging queue for this run.",
                    e,
                )
                self._client = None
                self._disabled = True
            else:
                logger.warning(f"Staging queue write failed: {e}")
            return None


# ── Main Gate Orchestrator ────────────────────────────────────────────────────


class DataQualityGate:
    """
    Orchestrates all 3 quality tiers. Mirrors Apache Iceberg's commit→staging→merge pattern:
      - Tier 1 (deterministic) → reject immediately for obvious junk
      - Tier 2 (LLM score) → reject borderline/irrelevant content
      - Tier 3 (staging) → human review queue for rejected items

    Only content with score ≥ quality_threshold is committed to Qdrant/Neo4j/LightRAG.
    """

    DEFAULT_THRESHOLD = 65  # score ≥ 65 → PASS, < 65 → stage for review

    def __init__(
        self,
        llm_service: Optional[Any] = None,
        supabase_client: Optional[Any] = None,
        quality_threshold: Optional[int] = None,
        enabled: Optional[bool] = None,
    ):
        from app.config import settings

        self._llm_scorer = LLMQualityScorer(llm_service) if llm_service else None
        self._staging = StagingQueue(supabase_client)
        self._deterministic = DeterministicChecker()
        raw_threshold = getattr(settings, "data_quality_threshold", None)
        if raw_threshold is None:
            raw_threshold = getattr(settings, "quality_gate_threshold", None)
        if raw_threshold is None:
            raw_threshold = self.DEFAULT_THRESHOLD
        self._threshold = quality_threshold if quality_threshold is not None else int(raw_threshold)
        raw_enabled = getattr(settings, "data_audit_enabled", None)
        if raw_enabled is None:
            raw_enabled = True
        self._enabled = enabled if enabled is not None else bool(raw_enabled)

    async def run(self, text: str, source_url: str = "", speaker: str = "") -> QualityResult:
        """
        Run all quality tiers. Returns QualityResult.
        If not enabled, always returns PASS with score=100.
        """
        import hashlib

        content_hash = hashlib.sha256(text.encode()).hexdigest()[:16]

        if not self._enabled:
            return QualityResult(
                passed=True,
                score=100,
                tier_reached=0,
                reasons=["Quality gate disabled"],
                source_url=source_url,
                content_hash=content_hash,
            )

        # ── Tier 1: Deterministic ──────────────────────────────────────────
        t1_ok, t1_penalty, t1_reasons = self._deterministic.check(text, source_url, speaker=speaker)
        if not t1_ok:
            self._record_rejection_metric(t1_reasons, tier=1)
            result = QualityResult(
                passed=False,
                score=0,
                tier_reached=1,
                reasons=t1_reasons,
                source_url=source_url,
                content_hash=content_hash,
            )
            result.staging_id = await self._staging.submit(
                source_url, text[:500], 0, t1_reasons, content_hash
            )
            logger.warning(f"Quality gate T1 FAIL: {source_url} — {t1_reasons}")
            return result

        score_from_t1 = max(0, 100 - t1_penalty)

        # ── Tier 2: LLM Scoring ───────────────────────────────────────────
        if self._llm_scorer:
            llm_score, llm_reasons = await self._llm_scorer.score(text, source_url)
            quality_unknown = any(
                str(reason).startswith("QUALITY_UNKNOWN:") for reason in llm_reasons
            )
            # Blend T1 (40%) and LLM (60%) scores for robustness
            final_score = int(score_from_t1 * 0.4 + llm_score * 0.6)
            all_reasons = t1_reasons + llm_reasons
            tier = 2
        else:
            final_score = score_from_t1
            all_reasons = t1_reasons
            tier = 1
            quality_unknown = False

        # Unknown is never a pass. A scorer outage must quarantine the candidate
        # release instead of allowing a pass-like fallback score to publish.
        passed = final_score >= self._threshold and not quality_unknown

        result = QualityResult(
            passed=passed,
            score=final_score,
            tier_reached=tier,
            reasons=all_reasons,
            source_url=source_url,
            content_hash=content_hash,
        )

        # ── Tier 3: Staging if failed ─────────────────────────────────────
        if not passed:
            self._record_rejection_metric(all_reasons, tier=tier)
            result.staging_id = await self._staging.submit(
                source_url, text[:500], final_score, all_reasons, content_hash
            )
            logger.warning(
                f"Quality gate T2 FAIL: {source_url} score={final_score} — staged for review"
            )
        else:
            logger.info(f"Quality gate PASS: {source_url} score={final_score}/100")

        return result

    @staticmethod
    def _record_rejection_metric(reasons: list[str], tier: int) -> None:
        """Increment INGEST_QUALITY_GATE_REJECTIONS_TOTAL counter with classified reason label."""
        try:
            from app.metrics import INGEST_QUALITY_GATE_REJECTIONS_TOTAL

            primary = reasons[0] if reasons else "unknown"
            primary_lower = primary.lower()
            if (
                "too_short" in primary_lower
                or "text too short" in primary_lower
                or "too few words" in primary_lower
            ):
                reason_label = "too_short"
            elif "high_html_ratio" in primary_lower or "html pollution" in primary_lower:
                reason_label = "high_html_ratio"
            elif "high_repetition_ratio" in primary_lower or "repetitive" in primary_lower:
                reason_label = "high_repetition_ratio"
            elif "third-party" in primary_lower or "third_party" in primary_lower:
                reason_label = "third_party_channel"
            elif "quality_unknown" in primary_lower:
                reason_label = "scorer_unknown"
            elif "artifact" in primary_lower:
                reason_label = "artifact_detected"
            else:
                reason_label = "low_spiritual_score"

            INGEST_QUALITY_GATE_REJECTIONS_TOTAL.labels(
                reason=reason_label, tier=str(tier), layer="quality_gate"
            ).inc()
        except Exception as e:
            logger.debug(f"Failed to record rejection metric (non-fatal): {e}")

    async def run_chunks(
        self, chunks: list[str], source_url: str = "", speaker: str = ""
    ) -> tuple[list[str], list[QualityResult]]:
        """
        Filter a list of chunks, returning only those that pass quality gate.
        Enforces 100% full-corpus inspection check (DEF-02) with zero bypass.
        Every rejected item is recorded in public.corpus_gate_rejections (Invariant X40 / DEF-03).
        """
        if not self._enabled or not chunks:
            return chunks, []

        results = []
        passed_chunks = []
        rejected_payloads = []

        for i, chunk in enumerate(chunks):
            qr = await self.run(chunk, source_url, speaker=speaker)
            results.append(qr)
            if qr.passed:
                passed_chunks.append(chunk)
            else:
                reason = qr.reasons[0] if qr.reasons else "low_quality"
                rejected_payloads.append((i, reason, chunk[:500]))
                logger.warning(
                    f"quality_gate chunk reject: source_url={source_url} index={i} reason={reason}"
                )

        if rejected_payloads:
            try:
                from app.telemetry_db import _get_client

                client = _get_client()
                if client is None:
                    raise RejectionLedgerPersistenceError(
                        "quality gate rejected chunks but the rejection ledger is unavailable"
                    )
                rows = []
                for idx, r, span in rejected_payloads:
                    tier = results[idx].tier_reached
                    # ``tier_reached`` is an int (0-3). A double or any other object means the
                    # verdict is unverified evidence, not a gate decision: X40 requires every
                    # rejection to be durable, it never licenses persisting corrupt provenance.
                    # Until 2026-11-12 this formatted the object straight into ``gate_layer``,
                    # so a mocked run wrote ``quality_gate_tier_<MagicMock ...>`` rows into the
                    # live ``corpus_gate_rejections`` table.
                    if (
                        isinstance(tier, bool)
                        or not isinstance(tier, int)
                        or tier not in (0, 1, 2, 3)
                    ):
                        raise RejectionLedgerPersistenceError(
                            "quality gate rejected a chunk with invalid tier provenance "
                            f"(index={idx})"
                        )
                    rows.append(
                        {
                            "source_url": source_url or "unknown",
                            "chunk_index": idx,
                            "gate_layer": f"quality_gate_tier_{tier}",
                            "gate_verdict": "rejected",
                            "reason": r,
                            "gate_reason": r,
                            "matched_span": span[:500],
                            "point_id": str(
                                uuid.uuid5(uuid.NAMESPACE_URL, f"{source_url}_{idx}_0")
                            ),
                        }
                    )
                client.table("corpus_gate_rejections").insert(rows).execute()
            except RejectionLedgerPersistenceError:
                raise
            except Exception as db_err:
                logger.error(
                    "Failed to persist corpus_gate_rejections in quality_gate: %s",
                    type(db_err).__name__,
                )
                raise RejectionLedgerPersistenceError(
                    "quality gate rejected chunks but could not persist their rejection ledger rows"
                ) from db_err

        return passed_chunks, results


def record_gate_rejections(
    source_url: str,
    gate_layer: str,
    rejections: list[tuple[int | None, str, str]],
) -> None:
    """Record adapter-level rejections in ``corpus_gate_rejections`` (X40, row 26.4.5).

    ``rejections`` is ``[(chunk_index | None, reason, matched_span)]``. This is a thin
    wrapper over ``ingest.pipeline._persist_ingestion_rejection`` so every adapter writes
    the SAME ledger through the SAME function (no second ledger).

    Failure policy (decided 2026-12-07, global rule "raise, never swallow"): an
    unavailable ledger or a failed insert raises ``RejectionLedgerPersistenceError`` and
    bumps ``corpus_gate_rejections_persist_failed_total``. A rejection that cannot be
    audited must not be dropped silently, so the adapter's ingest call fails instead of
    carrying on. The rejected item is never written either way, because the adapters
    filter it out before this call; the raise only stops the *job*, never accepts the item.
    """
    if not rejections:
        return
    from app.metrics import (
        CORPUS_GATE_REJECTIONS_PERSIST_FAILED_TOTAL,
        CORPUS_GATE_REJECTIONS_PERSISTED_TOTAL,
    )
    from app.telemetry_db import _get_client
    from ingest.pipeline import _persist_ingestion_rejection

    rows = []
    for idx, reason, span in rejections:
        row: dict[str, Any] = {
            "source_url": source_url or "unknown",
            "gate_layer": gate_layer,
            "gate_verdict": "rejected",
            "reason": reason[:200],
            "gate_reason": reason[:200],
            "matched_span": (span or "")[:500],
        }
        if idx is not None:
            row["chunk_index"] = idx
        rows.append(row)
    try:
        _persist_ingestion_rejection(_get_client(), rows)
    except RejectionLedgerPersistenceError:
        CORPUS_GATE_REJECTIONS_PERSIST_FAILED_TOTAL.inc(len(rows))
        raise
    CORPUS_GATE_REJECTIONS_PERSISTED_TOTAL.inc(len(rows))


async def arecord_gate_rejections(
    source_url: str,
    gate_layer: str,
    rejections: list[tuple[int | None, str, str]],
) -> None:
    """Async wrapper: the Supabase insert is blocking I/O, keep it off the event loop."""
    await asyncio.to_thread(record_gate_rejections, source_url, gate_layer, rejections)


if __name__ == "__main__":
    """Quick self-check."""
    import asyncio

    checker = DeterministicChecker()

    # Good spiritual text
    good = (
        "Sri Preethaji teaches us that the Beautiful State is a state of inner calm, "
        "not dependent on external circumstances. Through Soul Sync meditation, we learn "
        "to access this state moment by moment, regardless of what is happening around us. "
        "This is the essence of the Four Sacred Secrets taught at Ekam World Centre."
    )
    ok, pen, reasons = checker.check(good)
    print(f"Good text: passed={ok} penalty={pen} reasons={reasons}")

    # Bad repetitive text
    bad = "thank you thank you thank you so much thank you very much thank you " * 10
    ok2, pen2, reasons2 = checker.check(bad)
    print(f"Bad text: passed={ok2} penalty={pen2} reasons={reasons2}")
    assert not ok2, "Should reject repetitive text"

    # Information density self-check
    dense = "Consciousness liberation meditation dharma karma moksha awareness presence stillness"
    thin = "the the the the the the the the the the the the the the the the"
    print(f"dense density={information_density(dense):.2f}")
    print(f"thin density={information_density(thin):.2f}")
    assert information_density(dense) > information_density(thin)

    # Bias stub self-check
    assert detect_bias("this is a heretic teaching") == ["heretic"]
    assert detect_bias("a peaceful meditation") == []

    # Summary faithfulness gate: supported summary passes, fabrication is gated out
    class _FakeScorer:
        def score_faithfulness(self, q, context, answer):
            # crude stand-in: score = word overlap of answer with context
            ctx = set(re.findall(r"\w+", context.lower()))
            ans = set(re.findall(r"\w+", answer.lower()))
            return {"score": len(ans & ctx) / max(1, len(ans))}

    sources = ["Surrender is the path to the beautiful state taught at Ekam."]
    supported, s1 = gate_summary_faithfulness(
        "Surrender leads to the beautiful state.", sources, _FakeScorer()
    )
    fabricated, s2 = gate_summary_faithfulness(
        "Krishnaji promises followers guaranteed wealth and eternal youth.",
        sources,
        _FakeScorer(),
    )
    assert supported is True, f"supported summary should pass (score={s1})"
    assert fabricated is False, f"fabrication should be gated out (score={s2})"
    print("✅ Self-check passed")

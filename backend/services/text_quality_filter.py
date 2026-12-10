"""Shared LLM-artifact detector — the single gate for text that gets persisted.

Why this exists
---------------
A 2026-08-01 corpus audit found **13.7% of the 89,061 live `spiritual_wisdom`
chunks** (~12,193 chunks across 186 of 391 source videos) carried the extraction
LLM's own chain-of-thought, embedded and retrievable as doctrine. Verbatim, live:

    "Sadhana is a term in the teaching. a common transcription error where a
     space is omitted."

The root cause was not one bad function — it was three validators that each
guarded one path and never the others:

  * ``OKFQualityFilter``            → only ``OKFStore.list_entries()`` (23 entries)
  * ``raptor.py`` topic-label check → only RAPTOR summaries (correct: fail-closed)
  * ``_contains_prompt_leak``       → only ``ingest/corrector.py``

Nothing guarded the Qdrant write path, and ``pipeline._extract_topics`` salvaged
unparseable LLM output through a *blocklist* — which fails open by construction.
So reasoning text became a "topic", was written into the chunk header, embedded,
and served to seekers as teaching.

This module is the shared detector both paths now call, so a pattern added once
is enforced at every persistence point.

Design
------
**High precision over high recall.** Every pattern here is an unambiguous machine
artifact — markdown task scaffolding, explicit self-reference to the prompt, or a
known debug header. Ambiguous natural language is deliberately excluded: "We are
given" appears in real teachings, and deleting doctrine is a worse failure than
keeping one dirty chunk. Rejections are returned with the matched span so they
are auditable, never silently dropped.

**Index-preserving.** ``select_clean`` returns *indices*, not a filtered list, so
callers can realign parallel arrays (metadata, speaker labels). Returning a bare
filtered list is exactly what let ``_embed_and_upsert`` shift every subsequent
chunk's metadata onto the wrong chunk whenever one chunk was dropped.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from typing import Any

logger = logging.getLogger(__name__)

# Unambiguous machine artifacts. Every entry must be text a guru would never say.
# When in doubt, leave it out — a false positive deletes doctrine.
_ARTIFACT_PATTERNS: tuple[str, ...] = (
    # -- markdown task scaffolding emitted by a reasoning model --
    # The bare `\b` alternative (word-boundary with no `**`/numbering anchor)
    # was found live 2026-08-29: it matched ordinary prose containing the word
    # "conclusion" ("...this chunk is the closing blessing and conclusion of a
    # guided meditation...") -- real doctrine, not scaffolding. These words are
    # common in genuine spiritual teaching text; only the markdown-heading
    # SHAPE (bold, or a numbered-list item) is the actual artifact signal.
    # Lines 57/59/60 below already anchor the "Deconstruct/Analyze the X" and
    # numbered-heading cases precisely, so this line only needs the bold form.
    r"\*\*\s*(?:\d+[\s.)]+)?(?:\*\*)?\s*(?:Analyze|Analyse|Conclusion|Deconstruct|Synthesiz|Refine|Brainstorm)\b",
    r"\*\*\s*Step\s*\d",
    r"^\s*\d+[\s.)]+(?:\*\*)?[A-Z][a-z]+ the (?:Input|Text|Sentence|Rules|User|Request|Prompt)",
    r"^\s*\*\s+\*\*(?:Source Material|Core Problem|Key Concept|Persona|Primary Theme|Underlying Issue|Direct Answer)\s*:\*\*",
    r"\bDeconstruct the (?:User|Input|Text|Sentence|Rules|Request|Prompt)\b",
    r"\b(?:Analyze|Analyse) the (?:User|Input|Text|Sentence|Rules|Request|Prompt)\b",
    # -- explicit self-reference to the prompt / task --
    r"\bI(?:'ve| have) been asked to\b",
    r"\bMy task is to\b",
    r"\bI need to (?:analyze|analyse|determine|classify|extract|identify)\b",
    r"\bLet me (?:analyze|analyse|break this|think about)\b",
    r"\bThe user (?:wants me to|has provided|is asking|has essentially)\b",
    r"\bInterpret the Input\b",
    # -- rubric / self-evaluation commentary --
    r"\bThis (?:looks good|fits well|is a classic distinction)\b",
    r"^\s*\*\s+\"[^\"]{2,60}\"\s+-\s+This\b",
    r"\bThis gets to the\b",
    # -- instruction echo from the extraction prompt itself --
    r"\bReturn ONLY a JSON\b",
    r"\bDo NOT include reasoning\b",
    r"\bcomma-separated list\b",
    # -- meta-prompt analysis / topic generation scaffolding --
    r"\bThe system is analyzing\b",
    r"\bCore Task\s*:",
    r"\bThe output format is secondary\b",
    r"\bGenerating a topic label\b",
    r"\bRefining a list of potential topic\b",
    r"\bevaluating (?:several|potential) topic labels\b",
    r"\bDecompose a spiritual teaching\b",
    # -- transcription-correction commentary leaking into the teaching --
    r"\ba common transcription error\b",
    # -- known debug headers / unresolved provenance --
    r"RAPTOR Level\s*:",
    r"_\(Source:\s*unknown\)_",
    r"^\s*>\s*\[Source:",
    r"^\s*>\s*\[RAPTOR",
)

_ARTIFACT_RE = re.compile("|".join(_ARTIFACT_PATTERNS), re.IGNORECASE | re.MULTILINE)

_FAST_ARTIFACT_ANCHORS = (
    "**",
    "analyze",
    "analyse",
    "deconstruct",
    "asked to",
    "my task",
    "i need to",
    "let me",
    "the user",
    "interpret the",
    "this looks",
    "this fits",
    "this is a classic",
    "this gets",
    " - this",
    "return only",
    "do not include",
    "comma-separated",
    "the system is",
    "core task",
    "output format",
    "generating a topic",
    "refining a list",
    "evaluating",
    "decompose a",
    "transcription error",
    "raptor",
    "(source:",
    "[source:",
)


# ASR decoder-loop detection. Whisper's known long-form failure mode is emitting
# a phrase on repeat, most often over silence. The 2026-08-01 audit found this in
# 2.72% of live chunks (~2,422), worst case the word "Each" repeated 3,924 times.
# A vector built from one token repeated thousands of times is not merely useless
# — it sits in a pathological region of the space and can surface for arbitrary
# queries. Regex cannot express "same n-gram many times", so this is a counter.
_LOOP_NGRAM = 5
_LOOP_MIN_REPEATS = 4
_LOOP_MIN_WORDS = 25
# A distributed refrain is legitimate rhetoric, not a loop: the v7 corpus max is
# 8 spread-out repeats of one 5-gram in 359 words (live 2026-10-16). Only a
# massive count flags regardless of spacing; anything below it must run into
# itself (overlapping windows) to count. 12 sits 1.5x above the observed
# rhetorical max and orders below any true silence-loop.
_LOOP_HIGH_COUNT = 12
# Exact-phrase runs are the ASR-loop signature a 5-gram window misses: a whole
# multi-word phrase repeated back-to-back ("this is an asr repeat loop" x4)
# has overlapping 8-gram windows, while a rhetorical refrain varies its tail
# ("... parent / leader / child") so no 8-gram ever recurs. Short-phrase
# ingestion poisons (test_ingestion_pipeline) are caught here, not by the
# lenient 5-gram rule above.
_LOOP_LONG_NGRAM = 8
_LOOP_LONG_MIN_REPEATS = 3


def has_repetition_loop(text: str) -> str | None:
    """Single-pass O(N) 5-gram and 8-gram repetition loop detector."""
    if not text:
        return None
    words = text.lower().split()
    n = len(words)
    if n < _LOOP_MIN_WORDS:
        return None

    positions_5: dict[tuple[str, ...], list[int]] = {}
    positions_8: dict[tuple[str, ...], list[int]] = {}

    for i in range(n - 4):
        g5 = tuple(words[i : i + 5])
        positions_5.setdefault(g5, []).append(i)
        if i <= n - 8:
            g8 = tuple(words[i : i + 8])
            positions_8.setdefault(g8, []).append(i)

    for g5, pos in positions_5.items():
        if len(pos) >= _LOOP_HIGH_COUNT:
            return " ".join(g5)
        if len(pos) >= _LOOP_MIN_REPEATS and any(b - a < _LOOP_NGRAM for a, b in zip(pos, pos[1:])):
            return " ".join(g5)

    max_gap = 3 * _LOOP_LONG_NGRAM
    for g8, pos in positions_8.items():
        if len(pos) >= _LOOP_LONG_MIN_REPEATS:
            for i in range(len(pos) - 2):
                if pos[i + 1] - pos[i] <= max_gap and pos[i + 2] - pos[i + 1] <= max_gap:
                    return " ".join(g8)
    return None


def find_artifact(text: str) -> str | None:
    """Return the matched artifact span, or ``None`` when *text* is clean.

    Covers **all three** contamination vectors found in audits:

    1. **LLM chain-of-thought** (regex pattern match) — reasoning-tuned models
       (Sarvam-105b, DeepSeek-R1) leak "The user wants me to..." into generated
       context headers, topic labels, and RAPTOR summaries.

    2. **ASR decoder loops** (repetition counter) — Whisper emits one token on
       repeat over silence segments.

    3. **Provider graceful-degradation fallbacks** (marker match) — OpenRouter /
       NIM ``_graceful_degradation()`` returns a canned "I'm currently
       experiencing a temporary connection issue..." string INSTEAD OF RAISING
       when the provider call fails.  Correct behavior for a live chat reply,
       but catastrophic when the same code path is reused at ingestion time:
       the canned string reaches Qdrant verbatim as fake ``[Context: ...]``,
       ``[Potential Questions: ...]``, or RAPTOR summary content.

    .. rubric:: HARD RULE (L-INGEST-2)

       Every LLM ``.generate()`` output that reaches Qdrant MUST pass through
       this function before persistence.  Adding a new LLM call site in
       ``backend/ingest/`` or ``backend/services/`` that writes to Qdrant
       without calling ``find_artifact`` / ``is_clean`` / ``select_clean``
       is a **P0 bug** — see ``backend/docs/INGESTION_SAFETY.md``.

    Affected providers: OpenRouterService, NimService, SarvamService, OllamaService.
    """
    if not text:
        return None

    # --- Vector 3: Provider graceful-degradation canned fallback ---
    # Must check BEFORE regex patterns because the canned string is a complete
    # sentence that may not match any chain-of-thought pattern.
    # Import here to avoid circular imports (constants.py is lightweight).
    # Fallback to inline check when running standalone (self-check mode).
    try:
        from app.constants import is_graceful_degradation
    except ImportError:
        # Standalone execution (python services/text_quality_filter.py) — inline
        # the marker check so the self-check works without the full app package.
        _GD_MARKER = "temporary connect"

        def is_graceful_degradation(t: str) -> bool:
            return bool(t) and _GD_MARKER in t.lower()

    if is_graceful_degradation(text):
        return f"graceful-degradation fallback: {text[:80]!r}"

    # --- Vector 1: LLM chain-of-thought / reasoning artifacts ---
    low = text.lower()
    if any(anchor in low for anchor in _FAST_ARTIFACT_ANCHORS) or any(
        ch.isdigit() for ch in text[:16]
    ):
        match = _ARTIFACT_RE.search(text)
        if match:
            return match.group(0).strip()

    # --- Vector 2: ASR decoder loop ---
    loop = has_repetition_loop(text)
    if loop:
        return f"repetition loop: {loop!r}"
    return None


_MIN_ANSWER_ALNUM = 12
_MIN_ALNUM_RATIO = 0.4
_MAX_SINGLE_CHAR_SHARE = 0.6


def output_sanity_failure(text: str | None, *, min_alnum: int = _MIN_ANSWER_ALNUM) -> str | None:
    """Reason a generated *answer* is unusable, or ``None`` when it is plausible text.

    L-OUTPUT-SANITY-1 (2026-10-08): a live run served 136 ``!`` characters as a
    verified answer because an answer with no checkable claims passes a faithfulness
    gate vacuously. This is the gate that does not depend on claims. Reasons:
    ``empty``, ``provider_degraded`` (canned connectivity text), ``too_short``,
    ``symbol_noise``, ``repeated_character``.
    """
    stripped = (text or "").strip()
    if not stripped:
        return "empty"
    from app.constants import is_graceful_degradation

    if is_graceful_degradation(stripped):
        return "provider_degraded"
    chars = [c for c in stripped if not c.isspace()]
    alnum = [c for c in chars if c.isalnum()]
    if len(alnum) < min_alnum:
        return "too_short"
    if len(alnum) / len(chars) < _MIN_ALNUM_RATIO:
        return "symbol_noise"
    top = max(chars.count(c) for c in set(chars))
    if len(chars) >= 10 and top / len(chars) > _MAX_SINGLE_CHAR_SHARE:
        return "repeated_character"
    return None


def is_clean(text: str) -> bool:
    """True when *text* carries no detectable LLM artifact."""
    return find_artifact(text) is None


def select_clean(
    chunks: Iterable[str],
) -> tuple[list[int], list[tuple[int, str, str]]]:
    """Partition *chunks* into clean indices and audit-ready rejections.

    Returns ``(keep_indices, rejected)`` where ``rejected`` holds
    ``(index, matched_artifact, chunk_preview)``. Callers filter their own
    parallel arrays by ``keep_indices`` so metadata never drifts off its chunk.
    """
    keep: list[int] = []
    rejected: list[tuple[int, str, str]] = []
    for i, chunk in enumerate(chunks):
        artifact = find_artifact(chunk)
        if artifact is None:
            keep.append(i)
        else:
            rejected.append((i, artifact, (chunk or "")[:80].replace("\n", " ")))
    return keep, rejected


_REPEAT_ALARM_COUNT = 5


def _normalize_for_repeat(text: str) -> str:
    """Casefold + collapse whitespace, so trivial formatting drift still matches."""
    return " ".join((text or "").split()).casefold()


def collapse_repeats(
    texts: Sequence[str],
    sources: Sequence[str] | None = None,
    metadatas: Sequence[dict[str, Any]] | None = None,
) -> tuple[list[int], list[tuple[str, int, str]]]:
    """Collapse duplicate text chunks within a batch.

    Duplicates are keyed on ``(normalized_text, source)``. The same sentence
    appearing in two different talks is legitimate repetition and is kept;
    the same sentence written twice for one source is redundant by
    construction.

    If ``metadatas`` is provided, the highest-authority representative is selected.
    """
    if sources is not None and len(sources) != len(texts):
        raise ValueError(
            f"Length mismatch: texts has {len(texts)} items but sources has {len(sources)} items."
        )
    if metadatas is not None and len(metadatas) != len(texts):
        raise ValueError(
            f"Length mismatch: texts has {len(texts)} items but metadatas has {len(metadatas)} items."
        )

    def _tier_rank(meta: dict[str, Any] | None) -> int:
        if not meta:
            return 0
        tier = str(meta.get("authority_tier", "primary")).lower()
        ranks = {"primary": 3, "secondary": 2, "tertiary": 1}
        return ranks.get(tier, 0)

    seen: dict[tuple[str, str], int] = {}
    dropped: dict[tuple[str, str], int] = {}
    keep: list[int] = []

    for i, text in enumerate(texts):
        source = str(sources[i]) if sources is not None else ""
        key = (_normalize_for_repeat(text), source)
        if not key[0]:
            keep.append(i)  # empty/whitespace chunks are the quality gate's problem
            continue
        if key in seen:
            dropped[key] = dropped.get(key, 0) + 1
            if metadatas is not None:
                prev_idx = seen[key]
                if _tier_rank(metadatas[i]) > _tier_rank(metadatas[prev_idx]):
                    keep_pos = keep.index(prev_idx)
                    keep[keep_pos] = i
                    seen[key] = i
        else:
            seen[key] = i
            keep.append(i)

    repeats = [
        ((texts[seen[key]] or "")[:80].replace("\n", " "), count, key[1])
        for key, count in dropped.items()
    ]
    repeats.sort(key=lambda r: -r[1])
    return keep, repeats


def is_repeat_alarm(repeats: Sequence[tuple[str, int, str]]) -> bool:
    """True when a repeat count is high enough to mean an upstream generator loop.

    A couple of duplicate chunks is ordinary. Five or more copies of one text
    under one source is not redundancy — it is a writer that stopped advancing,
    and the corpus damage is upstream of this gate.
    """
    return any(count >= _REPEAT_ALARM_COUNT for _, count, _ in repeats)


def clean_topic_label(label: str, *, max_len: int = 60) -> str | None:
    """Validate one LLM-produced topic label. ``None`` means reject.

    Positive validation, not a blocklist: a topic is a short noun phrase. Anything
    multi-line, over-long, sentence-shaped, or artifact-bearing is not a topic —
    it is reasoning that leaked. Mirrors the check ``ingest/raptor.py`` already
    applies to RAPTOR summary labels, which is the one place that got it right.
    """
    if not label:
        return None
    cleaned = label.strip().strip('"').strip("'").strip()
    if not cleaned or len(cleaned) > max_len:
        return None
    if "\n" in cleaned or cleaned.count(".") > 1:
        return None
    if cleaned.endswith((":", ",", ";")):
        return None
    if find_artifact(cleaned) is not None:
        return None
    return cleaned


# ASR word-restart detection, for LABELLING only (WP6, 2026-10-07). Live
# first_person_v7 clips carry Whisper restarts the ingest cleaner
# (ingest/verbatim/asr_cleaner.py) only removes from NEW ingestion:
# "relationships. relationships.", "yourself yourself", "seek Seek".
# Served text must equal stored text byte for byte (L-SERVE-TIME-REWRITE-1), so
# serving never cleans; it marks the clip as an auto-transcript instead. A false
# positive here ("very very") costs only an auto-transcript label, which every
# unreviewed clip carries anyway — so no emphasis allowlist is needed.
# Deliberately still matches repeats across sentence-final punctuation even though
# the cleaner now PRESERVES them as rhetoric (2026-10-26): labelling stays
# conservative, and an over-cautious "auto_transcript" label costs nothing.
_ASR_WORD_RESTART_RE = re.compile(
    r"\b([A-Za-z]{2,})\b[.,;:!?]?\s+\1\b",
    re.IGNORECASE,
)
# Same-case grammatical doubles ("that that", "had had") are not restarts.
# Kept in step with asr_cleaner._LEGIT_DOUBLES.
_GRAMMATICAL_DOUBLES = frozenset({"that", "had", "is", "do"})


# Serve-time artifact filters (shared with batch ingest so serve-time blockers
# like ASR restarts or event addresses are rejected before Qdrant write).
_SERVE_ARTIFACT_ASR_RESTART_RE = re.compile(r"[.?!]\s+[a-z]{2,}[.?!](?=\s|$)")
_SERVE_ARTIFACT_AUDIENCE_RE = re.compile(
    r"please be seated|are you (?:all )?ready|from today you (?:are|will)|has freed",
    re.IGNORECASE,
)
_SERVE_ARTIFACT_PROMISE_RE = re.compile(
    r"magic potion|heal your \w+ of all|everything happens\.\s+everything comes|wellspring",
    re.IGNORECASE,
)


def artifact_problem(text: str) -> str | None:
    """Bounded reason code for an ASR/event/promise artifact in ``text``, else None."""
    if _SERVE_ARTIFACT_ASR_RESTART_RE.search(text):
        return "artifact_asr_restart"
    if _SERVE_ARTIFACT_AUDIENCE_RE.search(text):
        return "artifact_audience_address"
    if _SERVE_ARTIFACT_PROMISE_RE.search(text):
        return "artifact_outcome_promise"
    stripped = text.rstrip()
    if stripped.endswith("?") and len(re.split(r"[.!?]\s+", stripped[:-1])[-1].split()) <= 4:
        return "artifact_short_question_tail"
    return None


def find_asr_repetition_artifacts(text: str) -> list[str]:
    """Return each word that an ASR decoder restarted on (lowercased, in order,
    de-duplicated). Read-only: never use this to rewrite served text."""
    if not text:
        return []
    found: list[str] = []
    tokens = text.split()
    for i in range(len(tokens) - 1):
        t1 = tokens[i]
        t2 = tokens[i + 1]
        w1 = t1.rstrip(".,;:!?")
        p1 = t1[len(w1) :]
        if len(w1) < 2 or not w1.isalpha() or len(p1) > 1:
            continue
        w2_match = re.match(r"^([A-Za-z]{2,})\b", t2)
        if not w2_match:
            continue
        w2 = w2_match.group(1)
        if w1.lower() == w2.lower():
            if w1.lower() in _GRAMMATICAL_DOUBLES and w1 == w2 and not p1:
                continue
            low = w1.lower()
            if low not in found:
                found.append(low)
    return found


if __name__ == "__main__":  # runnable self-check
    poison = [
        '2.  **Analyze the Input Sentence:** "The State of Contemporary Anxiety."',
        "The rules are for a task that is *not* the one I've been asked to perform.",
        "Sadhana is a term in the teaching. a common transcription error where a space is omitted.",
        "[RAPTOR Level: 1 | Topic: Simple, Foundational Presence]",
        '*   "Ego and Control" - This gets to the *why* behind the flawed view.',
        # Numbered bold reasoning scaffolding
        "**1. Deconstruct the User's Request**\n* **Source Material:** A personal, emotional question",
        # L-INGEST-2: Provider graceful-degradation canned strings (OpenRouter / NIM)
        "I'm currently experiencing a temporary connectivity issue. Please try again in a moment.",
        "I'm here and listening. Due to a temporary connection issue, I need a moment to reconnect.",
    ]
    doctrine = [
        "In a beautiful state, you are powerful enough to help yourself and help others around you.",
        "Let us observe Nomi a little longer. Anger and confusion have mounted over his ideas of duty.",
        "We are given this life to live in connection, not in division.",
    ]
    for t in poison:
        assert not is_clean(t), f"MISSED artifact: {t!r}"
    for t in doctrine:
        assert is_clean(t), f"FALSE POSITIVE on doctrine: {t!r}"

    # Verify graceful-degradation is specifically caught by find_artifact
    gd_result = find_artifact("I'm currently experiencing a temporary connectivity issue.")
    assert gd_result is not None and "graceful-degradation" in gd_result, (
        f"find_artifact must catch graceful-degradation strings, got: {gd_result!r}"
    )

    keep, rejected = select_clean([poison[0], poison[1], doctrine[0]])
    assert keep == [2], keep
    assert len(rejected) == 2, rejected

    assert clean_topic_label("Nature of Suffering") == "Nature of Suffering"
    assert clean_topic_label("a common transcription error where a space is omitted.") is None
    assert clean_topic_label("x" * 80) is None
    assert clean_topic_label("Wait\nlet me reconsider") is None

    assert find_asr_repetition_artifacts("relationships. relationships. are") == ["relationships"]
    assert find_asr_repetition_artifacts("seek Seek the truth") == ["seek"]
    assert find_asr_repetition_artifacts("I know that that is so; he had had enough.") == []
    assert clean_topic_label("") is None

    print(f"patterns: {len(_ARTIFACT_PATTERNS)}")
    print(f"poison detected: {len(poison)}/{len(poison)}  false positives: 0/{len(doctrine)}")
    print("graceful-degradation detection: PASS")
    print("text_quality_filter self-check OK")

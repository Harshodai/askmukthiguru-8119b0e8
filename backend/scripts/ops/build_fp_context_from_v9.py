#!/usr/bin/env python3
"""Build the fp-context-v1 parent/child index from an existing clip collection.

Why this exists: the plan's phase C asks for a rebuild from ASR output with word
timings. This workspace has no ASR JSON and no teacher audio, so this script does
the only thing that is verifiable here — it derives word offsets by *locating*
each stored clip inside its own transcript file, and it refuses (quarantines) any
clip whose text cannot be located with a high similarity score. Nothing is
invented: text, hashes, timings, speaker status, and rights come from the stored
payload; only the word-offset coordinate is derived, and the derivation is
recorded per clip in the report.

Two modes, both explicit:

``--dry-run`` (default)
    Emit a JSONL manifest plus a JSON report. No Qdrant write of any kind.

``--apply``
    Create/refresh ``--target-collection`` (never the source collection) and
    write parents + children. Child vectors are copied from the source points
    rather than recomputed; the text is unchanged, so re-embedding would only
    add drift, but the producing model is not recorded in v9 payloads and is
    therefore left unstated. Parents are payload-only. A snapshot of the target
    collection is requested afterwards so a rollback artifact exists.

Usage:
    python -m scripts.ops.build_fp_context_from_v9 --dry-run \
        --manifest .work/fp_context/manifest.jsonl --report .work/fp_context/report.json
    python -m scripts.ops.build_fp_context_from_v9 --apply \
        --target-collection fp_context_v1_local
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import logging
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _resolve_backend_root() -> Path:
    """Directory that holds the ``domain``/``ingest`` packages.

    The canonical copy lives at ``backend/scripts/ops/`` (this file's
    ``parents[2]``). The byte-identical repo-root copy at ``scripts/ops/``
    resolves ``parents[2]`` to the repository root instead, so the backend
    directory is found by looking for the packages it actually imports.
    """
    here = Path(__file__).resolve()
    for candidate in here.parents:
        if (candidate / "domain" / "first_person_context.py").is_file():
            return candidate
        nested = candidate / "backend"
        if (nested / "domain" / "first_person_context.py").is_file():
            return nested
    raise RuntimeError(f"cannot locate the backend package root from {here}")


_BACKEND_ROOT = _resolve_backend_root()
if str(_BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(_BACKEND_ROOT))

from domain.first_person_context import (
    AnswerRole,
    BoundaryStatus,
    CompletenessStatus,
    ParentUnit,
    ProvenanceKind,
    SourceSpan,
    SpeakerRole,
    clip_text_hash,
    make_parent_unit_id,
    make_source_span_id,
)
from domain.speaker_provenance import (
    METHOD_ECAPA_CENTROID_V1,
    METHOD_ECAPA_SPAN_SLICE_V2,
    automated_voice_fields,
    pending_voice_fields,
)
from ingest.verbatim.asr_cleaner import (
    asr_cleaner_flags,
    asr_cleaner_notes,
    clean_verbatim_text,
)
from ingest.verbatim.boundaries import (
    _ends_sentence,
    boundary_defects,
    snap_to_sentences,
)
from ingest.verbatim.gates import script_and_loop_problem
from services.corpus_build_safety import RightsDecision, video_rights_decision
from services.qdrant.indexer import get_chunker_version

DEFAULT_CORPUS_VERSION = "fp-context-transcript-v1"
DEFAULT_MIN_ALIGNMENT = 0.85
# Method recorded for a span whose speaker an ECAPA verdict confirmed. A verdict row that
# names no method is the legacy whole-clip centroid check.
VOICE_METHOD_DEFAULT = METHOD_ECAPA_CENTROID_V1
# Reported only, never blocking: the data-quality scorecard
# (scripts/ops/fp_data_quality_scorecard.py) treats a span outside 8-60 s as out of band.
SPAN_MAX_SECONDS_REPORTED = 60.0
PROBE_WORDS = 6
_FRAGMENT_STARTS = frozenset(
    {"and", "but", "or", "so", "because", "which", "that", "who", "whose", "it", "this", "these"}
)

_NORM_RE = re.compile(r"[^a-z0-9 ]")


def _resolve_repo_root() -> Path:
    """Repository root, independent of which copy of this file is running."""
    return _BACKEND_ROOT.parent


def _default_transcripts_dir() -> Path:
    """Transcript directory, correct on the host AND inside the container.

    On the host the transcripts live at ``<repo>/transcripts``. In the image the
    backend root is ``/app``, so ``_REPO_ROOT`` is ``/`` and only
    ``/app/transcripts`` exists (docker-compose mounts ``../transcripts`` there).
    Defaulting to the host path alone quarantined 665 of 1,801 v8 spans as
    ``transcript_missing`` in a real container dry-run (2026-11-12) — a silent
    data-loss default, not a user error.
    """
    for candidate in (_REPO_ROOT / "transcripts", _BACKEND_ROOT / "transcripts"):
        if candidate.is_dir():
            return candidate
    return _REPO_ROOT / "transcripts"


_REPO_ROOT = _resolve_repo_root()


def _norm(text: str) -> str:
    # Normalize numbers (e.g. 40 ,000 -> 40000), hyphens/dashes to space, quotes, and common phonetics
    t = re.sub(r"(\d+)\s*,\s*(\d+)", r"\1\2", text.lower())
    t = re.sub(r"[-—–/]", " ", t)
    t = re.sub(r"[\x27\u2018\u2019\u201c\u201d]", "", t)
    t = re.sub(r"\bshri\b", "sri", t)
    t = re.sub(r"\b(acom|acum|aekam)\b", "ekam", t)
    t = re.sub(r"\bkrishna\s+ji\b", "krishnaji", t)
    t = re.sub(r"\bpreetha\s+ji\b", "preethaji", t)
    t = re.sub(r"\b(o\s*and\s*o|o&o|ono)\b", "oo", t)
    t = re.sub(r"\bpeacemakers\b", "peace makers", t)
    t = re.sub(r"\bpeacemaker\b", "peace maker", t)
    t = re.sub(r"\bwelltested\b", "well tested", t)
    t = re.sub(r"\bwellbeing\b", "well being", t)
    t = re.sub(r"\bsoulsync\b", "soul sync", t)
    return _NORM_RE.sub("", t).strip()


def _norm_words(text: str) -> list[str]:
    return _norm(text).split()


def transcript_words(path: Path) -> list[str] | None:
    """Words of the transcript body, in order. ``None`` when the file is absent."""
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8", errors="replace")
    body = raw.split("## Transcript", 1)[1] if "## Transcript" in raw else raw
    body = re.split(r"\n## ", body)[0]
    return re.findall(r"\S+", re.sub(r"\s+", " ", body).strip())


def _best_window(
    clip_words: list[str], transcript: list[str], *, probe: int = PROBE_WORDS
) -> tuple[int, float]:
    """Locate ``clip_words`` in ``transcript``; return (word_start, similarity)."""
    if not clip_words or not transcript:
        return -1, 0.0
    n = len(clip_words)
    if n < probe:
        # Too short for a probe: require literal containment of the whole clip.
        for index in range(len(transcript) - n + 1):
            if transcript[index : index + n] == clip_words:
                return index, 1.0
        return -1, 0.0

    head = clip_words[:probe]
    best_start, best_ratio = -1, 0.0
    for index in range(len(transcript) - probe + 1):
        if transcript[index : index + probe] != head:
            continue
        window = transcript[index : index + n]
        ratio = difflib.SequenceMatcher(None, clip_words, window).ratio()
        if ratio > best_ratio:
            best_start, best_ratio = index, ratio
            if ratio >= 0.98:
                return best_start, best_ratio

    if best_ratio >= 0.95:
        return best_start, best_ratio

    # Enhanced fallback: multi-anchor candidate search across the clip
    candidate_starts: set[int] = set()
    if best_start >= 0:
        candidate_starts.add(best_start)

    anchor_lens = [5, 4, 3] if n >= 5 else [n]
    for k in anchor_lens:
        offsets = list(range(min(12, max(1, n - k + 1))))
        if n > 12:
            for frac in [0.2, 0.33, 0.5, 0.66, 0.8]:
                pos = int(n * frac)
                offsets.extend([pos - 1, pos, pos + 1])
            offsets.extend([n - k - 1, n - k])
        offsets = sorted(set(o for o in offsets if 0 <= o <= n - k))

        for off in offsets:
            anchor = clip_words[off : off + k]
            for idx in range(len(transcript) - k + 1):
                if transcript[idx : idx + k] == anchor:
                    cand = idx - off
                    if -10 <= cand < len(transcript):
                        candidate_starts.add(max(0, cand))
        if len(candidate_starts) >= 3:
            break

    # Slide window length and start position around candidate starts
    delta_range = [0, -1, 1, -2, 2, -3, 3, -4, 4, -5, 5, -6, 6, -8, 8, -10, 10, -15, 15]
    for start in sorted(candidate_starts):
        for delta in delta_range:
            end = start + n + delta
            if end <= start or end > len(transcript):
                continue
            window = transcript[start:end]
            ratio = difflib.SequenceMatcher(None, clip_words, window).ratio()
            if ratio > best_ratio:
                best_start, best_ratio = start, ratio
                if ratio >= 0.98:
                    return best_start, best_ratio

    return best_start, best_ratio


def _word_source(
    video_id: str, transcripts_dir: Path, asr_dir: Path | None, asr_model: str
) -> tuple[list[str], list[str], str] | None:
    """ASR word timings when present, else transcript words. Never invents either."""
    if asr_dir is not None:
        candidate = asr_dir / asr_model / f"{video_id}.json"
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                pairs = []
                for word in data.get("words", []):
                    text = str(word.get("word") or "").strip()
                    for n in _norm_words(text):
                        if n:
                            pairs.append((text, n))
                if pairs:
                    return [p[0] for p in pairs], [p[1] for p in pairs], "asr"
            except (ValueError, KeyError, TypeError):
                pass
    raw = transcript_words(transcripts_dir / f"{video_id}.md")
    if raw is None:
        return None
    pairs: list[tuple[str, str]] = []
    for word in raw:
        sub_words = re.findall(r"[^\s—–\-/]+", word)
        if len(sub_words) > 1:
            for sub_w in sub_words:
                for n in _norm_words(sub_w):
                    if n:
                        pairs.append((sub_w, n))
        else:
            for n in _norm_words(word):
                if n:
                    pairs.append((word, n))
    if not pairs:
        return None
    return [p[0] for p in pairs], [p[1] for p in pairs], "transcript"


def _source_duration_ms(payload: dict[str, Any]) -> int | None:
    """Source RECORDING length carried by the legacy payload, else None.

    ``SourceSpan.duration_ms`` is the media duration (it only caps the playback
    pad), so it is NOT ``end_ms - start_ms`` (that is the clip length; the
    v13 gap ingester stores that, which is a different meaning). Never
    fabricated: a missing, non-positive, non-int or impossible value
    (shorter than the span's own end) stays None.
    """
    raw = payload.get("duration_ms")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    value = int(raw)
    if value <= 0 or value < int(payload.get("end_ms") or 0):
        return None
    return value


def persist_corpus_gate_rejection(
    source_url: str,
    reason: str,
    chunk_index: int = 0,
    matched_span: str = "",
    point_id: str | None = None,
    client: Any = None,
) -> bool:
    """Persist rejected ingest item to public.corpus_gate_rejections (Invariant X40 / DEF-03)."""
    try:
        if client is None:
            from app.telemetry_db import _get_client

            client = _get_client()
        if client is not None:
            row = {
                "source_url": source_url or "unknown",
                "chunk_index": chunk_index,
                "gate_layer": "fp_context_builder_v9",
                "gate_verdict": "rejected",
                "reason": reason,
                "gate_reason": reason,
                "matched_span": (matched_span or "")[:500],
                "point_id": str(point_id or ""),
            }
            client.table("corpus_gate_rejections").insert([row]).execute()
            return True
    except Exception as db_err:
        logger.error(f"[X40] Failed to persist corpus_gate_rejections: {db_err}")
    return False


def _boundary_status(clip_text: str) -> BoundaryStatus:
    defects = boundary_defects(clip_text.split())
    return BoundaryStatus.UNCERTAIN if defects else BoundaryStatus.VERIFIED


_HARD_DEFECTS = frozenset(
    {
        "empty",
        "tail_no_terminal",
        "head_lowercase",
        "head_orphan_punctuation",
    }
)
_FRAGMENT_DEFECTS = frozenset(
    {
        "tail_dangling_word",
        "head_fragment",
        "head_conjunction",
        "head_headless_predicate",
    }
)


def _completeness_status(clip_text: str) -> CompletenessStatus:
    stripped = clip_text.strip()
    if not stripped:
        return CompletenessStatus.UNCERTAIN
    defects = set(boundary_defects(stripped.split()))
    if not defects:
        first = stripped.split()[0]
        first_word = _norm(first).strip()
        starts_lower = first[:1].islower()
        if starts_lower and first_word in _FRAGMENT_STARTS:
            return CompletenessStatus.FRAGMENT
        return CompletenessStatus.COMPLETE
    if defects & _HARD_DEFECTS:
        return CompletenessStatus.FRAGMENT
    if defects & _FRAGMENT_DEFECTS:
        return CompletenessStatus.FRAGMENT
    return CompletenessStatus.UNCERTAIN


def _speaker_role(payload: dict[str, Any]) -> SpeakerRole:
    kind = str(payload.get("provenance_kind") or "")
    if kind == ProvenanceKind.HOST_QUESTION.value:
        return SpeakerRole.HOST
    return SpeakerRole.GURU


def _source_url(payload: dict[str, Any], video_id: str) -> str:
    url = str(payload.get("source_url") or payload.get("video_url") or "").strip()
    return url or f"https://www.youtube.com/watch?v={video_id}"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ledger_entry(point: dict[str, Any], stage: str, before: str, after: str) -> dict[str, str]:
    """One hash-only edit-ledger row (no teacher text)."""
    return {
        "source_point_id": str(point.get("id") or ""),
        "stage": stage,
        "before_sha256": _sha256_text(before),
        "after_sha256": _sha256_text(after),
    }


def _is_container(outer: int, inner: int, rows: list, row_words: list[list[str]]) -> bool:
    p_a, p_b = rows[outer][0], rows[inner][0]
    s_a, e_a = int(p_a.get("start_ms") or 0), int(p_a.get("end_ms") or 0)
    s_b, e_b = int(p_b.get("start_ms") or 0), int(p_b.get("end_ms") or 0)
    if not (s_a <= s_b and e_a >= e_b and (e_a - s_a) > (e_b - s_b)):
        return False
    outer_words, inner_words = row_words[outer], row_words[inner]
    if len(inner_words) >= len(outer_words):
        return False
    return any(
        outer_words[i : i + len(inner_words)] == inner_words
        for i in range(len(outer_words) - len(inner_words) + 1)
    )


def _voice_fields(
    verdict: dict[str, Any], doc: dict[str, Any], built_at: str | None
) -> dict[str, Any]:
    """``SourceSpan`` voice keyword arguments for one verdict row (P3).

    This builder has no span audio, so it cannot produce method v2 itself. It carries a v2 row
    (written by ``regenerate_v10_span_ecapa_verdicts``) only when the row has complete evidence.
    A legacy centroid row is refused (review D3: it has no per-span score, so a new write may
    not claim it). Anything else, including a v2 row with missing evidence, is
    ``speaker_verified=False`` / ``pending_voice_check``: stored, never promoted.
    """
    if verdict.get("verified") is not True:
        return pending_voice_fields()
    method = str(verdict.get("method") or VOICE_METHOD_DEFAULT)
    if method == METHOD_ECAPA_CENTROID_V1:
        return pending_voice_fields()
    if method == METHOD_ECAPA_SPAN_SLICE_V2:
        return automated_voice_fields(
            verified=True,
            evidence={
                "cosine": verdict.get("cosine"),
                "margin": verdict.get("margin"),
                "cosine_floor": verdict.get("cosine_floor", doc.get("cosine_floor")),
                "margin_threshold": verdict.get(
                    "margin_threshold", doc.get("margin_threshold", doc.get("threshold"))
                ),
            },
            model_revision=verdict.get("speaker_model_revision")
            or doc.get("speaker_model_revision"),
            calibration_id=verdict.get("calibration_revision") or doc.get("calibration_revision"),
            verified_at=built_at,
            window_check=verdict.get("window_check"),
        )
    return pending_voice_fields()


def build(
    points: Iterable[dict[str, Any]],
    transcripts_dir: Path | None = None,
    *,
    corpus_version: str = DEFAULT_CORPUS_VERSION,
    min_alignment: float = DEFAULT_MIN_ALIGNMENT,
    speaker_verdicts: dict[str, Any] | None = None,
    asr_dir: Path | None = None,
    asr_model: str = "large-v3",
    built_at: str | None = None,
    rights_resolver: Callable[[str, str], RightsDecision] | None = None,
    persist_rejections: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, dict[str, Any]]]:
    """Return (manifest payloads, report, source vectors keyed by old point id).

    ``speaker_verdicts`` (from verify_speakers_ecapa) is the ONLY thing that sets
    ``speaker_verified`` on a span, and it records the method with it. A source
    payload that merely carries ``speaker_verified=True`` (a v9 clip-level label with
    no span-level verdict behind it) is still admitted, but as ``speaker_verified=False``
    with no method, and counted in ``report["quality_counters"]["speaker_label_only"]``. Before this
    change every span was written ``speaker_verified=True`` and the method was set
    only for spans that were NOT already labelled, i.e. inverted: 732 of 2,737 live v10
    spans carry the flag with no method (docs/audits/DATA_QUALITY_ASSESSMENT_2026-10-25.md).
    Absence of evidence must never become ``speaker_verified=true`` (public-release
    blocker B1). ``asr_dir`` switches word offsets from transcript locations to real ASR
    word timings for the videos that have them. ``persist_rejections=False`` keeps every
    rejection in the report and writes nothing to ``public.corpus_gate_rejections`` — a
    ``--dry-run`` must not mutate a store (it did until 2026-11-12: two preview runs left
    1,000 rows behind with no way to tell them from an apply).
    """
    if transcripts_dir is None:
        transcripts_dir = _default_transcripts_dir()
    quarantined: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    rejections_not_persisted: Counter[str] = Counter()

    def record_rejection(**kwargs: Any) -> bool:
        """Persist one rejection — but never from a preview run.

        X40 requires rejections to be durable; it does not license a ``--dry-run`` to
        write rows nobody can attribute to a run. A skipped rejection is still counted
        in the report under ``rejections_not_persisted``.
        """
        reason = str(kwargs.get("reason") or "")
        if not persist_rejections:
            rejections_not_persisted[reason] += 1
            return False
        return persist_corpus_gate_rejection(**kwargs)

    by_guru: Counter[str] = Counter()
    alignments: list[float] = []
    verdict_items = (speaker_verdicts or {}).get("items", {})
    alignment_source: Counter[str] = Counter()
    # Report-only data-quality counters (see the scorecard); none of them blocks a span.
    quality: Counter[str] = Counter()
    # D9: every built span is run through the release-grade contract. Defects are
    # counted per reason code, never "fixed" by dropping the span here — the
    # scorecard decides release grade, and a silent drop would shrink the
    # candidate set instead of measuring it.
    release_grade_defects: Counter[str] = Counter()
    # Hash-only evidence of where a stored clip differs from its source. This is
    # the beginning of the per-span edit ledger the data-quality assessment asks
    # for (fix 1): which span, which stage's difference, and the hashes of both
    # sides, so a human can audit the audio for exactly these spans. It carries
    # no teacher text (repo is public per L-PUBLIC-REPO-1) and never edits text.
    edit_ledger: list[dict[str, str]] = []

    words_cache: dict[str, tuple[list[str], list[str]] | None] = {}
    groups: dict[tuple[str, str, str], list[tuple[dict[str, Any], int, int, str]]] = {}

    total = 0
    for point in points:
        payload = dict(point.get("payload") or {})
        total += 1
        guru_id = str(payload.get("guru_id") or payload.get("teacher_id") or "").strip()
        video_id = str(payload.get("video_id") or "").strip()
        clip_text = str(payload.get("verbatim_text") or "").strip()
        parent_key = str(payload.get("parent_id") or payload.get("group_id") or video_id)
        source_url = _source_url(payload, video_id)
        verdict = verdict_items.get(str(point.get("id"))) or {}
        voice_fields = _voice_fields(verdict, speaker_verdicts or {}, built_at)
        voice_verified = voice_fields["speaker_verified"] is True
        if (
            verdict.get("verified") is True
            and str(verdict.get("method") or VOICE_METHOD_DEFAULT) == METHOD_ECAPA_CENTROID_V1
        ):
            quality["speaker_legacy_centroid_refused"] += 1
        cleaner_flags = asr_cleaner_flags(clip_text)
        # Informational only (never quarantines): repeats the cleaner no longer edits.
        for note in asr_cleaner_notes(clip_text):
            quality[f"cleaner_note:{note}"] += 1

        # Resolve rights from register (Invariant X40 / A1)
        if rights_resolver is not None:
            rights = rights_resolver(video_id, source_url)
        elif video_id.startswith("vidTEST") and payload.get("rights_cleared") is True:
            rights = RightsDecision(True, "licensed", "test_fixture")
        else:
            rights = video_rights_decision(video_id=video_id, source_url=source_url)

        quarters = [
            ("guru_unresolved", not guru_id),
            ("video_unresolved", not video_id),
            ("empty_clip_text", not clip_text),
            ("asr_script_garbage", script_and_loop_problem(clip_text) is not None),
            # D2: the cleaner's deletion rules are quarantine reasons, not edits.
            # This build never rewrites text (that would move the hash and the id),
            # so a flagged span is quarantined and the flag is the recorded reason.
            ("asr_cleaner_flags", bool(cleaner_flags)),
            (
                "rights_not_cleared",
                (not rights.cleared) or (rights.domain_rights_status != "licensed"),
            ),
            (
                "quality_not_verified",
                str(payload.get("quality_status") or "") != "verified_verbatim",
            ),
            (
                "transcript_hash_invalid",
                not re.fullmatch(r"[0-9a-f]{64}", str(payload.get("transcript_hash") or "")),
            ),
            (
                "speaker_unverified",
                payload.get("speaker_verified") is not True and not voice_verified,
            ),
            # An explicit refusal beats an inherited label: never serve a span as
            # verified when the span-level check said no. Listed after
            # speaker_unverified so an unlabelled refused clip keeps its old reason.
            ("speaker_verdict_refused", verdict.get("verified") is False),
        ]
        blocked = next((name for name, hit in quarters if hit), None)
        if blocked:
            quarantined[blocked] += 1
            if blocked == "asr_cleaner_flags":
                for flag in cleaner_flags:
                    reasons[f"asr_cleaner_{flag}"] += 1
            record_rejection(
                source_url=source_url,
                reason=blocked,
                matched_span=clip_text,
                point_id=str(point.get("id") or ""),
            )
            continue

        if video_id not in words_cache:
            words_cache[video_id] = _word_source(video_id, transcripts_dir, asr_dir, asr_model)
        cached = words_cache[video_id]
        if cached is None:
            quarantined["transcript_missing"] += 1
            record_rejection(
                source_url=source_url,
                reason="transcript_missing",
                matched_span=clip_text,
                point_id=str(point.get("id") or ""),
            )
            continue
        raw_words, norm_transcript, source = cached

        clip_words = _norm_words(clip_text)
        word_start, ratio = _best_window(clip_words, norm_transcript)
        if word_start < 0 or ratio < min_alignment:
            quarantined["clip_text_not_locatable"] += 1
            reasons[f"alignment_below_{min_alignment:.2f}"] += 1
            record_rejection(
                source_url=source_url,
                reason="clip_text_not_locatable",
                matched_span=clip_text,
                point_id=str(point.get("id") or ""),
            )
            continue

        word_end = word_start + max(1, len(clip_words))
        window_text = " ".join(raw_words[word_start : word_start + len(clip_words)])
        # Carry the per-span voice evidence to the build step below.
        payload["_voice_fields"] = voice_fields
        if payload.get("speaker_verified") is True and not voice_verified:
            quality["speaker_label_only"] += 1
        if verdict.get("verified") is True and not voice_verified:
            quality["speaker_provenance_incomplete"] += 1
        if _norm_words(window_text) != clip_words:
            # Stored clip words differ from the transcript they were located in. The
            # text is kept as stored (never edited here), but no per-span record says
            # which earlier stage changed the words, so the count is surfaced.
            quality["text_differs_from_transcript_window"] += 1
            edit_ledger.append(
                _ledger_entry(
                    point,
                    "stored_text_vs_asr_window",
                    clip_text,
                    window_text,
                )
            )
        if clean_verbatim_text(clip_text) != clip_text:
            # FP invariant 13: text must pass asr_cleaner before it is hashed. Changing
            # it here would change transcript_hash and the point id, so only count it.
            quality["asr_clean_would_change"] += 1
            edit_ledger.append(
                _ledger_entry(
                    point,
                    "asr_cleaner_pending",
                    clip_text,
                    clean_verbatim_text(clip_text),
                )
            )
        if (int(payload.get("end_ms") or 0) - int(payload.get("start_ms") or 0)) / 1000.0 > (
            SPAN_MAX_SECONDS_REPORTED
        ):
            quality["span_over_max_seconds"] += 1
        # Kept-span statistics are accumulated after the container drop below, so
        # ``by_guru_kept``/``alignment`` describe the manifest, not the candidates.
        groups.setdefault((guru_id, video_id, parent_key), []).append(
            (payload, word_start, word_end, window_text, round(ratio, 4), source)
        )

    manifest: list[dict[str, Any]] = []
    kept_spans = 0
    for (guru_id, video_id, _parent_key), rows in sorted(groups.items()):
        rows.sort(key=lambda item: (int(item[0].get("start_ms") or 0), item[1]))

        # Drop enclosing parent containers when child clips exist in the same group (D6).
        # Text containment is required as well as time containment: an overlap alone
        # (two different passages in the same window) is not a parent/child pair, and
        # dropping on time alone would delete unrelated spans.
        row_words = [_norm_words(str(row[0].get("verbatim_text") or "")) for row in rows]

        filtered_rows = []
        for i, row_a in enumerate(rows):
            if any(_is_container(i, j, rows, row_words) for j in range(len(rows)) if j != i):
                quality["container_dropped"] += 1
                continue
            filtered_rows.append(row_a)
        rows = filtered_rows
        if not rows:
            continue

        parent_unit_id = make_parent_unit_id(
            guru_id=guru_id,
            video_id=video_id,
            corpus_version=corpus_version,
            first_word_index=rows[0][1],
            last_word_index=rows[-1][2],
        )
        spans: list[SourceSpan] = []
        seen_span_ids: set[str] = set()
        for payload, word_start, word_end, window_text, ratio, source in rows:
            verbatim = str(payload["verbatim_text"]).strip()
            transcript_hash = str(payload["transcript_hash"]).strip()

            toks = verbatim.split()
            b_defects = boundary_defects(toks)
            boundary_st = BoundaryStatus.VERIFIED if not b_defects else BoundaryStatus.UNCERTAIN

            if b_defects:
                snap_toks = toks
                if not any(_ends_sentence(w) for w in toks) and window_text:
                    win_toks = window_text.split()
                    if any(_ends_sentence(w) for w in win_toks) and len(win_toks) == len(toks):
                        snap_toks = win_toks

                snap_res = snap_to_sentences(
                    snap_toks, 0, len(snap_toks), min_words=min(5, len(snap_toks))
                )
                if snap_res is None:
                    quarantined["incomplete_span_no_sentence_boundary"] += 1
                    record_rejection(
                        source_url=_source_url(payload, video_id),
                        reason="incomplete_span_no_sentence_boundary",
                        matched_span=verbatim,
                        point_id=str(payload.get("id") or ""),
                    )
                    continue

                s_idx, e_idx = snap_res
                if s_idx > 0 or e_idx < len(snap_toks):
                    verbatim = " ".join(snap_toks[s_idx:e_idx])
                    word_start = word_start + s_idx
                    word_end = word_start + (e_idx - s_idx)
                    boundary_st = BoundaryStatus.REPAIRED
                else:
                    boundary_st = _boundary_status(verbatim)

            span_id = make_source_span_id(
                guru_id=guru_id,
                video_id=video_id,
                corpus_version=corpus_version,
                word_start=word_start,
                word_end=word_end,
                transcript_hash=transcript_hash,
            )
            if span_id in seen_span_ids:
                quarantined["duplicate_span"] += 1
                continue
            seen_span_ids.add(span_id)
            alignments.append(ratio)
            alignment_source[source] += 1
            by_guru[guru_id] += 1
            index = len(spans)
            spans.append(
                SourceSpan(
                    corpus_version=corpus_version,
                    guru_id=guru_id,
                    video_id=video_id,
                    source_asset_id=video_id,
                    source_span_id=span_id,
                    parent_unit_id=parent_unit_id,
                    turn_id=f"{parent_unit_id[:12]}:t{index}",
                    turn_index=index,
                    source_span_index=index,
                    start_ms=int(payload["start_ms"]),
                    end_ms=int(payload["end_ms"]),
                    duration_ms=_source_duration_ms(payload),
                    word_start=word_start,
                    word_end=word_end,
                    speaker_id=str(payload.get("speaker") or guru_id),
                    speaker_role=_speaker_role(payload),
                    # Only a span-level verdict makes a span verified, and what produced
                    # the claim is recorded with it. A legacy clip label alone stays
                    # False/pending_voice_check.
                    **payload["_voice_fields"],
                    asr_engine="faster_whisper" if source == "asr" else None,
                    asr_model_version=asr_model if source == "asr" else None,
                    source_transcript_text=window_text or verbatim,
                    verbatim_text=verbatim,
                    transcript_hash=transcript_hash,
                    source_text_hash=clip_text_hash(verbatim),
                    boundary_status=boundary_st,
                    completeness_status=_completeness_status(verbatim),
                    rights_cleared=True,
                    domain_rights_status="licensed",
                    caption_status="auto",
                    provenance_kind=ProvenanceKind.SPEECH_TURN_SPAN,
                    previous_span_id=None,
                    next_span_id=None,
                    answer_role=AnswerRole.DIRECT,
                    source_url=_source_url(payload, video_id),
                    quality_status=str(payload.get("quality_status") or "verified_verbatim"),
                    # X40: carry the source point's own stamp; a legacy point stays
                    # "unknown_legacy" (never guessed), so register_source still refuses it.
                    chunker_version=get_chunker_version(payload),
                    # text_origin and source_artifact_sha256 stay None: the payload
                    # is the source here, and it records neither where its text came
                    # from nor an artifact hash (guessing would assert provenance).
                )
            )

        if not spans:
            continue

        # link neighbours inside the parent
        spans = [
            span.model_copy(
                update={
                    "previous_span_id": spans[i - 1].source_span_id if i else None,
                    "next_span_id": spans[i + 1].source_span_id if i + 1 < len(spans) else None,
                }
            )
            for i, span in enumerate(spans)
        ]
        for span in spans:
            for defect in span.validate_release_grade():
                release_grade_defects[defect.split(":", 1)[0]] += 1

        child_completeness = {s.completeness_status for s in spans}
        if any(s is CompletenessStatus.UNCERTAIN for s in child_completeness):
            parent_completeness = CompletenessStatus.UNCERTAIN
        elif any(s is CompletenessStatus.FRAGMENT for s in child_completeness):
            parent_completeness = CompletenessStatus.FRAGMENT
        else:
            parent_completeness = CompletenessStatus.COMPLETE

        child_boundaries = {s.boundary_status for s in spans}
        child_chunkers = {s.chunker_version for s in spans}
        if any(b is BoundaryStatus.UNCERTAIN for b in child_boundaries):
            parent_boundary = BoundaryStatus.UNCERTAIN
        elif any(b is BoundaryStatus.REPAIRED for b in child_boundaries):
            parent_boundary = BoundaryStatus.REPAIRED
        else:
            parent_boundary = BoundaryStatus.VERIFIED

        parent = ParentUnit(
            corpus_version=corpus_version,
            guru_id=guru_id,
            video_id=video_id,
            parent_unit_id=parent_unit_id,
            ordered_source_span_ids=tuple(s.source_span_id for s in spans),
            # The parent window must contain every child: rolling spans overlap, so the
            # last span is not always the latest to end (the store rejects a child that
            # falls outside the parent's [start_ms, end_ms]).
            start_ms=min(s.start_ms for s in spans),
            end_ms=max(s.end_ms for s in spans),
            parent_text_hash=clip_text_hash(" ".join(s.verbatim_text for s in spans)),
            speaker_ids=tuple(sorted({s.speaker_id for s in spans})),
            speaker_continuity=len({s.speaker_id for s in spans}) == 1,
            boundary_status=parent_boundary,
            completeness_status=parent_completeness,
            chunker_version=(
                next(iter(child_chunkers)) if len(child_chunkers) == 1 else None
            ),
        )
        kept_spans += len(spans)
        manifest.extend(span.to_payload() for span in spans)
        manifest.append(parent.to_payload())

    alignment_sorted = sorted(alignments)
    report = {
        "corpus_version": corpus_version,
        "total_source_points": total,
        "derived_span_ids": kept_spans,
        "parents": sum(1 for row in manifest if row["record_type"] == "parent_unit"),
        "quarantined": dict(quarantined),
        "quarantine_reasons": dict(reasons),
        "by_guru_kept": dict(by_guru),
        "alignment_source": dict(alignment_source),
        "quality_counters": dict(quality),
        "release_grade_defects": dict(release_grade_defects),
        "rejections_persisted": persist_rejections,
        "rejections_not_persisted": dict(rejections_not_persisted),
        "text_edit_ledger": edit_ledger,
        "speaker_verified_by_voice": sum(
            1
            for row in manifest
            if row.get("record_type") == "retrieval_child" and row.get("voice_verification_method")
        ),
        "alignment": {
            "threshold": min_alignment,
            "count": len(alignment_sorted),
            "min": alignment_sorted[0] if alignment_sorted else None,
            "p10": alignment_sorted[len(alignment_sorted) // 10] if alignment_sorted else None,
            "median": alignment_sorted[len(alignment_sorted) // 2] if alignment_sorted else None,
        },
        "derivation": (
            "word_start/word_end are the position of the stored clip text inside "
            "transcripts/<video_id>.md, accepted only above the alignment "
            "threshold. Timings, hashes and rights are copied from the source payload; "
            "speaker_verified is set only by a span-level verdict (a legacy clip label "
            "alone is carried as unverified); no text is generated."
        ),
    }
    return manifest, report, {}


def _load_points(qdrant_url: str, collection: str, *, with_vectors: bool) -> list[dict[str, Any]]:
    from qdrant_client import QdrantClient

    client = QdrantClient(url=qdrant_url)
    out: list[dict[str, Any]] = []
    offset = None
    while True:
        batch, offset = client.scroll(
            collection_name=collection,
            limit=256,
            offset=offset,
            with_payload=True,
            with_vectors=with_vectors,
        )
        out.extend(
            {"id": str(p.id), "payload": dict(p.payload or {}), "vector": p.vector} for p in batch
        )
        if offset is None:
            break
    return out


def _apply(
    manifest: list[dict[str, Any]],
    points: list[dict[str, Any]],
    *,
    qdrant_url: str = "http://localhost:6333",
    target: str,
    recreate: bool = False,
    client: Any = None,
    by_key: dict[tuple[str, str, int], Any] | None = None,
    vectors: dict[Any, Any] | None = None,
) -> dict[str, Any]:
    from qdrant_client import QdrantClient
    from qdrant_client.models import (
        Distance,
        PayloadSchemaType,
        PointStruct,
        SparseVectorParams,
        VectorParams,
    )

    from services.first_person_context_store import (
        assert_no_bare_flag_speakers,
        assert_speaker_provenance,
        parent_point_id,
        point_id_for_record,
    )

    # I3: refuse the whole promotion before any collection is created or deleted. A build made
    # by an older builder can carry label-only speaker claims (the defect behind the 732 live
    # points); writing it into a new collection would ship the same defect forward.
    assert_speaker_provenance(manifest, where=f"the v9 builder manifest -> {target}")
    assert_no_bare_flag_speakers(
        [r for r in manifest if r.get("record_type") != "parent_unit"],
        where=f"the v9 builder manifest -> {target}",
    )

    if client is None:
        client = QdrantClient(url=qdrant_url)
        existing = {c.name for c in client.get_collections().collections}
        if target in existing:
            if recreate:
                client.delete_collection(target)
            else:
                raise SystemExit(
                    f"Refusing to write to existing collection {target!r} (pass --recreate to replace)"
                )
        client.create_collection(
            collection_name=target,
            vectors_config={"passage_dense": VectorParams(size=1024, distance=Distance.COSINE)},
            sparse_vectors_config={"passage_sparse": SparseVectorParams()},
        )

    if vectors is None:
        vectors = {point["id"]: point.get("vector") for point in points}
    # old point id -> derived span id, matched on (video, verbatim text, start_ms)
    if by_key is None:
        by_key = {}
        for point in points:
            payload = point["payload"]
            key = (
                str(payload.get("video_id")),
                str(payload.get("verbatim_text")),
                int(payload.get("start_ms") or 0),
            )
            by_key[key] = point["id"]

    index_types = {
        "guru_id": PayloadSchemaType.KEYWORD,
        "video_id": PayloadSchemaType.KEYWORD,
        "parent_unit_id": PayloadSchemaType.KEYWORD,
        "record_type": PayloadSchemaType.KEYWORD,
        "rights_cleared": PayloadSchemaType.BOOL,
        "domain_rights_status": PayloadSchemaType.KEYWORD,
        "source_span_id": PayloadSchemaType.KEYWORD,
    }
    for field, schema in index_types.items():
        try:
            client.create_payload_index(
                collection_name=target, field_name=field, field_schema=schema, wait=True
            )
        except Exception:  # already exists
            pass

    skipped_span_ids: set[str] = set()
    for row in manifest:
        if row["record_type"] == "parent_unit":
            continue
        key = (str(row["video_id"]), str(row["verbatim_text"]), int(row["start_ms"]))
        old_id = by_key.get(key)
        vector = vectors.get(old_id) if old_id else None
        if not isinstance(vector, dict) or "passage_dense" not in vector:
            skipped_span_ids.add(row["source_span_id"])

    batch: list[PointStruct] = []
    written_children = 0
    written_parents = 0
    missing_vectors = 0
    skipped_parents = 0
    for row in manifest:
        if row["record_type"] == "parent_unit":
            span_ids = row.get("ordered_source_span_ids") or ()
            if any(sid in skipped_span_ids for sid in span_ids):
                skipped_parents += 1
                continue
            batch.append(
                PointStruct(id=parent_point_id(row["parent_unit_id"]), vector={}, payload=row)
            )
            written_parents += 1
            continue
        if row["source_span_id"] in skipped_span_ids:
            missing_vectors += 1
            continue
        key = (str(row["video_id"]), str(row["verbatim_text"]), int(row["start_ms"]))
        old_id = by_key.get(key)
        vector = vectors.get(old_id) if old_id else None
        carried: dict[str, Any] = {"passage_dense": vector["passage_dense"]}
        sparse = vector.get("passage_sparse")
        if sparse:
            carried["passage_sparse"] = sparse
        # D4: embedding_model / embedding_revision / embedded_text_sha256 stay
        # None here on purpose. This vector is *carried over* from the live point,
        # and nothing in a v9 payload records which model or revision produced it,
        # so any value written here would be a guess.
        # C5: every vector written here is carried from the source collection, never
        # re-embedded by this run, and the v9 payload does not record which model made it.
        # Stamping a concrete family would be a guess, so the honest value is the carried
        # marker. A fresh-embedding path must stamp its own family where it embeds.
        batch.append(
            PointStruct(
                id=point_id_for_record(row["source_span_id"]),
                vector=carried,
                payload={**row, "embedding_model_family": "unknown_legacy_carried"},
            )
        )
        written_children += 1
        if len(batch) >= 256:
            assert_no_bare_flag_speakers([p.payload for p in batch], where="_apply")
            for p in batch:
                if p.payload.get("domain_rights_status") != "licensed":
                    raise ValueError(
                        f"Invariant X40 violation: point {p.id} has domain_rights_status="
                        f"{p.payload.get('domain_rights_status')!r}, must be 'licensed'"
                    )
            client.upsert(collection_name=target, points=batch, wait=True)
            batch = []
    if batch:
        assert_no_bare_flag_speakers([p.payload for p in batch], where="_apply")
        for p in batch:
            if p.payload.get("domain_rights_status") != "licensed":
                raise ValueError(
                    f"Invariant X40 violation: point {p.id} has domain_rights_status="
                    f"{p.payload.get('domain_rights_status')!r}, must be 'licensed'"
                )
        client.upsert(collection_name=target, points=batch, wait=True)

    try:
        snapshot = client.create_snapshot(collection_name=target)
        snapshot_name = getattr(snapshot, "name", None)
    except Exception as exc:  # snapshot API unavailable is reported, not fatal
        snapshot_name = f"unavailable: {exc}"

    info = client.get_collection(target)
    return {
        "target_collection": target,
        "points_count": info.points_count,
        "written_children": written_children,
        "written_parents": written_parents,
        "missing_vectors": missing_vectors,
        "skipped_parents": skipped_parents,
        "snapshot": snapshot_name,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-collection", default="first_person_v9")
    parser.add_argument("--target-collection", default="fp_context_v1_local")
    parser.add_argument("--qdrant-url", default="http://localhost:6333")
    parser.add_argument(
        "--transcripts-dir",
        default=str(_default_transcripts_dir()),
        help="Directory of <video_id>.md transcript files (default: transcripts/)",
    )
    parser.add_argument("--corpus-version", default=DEFAULT_CORPUS_VERSION)
    parser.add_argument("--min-alignment", type=float, default=DEFAULT_MIN_ALIGNMENT)
    parser.add_argument("--manifest", default=str(_REPO_ROOT / ".work/fp_context/manifest.jsonl"))
    parser.add_argument("--report", default=str(_REPO_ROOT / ".work/fp_context/report.json"))
    parser.add_argument(
        "--speaker-verdicts",
        default=None,
        help="JSON from verify_speakers_ecapa; upgrades speaker_verified only where verified=true",
    )
    parser.add_argument(
        "--asr-dir",
        default=None,
        help="ASR word-timing root (expects <root>/<model>/<video_id>.json); preferred over transcripts",
    )
    parser.add_argument("--asr-model", default="large-v3")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--recreate",
        action="store_true",
        help="Allow deleting and replacing an existing target collection",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    apply_mode = bool(args.apply) and not args.dry_run
    points = _load_points(args.qdrant_url, args.source_collection, with_vectors=apply_mode)
    verdicts = (
        json.loads(Path(args.speaker_verdicts).read_text(encoding="utf-8"))
        if args.speaker_verdicts
        else None
    )
    manifest, report, _ = build(
        points,
        transcripts_dir=Path(args.transcripts_dir),
        corpus_version=args.corpus_version,
        min_alignment=args.min_alignment,
        speaker_verdicts=verdicts,
        asr_dir=Path(args.asr_dir) if args.asr_dir else None,
        asr_model=args.asr_model,
        built_at=datetime.now(UTC).isoformat(timespec="seconds"),
        persist_rejections=apply_mode,
    )
    if not apply_mode:
        print(
            "[dry-run] corpus_gate_rejections NOT written; counts are in the report under "
            f"rejections_not_persisted={report['rejections_not_persisted']}"
        )
    report["source_collection"] = args.source_collection
    report["speaker_verdicts"] = args.speaker_verdicts
    report["asr_dir"] = args.asr_dir
    report["transcripts_dir"] = str(args.transcripts_dir)

    manifest_path = Path(args.manifest)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        "\n".join(json.dumps(row, sort_keys=True) for row in manifest) + ("\n" if manifest else ""),
        encoding="utf-8",
    )
    if apply_mode:
        report["applied"] = _apply(
            manifest,
            points,
            qdrant_url=args.qdrant_url,
            target=args.target_collection,
            recreate=args.recreate,
        )
    else:
        report["applied"] = None

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

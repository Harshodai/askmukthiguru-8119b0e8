"""Modern first-person batch builder for the fp-context-v1 contract.

This module constructs validated, bounded ParentUnit/SourceSpan records, embeds
retrieval text, and delegates writes to FirstPersonContextStore. Speaker identity
is never inferred from titles or channel metadata. Rejected windows are recorded
before any Qdrant write; raw ASR text is preserved verbatim and never rewritten.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from qdrant_client.http.models import SparseVector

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
from ingest.verbatim.asr_cleaner import asr_cleaner_flags
from ingest.verbatim.boundaries import TERMINAL, boundary_defects, terminal_tokens
from ingest.verbatim.gates import expected_script_for, script_and_loop_problem
from services.guru_registry import shared_attribution
from services.qdrant.indexer import resolve_source_rights_status
from services.text_quality_filter import artifact_problem, find_artifact

CORPUS_VERSION = "fp-context-resegment-v2"
# X40: ``chunker_version`` names the algorithm that built a point. Points already
# stamped ``boundary_v1:sentence_closing_18-25s`` remain valid historical values --
# never rewritten, never treated as invalid. Only new windows carry this string.
CHUNKER_VERSION = "boundary_v1:sentence_closing_12-40s"
SHARED_GURU_ID = shared_attribution()[0] or "shared"
SHARED_SPEAKER_ID = "shared_unverified"
# Measured on live first_person_v13_shadow (2026-12-09): 131 wpm, median 52 words
# per span, MS MARCO passage average 56 words. An 18-25 s band rejects every
# 12-17 s clean window; a 12 s floor recovers 28 of 66 all-windows-rejected videos
# while the 40 s ceiling stays well inside a parent's 60 s budget.
MIN_WINDOW_MS = 12_000
MAX_WINDOW_MS = 40_000
MAX_PARENT_DURATION_MS = 60_000
MAX_PARENT_SPANS = 4
MAX_PARENT_GAP_MS = 30_000
# The ASR sentence splitter emits "…" as a terminal; the boundaries vocabulary is
# ASCII + Indic danda, so it is carried here rather than silently rejecting a
# window the splitter just closed.
EXTRA_TERMINAL_TOKENS = ("…",)
# Head defects a shrink-only repair may clear by dropping leading sentences.
SHRINKABLE_HEAD_DEFECTS = frozenset(
    {"head_lowercase", "head_fragment", "head_orphan_punctuation", "head_headless_predicate"}
)
# Payload marker for a span whose head was repaired by dropping leading sentences.
WINDOW_SHRINK_TAG = "window_shrink_applied"
WINDOW_SHRINK_DROPPED_TAG = "window_shrink_dropped_sentences"
_LEADING_ACK_SENTENCE_RE = re.compile(r"^(?:Yes|Right|Okay|OK|Sure)[.!]?$", re.IGNORECASE)


@dataclass(frozen=True)
class WindowSentence:
    """One ASR segment inside a window; the unit a head shrink may drop."""

    start_ms: int
    end_ms: int
    text: str
    word_start: int
    word_end: int


@dataclass(frozen=True)
class Window:
    start_ms: int
    end_ms: int
    text: str
    word_start: int
    word_end: int
    sentences: tuple[WindowSentence, ...] = ()
    shrink_applied: bool = False
    shrink_dropped_sentences: int = 0


def _terminals(language: str) -> tuple[str, ...]:
    """Terminal punctuation for a declared language, plus the ASR ellipsis."""
    return terminal_tokens(language) + EXTRA_TERMINAL_TOKENS


def _ends_sentence(text: str, terminals: tuple[str, ...] = TERMINAL) -> bool:
    stripped = text.rstrip().rstrip("\"'”’)]")
    return bool(stripped) and stripped.endswith(terminals)


def build_sentence_closing_windows(
    segments: Iterable[Mapping[str, Any]],
    *,
    min_window_ms: int = MIN_WINDOW_MS,
    max_window_ms: int = MAX_WINDOW_MS,
    language: str = "en",
) -> list[Window]:
    """Merge timestamped ASR segments, closing at sentence boundaries when possible.

    Interval overlap is preserved, and absent word indexes are assigned from the
    deterministic flattened segment order. Incomplete tail windows are returned
    for rejection/ledgering, never silently rounded up to a sentence. A declared
    non-English ``language`` also accepts the Indic danda pair as a terminator.
    """
    terminals = _terminals(language)
    normalized: list[dict[str, Any]] = []
    next_word = 0
    for segment in segments:
        text = str(segment.get("text") or "").strip()
        start = int(round(float(segment.get("start_ms", float(segment.get("start", 0)) * 1000))))
        end = int(round(float(segment.get("end_ms", float(segment.get("end", 0)) * 1000))))
        if not text or end <= start:
            continue
        words = segment.get("words") or []
        count = len(words) if words else len(text.split())
        word_start = int(segment.get("word_start", next_word))
        word_end = int(segment.get("word_end", word_start + count))
        next_word = max(next_word, word_end)
        normalized.append(
            {
                "start_ms": start,
                "end_ms": end,
                "text": text,
                "word_start": word_start,
                "word_end": word_end,
                "speaker_boundary": bool(segment.get("speaker_boundary", False)),
            }
        )
    normalized.sort(key=lambda item: (item["start_ms"], item["end_ms"], item["word_start"]))

    windows: list[Window] = []
    current: list[dict[str, Any]] = []
    for item in normalized:
        if not current:
            current = [item]
            continue
        if item.get("speaker_boundary"):
            windows.append(_make_window(current))
            current = [item]
            continue
        proposed_end = max(current[-1]["end_ms"], item["end_ms"])
        current_start = current[0]["start_ms"]
        if proposed_end - current_start > max_window_ms:
            boundary = next(
                (
                    i
                    for i in range(len(current) - 1, -1, -1)
                    if _ends_sentence(current[i]["text"], terminals)
                ),
                None,
            )
            cut = boundary if boundary is not None else len(current) - 1
            windows.append(_make_window(current[: cut + 1]))
            current = current[cut + 1 :]
            if not current:
                current = [item]
            else:
                current.append(item)
            continue
        current.append(item)
        if item["end_ms"] - current_start >= min_window_ms and _ends_sentence(
            item["text"], terminals
        ):
            windows.append(_make_window(current))
            current = []
    if current:
        windows.append(_make_window(current))
    return [window for window in windows if window.end_ms > window.start_ms and window.text]


def _make_window(items: list[dict[str, Any]]) -> Window:
    sentences = tuple(
        WindowSentence(
            start_ms=int(item["start_ms"]),
            end_ms=int(item["end_ms"]),
            text=str(item["text"]).strip(),
            word_start=int(item["word_start"]),
            word_end=int(item["word_end"]),
        )
        for item in items
    )
    return _window_from_sentences(sentences)


def _window_from_sentences(
    sentences: Iterable[WindowSentence], *, shrink_dropped_sentences: int = 0
) -> Window:
    parts = list(sentences)
    if not parts:
        raise ValueError("a window needs at least one sentence")
    return Window(
        start_ms=min(part.start_ms for part in parts),
        end_ms=max(part.end_ms for part in parts),
        text=" ".join(part.text for part in parts if part.text).strip(),
        word_start=min(part.word_start for part in parts),
        word_end=max(part.word_end for part in parts),
        sentences=tuple(parts),
        shrink_applied=shrink_dropped_sentences > 0,
        shrink_dropped_sentences=shrink_dropped_sentences,
    )


def _shrinkable_head_defects(text: str) -> list[str]:
    return [
        defect for defect in boundary_defects(text.split()) if defect in SHRINKABLE_HEAD_DEFECTS
    ]


def _is_leading_ack_sentence(text: str) -> bool:
    return bool(_LEADING_ACK_SENTENCE_RE.match(text.strip()))


def _has_leading_ack_sentence(window: Window) -> bool:
    return len(window.sentences) >= 2 and _is_leading_ack_sentence(window.sentences[0].text)


def shrink_window_head(
    window: Window,
    *,
    min_window_ms: int = MIN_WINDOW_MS,
    language: str = "en",
) -> Window | None:
    """Drop leading sentences until the head defects clear; None if it cannot be saved.

    Shrink-only by construction: sentences are removed from the head, the tail and
    every surviving word come from the build, so a repair can never extend the span
    or cross into another window's words. ``None`` means the remaining span fell
    under ``min_window_ms``, stopped ending on its terminator, or never cleared.
    """
    sentences = list(window.sentences)
    if len(sentences) < 2:
        return None
    terminals = _terminals(language)
    dropped = 0
    while _shrinkable_head_defects(" ".join(part.text for part in sentences)) or (
        len(sentences) >= 2 and _is_leading_ack_sentence(sentences[0].text)
    ):
        if len(sentences) < 2:
            return None
        sentences.pop(0)
        dropped += 1
    if not dropped:
        return None
    if sentences[-1].end_ms - sentences[0].start_ms < min_window_ms:
        return None
    if not _ends_sentence(sentences[-1].text, terminals):
        return None
    return _window_from_sentences(sentences, shrink_dropped_sentences=dropped)


def _group_windows(windows: list[Window]) -> list[list[Window]]:
    """Make bounded chronological parents; never expand a whole video as one parent."""
    groups: list[list[Window]] = []
    current: list[Window] = []
    for window in windows:
        exceeds_duration = (
            bool(current) and window.end_ms - current[0].start_ms > MAX_PARENT_DURATION_MS
        )
        exceeds_count = len(current) >= MAX_PARENT_SPANS
        long_gap = bool(current) and window.start_ms - current[-1].end_ms > MAX_PARENT_GAP_MS
        if exceeds_duration or exceeds_count or long_gap:
            groups.append(current)
            current = []
        current.append(window)
    if current:
        groups.append(current)
    return groups


def _sparse_vector(value: Any) -> SparseVector:
    if isinstance(value, SparseVector):
        result = value
    elif isinstance(value, Mapping):
        if "indices" in value and "values" in value:
            result = SparseVector(
                indices=[int(x) for x in value["indices"]],
                values=[float(x) for x in value["values"]],
            )
        else:
            result = SparseVector(
                indices=[int(k) for k in value],
                values=[float(v) for v in value.values()],
            )
    else:
        indices = getattr(value, "indices", [])
        values = getattr(value, "values", [])
        if hasattr(indices, "tolist"):
            indices = indices.tolist()
        if hasattr(values, "tolist"):
            values = values.tolist()
        result = SparseVector(indices=[int(x) for x in indices], values=[float(x) for x in values])
    if len(result.indices) != len(result.values):
        raise ValueError("sparse embedding indices and values have different lengths")
    if any(not math.isfinite(float(value)) for value in result.values):
        raise ValueError("sparse embedding contains a non-finite value")
    return result


def _video_transcript_hash(segments: list[Mapping[str, Any]]) -> str:
    transcript = " ".join(str(segment.get("text") or "").strip() for segment in segments).strip()
    return sha256(transcript.encode("utf-8")).hexdigest()


def _persist_rejection(
    *,
    source_url: str,
    reason: str,
    chunk_index: int,
    matched_span: str,
    source_coordinates: str = "",
    point_id: str = "",
) -> bool:
    """Persist one rejected window through the guarded telemetry adapter."""
    try:
        from app.telemetry_db import _get_client

        client = _get_client()
        if client is None:
            return False
        row = {
            "source_url": source_url,
            "chunk_index": chunk_index,
            "gate_layer": "fp_context_batch_pipeline_tier_1",
            "gate_verdict": "rejected",
            "reason": reason,
            "gate_reason": f"{reason}; {source_coordinates}" if source_coordinates else reason,
            "matched_span": matched_span[:500],
            "point_id": point_id,
        }
        for attempt in range(2):
            try:
                client.table("corpus_gate_rejections").insert([row]).execute()
                return True
            except Exception:
                if attempt == 0:
                    import time

                    time.sleep(0.5)
                    continue
                return False
    except Exception:
        return False


def _persist_rejection_or_raise(
    persistor: Callable[..., bool],
    *,
    video_id: str,
    canonical_url: str,
    index: int,
    reason: str,
    matched_span: str,
    coordinates: str,
) -> None:
    """Persist one rejection; a source that cannot record its refusal is not written.

    X40: rejections must reach ``public.corpus_gate_rejections``. A persistor that
    returns False (no client, failed insert) aborts the batch rather than reporting
    an unpersisted refusal as clean.
    """
    if not persistor(
        source_url=canonical_url,
        reason=reason,
        chunk_index=index,
        matched_span=matched_span,
        source_coordinates=coordinates,
        point_id="",
    ):
        raise RuntimeError(
            f"rejected source window {video_id}#{index} could not be persisted; "
            "refusing Qdrant write"
        )


def build_context_records(
    *,
    video_id: str,
    segments: Iterable[Mapping[str, Any]],
    source_url: str | None = None,
    ingest_namespace: str | None = None,
    corpus_version: str = CORPUS_VERSION,
    asr_engine: str | None = None,
    asr_model_version: str | None = None,
    source_artifact_sha256: str | None = None,
    language: str = "en",
    speech_ratio: float | None = None,
    audio_duration_ms: int | None = None,
    rights_resolver: Callable[..., str] = resolve_source_rights_status,
    rejection_persistor: Callable[..., bool] = _persist_rejection,
) -> tuple[list[ParentUnit], list[SourceSpan], int]:
    """Build bounded parent groups and ordered, unverified child spans for a video.

    ``language`` widens sentence termination to the Indic danda pair for a declared
    non-English transcript (an English-only vocabulary rejects 100% of Hindi and
    Telugu windows as ``window_missing_sentence_terminator``). ``speech_ratio`` is
    the measured pre-ASR speech fraction, recorded verbatim in the rejection reason
    when the transcript carries no segments at all. ``audio_duration_ms`` is the
    source WAV duration used for ``video_shorter_than_min_window`` when provided.
    """
    if ingest_namespace is not None and not ingest_namespace.strip():
        raise ValueError("ingest_namespace must be non-empty when supplied")
    raw = [dict(segment) for segment in segments]
    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    if source_url and source_url != canonical_url:
        canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    rights = rights_resolver(source_url=canonical_url, video_id=video_id)
    if rights != "licensed":
        raise ValueError(f"source is not licensed in curated register: {video_id} ({rights})")

    if not raw:
        empty_audio_ms = int(audio_duration_ms) if audio_duration_ms is not None else 0
        _persist_rejection_or_raise(
            rejection_persistor,
            video_id=video_id,
            canonical_url=canonical_url,
            index=0,
            reason=f"no_speech_detected:{float(speech_ratio or 0.0):.4f}",
            matched_span="",
            coordinates=f"total_audio_ms={empty_audio_ms}",
        )
        raise ValueError(f"no_speech_detected:{float(speech_ratio or 0.0):.4f} for {video_id}")

    transcript_span_ms = max(
        int(round(float(seg.get("end_ms", float(seg.get("end", 0)) * 1000)))) for seg in raw
    ) - min(
        int(round(float(seg.get("start_ms", float(seg.get("start", 0)) * 1000)))) for seg in raw
    )
    total_ms = int(audio_duration_ms) if audio_duration_ms is not None else transcript_span_ms
    if total_ms < MIN_WINDOW_MS:
        # Distinct from a per-window defect: no window can ever be long enough.
        _persist_rejection_or_raise(
            rejection_persistor,
            video_id=video_id,
            canonical_url=canonical_url,
            index=0,
            reason=f"video_shorter_than_min_window:{total_ms}",
            matched_span=" ".join(str(seg.get("text") or "").strip() for seg in raw).strip(),
            coordinates=f"total_audio_ms={total_ms};min_window_ms={MIN_WINDOW_MS}",
        )
        raise ValueError(f"video_shorter_than_min_window:{total_ms} for {video_id}")

    terminals = _terminals(language)
    windows = build_sentence_closing_windows(
        raw, min_window_ms=MIN_WINDOW_MS, max_window_ms=MAX_WINDOW_MS, language=language
    )
    if not windows:
        no_text = not any(str(seg.get("text") or "").strip() for seg in raw)
        reason = (
            f"no_speech_detected:{float(speech_ratio or 0.0):.4f}"
            if no_text
            else "no_usable_sentence_closing_windows"
        )
        _persist_rejection_or_raise(
            rejection_persistor,
            video_id=video_id,
            canonical_url=canonical_url,
            index=0,
            reason=reason,
            matched_span=" ".join(str(seg.get("text") or "").strip() for seg in raw).strip(),
            coordinates=f"total_audio_ms={total_ms}",
        )
        raise ValueError(f"{reason} for {video_id}")

    transcript_hash = _video_transcript_hash(raw)
    accepted: list[Window] = []
    rejected_count = 0
    for index, window in enumerate(windows):
        original = window
        defects = boundary_defects(window.text.split())
        if (
            defects and any(defect in SHRINKABLE_HEAD_DEFECTS for defect in defects)
        ) or _has_leading_ack_sentence(window):
            repaired = shrink_window_head(window, min_window_ms=MIN_WINDOW_MS, language=language)
            if repaired is not None:
                window = repaired
                defects = boundary_defects(window.text.split())
        reasons: list[str] = []
        duration_ms = window.end_ms - window.start_ms
        if duration_ms < MIN_WINDOW_MS or duration_ms > MAX_WINDOW_MS:
            reasons.append(f"window_duration_out_of_range:{duration_ms}ms")
        if not _ends_sentence(window.text, terminals):
            reasons.append("window_missing_sentence_terminator")
        if defects:
            reasons.append("boundary_defects:" + ",".join(defects))
        artifact = find_artifact(window.text)
        if artifact:
            reasons.append("text_artifact:" + str(artifact))
        serve_artifact = artifact_problem(window.text)
        if serve_artifact:
            reasons.append(serve_artifact)
        script_problem = script_and_loop_problem(
            window.text, expected_script=expected_script_for(language)
        )
        if script_problem:
            reasons.append(script_problem)
        flags = asr_cleaner_flags(window.text)
        if flags:
            reasons.append("asr_cleaner_flags:" + ",".join(flags))
        if reasons:
            # A window that could not be shrunk into shape is rejected on its own
            # original defects -- the repair attempt is never reported as a reason.
            _persist_rejection_or_raise(
                rejection_persistor,
                video_id=video_id,
                canonical_url=canonical_url,
                index=index,
                reason=";".join(reasons),
                matched_span=original.text,
                coordinates=(
                    f"start_ms={original.start_ms};end_ms={original.end_ms};"
                    f"word_start={original.word_start};word_end={original.word_end}"
                ),
            )
            rejected_count += 1
            continue
        accepted.append(window)

    if not accepted:
        raise ValueError(f"all ASR windows failed quality gates for {video_id}")

    parents: list[ParentUnit] = []
    spans: list[SourceSpan] = []
    global_index = 0
    for group in _group_windows(accepted):
        parent_id = make_parent_unit_id(
            guru_id=SHARED_GURU_ID,
            video_id=video_id,
            corpus_version=corpus_version,
            first_word_index=group[0].word_start,
            last_word_index=group[-1].word_end,
        )
        group_spans: list[SourceSpan] = []
        for window in group:
            span_id = make_source_span_id(
                guru_id=SHARED_GURU_ID,
                video_id=video_id,
                corpus_version=corpus_version,
                word_start=window.word_start,
                word_end=window.word_end,
                transcript_hash=transcript_hash,
            )
            shrink_tags: tuple[str, ...] = ()
            if window.shrink_applied:
                shrink_tags = (
                    WINDOW_SHRINK_TAG,
                    f"{WINDOW_SHRINK_DROPPED_TAG}={window.shrink_dropped_sentences}",
                )
            group_spans.append(
                SourceSpan(
                    corpus_version=corpus_version,
                    guru_id=SHARED_GURU_ID,
                    video_id=video_id,
                    source_asset_id=video_id,
                    source_span_id=span_id,
                    parent_unit_id=parent_id,
                    turn_id=f"{video_id}:asr-window:{global_index}",
                    turn_index=global_index,
                    source_span_index=global_index,
                    start_ms=window.start_ms,
                    end_ms=window.end_ms,
                    word_start=window.word_start,
                    word_end=window.word_end,
                    speaker_id=SHARED_SPEAKER_ID,
                    speaker_role=SpeakerRole.UNKNOWN,
                    speaker_verified=False,
                    speaker_verification_status="pending_voice_check",
                    source_transcript_text=window.text,
                    verbatim_text=window.text,
                    transcript_hash=transcript_hash,
                    source_text_hash=clip_text_hash(window.text),
                    is_verbatim=True,
                    first_person_eligible=True,
                    chunker_version=CHUNKER_VERSION,
                    boundary_status=(
                        BoundaryStatus.REPAIRED
                        if window.shrink_applied
                        else BoundaryStatus.VERIFIED
                    ),
                    completeness_status=CompletenessStatus.COMPLETE,
                    rights_cleared=True,
                    domain_rights_status=rights,
                    caption_status="auto_asr",
                    provenance_kind=ProvenanceKind.SPEECH_TURN_SPAN,
                    answer_role=AnswerRole.DIRECT,
                    tags=shrink_tags,
                    source_url=canonical_url,
                    asr_engine=asr_engine,
                    asr_model_version=asr_model_version,
                    language=language.strip().lower() if language and language.strip() else None,
                    quality_status="auto_asr_candidate",
                    ingest_namespace=ingest_namespace,
                    source_artifact_sha256=source_artifact_sha256,
                )
            )
            global_index += 1

        group_spans = [
            span.model_copy(
                update={
                    "previous_span_id": group_spans[index - 1].source_span_id if index else None,
                    "next_span_id": (
                        group_spans[index + 1].source_span_id
                        if index + 1 < len(group_spans)
                        else None
                    ),
                }
            )
            for index, span in enumerate(group_spans)
        ]
        parent = ParentUnit(
            corpus_version=corpus_version,
            guru_id=SHARED_GURU_ID,
            video_id=video_id,
            parent_unit_id=parent_id,
            ordered_source_span_ids=tuple(span.source_span_id for span in group_spans),
            start_ms=min(span.start_ms for span in group_spans),
            end_ms=max(span.end_ms for span in group_spans),
            parent_text_hash=clip_text_hash(" ".join(span.verbatim_text for span in group_spans)),
            speaker_ids=(SHARED_SPEAKER_ID,),
            speaker_continuity=False,
            boundary_status=BoundaryStatus.VERIFIED,
            completeness_status=CompletenessStatus.COMPLETE,
            ingest_namespace=ingest_namespace,
            speaker_verified=False,
            chunker_version=CHUNKER_VERSION,
            domain_rights_status=rights,
        )
        parents.append(parent)
        spans.extend(group_spans)

    return parents, spans, rejected_count


def encode_vectors(
    embedding_service: Any, spans: Iterable[SourceSpan]
) -> dict[str, dict[str, Any]]:
    span_list = list(spans)
    if not span_list:
        raise ValueError("cannot embed an empty span list")
    encoded = embedding_service.encode_batch([span.retrieval_text() for span in span_list])
    if not isinstance(encoded, Mapping):
        raise TypeError("encode_batch must return a mapping with dense and sparse vectors")
    dense = encoded.get("dense")
    sparse = encoded.get("sparse")
    if not isinstance(dense, (list, tuple)) or not isinstance(sparse, (list, tuple)):
        raise ValueError("encode_batch omitted dense or sparse vector rows")
    if len(dense) != len(span_list) or len(sparse) != len(span_list):
        raise ValueError("embedding row count does not match source span count")

    dense_rows: list[list[float]] = []
    expected_dim: int | None = None
    for row in dense:
        values = [float(value) for value in row]
        if not values or any(not math.isfinite(value) for value in values):
            raise ValueError("dense embedding is empty or contains a non-finite value")
        if expected_dim is None:
            expected_dim = len(values)
        elif len(values) != expected_dim:
            raise ValueError("dense embedding dimensions are inconsistent within the batch")
        dense_rows.append(values)

    return {
        span.source_span_id: {
            "passage_dense": dense_rows[index],
            "passage_sparse": _sparse_vector(sparse[index]),
        }
        for index, span in enumerate(span_list)
    }


def upsert_video(
    *,
    store: Any,
    embedding_service: Any,
    video_id: str,
    segments: Iterable[Mapping[str, Any]],
    source_url: str | None = None,
    ingest_namespace: str | None = None,
    asr_engine: str | None = None,
    asr_model_version: str | None = None,
    source_artifact_sha256: str | None = None,
    language: str = "en",
    speech_ratio: float | None = None,
    audio_duration_ms: int | None = None,
    rights_resolver: Callable[..., str] = resolve_source_rights_status,
) -> dict[str, Any]:
    parents, spans, rejected_count = build_context_records(
        video_id=video_id,
        segments=segments,
        source_url=source_url,
        ingest_namespace=ingest_namespace,
        asr_engine=asr_engine,
        asr_model_version=asr_model_version,
        source_artifact_sha256=source_artifact_sha256,
        language=language,
        speech_ratio=speech_ratio,
        audio_duration_ms=audio_duration_ms,
        rights_resolver=rights_resolver,
    )
    vectors = encode_vectors(embedding_service, spans)
    store.ensure_indexes()
    spans_by_parent: dict[str, list[SourceSpan]] = {}
    for span in spans:
        spans_by_parent.setdefault(span.parent_unit_id, []).append(span)
    written = 0
    for parent in parents:
        children = spans_by_parent[parent.parent_unit_id]
        written += store.upsert(parent, children, vectors)  # fp-write-ok
    shrunk_spans = [span for span in spans if WINDOW_SHRINK_TAG in span.tags]
    return {
        "status": "ok",
        "video_id": video_id,
        "parent_units_indexed": len(parents),
        "spans_indexed": len(spans),
        "rejected_windows": rejected_count,
        "points_written": written,
        "windows_shrunk": len(shrunk_spans),
        "leading_sentences_dropped": sum(
            int(tag.split("=", 1)[1])
            for span in shrunk_spans
            for tag in span.tags
            if tag.startswith(f"{WINDOW_SHRINK_DROPPED_TAG}=") and tag.split("=", 1)[1].isdigit()
        ),
        "source_url": spans[0].source_url,
    }

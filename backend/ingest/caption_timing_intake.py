"""Source-backed caption timing intake for canonical video/audio evidence spans.

Parses and validates explicit source timing cues (WebVTT, SRT, or structured cue dicts)
against canonical evidence span bounds and verbatim text, then registers them via
`EvidenceGovernanceStore.register_source` so `canonical_evidence.provenance['caption_cues']`
feeds `public.resolve_editorial_caption_cues` and `build_caption_bundle` without ever
inventing words or timestamps.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from typing import Any

from domain.evidence_contract import CanonicalEvidenceRecord, make_source_id
from services.editorial.media_captions import (
    _compute_uncovered_intervals,
    is_grounded_cue_text,
    normalize_caption_ws,
)
from services.evidence_governance import EvidenceGovernanceStore

_VTT_TS_RE = re.compile(r"^(?:(\d{2,}):)?([0-5]\d):([0-5]\d)\.(\d{3})$")
_SRT_TS_RE = re.compile(r"^(\d{2,}):([0-5]\d):([0-5]\d),(\d{3})$")
_TAG_RE = re.compile(r"<[^>]+>")


class CaptionTimingIntakeError(ValueError):
    """Raised when timed caption inputs contain malformed, out-of-bounds, or ungrounded cues."""

    def __init__(
        self,
        message: str,
        *,
        reasons: list[str] | None = None,
        cue_index: int | None = None,
        cue_start_time_ms: int | None = None,
        cue_end_time_ms: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reasons = list(reasons or [])
        self.cue_index = cue_index
        self.cue_start_time_ms = cue_start_time_ms
        self.cue_end_time_ms = cue_end_time_ms


def _exact_cue_time(cue: Any, key: str) -> int | None:
    """Return explicit integer source timing without coercing bools or lossy values."""
    if not isinstance(cue, dict):
        return None
    value = cue.get(key)
    if type(value) is int and -(2**63) <= value <= 2**63 - 1:
        return value
    return None


def parse_caption_timestamp_ms(raw: str, *, fmt: str = "vtt") -> int:
    """Parse an explicit WebVTT (`HH:MM:SS.mmm` / `MM:SS.mmm`) or SRT (`HH:MM:SS,mmm`) timestamp."""
    value = (raw or "").strip()
    pattern = _VTT_TS_RE if fmt == "vtt" else _SRT_TS_RE
    match = pattern.fullmatch(value)
    if match is None:
        raise CaptionTimingIntakeError(
            f"Malformed {fmt.upper()} timestamp: {raw!r}",
            reasons=[f"malformed_{fmt}_timestamp"],
        )
    hours_raw, minutes_raw, seconds_raw, millis_raw = match.groups()
    hours = int(hours_raw) if hours_raw is not None else 0
    minutes = int(minutes_raw)
    seconds = int(seconds_raw)
    millis = int(millis_raw)
    return ((hours * 3600) + (minutes * 60) + seconds) * 1000 + millis


def _clean_cue_lines(lines: list[str]) -> str:
    cleaned_parts: list[str] = []
    for line in lines:
        stripped = _TAG_RE.sub("", line).strip()
        if stripped:
            cleaned_parts.append(stripped)
    return normalize_caption_ws(" ".join(cleaned_parts))


def parse_timed_cues_vtt(content: str) -> list[dict[str, Any]]:
    """Parse WebVTT text into explicit millisecond cue dicts without inventing timing."""
    if not isinstance(content, str) or not content.strip():
        raise CaptionTimingIntakeError("WebVTT caption track is empty", reasons=["empty_vtt"])
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", normalized.strip())
    header = blocks[0].strip()
    if not header.startswith("WEBVTT"):
        raise CaptionTimingIntakeError("Missing WEBVTT header", reasons=["missing_webvtt_header"])

    cues: list[dict[str, Any]] = []
    for block in blocks[1:]:
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        if lines[0].startswith(("NOTE", "STYLE", "REGION")):
            continue
        timing_idx = 0
        if "-->" not in lines[0]:
            if len(lines) >= 2 and "-->" in lines[1]:
                timing_idx = 1
            else:
                raise CaptionTimingIntakeError(
                    f"Caption cue block missing timing line: {block!r}",
                    reasons=["cue_missing_timing"],
                )
        timing_line = lines[timing_idx]
        parts = timing_line.split("-->")
        if len(parts) != 2:
            raise CaptionTimingIntakeError(
                f"Malformed VTT timing range: {timing_line!r}",
                reasons=["malformed_vtt_timing_line"],
            )
        start_str = parts[0].strip()
        end_str = parts[1].strip().split()[0] if parts[1].strip() else ""
        start_ms = parse_caption_timestamp_ms(start_str, fmt="vtt")
        end_ms = parse_caption_timestamp_ms(end_str, fmt="vtt")
        if end_ms <= start_ms:
            raise CaptionTimingIntakeError(
                f"VTT cue end_time_ms ({end_ms}) must exceed start_time_ms ({start_ms})",
                reasons=["non_positive_cue_duration"],
            )
        text = _clean_cue_lines(lines[timing_idx + 1 :])
        if not text:
            raise CaptionTimingIntakeError(
                f"VTT cue [{start_ms}..{end_ms}] has empty caption text",
                reasons=["empty_cue_text"],
            )
        cues.append({"start_time_ms": start_ms, "end_time_ms": end_ms, "text": text})
    return cues


def parse_timed_cues_srt(content: str) -> list[dict[str, Any]]:
    """Parse SubRip (.srt) text into explicit millisecond cue dicts without inventing timing."""
    if not isinstance(content, str) or not content.strip():
        raise CaptionTimingIntakeError("SRT caption track is empty", reasons=["empty_srt"])
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", normalized.strip())
    cues: list[dict[str, Any]] = []
    for block in blocks:
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        timing_idx = 1 if (len(lines) >= 2 and lines[0].isdigit() and "-->" in lines[1]) else 0
        if "-->" not in lines[timing_idx]:
            raise CaptionTimingIntakeError(
                f"SRT cue block missing timing line: {block!r}",
                reasons=["cue_missing_timing"],
            )
        parts = lines[timing_idx].split("-->")
        if len(parts) != 2:
            raise CaptionTimingIntakeError(
                f"Malformed SRT timing range: {lines[timing_idx]!r}",
                reasons=["malformed_srt_timing_line"],
            )
        start_ms = parse_caption_timestamp_ms(parts[0].strip(), fmt="srt")
        end_ms = parse_caption_timestamp_ms(
            parts[1].strip().split()[0] if parts[1].strip() else "", fmt="srt"
        )
        if end_ms <= start_ms:
            raise CaptionTimingIntakeError(
                f"SRT cue end_time_ms ({end_ms}) must exceed start_time_ms ({start_ms})",
                reasons=["non_positive_cue_duration"],
            )
        text = _clean_cue_lines(lines[timing_idx + 1 :])
        if not text:
            raise CaptionTimingIntakeError(
                f"SRT cue [{start_ms}..{end_ms}] has empty caption text",
                reasons=["empty_cue_text"],
            )
        cues.append({"start_time_ms": start_ms, "end_time_ms": end_ms, "text": text})
    return cues


def _validate_span_cues(
    span: CanonicalEvidenceRecord,
    raw_cues: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate cues against span bounds, ordering, and verbatim passage text."""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    if span.start_time_ms is None or span.end_time_ms is None:
        return [], [
            {
                "evidence_id": span.evidence_id,
                "reason": "span_missing_source_timing",
                "cue": cue,
            }
            for cue in raw_cues
        ]
    if (
        type(span.start_time_ms) is not int
        or type(span.end_time_ms) is not int
        or span.start_time_ms < 0
        or span.end_time_ms <= span.start_time_ms
    ):
        return [], [
            {
                "evidence_id": span.evidence_id,
                "reason": "span_invalid_source_timing",
                "cue": cue,
            }
            for cue in raw_cues
        ]

    norm_passage = normalize_caption_ws(span.original_text)
    last_end_ms: int | None = None
    text_cursor = 0

    for idx, raw_cue in enumerate(raw_cues):
        if not isinstance(raw_cue, dict):
            rejected.append({"index": idx, "reason": "cue_not_an_object", "cue": raw_cue})
            continue
        start_ms = raw_cue.get("start_time_ms")
        end_ms = raw_cue.get("end_time_ms")
        cue_text_raw = raw_cue.get("text")
        if (
            type(start_ms) is not int
            or type(end_ms) is not int
            or not isinstance(cue_text_raw, str)
        ):
            rejected.append({"index": idx, "reason": "malformed_cue_fields", "cue": raw_cue})
            continue
        cue_text = cue_text_raw.strip()
        if start_ms < 0 or end_ms <= start_ms:
            rejected.append({"index": idx, "reason": "invalid_cue_duration", "cue": raw_cue})
            continue
        if "\0" in cue_text or len(cue_text) > 1200:
            rejected.append({"index": idx, "reason": "cue_text_out_of_bounds", "cue": raw_cue})
            continue
        if start_ms < span.start_time_ms or end_ms > span.end_time_ms:
            rejected.append({"index": idx, "reason": "cue_outside_span_bounds", "cue": raw_cue})
            continue
        if last_end_ms is not None and start_ms < last_end_ms:
            rejected.append(
                {"index": idx, "reason": "overlapping_or_out_of_order_cue", "cue": raw_cue}
            )
            continue
        if not is_grounded_cue_text(cue_text, span.original_text):
            rejected.append({"index": idx, "reason": "ungrounded_cue_text", "cue": raw_cue})
            continue
        norm_cue = normalize_caption_ws(cue_text)
        matched_at = norm_passage.find(norm_cue, text_cursor)
        if matched_at < 0:
            rejected.append({"index": idx, "reason": "cue_text_order_mismatch", "cue": raw_cue})
            continue

        last_end_ms = end_ms
        text_cursor = matched_at + len(norm_cue)
        accepted.append({"start_time_ms": start_ms, "end_time_ms": end_ms, "text": cue_text})

    return accepted, rejected


def attach_grounded_caption_cues(
    spans: Sequence[CanonicalEvidenceRecord],
    cues_by_evidence_id: dict[str, Sequence[dict[str, Any]]],
    *,
    strict: bool = True,
) -> tuple[list[CanonicalEvidenceRecord], dict[str, Any]]:
    """Attach validated source-backed caption cues to canonical evidence spans.

    Never invents words or timestamps. In `strict=True` mode, any malformed, out-of-bounds,
    overlapping, or ungrounded cue raises `CaptionTimingIntakeError`.
    """
    updated_spans: list[CanonicalEvidenceRecord] = []
    span_reports: list[dict[str, Any]] = []
    all_rejections: list[dict[str, Any]] = []

    for span in spans:
        raw_cues = list(cues_by_evidence_id.get(span.evidence_id) or [])
        if not raw_cues:
            updated_spans.append(span)
            span_reports.append(
                {
                    "evidence_id": span.evidence_id,
                    "accepted_cue_count": 0,
                    "rejected_cue_count": 0,
                    "coverage": "missing",
                    "uncovered_ranges": (
                        [{"start_time_ms": span.start_time_ms, "end_time_ms": span.end_time_ms}]
                        if span.start_time_ms is not None and span.end_time_ms is not None
                        else []
                    ),
                }
            )
            continue

        accepted, rejected = _validate_span_cues(span, raw_cues)
        if rejected and strict:
            reasons = sorted({str(r["reason"]) for r in rejected})
            raise CaptionTimingIntakeError(
                f"Rejected caption cues for {span.evidence_id}: {', '.join(reasons)}",
                reasons=reasons,
                cue_index=(
                    int(rejected[0]["index"]) if isinstance(rejected[0].get("index"), int) else None
                ),
                cue_start_time_ms=_exact_cue_time(rejected[0].get("cue"), "start_time_ms"),
                cue_end_time_ms=_exact_cue_time(rejected[0].get("cue"), "end_time_ms"),
            )
        for item in rejected:
            all_rejections.append({"evidence_id": span.evidence_id, **item})

        gaps: list[tuple[int, int]] = []
        if span.start_time_ms is not None and span.end_time_ms is not None:
            gaps = _compute_uncovered_intervals(
                span.start_time_ms,
                span.end_time_ms,
                [(c["start_time_ms"], c["end_time_ms"]) for c in accepted],
            )
        if not accepted:
            coverage = "missing"
        elif gaps:
            coverage = "partial"
        else:
            coverage = "cue_backed"

        provenance = dict(span.provenance)
        if accepted:
            provenance["caption_cues"] = accepted
        else:
            provenance.pop("caption_cues", None)

        updated_spans.append(span.model_copy(update={"provenance": provenance}))
        span_reports.append(
            {
                "evidence_id": span.evidence_id,
                "accepted_cue_count": len(accepted),
                "rejected_cue_count": len(rejected),
                "coverage": coverage,
                "uncovered_ranges": [{"start_time_ms": s, "end_time_ms": e} for s, e in gaps],
            }
        )

    return updated_spans, {
        "spans": span_reports,
        "rejected_cues": all_rejections,
    }


def register_timed_caption_source(
    store: EvidenceGovernanceStore,
    *,
    corpus_id: str,
    source_identity: str,
    tenant_id: str,
    source_checksum: str,
    spans: Sequence[CanonicalEvidenceRecord],
    cues_by_evidence_id: dict[str, Sequence[dict[str, Any]]] | None = None,
    vtt_by_evidence_id: dict[str, str] | None = None,
    srt_by_evidence_id: dict[str, str] | None = None,
    strict: bool = True,
    assign_timed_release_version: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Parse, validate, and register authorized spans with grounded caption cues."""
    merged_cues: dict[str, list[dict[str, Any]]] = {
        eid: [dict(c) for c in cues] for eid, cues in (cues_by_evidence_id or {}).items()
    }
    for eid, vtt_text in (vtt_by_evidence_id or {}).items():
        if eid in merged_cues:
            raise CaptionTimingIntakeError(
                f"Duplicate caption cue input provided for {eid}",
                reasons=["duplicate_caption_input"],
            )
        merged_cues[eid] = parse_timed_cues_vtt(vtt_text)
    for eid, srt_text in (srt_by_evidence_id or {}).items():
        if eid in merged_cues:
            raise CaptionTimingIntakeError(
                f"Duplicate caption cue input provided for {eid}",
                reasons=["duplicate_caption_input"],
            )
        merged_cues[eid] = parse_timed_cues_srt(srt_text)

    validated_spans, report = attach_grounded_caption_cues(spans, merged_cues, strict=strict)
    versioning = {"assign_timed_release_version": True} if assign_timed_release_version else {}
    release_id = store.register_source(
        corpus_id=corpus_id,
        source_identity=source_identity,
        tenant_id=tenant_id,
        source_checksum=source_checksum,
        spans=validated_spans,
        **versioning,
    )
    return str(release_id), report


def register_video_caption_track(
    store: EvidenceGovernanceStore,
    *,
    corpus_id: str,
    tenant_id: str,
    video_id: str,
    title: str,
    language: str,
    tags: Sequence[str],
    cues: Sequence[dict[str, Any]],
) -> tuple[str, int]:
    """Register source cues without filling gaps or using an LLM-corrected transcript."""
    if not 1 <= len(cues) <= 25_000:
        raise CaptionTimingIntakeError("A bounded nonempty caption track is required")
    normalized = []
    previous_start = -1
    previous_end: int | None = None
    for index, cue in enumerate(cues):
        if not isinstance(cue, dict):
            raise CaptionTimingIntakeError(
                "Invalid source cue", reasons=["cue_not_an_object"], cue_index=index
            )
        start = cue.get("start_time_ms")
        end = cue.get("end_time_ms")
        text = cue.get("text")
        if (
            type(start) is not int
            or type(end) is not int
            or not 0 <= start < end <= 2**63 - 1
            or start < previous_start
            or not isinstance(text, str)
            or not text.strip()
            or "\0" in text
            or len(text) > 1200
        ):
            raise CaptionTimingIntakeError(
                "Invalid or out-of-order source cue",
                reasons=["malformed_cue_fields"],
                cue_index=index,
                cue_start_time_ms=_exact_cue_time(cue, "start_time_ms"),
                cue_end_time_ms=_exact_cue_time(cue, "end_time_ms"),
            )
        if previous_end is not None and start < previous_end:
            raise CaptionTimingIntakeError(
                "Overlapping source cues cannot be registered as separate caption sub-cues",
                reasons=["overlapping_or_out_of_order_cue"],
                cue_index=index,
                cue_start_time_ms=start,
                cue_end_time_ms=end,
            )
        previous_start = start
        previous_end = end
        normalized.append({"start_time_ms": start, "end_time_ms": end, "text": text.strip()})

    source_url = f"https://www.youtube.com/watch?v={video_id}"
    source_id = make_source_id(source_url)
    immutable_tags = sorted({tag.strip() for tag in tags if tag.strip()})
    checksum = hashlib.sha256(
        json.dumps(
            [title, language, immutable_tags, normalized], ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_chars = 0
    for cue in normalized:
        if current and (
            cue["end_time_ms"] - current[0]["start_time_ms"] > 30_000
            or current_chars + 1 + len(cue["text"]) > 1200
        ):
            groups.append(current)
            current = []
            current_chars = 0
        current.append(cue)
        current_chars += 1 + len(cue["text"])
    groups.append(current)
    if len(groups) > 4000:
        raise CaptionTimingIntakeError("Caption track exceeds the canonical span limit")

    spans = []
    cues_by_evidence_id = {}
    for number, group in enumerate(groups):
        evidence_id = hashlib.sha256(
            json.dumps([tenant_id, corpus_id, source_id, checksum, number]).encode()
        ).hexdigest()
        spans.append(
            CanonicalEvidenceRecord(
                evidence_id=evidence_id,
                source_id=source_id,
                source_type="video",
                source_title=title,
                canonical_uri=source_url,
                original_text=" ".join(cue["text"] for cue in group),
                start_time_ms=group[0]["start_time_ms"],
                end_time_ms=group[-1]["end_time_ms"],
                language=language,
                chunker_version="boundary_v1:source_caption_cues",
                provenance={"tags": immutable_tags},
            )
        )
        cues_by_evidence_id[evidence_id] = group
    release, _ = register_timed_caption_source(
        store,
        corpus_id=corpus_id,
        source_identity=video_id,
        tenant_id=tenant_id,
        source_checksum=checksum,
        spans=spans,
        cues_by_evidence_id=cues_by_evidence_id,
        assign_timed_release_version=True,
    )
    return release, len(spans)


if __name__ == "__main__":
    sample_vtt = (
        "WEBVTT\n\n"
        "00:00:00.250 --> 00:00:00.750\n"
        "<v speaker>Observe without division</v>\n\n"
        "00:00:00.750 --> 00:00:01.250\n"
        "<v speaker>and inner noise settles.</v>\n"
    )
    parsed = parse_timed_cues_vtt(sample_vtt)
    assert len(parsed) == 2
    assert parsed[0] == {
        "start_time_ms": 250,
        "end_time_ms": 750,
        "text": "Observe without division",
    }
    print("caption_timing_intake self-check OK")

"""Source-backed caption generation and verification for editorial media renders."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

_GAP_THRESHOLD_MS = 250


def _crossfade_overlap_ms(segments: list[dict[str, Any]]) -> int:
    from app.config import settings
    from services.video_composition import effective_overlap_ms

    if not settings.editorial_media_crossfade_enabled:
        return 0
    durs = [int(s["output_end_ms"]) - int(s["output_start_ms"]) for s in segments]
    return effective_overlap_ms(durs, settings.editorial_media_crossfade_ms)


def _shift_for_crossfade(segments: list[dict[str, Any]], overlap_ms: int) -> list[dict[str, Any]]:
    """Move output positions onto the shortened xfade timeline; source timestamps untouched."""
    from services.video_composition import output_starts_ms

    durs = [int(s["output_end_ms"]) - int(s["output_start_ms"]) for s in segments]
    return [
        {**s, "output_start_ms": o, "output_end_ms": o + d}
        for s, o, d in zip(segments, output_starts_ms(durs, overlap_ms), durs)
    ]


def normalize_caption_ws(text: str) -> str:
    return " ".join((text or "").split())


def is_grounded_cue_text(cue_text: str, passage_text: str) -> bool:
    norm_cue = normalize_caption_ws(cue_text)
    norm_passage = normalize_caption_ws(passage_text)
    return bool(norm_cue and norm_passage and norm_cue in norm_passage)


def format_vtt_timestamp(total_ms: int) -> str:
    ms = max(0, int(total_ms))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def format_srt_timestamp(total_ms: int) -> str:
    return format_vtt_timestamp(total_ms).replace(".", ",")


def _escape_vtt_text(text: str) -> str:
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    lines = [line.strip() for line in cleaned.split("\n") if line.strip()]
    return "\n".join(lines)


def _sanitize_speaker_tag(speaker: str) -> str:
    cleaned = normalize_caption_ws(speaker)
    for ch in ("<", ">", "&"):
        cleaned = cleaned.replace(ch, "")
    return cleaned or "Teacher"


def _compute_uncovered_intervals(
    window_start_ms: int,
    window_end_ms: int,
    covered_intervals: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    if not covered_intervals:
        return [(window_start_ms, window_end_ms)]
    merged: list[tuple[int, int]] = []
    for start, end in sorted(covered_intervals):
        clamped_start = max(window_start_ms, start)
        clamped_end = min(window_end_ms, end)
        if clamped_end <= clamped_start:
            continue
        if merged and clamped_start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], clamped_end))
        else:
            merged.append((clamped_start, clamped_end))
    if not merged:
        return [(window_start_ms, window_end_ms)]
    gaps: list[tuple[int, int]] = []
    cursor = window_start_ms
    for start, end in merged:
        if start - cursor >= _GAP_THRESHOLD_MS:
            gaps.append((cursor, start))
        cursor = max(cursor, end)
    if window_end_ms - cursor >= _GAP_THRESHOLD_MS:
        gaps.append((cursor, window_end_ms))
    return gaps


def _normalize_segment_inputs(
    job: dict[str, Any], resolved: dict[str, Any]
) -> list[dict[str, Any]]:
    if job.get("job_kind") == "sequence":
        return list(resolved.get("segments") or [])
    start_ms = int(
        resolved.get("source_start_time_ms")
        if resolved.get("source_start_time_ms") is not None
        else round(float(resolved["start_time"]) * 1000)
    )
    end_ms = int(
        resolved.get("source_end_time_ms")
        if resolved.get("source_end_time_ms") is not None
        else round(float(resolved["end_time"]) * 1000)
    )
    return [
        {
            **resolved,
            "position": 0,
            "start_time_ms": start_ms,
            "end_time_ms": end_ms,
            "source_start_time_ms": start_ms,
            "source_end_time_ms": end_ms,
            "output_start_ms": 0,
            "output_end_ms": end_ms - start_ms,
        }
    ]


def _manifest_digest(job: dict[str, Any], is_sequence: bool, overlap_ms: int) -> str | None:
    if not is_sequence:
        return None
    from services.video_composition import transition_digest

    base = job.get("sequence_digest")
    return transition_digest(base, overlap_ms) if base else base


def build_caption_bundle(job: dict[str, Any], resolved: dict[str, Any]) -> dict[str, Any]:
    """Build a strictly source-backed caption manifest from resolved canonical evidence.

    - Full approved passages with only passage-level timestamps produce one passage-level cue.
    - Clipped sub-ranges require source-backed cues fully contained within the clipped window.
    - Uncovered clipped intervals are surfaced honestly as missing coverage rather than guessed.
    """
    raw_segments = _normalize_segment_inputs(job, resolved)
    is_sequence = job.get("job_kind") == "sequence"
    overlap_ms = _crossfade_overlap_ms(raw_segments) if is_sequence else 0
    if overlap_ms:
        raw_segments = _shift_for_crossfade(raw_segments, overlap_ms)
    cues: list[dict[str, Any]] = []
    segments_out: list[dict[str, Any]] = []
    missing_segments: list[dict[str, Any]] = []

    for idx, seg in enumerate(raw_segments):
        position = int(seg.get("position", idx))
        evidence_id = str(seg["evidence_id"])
        source_id = str(seg["source_id"])
        speaker = str(seg.get("teacher_id") or "teacher")
        language = str(seg.get("language") or "en")
        passage_text = str(seg.get("text") or "").strip()

        req_start_ms = int(seg["start_time_ms"])
        req_end_ms = int(seg["end_time_ms"])
        src_start_ms = int(
            seg.get("source_start_time_ms")
            if seg.get("source_start_time_ms") is not None
            else req_start_ms
        )
        src_end_ms = int(
            seg.get("source_end_time_ms")
            if seg.get("source_end_time_ms") is not None
            else req_end_ms
        )
        out_start_ms = int(seg["output_start_ms"])
        out_end_ms = int(seg["output_end_ms"])
        is_clipped = req_start_ms > src_start_ms or req_end_ms < src_end_ms

        raw_cues = seg.get("caption_cues") or []
        valid_source_cues: list[tuple[int, int, str]] = []
        for raw_cue in raw_cues:
            if not isinstance(raw_cue, dict):
                continue
            raw_start = raw_cue.get("start_time_ms")
            raw_end = raw_cue.get("end_time_ms")
            if type(raw_start) is not int or type(raw_end) is not int:
                continue
            cue_start = raw_start
            cue_end = raw_end
            cue_text = str(raw_cue.get("text") or "").strip()
            if (
                cue_start >= req_start_ms
                and cue_end <= req_end_ms
                and cue_end > cue_start
                and is_grounded_cue_text(cue_text, passage_text)
            ):
                valid_source_cues.append((cue_start, cue_end, cue_text))
        valid_source_cues.sort(key=lambda item: (item[0], item[1]))

        seg_cues: list[dict[str, Any]] = []
        missing_ranges: list[dict[str, int]] = []
        missing_reason: str | None = None

        if valid_source_cues:
            for cue_start, cue_end, cue_text in valid_source_cues:
                cue_out_start = out_start_ms + (cue_start - req_start_ms)
                cue_out_end = out_start_ms + (cue_end - req_start_ms)
                seg_cues.append(
                    {
                        "cue_index": len(cues),
                        "segment_position": position,
                        "evidence_id": evidence_id,
                        "source_id": source_id,
                        "speaker": speaker,
                        "language": language,
                        "source_start_time_ms": cue_start,
                        "source_end_time_ms": cue_end,
                        "output_start_ms": cue_out_start,
                        "output_end_ms": cue_out_end,
                        "text": cue_text,
                        "precision": "cue_backed",
                    }
                )
                cues.append(seg_cues[-1])

            gaps = _compute_uncovered_intervals(
                req_start_ms,
                req_end_ms,
                [(c_start, c_end) for c_start, c_end, _ in valid_source_cues],
            )
            if gaps:
                coverage = "partial"
                missing_reason = (
                    "partial_cue_coverage_for_clipped_range"
                    if is_clipped
                    else "partial_cue_coverage"
                )
                missing_ranges = [
                    {
                        "source_start_time_ms": gap_start,
                        "source_end_time_ms": gap_end,
                        "output_start_ms": out_start_ms + (gap_start - req_start_ms),
                        "output_end_ms": out_start_ms + (gap_end - req_start_ms),
                    }
                    for gap_start, gap_end in gaps
                ]
            else:
                coverage = "cue_backed"
        elif not is_clipped:
            # Full approved passage with passage-level timestamps only.
            if passage_text and out_end_ms > out_start_ms:
                seg_cues.append(
                    {
                        "cue_index": len(cues),
                        "segment_position": position,
                        "evidence_id": evidence_id,
                        "source_id": source_id,
                        "speaker": speaker,
                        "language": language,
                        "source_start_time_ms": req_start_ms,
                        "source_end_time_ms": req_end_ms,
                        "output_start_ms": out_start_ms,
                        "output_end_ms": out_end_ms,
                        "text": passage_text,
                        "precision": "passage",
                    }
                )
                cues.append(seg_cues[-1])
                coverage = "passage"
            else:
                coverage = "missing"
                missing_reason = "empty_passage_text"
                missing_ranges = [
                    {
                        "source_start_time_ms": req_start_ms,
                        "source_end_time_ms": req_end_ms,
                        "output_start_ms": out_start_ms,
                        "output_end_ms": out_end_ms,
                    }
                ]
        else:
            coverage = "missing"
            missing_reason = "clipped_range_requires_cue_timestamps"
            missing_ranges = [
                {
                    "source_start_time_ms": req_start_ms,
                    "source_end_time_ms": req_end_ms,
                    "output_start_ms": out_start_ms,
                    "output_end_ms": out_end_ms,
                }
            ]

        seg_record = {
            "position": position,
            "evidence_id": evidence_id,
            "source_id": source_id,
            "speaker": speaker,
            "language": language,
            "source_start_time_ms": src_start_ms,
            "source_end_time_ms": src_end_ms,
            "requested_start_time_ms": req_start_ms,
            "requested_end_time_ms": req_end_ms,
            "output_start_ms": out_start_ms,
            "output_end_ms": out_end_ms,
            "is_clipped": is_clipped,
            "caption_coverage": coverage,
            "missing_reason": missing_reason,
            "missing_ranges": missing_ranges,
            "cue_count": len(seg_cues),
        }
        segments_out.append(seg_record)
        if coverage in ("partial", "missing"):
            missing_segments.append(
                {
                    "position": position,
                    "evidence_id": evidence_id,
                    "caption_coverage": coverage,
                    "missing_reason": missing_reason,
                    "missing_ranges": missing_ranges,
                }
            )

    coverages = {seg["caption_coverage"] for seg in segments_out}
    if not cues:
        caption_status = "missing"
    elif coverages <= {"cue_backed", "passage"}:
        caption_status = "complete"
    else:
        caption_status = "partial"

    total_duration_ms = sum(seg["output_end_ms"] - seg["output_start_ms"] for seg in segments_out)
    if overlap_ms:
        total_duration_ms -= (len(segments_out) - 1) * overlap_ms
    return {
        "job_id": str(job["id"]),
        "script_id": str(job["script_id"]),
        "job_kind": "sequence" if is_sequence else "single",
        "sequence_digest": _manifest_digest(job, is_sequence, overlap_ms),
        "format": "vtt",
        "total_duration_ms": total_duration_ms,
        "caption_status": caption_status,
        "cue_count": len(cues),
        "segments": segments_out,
        "cues": cues,
        "missing_segments": missing_segments,
    }


def render_webvtt(bundle: dict[str, Any]) -> str:
    """Format a verified CaptionBundle as standard WebVTT."""
    lines: list[str] = ["WEBVTT", ""]
    for cue in bundle.get("cues") or []:
        body = _escape_vtt_text(str(cue.get("text") or ""))
        if not body:
            continue
        start = format_vtt_timestamp(int(cue["output_start_ms"]))
        end = format_vtt_timestamp(int(cue["output_end_ms"]))
        speaker = _sanitize_speaker_tag(str(cue.get("speaker") or "Teacher"))
        lines.append(f"{start} --> {end}")
        lines.append(f"<v {speaker}>{body}</v>")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_srt(bundle: dict[str, Any]) -> str:
    """Format a verified CaptionBundle as SubRip (.srt)."""
    lines: list[str] = []
    idx = 1
    for cue in bundle.get("cues") or []:
        text = normalize_caption_ws(str(cue.get("text") or ""))
        if not text:
            continue
        start = format_srt_timestamp(int(cue["output_start_ms"]))
        end = format_srt_timestamp(int(cue["output_end_ms"]))
        speaker = _sanitize_speaker_tag(str(cue.get("speaker") or "Teacher"))
        lines.append(str(idx))
        lines.append(f"{start} --> {end}")
        lines.append(f"[{speaker}] {text}")
        lines.append("")
        idx += 1
    return "\n".join(lines)


def _atomic_write_text(target: Path, content: str) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    with NamedTemporaryFile(mode="wb", prefix=".tmp-", dir=target.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    tmp_path.replace(target)
    dir_fd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return digest


def write_caption_artifacts(bundle: dict[str, Any], vtt_path: Path, manifest_path: Path) -> str:
    """Persist WebVTT and structured caption manifest atomically. Returns VTT sha256."""
    vtt_text = render_webvtt(bundle)
    vtt_sha = _atomic_write_text(vtt_path, vtt_text)
    manifest_payload = {**bundle, "vtt_sha256": vtt_sha}
    _atomic_write_text(
        manifest_path, json.dumps(manifest_payload, ensure_ascii=False, sort_keys=True)
    )
    return vtt_sha


def verify_caption_manifest(
    manifest: dict[str, Any], job: dict[str, Any], resolved: dict[str, Any]
) -> bool:
    """Confirm a stored caption manifest still matches the authorized source timeline."""
    expected = build_caption_bundle(job, resolved)
    vtt_digest = hashlib.sha256(render_webvtt(expected).encode("utf-8")).hexdigest()
    return manifest == {**expected, "vtt_sha256": vtt_digest}

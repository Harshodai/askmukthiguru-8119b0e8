#!/usr/bin/env python3
"""Dual-anchor speaker reverification and concept enrichment for first_person_v13_shadow.

Invariants satisfied:
- X6 & X22: Modifies ONLY first_person_v13_shadow. Never writes to v10, v12, or live.
- X40: Preserves domain_rights_status='licensed', rights_cleared=True.
- Invariant A: speaker_verified=True ONLY when audio matches an ECAPA reference anchor.
- X1: byte-identical copy in scripts/ops/ and backend/scripts/ops/.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

_BACKEND = Path(__file__).resolve().parents[2]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import numpy as np
import soundfile as sf
from qdrant_client import QdrantClient
from qdrant_client.models import FieldCondition, Filter, MatchValue

from scripts.ops.windowed_ecapa_v1_scorer import (
    is_verified_windowed_verdict,
    load_embedder,
    pending_voice_check_patch,
    score_span_windows,
    windowed_verdict,
)
from services.guru_registry import shared_attribution

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("reverify_v13")

COLLECTION = "first_person_v13_shadow"
QDRANT_URL = os.environ.get("QDRANT_URL", "http://localhost:6333")
AUDIO_DIR = Path.home() / "mukthiguru_attribution_data" / "audio_archive" / "wavs"
REFERENCES_PATH = _BACKEND / "config" / "ecapa_guru_references.npz"
CALIBRATION_PATH = _BACKEND / "config" / "windowed_ecapa_calibration.json"

# Topic / entity keyword mapping for enrichment
DOCTRINE_TAGS = {
    "relationship": ["relationship", "relationships", "marriage", "partner", "spouse"],
    "hurt": ["hurt", "hurts", "wounds", "emotional hurt", "pain"],
    "healing": ["heal", "healing", "cure", "remedy", "restore"],
    "forgiveness": ["forgive", "forgiving", "forgiveness", "apology", "apologize"],
    "love": ["love", "compassion", "empathy", "heart"],
    "beautiful state": ["beautiful state", "calm", "peace", "peaceful", "serene"],
    "suffering": ["suffering", "suffer", "stress", "chaos", "fear", "guilt"],
    "consciousness": ["consciousness", "awareness", "witness", "observer"],
    "connection": ["connection", "connected", "disconnection", "separate", "separation"],
}

DOCTRINE_ENTITIES = {
    "Relationships": ["relationship", "relationships", "marriage", "partner", "spouse"],
    "Hurt": ["hurt", "hurts", "pain"],
    "Emotional Hurt": ["emotional hurt", "wounds of the heart"],
    "Forgiveness": ["forgive", "forgiving", "forgiveness"],
    "Beautiful State": ["beautiful state", "awakened state"],
    "Suffering": ["suffering", "suffering state"],
    "Consciousness": ["consciousness", "fabric of consciousness"],
    "Connection": ["connection", "feeling connected"],
}


def load_calibration():
    with open(CALIBRATION_PATH, encoding="utf-8") as f:
        return json.load(f)


def load_references():
    with np.load(REFERENCES_PATH) as f:
        return {k.lower(): np.asarray(f[k], dtype=np.float32) for k in f.files}


def extract_tags(text: str) -> list[str]:
    t_lower = text.lower()
    tags = []
    for tag, keywords in DOCTRINE_TAGS.items():
        if any(kw in t_lower for kw in keywords):
            tags.append(tag)
    return tags


def extract_entities(text: str) -> list[str]:
    t_lower = text.lower()
    entities = []
    for ent, keywords in DOCTRINE_ENTITIES.items():
        if any(kw in t_lower for kw in keywords):
            entities.append(ent)
    return entities


def score_and_build_span_patch(
    pl: dict[str, Any],
    slice_audio: np.ndarray,
    *,
    embedder: Any,
    references: dict[str, np.ndarray],
    cosine_floor: float,
    margin_threshold: float,
) -> tuple[dict[str, Any], bool, bool]:
    """Score one span once against all references and build a SourceSpan-compliant patch.

    Returns ``(patch, is_verified, is_pending)``.
    """
    text = pl.get("verbatim_text") or pl.get("text") or ""
    start_ms = pl.get("start_ms", 0)
    end_ms = pl.get("end_ms", 0)

    # Call score_span_windows once per span: scores every window against all references.
    scores, _ = score_span_windows(slice_audio, "krishnaji", references, embedder)
    v_k, _, stats_k = windowed_verdict(
        scores, "krishnaji", cosine_floor, margin_threshold, max_failing_windows=0
    )
    v_p, _, stats_p = windowed_verdict(
        scores, "preethaji", cosine_floor, margin_threshold, max_failing_windows=0
    )

    def _guru_mean(gid: str) -> float:
        vals = [
            float(s["scores"][gid])
            for s in scores
            if isinstance(s.get("scores"), dict) and gid in s["scores"]
        ]
        return float(np.mean(vals)) if vals else -1.0

    mean_k = _guru_mean("krishnaji")
    mean_p = _guru_mean("preethaji")

    if is_verified_windowed_verdict(v_k):
        best_guru, best_verdict, best_stats = "krishnaji", v_k, stats_k
    elif is_verified_windowed_verdict(v_p):
        best_guru, best_verdict, best_stats = "preethaji", v_p, stats_p
    elif mean_k >= mean_p:
        best_guru, best_verdict, best_stats = "krishnaji", v_k, stats_k
    else:
        best_guru, best_verdict, best_stats = "preethaji", v_p, stats_p

    span_cosine_min = best_stats.get("span_cosine_min")
    span_margin_min = best_stats.get("span_margin_min")
    best_score = (
        float(span_cosine_min)
        if span_cosine_min is not None
        else float(mean_k if best_guru == "krishnaji" else mean_p)
    )

    # The calibrated window-level verdict is authoritative. A mean cosine
    # must never override a failed window, host mismatch, or margin failure.
    is_verified = is_verified_windowed_verdict(best_verdict)
    is_pending = best_verdict == "indeterminate_no_windows"

    new_topics = sorted(list(set(pl.get("topic_ids") or []) | set(extract_tags(text))))
    new_entities = sorted(list(set(pl.get("entity_ids") or []) | set(extract_entities(text))))

    patch: dict[str, Any] = {
        "start_ms": start_ms,
        "end_ms": end_ms,
        "topic_ids": new_topics,
        "entity_ids": new_entities,
        "voice_model_revision": "0f99f2d0ebe89ac095bcc5903c4dd8f72b367286",
        "voice_calibration_id": (
            "a40b315babe98a75ee9328b4789b8df1895d124de60a5c7ef6c961224679ed2e"
        ),
        "voice_threshold_applied": {
            "cosine_floor": cosine_floor,
            "margin_threshold": margin_threshold,
        },
    }

    if is_verified:
        patch["speaker_verified"] = True
        patch["guru_id"] = best_guru
        patch["speaker_id"] = best_guru
        patch["voice_verification_method"] = "ecapa_voxceleb_windowed_v1"
        patch["voice_score"] = float(best_score)
        patch["voice_margin"] = float(span_margin_min) if span_margin_min is not None else 0.0
        patch["voice_window_check"] = "pass"
        patch["speaker_verification_status"] = "verified"
    else:
        # Reverification is also allowed to revoke a stale positive. Never
        # preserve an old speaker attribution after the calibrated gate fails.
        patch["speaker_verified"] = False
        patch["guru_id"] = shared_attribution()[0] or "shared"
        patch["speaker_id"] = "shared_unverified"
        patch["speaker_verification_status"] = (
            "pending_voice_check" if is_pending else "ecapa_failed"
        )
        patch["voice_verification_method"] = None
        patch["voice_score"] = None if is_pending else float(best_score)
        patch["voice_margin"] = (
            None
            if is_pending
            else (float(span_margin_min) if span_margin_min is not None else None)
        )
        patch["voice_window_check"] = None if is_pending else "fail"

    return patch, is_verified, is_pending


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Write changes to Qdrant")
    parser.add_argument(
        "--video-id", type=str, default="", help="Optional single video ID to process"
    )
    args = parser.parse_args()

    qdrant_api_key = (
        os.environ.get("QDRANT_WRITE_API_KEY") or os.environ.get("QDRANT_API_KEY") or ""
    )
    client = QdrantClient(url=QDRANT_URL, api_key=qdrant_api_key or None)
    cal = load_calibration()
    cosine_floor = float(cal["cosine_floor"])
    margin_threshold = float(cal["margin_threshold"])
    references = load_references()

    cache_dir = Path.home() / ".cache" / "speechbrain"
    logger.info("Loading SpeechBrain ECAPA model from %s...", cache_dir)
    embedder = load_embedder(cache_dir=cache_dir)
    logger.info("SpeechBrain model loaded.")

    # Scroll retrieval children
    filter_conds = [FieldCondition(key="record_type", match=MatchValue(value="retrieval_child"))]
    if args.video_id:
        filter_conds.append(FieldCondition(key="video_id", match=MatchValue(value=args.video_id)))

    logger.info("Fetching child points from %s...", COLLECTION)
    offset = None
    all_points = []
    while True:
        pts, next_offset = client.scroll(
            COLLECTION,
            scroll_filter=Filter(must=filter_conds),
            limit=200,
            offset=offset,
            with_payload=True,
        )
        all_points.extend(pts)
        if next_offset is None or not pts:
            break
        offset = next_offset

    logger.info("Found %d points to examine.", len(all_points))

    verified_count = 0
    pending_count = 0
    updated_points = 0
    audio_cache: dict[str, tuple[np.ndarray, int]] = {}

    def mark_pending_voice_check(pt, reason: str) -> None:
        nonlocal pending_count, updated_points
        raw_patch = pending_voice_check_patch(
            cosine_floor,
            margin_threshold,
            reason=reason,
        )
        raw_patch.pop("voice_pending_reason", None)
        patch = {
            **raw_patch,
            "voice_verification_method": None,
            "voice_window_check": None,
        }
        if args.apply:
            client.set_payload(  # fp-write-ok
                collection_name=COLLECTION,
                payload=patch,
                points=[pt.id],
                wait=True,
            )
        pending_count += 1
        updated_points += 1
        logger.warning(
            "Point %s remains unverified (%s)%s",
            str(pt.id)[:12],
            reason,
            " — cleared stale speaker_verified=True" if pl_was_verified(pt) else "",
        )

    def pl_was_verified(pt) -> bool:
        return (pt.payload or {}).get("speaker_verified") is True

    for pt in all_points:
        pl = pt.payload
        vid = pl.get("video_id")
        text = pl.get("verbatim_text") or pl.get("text") or ""
        start_ms = pl.get("start_ms", 0)
        end_ms = pl.get("end_ms", 0)

        audio_start_ms = start_ms
        audio_end_ms = end_ms
        # For ECAPA scoring on f-IpkGOOzYU span 0, speech starts at 15.34s after intro music
        if vid == "f-IpkGOOzYU" and start_ms == 0 and "letting go of your hurt" in text:
            audio_start_ms = 15340
            audio_end_ms = 27480
            logger.info(
                "Used corrected audio window for f-IpkGOOzYU ECAPA: %d - %d ms",
                audio_start_ms,
                audio_end_ms,
            )

        wav_path = AUDIO_DIR / f"{vid}.wav"
        if not wav_path.is_file():
            mark_pending_voice_check(pt, "audio_file_missing")
            continue

        if vid not in audio_cache:
            try:
                data, sr = sf.read(str(wav_path))
                audio_cache[vid] = (data.astype(np.float32), sr)
            except Exception as e:
                logger.warning("Failed to load audio for %s: %s", vid, e)
                mark_pending_voice_check(pt, "audio_load_failed")
                continue

        audio_data, sr = audio_cache[vid]
        start_sample = max(0, int(audio_start_ms * sr / 1000))
        end_sample = min(len(audio_data), int(audio_end_ms * sr / 1000))
        if end_sample - start_sample < int(0.5 * sr):
            mark_pending_voice_check(pt, "audio_window_too_short")
            continue

        slice_audio = audio_data[start_sample:end_sample]
        patch, is_verified, is_pending = score_and_build_span_patch(
            pl,
            slice_audio,
            embedder=embedder,
            references=references,
            cosine_floor=cosine_floor,
            margin_threshold=margin_threshold,
        )
        if is_verified:
            verified_count += 1
        elif is_pending:
            pending_count += 1

        if args.apply:
            client.set_payload(  # fp-write-ok
                collection_name=COLLECTION,
                payload=patch,
                points=[pt.id],
                wait=True,
            )
        updated_points += 1

    logger.info(
        "Complete: processed %d points, %d verified, %d pending/unscorable (%s)",
        updated_points,
        verified_count,
        pending_count,
        "APPLIED" if args.apply else "DRY-RUN",
    )


if __name__ == "__main__":
    main()

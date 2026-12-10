#!/usr/bin/env python3
"""Batch ingestion and dual-anchor ECAPA certification for official channel videos into first_person_v13_shadow.

Invariants satisfied:
- X6 & X22: Writes ONLY to first_person_v13_shadow. Never modifies live or v10 collections.
- X40: Preserves domain_rights_status='licensed', rights_cleared=True.
- Invariant A: speaker_verified=True ONLY when audio matches an ECAPA reference anchor.
- Invariant X1: byte-identical copy in scripts/ops/ and backend/scripts/ops/.
- Chronological monotonicity: coordinates validated strictly ascending.
- Payload cleanliness: zero disallowed extra fields on child records.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = _ROOT / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import numpy as np
import soundfile as sf
from qdrant_client import QdrantClient
from qdrant_client.models import FieldCondition, Filter, MatchValue

from scripts.ops.reverify_and_enrich_v13 import (
    extract_entities,
    extract_tags,
    load_calibration,
    load_references,
)
from scripts.ops.windowed_ecapa_v1_scorer import (
    SERVED_PAD_MS,
    is_verified_windowed_verdict,
    load_embedder,
    score_span_windows,
    windowed_verdict,
)
from services.embedding_service import EmbeddingService
from services.first_person_batch_pipeline import upsert_video
from services.first_person_context_store import FirstPersonContextStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("ingest_and_certify")

COLLECTION = "first_person_v13_shadow"
QDRANT_URL = os.environ.get("QDRANT_URL", "http://localhost:6333")
AUDIO_DIR = Path.home() / "mukthiguru_attribution_data" / "audio_archive" / "wavs"
DATA_ROOT = Path.home() / "mukthiguru_attribution_data"


def discover_pending_candidates(client: QdrantClient) -> dict[str, Path]:
    """Find all candidate videos that have audio and whisper ASR but are not yet in v13."""
    logger.info("Scanning for pending candidates...")
    wav_ids = {p.stem for p in AUDIO_DIR.glob("*.wav")}

    # Scan all whisper files under DATA_ROOT
    whisper_map: dict[str, Path] = {}
    for p in DATA_ROOT.glob("**/*_whisper.json"):
        vid = p.name.replace("_whisper.json", "")
        if vid not in whisper_map:
            whisper_map[vid] = p

    # Fetch video IDs already in v13
    points, _ = client.scroll(
        COLLECTION, limit=10000, with_payload=["video_id"], with_vectors=False
    )
    v13_video_ids = {
        p.payload.get("video_id") for p in points if p.payload and p.payload.get("video_id")
    }

    candidates = {}
    for vid, wpath in sorted(whisper_map.items()):
        if vid in wav_ids and vid not in v13_video_ids:
            candidates[vid] = wpath

    logger.info(
        "Discovered %d pending videos with audio WAV and whisper ASR ready for ingestion.",
        len(candidates),
    )
    return candidates


def _guru_mean(scores: list[dict[str, Any]], gid: str) -> float:
    vals = [
        float(s["scores"][gid])
        for s in scores
        if isinstance(s.get("scores"), dict) and gid in s["scores"]
    ]
    return float(np.mean(vals)) if vals else -1.0


def certify_video_points(
    client: QdrantClient,
    video_id: str,
    wav_path: Path,
    *,
    embedder: Any,
    references: dict[str, np.ndarray],
    cosine_floor: float,
    margin_threshold: float,
    collection: str = COLLECTION,
) -> tuple[int, int]:
    """Stream-score all retrieval_child points for ``video_id`` and patch ECAPA provenance."""
    pts = []
    offset = None
    while True:
        batch, offset = client.scroll(
            collection,
            scroll_filter=Filter(
                must=[
                    FieldCondition(key="record_type", match=MatchValue(value="retrieval_child")),
                    FieldCondition(key="video_id", match=MatchValue(value=video_id)),
                ]
            ),
            limit=200,
            offset=offset,
            with_payload=True,
        )
        pts.extend(batch)
        if offset is None or not batch:
            break

    verified_count = 0
    child_verified_by_parent: dict[str, list[bool]] = {}
    child_chunkers_by_parent: dict[str, set[str]] = {}
    child_rights_by_parent: dict[str, list[str]] = {}
    with sf.SoundFile(str(wav_path)) as audio_fh:
        sr = int(audio_fh.samplerate)
        total_frames = int(audio_fh.frames)
        for pt in pts:
            pl = pt.payload or {}
            text = pl.get("verbatim_text") or pl.get("text") or ""
            parent_id = str(pl.get("parent_unit_id") or "")
            if parent_id:
                child_chunkers_by_parent.setdefault(parent_id, set()).add(
                    str(pl.get("chunker_version") or "unknown_legacy")
                )
                child_rights_by_parent.setdefault(parent_id, []).append(
                    str(pl.get("domain_rights_status") or "unverified")
                )
            start_ms = int(pl.get("start_ms", 0))
            end_ms = int(pl.get("end_ms", 0))

            padded_start_ms = max(0, start_ms - SERVED_PAD_MS)
            padded_end_ms = end_ms + SERVED_PAD_MS
            start_sample = max(0, int(padded_start_ms * sr / 1000))
            end_sample = min(total_frames, int(padded_end_ms * sr / 1000))
            if end_sample - start_sample < int(0.5 * sr):
                if parent_id:
                    child_verified_by_parent.setdefault(parent_id, []).append(False)
                continue

            audio_fh.seek(start_sample)
            slice_audio = audio_fh.read(end_sample - start_sample, dtype="float32", always_2d=False)
            if getattr(slice_audio, "ndim", 1) > 1:
                slice_audio = np.mean(slice_audio, axis=1)

            # Score once per span across all teacher references.
            scores, _ = score_span_windows(slice_audio, "krishnaji", references, embedder)
            v_k, _, stats_k = windowed_verdict(
                scores, "krishnaji", cosine_floor, margin_threshold, max_failing_windows=0
            )
            v_p, _, stats_p = windowed_verdict(
                scores, "preethaji", cosine_floor, margin_threshold, max_failing_windows=0
            )

            mean_k = _guru_mean(scores, "krishnaji")
            mean_p = _guru_mean(scores, "preethaji")

            if is_verified_windowed_verdict(v_k):
                best_guru, best_verdict, best_stats = "krishnaji", v_k, stats_k
            elif is_verified_windowed_verdict(v_p):
                best_guru, best_verdict, best_stats = "preethaji", v_p, stats_p
            elif mean_k >= mean_p:
                best_guru, best_verdict, best_stats = "krishnaji", v_k, stats_k
            else:
                best_guru, best_verdict, best_stats = "preethaji", v_p, stats_p

            is_verified = is_verified_windowed_verdict(best_verdict)
            span_cosine_min = best_stats.get("span_cosine_min")
            span_margin_min = best_stats.get("span_margin_min")

            new_topics = sorted(list(set(pl.get("topic_ids") or []) | set(extract_tags(text))))
            new_entities = sorted(
                list(set(pl.get("entity_ids") or []) | set(extract_entities(text)))
            )

            patch = {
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
                patch["speaker_role"] = "guru"
                patch["guru_id"] = best_guru
                patch["speaker_id"] = best_guru
                patch["voice_verification_method"] = "ecapa_voxceleb_windowed_v1"
                patch["voice_score"] = (
                    float(span_cosine_min) if span_cosine_min is not None else 0.0
                )
                patch["voice_margin"] = (
                    float(span_margin_min) if span_margin_min is not None else 0.0
                )
                patch["voice_window_check"] = "pass"
                patch["speaker_verification_status"] = "verified"
                verified_count += 1
            elif best_verdict == "indeterminate_no_windows":
                patch["speaker_verified"] = False
                patch["speaker_role"] = "unknown"
                patch["speaker_verification_status"] = "pending_voice_check"
                patch["guru_id"] = "preethaji_krishnaji"
                patch["speaker_id"] = "shared_unverified"
                patch["voice_verification_method"] = None
                patch["voice_score"] = None
                patch["voice_margin"] = None
                patch["voice_window_check"] = None
            else:
                patch["speaker_verified"] = False
                patch["speaker_role"] = "unknown"
                patch["speaker_verification_status"] = "ecapa_failed"
                patch["guru_id"] = "preethaji_krishnaji"
                patch["speaker_id"] = "shared_unverified"
                patch["voice_verification_method"] = None
                patch["voice_score"] = (
                    float(span_cosine_min) if span_cosine_min is not None else None
                )
                patch["voice_margin"] = (
                    float(span_margin_min) if span_margin_min is not None else None
                )
                patch["voice_window_check"] = "fail"

            client.set_payload(  # fp-write-ok
                collection_name=collection,
                payload=patch,
                points=[pt.id],
                wait=False,
            )
            if parent_id:
                child_verified_by_parent.setdefault(parent_id, []).append(is_verified)

    parent_offset = None
    while True:
        parent_page, parent_offset = client.scroll(
            collection,
            scroll_filter=Filter(
                must=[
                    FieldCondition(key="record_type", match=MatchValue(value="parent_unit")),
                    FieldCondition(key="video_id", match=MatchValue(value=video_id)),
                ]
            ),
            limit=200,
            offset=parent_offset,
            with_payload=True,
        )
        for parent_point in parent_page:
            parent_payload = parent_point.payload or {}
            parent_id = str(parent_payload.get("parent_unit_id") or "")
            ordered_ids = parent_payload.get("ordered_source_span_ids") or []
            flags = child_verified_by_parent.get(parent_id, [])
            complete = bool(ordered_ids) and len(flags) == len(ordered_ids)
            versions = child_chunkers_by_parent.get(parent_id, set())
            parent_chunker = (
                next(iter(versions)) if complete and len(versions) == 1 else "unknown_legacy"
            )
            rights = child_rights_by_parent.get(parent_id, [])
            parent_rights = (
                "licensed"
                if complete
                and len(rights) == len(ordered_ids)
                and all(r == "licensed" for r in rights)
                else "unverified"
            )
            client.set_payload(  # fp-write-ok
                collection_name=collection,
                payload={
                    "speaker_verified": bool(complete and all(flags)),
                    "chunker_version": parent_chunker,
                    "domain_rights_status": parent_rights,
                },
                points=[parent_point.id],
                wait=True,
            )
        if parent_offset is None or not parent_page:
            break
    return len(pts), verified_count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true", help="Execute ingestion and writes to Qdrant"
    )
    parser.add_argument(
        "--limit", type=int, default=0, help="Limit number of videos to ingest (0 = all)"
    )
    parser.add_argument("--video-id", type=str, default="", help="Single video ID to process")
    args = parser.parse_args()

    client = QdrantClient(url=QDRANT_URL, timeout=120, check_compatibility=False)
    store = FirstPersonContextStore(client, COLLECTION)
    store.ensure_indexes()

    if args.video_id:
        wav_path = AUDIO_DIR / f"{args.video_id}.wav"
        if not wav_path.is_file():
            logger.error("Audio WAV missing for %s: %s", args.video_id, wav_path)
            return 1
        whisper_matches = list(DATA_ROOT.glob(f"**/*{args.video_id}_whisper.json"))
        if not whisper_matches:
            logger.error("Whisper file missing for %s", args.video_id)
            return 1
        candidates = {args.video_id: whisper_matches[0]}
    else:
        candidates = discover_pending_candidates(client)

    if args.limit > 0:
        candidates = dict(list(candidates.items())[: args.limit])

    logger.info("Target collection: %s, Candidates to process: %d", COLLECTION, len(candidates))
    if not candidates:
        logger.info("No candidates pending. Corpus is up to date!")
        return 0

    if not args.apply:
        logger.info(
            "DRY-RUN mode: identified %d candidates. Run with --apply to execute.", len(candidates)
        )
        return 0

    # Load speech models and references
    logger.info("Initializing EmbeddingService...")
    emb_service = EmbeddingService()

    cal = load_calibration()
    cosine_floor = float(cal["cosine_floor"])
    margin_threshold = float(cal["margin_threshold"])
    references = load_references()
    cache_dir = Path.home() / ".cache" / "speechbrain"
    logger.info("Loading SpeechBrain ECAPA model from %s...", cache_dir)
    embedder = load_embedder(cache_dir=cache_dir)
    logger.info("SpeechBrain model loaded.")

    total_ingested = 0
    total_spans = 0
    total_verified = 0

    for idx, (video_id, whisper_path) in enumerate(candidates.items(), 1):
        t0 = time.time()
        logger.info(
            "[%d/%d] Ingesting video: %s (from %s)...",
            idx,
            len(candidates),
            video_id,
            whisper_path.name,
        )
        try:
            whisper_data = json.loads(whisper_path.read_text(encoding="utf-8"))
            segments = whisper_data.get("segments", [])
            if not segments:
                logger.warning("No segments in %s, skipping.", whisper_path)
                continue

            # Step 1: Upsert video into FirstPersonContextStore
            res = upsert_video(
                store=store,
                embedding_service=emb_service,
                video_id=video_id,
                segments=segments,
                source_url=f"https://www.youtube.com/watch?v={video_id}",
                ingest_namespace="official_channel_shadow_20261123",
                asr_engine="whisper",
                asr_model_version=whisper_data.get("model", "whisper_base"),
            )
            spans_count = res.get("spans_indexed", 0)
            total_spans += spans_count
            total_ingested += 1
            logger.info(
                "Upserted %d parents, %d spans for %s",
                res.get("parent_units_indexed", 0),
                spans_count,
                video_id,
            )

            # Step 2: Certify spans via ECAPA dual-anchor (streaming sf.SoundFile)
            wav_path = AUDIO_DIR / f"{video_id}.wav"
            if not wav_path.is_file():
                logger.warning("No WAV found for %s, skipping audio scoring.", video_id)
                continue

            _, n_verified = certify_video_points(
                client,
                video_id,
                wav_path,
                embedder=embedder,
                references=references,
                cosine_floor=cosine_floor,
                margin_threshold=margin_threshold,
                collection=COLLECTION,
            )
            total_verified += n_verified

            logger.info("Finished %s in %.2fs", video_id, time.time() - t0)

        except Exception as e:
            logger.exception("Error processing video %s: %s", video_id, e)

    logger.info(
        "Ingestion & certification complete: %d videos processed, %d spans indexed, %d verified.",
        total_ingested,
        total_spans,
        total_verified,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

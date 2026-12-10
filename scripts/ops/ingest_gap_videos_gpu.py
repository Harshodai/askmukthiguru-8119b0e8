#!/usr/bin/env python3
"""Resumable local GPU/CPU ingestion of rights-licensed zero-point gap videos.

Runs Apple Silicon Metal GPU ASR (`mlx_whisper` when available, with `faster_whisper`
CPU fallback), sentence-closing window segmentation, X40 rejection persistence to
`public.corpus_gate_rejections`, BGE-M3 dense+sparse indexing into
`first_person_v13_shadow`, and dual-anchor SpeechBrain ECAPA voice verification.

Usage (from repo root, keep awake on macOS with caffeinate + nohup):
    nohup /usr/bin/caffeinate -dimsu backend/.venv/bin/python -u \\
        scripts/ops/ingest_gap_videos_gpu.py --apply > logs/gpu_gap_ingest.log 2>&1 &
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _resolve_repo_root() -> Path:
    here = Path(__file__).resolve()
    for candidate in here.parents:
        if (candidate / "backend" / "services" / "first_person_batch_pipeline.py").is_file():
            return candidate
    raise RuntimeError(f"cannot locate repository root from {here}")


REPO_ROOT = _resolve_repo_root()
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

for _k in (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "AWS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
):
    os.environ.pop(_k, None)
try:
    import certifi

    os.environ["SSL_CERT_FILE"] = certifi.where()
    os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()
except ImportError:
    pass
os.environ["NO_PROXY"] = "localhost,127.0.0.1,::1"
os.environ["no_proxy"] = "localhost,127.0.0.1,::1"

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402
from qdrant_client import QdrantClient  # noqa: E402
from qdrant_client.models import FieldCondition, Filter, FilterSelector, MatchValue  # noqa: E402

from ingest.verbatim.boundaries import terminal_tokens  # noqa: E402
from scripts.ops.reverify_and_enrich_v13 import (  # noqa: E402
    extract_entities,
    extract_tags,
    load_calibration,
    load_references,
)
from scripts.ops.windowed_ecapa_v1_scorer import (  # noqa: E402
    SERVED_PAD_MS,
    is_verified_windowed_verdict,
    load_embedder,
    score_span_windows,
    windowed_verdict,
)
from services.embedding_service import EmbeddingService  # noqa: E402
from services.first_person_batch_pipeline import (  # noqa: E402
    _persist_rejection,
    _persist_rejection_or_raise,
    _video_transcript_hash,
    upsert_video,
)
from services.first_person_context_store import FirstPersonContextStore  # noqa: E402
from services.guru_registry import get_gurus, label_for, shared_attribution  # noqa: E402
from services.qdrant.indexer import resolve_source_rights_status  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
LOG = logging.getLogger("ingest_gap_videos_gpu")

COLLECTION = "first_person_v13_shadow"
QDRANT_URL = os.environ.get("QDRANT_URL", "http://127.0.0.1:6333")
DATA_ROOT = Path.home() / "mukthiguru_attribution_data"
AUDIO_DIR = DATA_ROOT / "audio_archive" / "wavs"
GPU_ASR_DIR = DATA_ROOT / "mass_ingest_2026-10" / "gpu_whisper"
DEFAULT_GAP_LIST = REPO_ROOT / "evals" / "results" / "release_corpus_2026-12-07" / "gap_list.json"
PRIORITY_IDS = (
    "Fn62UQTIMEk",
    "N0EoDEdWKA4",
    "EBBd2MOeOIU",
    "6rLvPzNyLRw",
    "UKYZ4NtUMTw",
    "1cs5nliQUSQ",
)
WHISPER_REPO = "mlx-community/whisper-large-v3-turbo"
ECAPA_REVISION = "0f99f2d0ebe89ac095bcc5903c4dd8f72b367286"
CAL_REVISION = "a40b315babe98a75ee9328b4789b8df1895d124de60a5c7ef6c961224679ed2e"
MIN_SPEECH_RATIO = 0.10


@dataclass(frozen=True)
class PreAsrRejection(RuntimeError):
    """A persisted, structured rejection that prevents ASR from running."""

    video_id: str
    reason: str
    speech_ratio: float
    audio_duration_ms: int

    def __post_init__(self) -> None:
        RuntimeError.__init__(self, f"{self.reason} for {self.video_id}")

    def as_entry(self, elapsed_s: float) -> dict[str, Any]:
        return {
            "status": "rejected",
            "reason": self.reason,
            "speech_ratio": round(self.speech_ratio, 4),
            "audio_duration_ms": self.audio_duration_ms,
            "elapsed_s": round(elapsed_s, 2),
        }


def normalize_requested_language(value: str | None) -> str:
    """Return an explicit ISO override, or empty for Whisper auto-detection."""
    normalized = str(value or "").strip()
    return "" if normalized.lower() == "auto" else normalized


def wav_duration_ms(wav_path: Path) -> int:
    info = sf.info(str(wav_path))
    if info.samplerate <= 0:
        return 0
    return int(round(info.frames * 1000.0 / info.samplerate))


def speech_ratio_from_wav(wav_path: Path, frame_ms: int = 30) -> float:
    """Streaming 30 ms RMS speech-ratio estimator (zero extra dependencies)."""
    rms_values: list[float] = []
    with sf.SoundFile(str(wav_path)) as handle:
        sr = int(handle.samplerate)
        if sr <= 0 or handle.frames <= 0:
            return 0.0
        block_frames = max(1, int(round(sr * frame_ms / 1000.0)))
        for block in handle.blocks(blocksize=block_frames, dtype="float32", always_2d=False):
            if block.size == 0:
                continue
            if getattr(block, "ndim", 1) > 1:
                block = np.mean(block, axis=1)
            rms = float(np.sqrt(np.mean(block.astype(np.float64) ** 2)))
            rms_values.append(rms)
    if not rms_values:
        return 0.0
    arr = np.asarray(rms_values, dtype=np.float64)
    p10 = float(np.percentile(arr, 10))
    threshold = max(p10 * 3.0, 0.005)
    return float(np.mean(arr >= threshold))


def _initial_prompt() -> str:
    shared_label, member_ids = shared_attribution()
    names = " and ".join(filter(None, (label_for(g) for g in member_ids))) or shared_label
    return (
        f"{names}, Ekam, Oneness, Beautiful State, "
        "Suffering State, Mukthi, Deeksha, Serene Mind, Soul Sync."
    )


def existing_video_ids(client: QdrantClient, collection: str = COLLECTION) -> set[str]:
    vids: set[str] = set()
    offset = None
    while True:
        pts, next_offset = client.scroll(
            collection,
            limit=1000,
            offset=offset,
            with_payload=["video_id"],
            with_vectors=False,
        )
        for p in pts:
            if p.payload and p.payload.get("video_id"):
                vids.add(str(p.payload["video_id"]))
        if next_offset is None:
            break
        offset = next_offset
    return vids


def split_sentences_from_whisper(
    res: dict[str, Any], *, language: str | None = None
) -> list[dict[str, Any]]:
    """Split Whisper segments at word-level sentence boundaries preserving exact ASR timestamps."""
    lang = str(language or res.get("language") or "en").strip() or "en"
    terminals = terminal_tokens(lang) + ("…",)
    segs: list[dict[str, Any]] = []
    for s in res.get("segments", []):
        words = s.get("words") or []
        if not words:
            txt = str(s.get("text") or "").strip()
            st, en = float(s.get("start", 0.0)), float(s.get("end", 0.0))
            if txt and en > st:
                segs.append({"start": st, "end": en, "text": txt, "words": []})
            continue
        cur_w: list[dict[str, Any]] = []
        for w in words:
            wt = str(w.get("word") or "")
            if not wt.strip():
                continue
            cur_w.append(w)
            if wt.rstrip().endswith(terminals):
                txt = "".join(str(x.get("word") or "") for x in cur_w).strip()
                st, en = float(cur_w[0]["start"]), float(cur_w[-1]["end"])
                if txt and en > st:
                    segs.append({"start": st, "end": en, "text": txt, "words": cur_w})
                cur_w = []
        if cur_w:
            txt = "".join(str(x.get("word") or "") for x in cur_w).strip()
            st, en = float(cur_w[0]["start"]), float(cur_w[-1]["end"])
            if txt and en > st:
                segs.append({"start": st, "end": en, "text": txt, "words": cur_w})
    return segs


def ensure_wav(video_id: str, audio_dir: Path = AUDIO_DIR) -> Path:
    audio_dir.mkdir(parents=True, exist_ok=True)
    wav_path = audio_dir / f"{video_id}.wav"
    if wav_path.is_file() and wav_path.stat().st_size > 16000:
        return wav_path

    ytdlp_bin = shutil.which("yt-dlp") or "/opt/homebrew/bin/yt-dlp"
    ffmpeg_bin = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    url = f"https://www.youtube.com/watch?v={video_id}"
    with tempfile.TemporaryDirectory(prefix=f"dl_{video_id}_") as tmp:
        tmp_dir = Path(tmp)
        dl_tpl = str(tmp_dir / f"{video_id}.%(ext)s")
        dl_cmd = [
            ytdlp_bin,
            "--no-playlist",
            "--sleep-requests",
            "2",
            "-f",
            "bestaudio/best",
            "-o",
            dl_tpl,
            url,
        ]
        LOG.info("Downloading audio for %s...", video_id)
        dl = None
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                dl = subprocess.run(
                    dl_cmd, capture_output=True, text=True, timeout=900, check=False
                )
            except subprocess.TimeoutExpired as exc:
                last_exc = exc
                if attempt == 0:
                    LOG.warning("yt-dlp timed out for %s (attempt 1/2), retrying once...", video_id)
                    continue
                raise RuntimeError(f"yt-dlp failed (timeout): {exc}") from exc
            if dl.returncode == 0:
                break
            if attempt == 0:
                LOG.warning(
                    "yt-dlp failed (%d) for %s (attempt 1/2), retrying once...",
                    dl.returncode,
                    video_id,
                )
        if dl is None or dl.returncode != 0:
            code = dl.returncode if dl is not None else -1
            stderr = dl.stderr[-300:] if dl is not None else str(last_exc)
            raise RuntimeError(f"yt-dlp failed ({code}): {stderr}")
        media_files = [p for p in tmp_dir.iterdir() if p.is_file()]
        if not media_files:
            raise RuntimeError(f"yt-dlp produced no media file for {video_id}")
        raw_media = media_files[0]
        tmp_wav = audio_dir / f".{video_id}.tmp.wav"
        ff_cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(raw_media),
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(tmp_wav),
        ]
        ff = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=900, check=False)
        if ff.returncode != 0 or not tmp_wav.is_file() or tmp_wav.stat().st_size < 16000:
            tmp_wav.unlink(missing_ok=True)
            raise RuntimeError(f"ffmpeg conversion failed for {video_id}: {ff.stderr[-300:]}")
        os.replace(tmp_wav, wav_path)
    return wav_path


def _transcribe_wav(
    wav_path: Path, *, language: str | None = None, speech_ratio: float | None = None
) -> tuple[str, str, str, list[dict[str, Any]]]:
    if speech_ratio is None and wav_path.is_file():
        speech_ratio = speech_ratio_from_wav(wav_path)
    prompt = (
        _initial_prompt() if (speech_ratio is None or speech_ratio >= MIN_SPEECH_RATIO) else None
    )
    req_lang = (language or "").strip() or None
    if req_lang and req_lang.lower() == "auto":
        req_lang = None
    try:
        import mlx_whisper

        kwargs: dict[str, Any] = {
            "path_or_hf_repo": WHISPER_REPO,
            "word_timestamps": True,
            "condition_on_previous_text": False,
        }
        if req_lang:
            kwargs["language"] = req_lang
        if prompt:
            kwargs["initial_prompt"] = prompt
        res = mlx_whisper.transcribe(str(wav_path), **kwargs)
        detected_lang = str(res.get("language") or req_lang or "en").strip() or "en"
        return (
            "mlx_whisper",
            WHISPER_REPO,
            detected_lang,
            split_sentences_from_whisper(res, language=detected_lang),
        )
    except ImportError:
        from faster_whisper import WhisperModel

        model = WhisperModel("large-v3", device="cpu", compute_type="int8")
        fw_kwargs: dict[str, Any] = {
            "beam_size": 5,
            "vad_filter": True,
            "word_timestamps": True,
            "condition_on_previous_text": False,
        }
        if req_lang:
            fw_kwargs["language"] = req_lang
        if prompt:
            fw_kwargs["initial_prompt"] = prompt
        raw_segs, info = model.transcribe(str(wav_path), **fw_kwargs)
        detected_lang = str(getattr(info, "language", None) or req_lang or "en").strip() or "en"
        segs = [
            {
                "start": float(s.start),
                "end": float(s.end),
                "text": str(s.text),
                "words": [
                    {"word": w.word, "start": float(w.start), "end": float(w.end)}
                    for w in (s.words or [])
                ],
            }
            for s in raw_segs
        ]
        return (
            "faster_whisper",
            "Systran/faster-whisper-large-v3",
            detected_lang,
            split_sentences_from_whisper(
                {"segments": segs, "language": detected_lang}, language=detected_lang
            ),
        )


def ensure_gpu_asr(
    video_id: str,
    wav_path: Path,
    asr_dir: Path = GPU_ASR_DIR,
    *,
    language: str | None = None,
    speech_ratio: float | None = None,
) -> Path:
    asr_dir.mkdir(parents=True, exist_ok=True)
    out_path = asr_dir / f"{video_id}_whisper.json"
    if out_path.is_file() and out_path.stat().st_size > 100:
        return out_path
    LOG.info("Running ASR on %s...", video_id)
    t0 = time.time()
    engine, model_ver, detected_lang, segs = _transcribe_wav(
        wav_path, language=language, speech_ratio=speech_ratio
    )
    payload = {
        "video_id": video_id,
        "asr_engine": engine,
        "asr_model_version": model_ver,
        "language": detected_lang,
        "transcribed_at": datetime.now(UTC).isoformat(),
        "elapsed_s": round(time.time() - t0, 2),
        "segments": segs,
    }
    tmp_json = asr_dir / f".{video_id}.tmp.json"
    tmp_json.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_json, out_path)
    LOG.info(
        "ASR %s (%s, lang=%s) -> %d sentence segments in %.2fs",
        video_id,
        engine,
        detected_lang,
        len(segs),
        payload["elapsed_s"],
    )
    return out_path


def delete_video_points(client: QdrantClient, video_id: str, collection: str = COLLECTION) -> None:
    """Strictly delete only points belonging to ``video_id`` before re-indexing."""
    if not video_id or not video_id.strip():
        raise ValueError("refusing unscoped delete without video_id")
    client.delete(  # fp-write-ok
        collection_name=collection,
        points_selector=FilterSelector(
            filter=Filter(must=[FieldCondition(key="video_id", match=MatchValue(value=video_id))])
        ),
        wait=True,
    )


def find_duplicate_transcript_video(
    client: QdrantClient,
    transcript_hash: str,
    video_id: str,
    collection: str = COLLECTION,
) -> str | None:
    """Return another video_id in ``collection`` sharing ``transcript_hash``, else None."""
    if not transcript_hash:
        return None
    offset = None
    seen_offsets: set[Any] = set()
    while True:
        pts, next_offset = client.scroll(
            collection,
            scroll_filter=Filter(
                must=[
                    FieldCondition(key="record_type", match=MatchValue(value="retrieval_child")),
                    FieldCondition(key="transcript_hash", match=MatchValue(value=transcript_hash)),
                ]
            ),
            limit=100,
            offset=offset,
            with_payload=["video_id"],
            with_vectors=False,
        )
        for pt in pts:
            other = str((pt.payload or {}).get("video_id") or "").strip()
            if other and other != video_id:
                return other
        if next_offset is None or next_offset == offset or next_offset in seen_offsets:
            break
        seen_offsets.add(next_offset)
        offset = next_offset
    return None


_NON_GURU_MAX_COSINE = 0.28


def annotate_speaker_turn_boundaries(
    segments: list[dict[str, Any]],
    wav_path: Path,
    *,
    embedder: Any,
    references: dict[str, np.ndarray],
    cosine_floor: float,
    segment_scorer: Any = None,
) -> list[dict[str, Any]]:
    """Mark ``speaker_boundary=True`` only on sentence boundaries crossing teacher <-> non-guru.

    Uses a hysteresis deadband (``[_NON_GURU_MAX_COSINE, cosine_floor)`` keeps the prior label)
    and never marks mid-sentence clauses so single-speaker monologues are not shredded.
    """
    out: list[dict[str, Any]] = [dict(seg) for seg in segments]
    if len(out) < 2:
        return out
    ref_guru = next(iter(sorted(references)), "krishnaji")
    prev_label: str | None = None
    prev_ended_sentence = True
    with sf.SoundFile(str(wav_path)) as audio_fh:
        sr = int(audio_fh.samplerate)
        total_frames = int(audio_fh.frames)
        min_samples = int(2.0 * sr)
        for seg in out:
            text = str(seg.get("text") or "").strip()
            start_ms = int(round(float(seg.get("start_ms", float(seg.get("start", 0)) * 1000))))
            end_ms = int(round(float(seg.get("end_ms", float(seg.get("end", 0)) * 1000))))
            start_sample = max(0, int(start_ms * sr / 1000))
            end_sample = min(total_frames, int(end_ms * sr / 1000))
            if end_sample - start_sample >= min_samples:
                audio_fh.seek(start_sample)
                slice_audio = audio_fh.read(
                    end_sample - start_sample, dtype="float32", always_2d=False
                )
                if getattr(slice_audio, "ndim", 1) > 1:
                    slice_audio = np.mean(slice_audio, axis=1)
                if segment_scorer is not None:
                    scores = segment_scorer(slice_audio, seg)
                else:
                    scores, _ = score_span_windows(slice_audio, ref_guru, references, embedder)
                if scores:
                    mean_cos = float(np.mean([float(w.get("cosine", -1.0)) for w in scores]))
                    pred = str(scores[-1].get("predicted") or ref_guru)
                    if mean_cos >= cosine_floor:
                        curr_label = pred
                    elif mean_cos < _NON_GURU_MAX_COSINE:
                        curr_label = "__unknown__"
                    else:
                        curr_label = prev_label
                    if (
                        prev_label is not None
                        and curr_label is not None
                        and curr_label != prev_label
                        and prev_ended_sentence
                    ):
                        seg["speaker_boundary"] = True
                    if curr_label is not None:
                        prev_label = curr_label
            prev_ended_sentence = bool(text) and text.rstrip().endswith(
                (".", "?", "!", "…", "\u0964", "\u0965")
            )
    return out


def certify_video_spans(
    client: QdrantClient,
    video_id: str,
    wav_path: Path,
    *,
    embedder: Any,
    references: dict[str, Any],
    cosine_floor: float,
    margin_threshold: float,
    collection: str = COLLECTION,
) -> tuple[int, int]:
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
        if offset is None:
            break

    guru_ids = [
        gid
        for g in get_gurus()
        for gid in [g.get("guru_id") or g.get("id") if isinstance(g, dict) else str(g)]
        if gid and gid in references
    ]
    if not guru_ids:
        guru_ids = sorted(references)
    shared_guru_id, _ = shared_attribution()
    verified = 0
    child_verified_by_parent: dict[str, list[bool]] = {}
    child_chunker_by_parent: dict[str, set[str]] = {}
    child_rights_by_parent: dict[str, list[str]] = {}
    now_iso = datetime.now(UTC).isoformat()

    with sf.SoundFile(str(wav_path)) as audio_fh:
        sr = int(audio_fh.samplerate)
        total_frames = int(audio_fh.frames)
        for pt in pts:
            pl = pt.payload or {}
            text = pl.get("verbatim_text") or pl.get("text") or ""
            parent_id = str(pl.get("parent_unit_id") or "")
            if parent_id:
                child_chunker_by_parent.setdefault(parent_id, set()).add(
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

            # Call score_span_windows once per span: scores every window against all references.
            scores, _ = score_span_windows(slice_audio, guru_ids[0], references, embedder)
            verdicts: dict[str, str] = {}
            stats_by_guru: dict[str, dict[str, Any]] = {}
            means: dict[str, float] = {}
            for gid in guru_ids:
                verdict, _, stats = windowed_verdict(
                    scores, gid, cosine_floor, margin_threshold, max_failing_windows=0
                )
                verdicts[gid] = verdict
                stats_by_guru[gid] = stats
                gid_cosines = [
                    float(s["scores"][gid])
                    for s in scores
                    if isinstance(s.get("scores"), dict) and gid in s["scores"]
                ]
                means[gid] = float(np.mean(gid_cosines)) if gid_cosines else -1.0

            verified_gurus = [g for g in guru_ids if is_verified_windowed_verdict(verdicts[g])]
            best_guru = (
                verified_gurus[0] if verified_gurus else max(guru_ids, key=lambda g: means[g])
            )
            best_verdict = verdicts[best_guru]
            best_stats = stats_by_guru[best_guru]
            is_verified = is_verified_windowed_verdict(best_verdict)
            span_cosine_min = best_stats.get("span_cosine_min")
            span_margin_min = best_stats.get("span_margin_min")

            raw_tags = [
                t.get("id") or t.get("name") if isinstance(t, dict) else t
                for t in (extract_tags(text) or [])
            ]
            raw_entities = [
                e.get("id") or e.get("name") if isinstance(e, dict) else e
                for e in (extract_entities(text) or [])
            ]
            patch: dict[str, Any] = {
                "topic_ids": sorted(
                    {str(x) for x in (pl.get("topic_ids") or []) if x}
                    | {str(x) for x in raw_tags if x}
                ),
                "entity_ids": sorted(
                    {str(x) for x in (pl.get("entity_ids") or []) if x}
                    | {str(x) for x in raw_entities if x}
                ),
                "voice_model_revision": ECAPA_REVISION,
                "voice_calibration_id": CAL_REVISION,
                "voice_threshold_applied": {
                    "cosine_floor": cosine_floor,
                    "margin_threshold": margin_threshold,
                },
            }
            if is_verified:
                patch.update(
                    {
                        "speaker_verified": True,
                        "speaker_role": "guru",
                        "guru_id": best_guru,
                        "speaker_id": best_guru,
                        "voice_verification_method": "ecapa_voxceleb_windowed_v1",
                        "voice_score": (
                            float(span_cosine_min) if span_cosine_min is not None else 0.0
                        ),
                        "voice_margin": (
                            float(span_margin_min) if span_margin_min is not None else 0.0
                        ),
                        "voice_window_check": "pass",
                        "voice_verified_at": now_iso,
                        "speaker_verification_status": "verified",
                    }
                )
                verified += 1
            elif best_verdict == "indeterminate_no_windows":
                patch.update(
                    {
                        "speaker_verified": False,
                        "speaker_role": "unknown",
                        "guru_id": shared_guru_id,
                        "speaker_id": "shared_unverified",
                        "voice_verification_method": None,
                        "voice_score": None,
                        "voice_margin": None,
                        "voice_window_check": None,
                        "voice_verified_at": None,
                        "speaker_verification_status": "pending_voice_check",
                    }
                )
            else:
                patch.update(
                    {
                        "speaker_verified": False,
                        "speaker_role": "unknown",
                        "guru_id": shared_guru_id,
                        "speaker_id": "shared_unverified",
                        "voice_verification_method": None,
                        "voice_score": (
                            float(span_cosine_min) if span_cosine_min is not None else None
                        ),
                        "voice_margin": (
                            float(span_margin_min) if span_margin_min is not None else None
                        ),
                        "voice_window_check": "fail",
                        "voice_verified_at": None,
                        "speaker_verification_status": "ecapa_failed",
                    }
                )
            if parent_id:
                child_verified_by_parent.setdefault(parent_id, []).append(is_verified)
            client.set_payload(  # fp-write-ok
                collection_name=collection, payload=patch, points=[pt.id], wait=True
            )

    # Patch parent_unit metadata to reflect verified child states and X40 lineage.
    parent_pts = []
    p_offset = None
    while True:
        p_batch, p_offset = client.scroll(
            collection,
            scroll_filter=Filter(
                must=[
                    FieldCondition(key="record_type", match=MatchValue(value="parent_unit")),
                    FieldCondition(key="video_id", match=MatchValue(value=video_id)),
                ]
            ),
            limit=200,
            offset=p_offset,
            with_payload=True,
        )
        parent_pts.extend(p_batch)
        if p_offset is None:
            break

    for p_pt in parent_pts:
        p_pl = p_pt.payload or {}
        parent_id = str(p_pl.get("parent_unit_id") or "")
        ordered_ids = p_pl.get("ordered_source_span_ids") or []
        child_flags = child_verified_by_parent.get(parent_id, [])
        all_children_verified = (
            bool(child_flags)
            and (not ordered_ids or len(child_flags) == len(ordered_ids))
            and all(child_flags)
        )
        rights_list = child_rights_by_parent.get(parent_id, [])
        complete_children = bool(ordered_ids) and len(child_flags) == len(ordered_ids)
        chunker_versions = child_chunker_by_parent.get(parent_id, set())
        parent_chunker = (
            next(iter(chunker_versions))
            if complete_children and len(chunker_versions) == 1
            else "unknown_legacy"
        )
        parent_rights = (
            "licensed"
            if complete_children
            and len(rights_list) == len(ordered_ids)
            and all(r == "licensed" for r in rights_list)
            else "unverified"
        )
        parent_patch = {
            "speaker_verified": all_children_verified,
            "chunker_version": parent_chunker,
            "domain_rights_status": parent_rights,
        }
        client.set_payload(  # fp-write-ok
            collection_name=collection, payload=parent_patch, points=[p_pt.id], wait=True
        )
    return len(pts), verified


def build_queue(
    *,
    gap_list_path: Path = DEFAULT_GAP_LIST,
    already_indexed: set[str] | None = None,
    video_id: str = "",
    limit: int = 0,
    reprocess_indexed: bool = False,
    rights_resolver: Any = resolve_source_rights_status,
) -> tuple[list[str], list[str]]:
    """Return `(licensed_queue, skipped_unlicensed)` preserving priority gap order."""
    if video_id:
        raw_ids = [video_id]
    else:
        gap_data = json.loads(gap_list_path.read_text(encoding="utf-8"))
        all_gap_ids = [a["video_id"] for a in gap_data.get("assets", []) if a.get("video_id")]
        priority_set = set(PRIORITY_IDS)
        raw_ids = [v for v in PRIORITY_IDS if v in all_gap_ids] + [
            v for v in all_gap_ids if v not in priority_set
        ]
    seen = already_indexed or set()
    licensed: list[str] = []
    skipped: list[str] = []
    for vid in raw_ids:
        if not video_id and not reprocess_indexed and vid in seen:
            continue
        url = f"https://www.youtube.com/watch?v={vid}"
        if rights_resolver(url, vid) == "licensed":
            licensed.append(vid)
        else:
            skipped.append(vid)
    if limit > 0:
        licensed = licensed[:limit]
    return licensed, skipped


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Write indexed spans into Qdrant.")
    parser.add_argument("--video-id", default="", help="Ingest a single licensed YouTube ID.")
    parser.add_argument("--limit", type=int, default=0, help="Max videos to process (0 = all).")
    parser.add_argument(
        "--reprocess-indexed",
        action="store_true",
        help="Delete and re-ingest videos already present in Qdrant.",
    )
    parser.add_argument(
        "--language",
        default="",
        help="Optional ISO 639-1 language override (empty = Whisper auto-detect).",
    )
    parser.add_argument(
        "--split-speaker-turns",
        action="store_true",
        help="Run pre-windowing ECAPA speaker-turn boundary detection on segments.",
    )
    parser.add_argument("--gap-list", type=Path, default=DEFAULT_GAP_LIST)
    parser.add_argument(
        "--status-file",
        type=Path,
        default=REPO_ROOT / "logs" / "gpu_gap_ingest_status.json",
    )
    args = parser.parse_args()

    client = QdrantClient(url=QDRANT_URL, timeout=120, check_compatibility=False)
    already = existing_video_ids(client)
    queue, skipped = build_queue(
        gap_list_path=args.gap_list,
        already_indexed=already,
        video_id=args.video_id,
        limit=args.limit,
        reprocess_indexed=args.reprocess_indexed,
    )
    LOG.info(
        "Collection=%s existing_videos=%d queued_licensed=%d skipped_unlicensed=%d",
        COLLECTION,
        len(already),
        len(queue),
        len(skipped),
    )
    if not args.apply:
        LOG.info("DRY-RUN complete. Pass --apply to execute Qdrant/Postgres ingestion.")
        return 0
    if not queue:
        return 0

    store = FirstPersonContextStore(client, COLLECTION)
    store.ensure_indexes()
    emb_service = EmbeddingService()
    cal = load_calibration()
    cosine_floor = float(cal["cosine_floor"])
    margin_threshold = float(cal["margin_threshold"])
    references = load_references()
    embedder = load_embedder(cache_dir=Path.home() / ".cache" / "speechbrain")

    summary: dict[str, Any] = {
        "started_at": datetime.now(UTC).isoformat(),
        "total_queued": len(queue),
        "processed": 0,
        "succeeded": 0,
        "failed_or_all_rejected": 0,
        "skipped_unlicensed": len(skipped),
        "spans_indexed": 0,
        "spans_ecapa_verified": 0,
        "recent": [],
    }
    args.status_file.parent.mkdir(parents=True, exist_ok=True)
    seen_transcript_hashes: dict[str, str] = {}

    for idx, vid in enumerate(queue, 1):
        url = f"https://www.youtube.com/watch?v={vid}"
        t0 = time.time()
        entry: dict[str, Any] = {"video_id": vid}
        try:
            requested_language = normalize_requested_language(args.language)
            wav_path = ensure_wav(vid)
            audio_dur_ms = wav_duration_ms(wav_path)
            speech_ratio = speech_ratio_from_wav(wav_path)
            if speech_ratio < MIN_SPEECH_RATIO:
                reason = f"no_speech_detected:{speech_ratio:.4f}"
                _persist_rejection_or_raise(
                    _persist_rejection,
                    video_id=vid,
                    canonical_url=url,
                    index=0,
                    reason=reason,
                    matched_span="",
                    coordinates=f"total_audio_ms={audio_dur_ms}",
                )
                raise PreAsrRejection(vid, reason, speech_ratio, audio_dur_ms)
            asr_path = ensure_gpu_asr(
                vid,
                wav_path,
                language=requested_language or None,
                speech_ratio=speech_ratio,
            )
            asr_bytes = asr_path.read_bytes()
            asr_data = json.loads(asr_bytes.decode("utf-8"))
            segs = asr_data.get("segments") or []
            detected_lang = (
                str(asr_data.get("language") or requested_language or "en").strip() or "en"
            )
            if segs:
                thash = _video_transcript_hash(segs)
                dup_vid = seen_transcript_hashes.get(thash)
                if dup_vid == vid:
                    dup_vid = None
                if not dup_vid:
                    dup_vid = find_duplicate_transcript_video(
                        client, thash, vid, collection=COLLECTION
                    )
                if dup_vid:
                    reason = f"duplicate_transcript_of:{dup_vid}"
                    _persist_rejection_or_raise(
                        _persist_rejection,
                        video_id=vid,
                        canonical_url=url,
                        index=0,
                        reason=reason,
                        matched_span="",
                        coordinates=f"transcript_hash={thash};total_audio_ms={audio_dur_ms}",
                    )
                    if args.reprocess_indexed and vid in already:
                        delete_video_points(client, vid, collection=COLLECTION)
                    summary["failed_or_all_rejected"] += 1
                    entry.update(
                        {
                            "status": "rejected",
                            "reason": reason,
                            "duplicate_of": dup_vid,
                            "elapsed_s": round(time.time() - t0, 2),
                        }
                    )
                    LOG.warning("[%d/%d] %s rejected dedupe: %s", idx, len(queue), vid, reason)
                    continue

            if args.split_speaker_turns and segs:
                segs = annotate_speaker_turn_boundaries(
                    segs,
                    wav_path,
                    embedder=embedder,
                    references=references,
                    cosine_floor=cosine_floor,
                )

            if args.reprocess_indexed:
                delete_video_points(client, vid, collection=COLLECTION)

            res = upsert_video(
                store=store,
                embedding_service=emb_service,
                video_id=vid,
                segments=segs,
                source_url=url,
                ingest_namespace="official_channel_gpu_gap_20261209",
                asr_engine=str(asr_data.get("asr_engine") or "mlx_whisper"),
                asr_model_version=str(asr_data.get("asr_model_version") or WHISPER_REPO),
                source_artifact_sha256=hashlib.sha256(asr_bytes).hexdigest(),
                language=detected_lang,
                speech_ratio=speech_ratio,
                audio_duration_ms=audio_dur_ms,
            )
            seen_transcript_hashes[_video_transcript_hash(segs)] = vid
            n_spans, n_verified = certify_video_spans(
                client,
                vid,
                wav_path,
                embedder=embedder,
                references=references,
                cosine_floor=cosine_floor,
                margin_threshold=margin_threshold,
            )
            summary["succeeded"] += 1
            summary["spans_indexed"] += int(res.get("spans_indexed", 0))
            summary["spans_ecapa_verified"] += n_verified
            entry.update(
                {
                    "status": "ok",
                    "language": detected_lang,
                    "parents": res.get("parent_units_indexed", 0),
                    "spans": n_spans,
                    "ecapa_verified": n_verified,
                    "rejected_windows": res.get("rejected_windows", 0),
                    "elapsed_s": round(time.time() - t0, 2),
                }
            )
            LOG.info(
                "[%d/%d] %s DONE: spans=%d ecapa_verified=%d rejected=%d in %.2fs",
                idx,
                len(queue),
                vid,
                n_spans,
                n_verified,
                res.get("rejected_windows", 0),
                entry["elapsed_s"],
            )
        except PreAsrRejection as rejection:
            if args.reprocess_indexed and vid in already:
                delete_video_points(client, vid, collection=COLLECTION)
            summary["failed_or_all_rejected"] += 1
            entry.update(rejection.as_entry(time.time() - t0))
            LOG.warning("[%d/%d] %s rejected pre-ASR: %s", idx, len(queue), vid, rejection.reason)
        except Exception as exc:
            summary["failed_or_all_rejected"] += 1
            entry.update(
                {
                    "status": "error",
                    "error": str(exc)[:300],
                    "elapsed_s": round(time.time() - t0, 2),
                }
            )
            LOG.warning("[%d/%d] %s skipped/failed: %s", idx, len(queue), vid, exc)
        finally:
            summary["processed"] += 1
            summary["updated_at"] = datetime.now(UTC).isoformat()
            summary["recent"] = (summary["recent"] + [entry])[-20:]
            tmp_st = args.status_file.with_suffix(".tmp")
            tmp_st.write_text(json.dumps(summary, indent=2), encoding="utf-8")
            os.replace(tmp_st, args.status_file)

    LOG.info("Batch finished: %s", json.dumps({k: v for k, v in summary.items() if k != "recent"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

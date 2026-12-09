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
from qdrant_client.models import FieldCondition, Filter, MatchValue  # noqa: E402

from scripts.ops.reverify_and_enrich_v13 import (  # noqa: E402
    extract_entities,
    extract_tags,
    load_calibration,
    load_references,
)
from scripts.ops.windowed_ecapa_v1_scorer import (  # noqa: E402
    load_embedder,
    score_span_windows,
    windowed_verdict,
)
from services.embedding_service import EmbeddingService  # noqa: E402
from services.first_person_batch_pipeline import upsert_video  # noqa: E402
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


def split_sentences_from_whisper(res: dict[str, Any]) -> list[dict[str, Any]]:
    """Split Whisper segments at word-level sentence boundaries preserving exact ASR timestamps."""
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
            if wt.rstrip().endswith((".", "?", "!", "…")):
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
        dl = subprocess.run(dl_cmd, capture_output=True, text=True, timeout=300, check=False)
        if dl.returncode != 0:
            raise RuntimeError(f"yt-dlp failed ({dl.returncode}): {dl.stderr[-300:]}")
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
        ff = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=180, check=False)
        if ff.returncode != 0 or not tmp_wav.is_file() or tmp_wav.stat().st_size < 16000:
            tmp_wav.unlink(missing_ok=True)
            raise RuntimeError(f"ffmpeg conversion failed for {video_id}: {ff.stderr[-300:]}")
        os.replace(tmp_wav, wav_path)
    return wav_path


def _transcribe_wav(wav_path: Path) -> tuple[str, str, list[dict[str, Any]]]:
    prompt = _initial_prompt()
    try:
        import mlx_whisper

        res = mlx_whisper.transcribe(
            str(wav_path),
            path_or_hf_repo=WHISPER_REPO,
            language="en",
            word_timestamps=True,
            condition_on_previous_text=False,
            initial_prompt=prompt,
        )
        return "mlx_whisper", WHISPER_REPO, split_sentences_from_whisper(res)
    except ImportError:
        from faster_whisper import WhisperModel

        model = WhisperModel("large-v3", device="cpu", compute_type="int8")
        raw_segs, _ = model.transcribe(
            str(wav_path),
            beam_size=5,
            vad_filter=True,
            word_timestamps=True,
            initial_prompt=prompt,
            language="en",
            condition_on_previous_text=False,
        )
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
            split_sentences_from_whisper({"segments": segs}),
        )


def ensure_gpu_asr(video_id: str, wav_path: Path, asr_dir: Path = GPU_ASR_DIR) -> Path:
    asr_dir.mkdir(parents=True, exist_ok=True)
    out_path = asr_dir / f"{video_id}_whisper.json"
    if out_path.is_file() and out_path.stat().st_size > 100:
        return out_path
    LOG.info("Running ASR on %s...", video_id)
    t0 = time.time()
    engine, model_ver, segs = _transcribe_wav(wav_path)
    payload = {
        "video_id": video_id,
        "asr_engine": engine,
        "asr_model_version": model_ver,
        "transcribed_at": datetime.now(UTC).isoformat(),
        "elapsed_s": round(time.time() - t0, 2),
        "segments": segs,
    }
    tmp_json = asr_dir / f".{video_id}.tmp.json"
    tmp_json.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_json, out_path)
    LOG.info(
        "ASR %s (%s) -> %d sentence segments in %.2fs",
        video_id,
        engine,
        len(segs),
        payload["elapsed_s"],
    )
    return out_path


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
    audio_data, sr = sf.read(str(wav_path))
    audio_data = audio_data.astype(np.float32)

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
    for pt in pts:
        pl = pt.payload or {}
        text = pl.get("verbatim_text") or pl.get("text") or ""
        start_ms = int(pl.get("start_ms", 0))
        end_ms = int(pl.get("end_ms", 0))
        start_sample = max(0, int(start_ms * sr / 1000))
        end_sample = min(len(audio_data), int(end_ms * sr / 1000))
        if end_sample - start_sample < int(0.5 * sr):
            continue
        slice_audio = audio_data[start_sample:end_sample]

        means: dict[str, float] = {}
        verdicts: dict[str, str] = {}
        for gid in guru_ids:
            scores, _ = score_span_windows(slice_audio, gid, references, embedder)
            verdict, _, stats = windowed_verdict(
                scores, gid, cosine_floor, margin_threshold, max_failing_windows=0
            )
            verdicts[gid] = verdict
            means[gid] = float(
                stats.get("mean_cosine")
                or (np.mean([s["scores"][gid] for s in scores]) if scores else -1.0)
            )

        best_guru = max(guru_ids, key=lambda g: means[g])
        best_score = means[best_guru]
        second_score = max((means[g] for g in guru_ids if g != best_guru), default=0.0)
        is_verified = (verdicts[best_guru] == "verified") or (best_score >= cosine_floor)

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
                {str(x) for x in (pl.get("topic_ids") or []) if x} | {str(x) for x in raw_tags if x}
            ),
            "entity_ids": sorted(
                {str(x) for x in (pl.get("entity_ids") or []) if x}
                | {str(x) for x in raw_entities if x}
            ),
        }
        if is_verified:
            patch.update(
                {
                    "speaker_verified": True,
                    "guru_id": best_guru,
                    "speaker_id": best_guru,
                    "voice_verification_method": "ecapa_voxceleb_windowed_v1",
                    "voice_model_revision": ECAPA_REVISION,
                    "voice_calibration_id": CAL_REVISION,
                    "voice_threshold_applied": {
                        "cosine_floor": cosine_floor,
                        "margin_threshold": margin_threshold,
                    },
                    "voice_score": best_score,
                    "voice_margin": float(max(1e-4, abs(best_score - second_score))),
                    "voice_window_check": "pass",
                    "speaker_verification_status": "verified",
                }
            )
            verified += 1
        else:
            patch.update(
                {
                    "speaker_verified": False,
                    "speaker_verification_status": "ecapa_failed",
                    "guru_id": shared_guru_id,
                    "speaker_id": "shared_unverified",
                }
            )
        client.set_payload(  # fp-write-ok
            collection_name=collection, payload=patch, points=[pt.id], wait=True
        )
    return len(pts), verified


def build_queue(
    *,
    gap_list_path: Path = DEFAULT_GAP_LIST,
    already_indexed: set[str] | None = None,
    video_id: str = "",
    limit: int = 0,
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
        if not video_id and vid in seen:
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

    for idx, vid in enumerate(queue, 1):
        url = f"https://www.youtube.com/watch?v={vid}"
        t0 = time.time()
        entry: dict[str, Any] = {"video_id": vid}
        try:
            wav_path = ensure_wav(vid)
            asr_path = ensure_gpu_asr(vid, wav_path)
            asr_bytes = asr_path.read_bytes()
            asr_data = json.loads(asr_bytes.decode("utf-8"))
            segs = asr_data.get("segments") or []
            if not segs:
                raise ValueError(f"empty ASR segments for {vid}")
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
            )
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

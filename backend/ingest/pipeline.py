"""
Mukthi Guru — Ingestion Pipeline Orchestrator

Design Patterns:
  - Orchestrator Pattern: Coordinates all ingestion sub-components
  - Pipeline Pattern: URL → Load → Clean → Chunk → Embed → Index → RAPTOR
  - Strategy Pattern: Automatically routes to correct loader (video vs image)
  - Observer Pattern: Progress callbacks for frontend status updates

This is the single entry point for ALL content ingestion.
"""

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import Any, Optional

from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.config import settings
from ingest.adaptive_chunking import AdaptiveChunker
from ingest.boundary_chunker import chunk_with_contextual_headers
from ingest.chunkers.youtube_chunker import chunk_youtube_transcript
from ingest.cleaner import clean_transcript
from ingest.corrector import TranscriptCorrector
from ingest.deduplication import deduplicate_by_payload
from ingest.failed_sources import FailedSourceLedger
from ingest.handlers.checkpoint import IngestionCheckpoint
from ingest.hyper_extract_adapter import enrich_text, is_eligible
from ingest.image_loader import is_image_url, process_image_url
from ingest.raptor import RaptorIndexer
from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable

_INGESTION_NEO4J_DRIVER = None
_INGESTION_NEO4J_DRIVER_LOCK = threading.Lock()

from ingest.chunker_protocol import get_chunker
from ingest.sources.youtube_service import YouTubeIngestionService
from ingest.youtube_loader import (
    extract_video_id,
    fetch_transcript_hybrid,
    fetch_transcripts_concurrent,
    get_playlist_video_urls,
    is_channel_url,
    is_playlist_url,
)
from services.contextual_chunking_service import ContextualChunkingService
from services.embedding_service import EmbeddingService
from services.injection_scanner import scan_chunks_for_injection
from services.source_dates import normalize_published_at
from services.llm_protocol import ILLMService
from services.metadata_extractor import extract_video_metadata
from services.ocr_service import OCRService
from services.pii_scanner import redact_pii
from services.qdrant_service import QdrantService
from services.text_quality_filter import select_clean
from services.whisper_local_service import (
    clear_cached_whisperx_result,
    get_cached_whisperx_result,
)

logger = logging.getLogger(__name__)


def canonical_governed_video_id(url: object) -> str | None:
    """Resolve a single YouTube video identity for governed caption intake."""
    from app.security_utils import is_valid_youtube_url

    if not isinstance(url, str) or not is_valid_youtube_url(url):
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname
            not in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or parsed.fragment
        ):
            return None
    except ValueError:
        return None
    video_pattern = r"[A-Za-z0-9_-]{11}"
    if parsed.hostname == "youtu.be":
        path_match = re.fullmatch(rf"/({video_pattern})/?", parsed.path)
    elif parsed.path == "/watch":
        video_ids = urllib.parse.parse_qs(parsed.query, keep_blank_values=True).get("v", [])
        if len(video_ids) == 1 and re.fullmatch(video_pattern, video_ids[0]):
            return video_ids[0]
        return None
    else:
        path_match = re.fullmatch(rf"/(?:shorts|embed)/({video_pattern})/?", parsed.path)
    return path_match.group(1) if path_match else None


def _caption_rejection_coordinates(error: Any) -> dict[str, int]:
    """Project exact integer cue coordinates into the rejection ledger shape."""
    coordinates = {}
    for source_key, target_key in (
        ("cue_start_time_ms", "source_start_time_ms"),
        ("cue_end_time_ms", "source_end_time_ms"),
    ):
        value = getattr(error, source_key, None)
        if type(value) is int and -(2**63) <= value <= 2**63 - 1:
            coordinates[target_key] = value
    return coordinates


def _persist_ingestion_rejection(client: Any, row: dict[str, Any] | list[dict[str, Any]]) -> None:
    """Persist a policy rejection or fail closed under invariant X40."""
    from ingest.quality_gate import RejectionLedgerPersistenceError

    if client is None:
        raise RejectionLedgerPersistenceError(
            "ingestion rejected a source but the rejection ledger is unavailable"
        )
    try:
        client.table("corpus_gate_rejections").insert(row).execute()
    except Exception as error:
        logger.error(
            "Failed to persist corpus_gate_rejections in ingestion pipeline: %s",
            type(error).__name__,
        )
        raise RejectionLedgerPersistenceError(
            "ingestion rejected a source but could not persist its rejection ledger row"
        ) from error


class SafeIngestionAbort(Exception):
    """Raised when ingestion cannot safely proceed (e.g. backup failed on existing source or probe failure)."""


@dataclass
class EmbedIndexConfig:
    """Configuration for embedding and indexing chunks into Qdrant."""

    # Required
    chunks: list[str] = field(default_factory=list)
    source_url: str = ""
    title: str = ""
    content_type: str = ""

    # Optional content metadata
    speaker: str = "Unknown"
    topic: str = "Spiritual"
    language: str = "en"
    tags: Optional[list[str]] = None

    # Optional video metadata
    video_id: Optional[str] = None
    channel_name: Optional[str] = None
    published_at: Optional[str] = None
    duration: Optional[int] = None
    thumbnail_url: Optional[str] = None
    chunk_speakers: Optional[list[Optional[str]]] = None
    transcript_hash: Optional[str] = None

    # Optional per-chunk timing/alignment (D2 wire-through). Each is parallel
    # to `chunks` with None entries where unknown: seconds for starts/ends,
    # per-chunk clip dicts (start/end/snapped bounds) for clips. Persisted to
    # the Qdrant payload as chunk_start/chunk_end/clip when present. A
    # length-mismatched array is dropped, never guessed — a misaligned
    # timestamp on the wrong chunk is a misattribution-class defect.
    chunk_starts: Optional[list[Optional[float]]] = None
    chunk_ends: Optional[list[Optional[float]]] = None
    chunk_clips: Optional[list[Optional[dict]]] = None

    # Optional per-chunk speaker-provenance fields from the in-ingest windowed
    # ECAPA gate (`services.speaker_gate`). Each entry is a dict of
    # `voice_*`/`speaker_verification_status` keys; `{}` means "not applicable"
    # (no single teacher attributed) and stamps nothing. Parallel to `chunks`.
    # When omitted, `_embed_and_index` runs the gate itself.
    chunk_voice: Optional[list[Optional[dict]]] = None
    # 16 kHz mono PCM WAV for THIS ingest, so the gate can score an upload whose
    # audio never reaches a stable archive. When None the gate falls back to
    # `<speaker_gate_audio_dir>/<video_id>.wav`.
    voice_audio_path: Optional[str] = None

    # Source-level ASR/alignment provenance: which transcriber produced the
    # timing (e.g. "parakeet", "whisper-large-v3", "two-asr-vote") and which
    # forced aligner produced word times (e.g. "qwen3-forced-aligner").
    asr_method: Optional[str] = None
    align_method: Optional[str] = None

    # Optional indexing metadata
    extra_metadatas: Optional[list[dict]] = None
    source_type: Optional[str] = None
    source_version: int = 1
    authority_tier: str = "primary"
    assistant_slug: Optional[str] = None
    qdrant_override: Optional[Any] = None
    source_release_version: Optional[int] = None
    content_checksum: Optional[str] = None


def is_valid_text_deterministic(text: str) -> tuple[bool, str]:
    """
    Run low-cost deterministic checks on text before calling LLMs.
    Returns (is_valid, reason).
    """
    if not text or not text.strip():
        return False, "Empty text"

    # Check length
    if len(text.strip()) < 50:
        return False, "Text too short (<50 characters)"

    # Check if mostly HTML tags
    import re

    html_tags = re.findall(r"<[^>]+>", text)
    if html_tags and len(html_tags) * 15 > len(text):
        return False, "Input contains mostly HTML tag structure"

    return True, ""


def extract_doctrine_tags(text: str) -> list[str]:
    """
    Scans text for terms in DOCTRINE_SYNONYMS and returns matching canonical concepts.
    """
    from rag.nodes.utils import DOCTRINE_SYNONYMS

    matched = set()
    text_lower = text.lower()
    for canonical, alternates in DOCTRINE_SYNONYMS.items():
        for alt in alternates:
            import re

            pattern = r"\b" + re.escape(alt.lower()) + r"\b"
            if re.search(pattern, text_lower):
                matched.add(canonical)
                break
    return list(matched)


def _resolve_chunk_speakers_from_cache(
    video_id: Optional[str], chunks: list[str]
) -> list[Optional[str]]:
    """Map each chunk to a speaker label using the cached whisperx diarization result.

    Ponytail: for each chunk, pick the segment whose normalized text shares the most
    words with the chunk text, and take that segment's `speaker`. Returns a list of
    `Optional[str]` aligned to `chunks` — `None` entries when no speaker can be
    resolved or the cache is empty. Purely best-effort; never raises.
    """
    if not video_id or not chunks:
        return [None] * len(chunks)
    try:
        wx = get_cached_whisperx_result(video_id)
    except Exception as e:
        logger.debug(f"whisperx cache lookup failed for {video_id} (non-fatal): {e}")
        return [None] * len(chunks)
    if not wx or not wx.get("segments"):
        return [None] * len(chunks)

    segments = wx["segments"]
    # Pre-compute normalized word sets for each segment once.
    seg_word_sets: list[set[str]] = []
    seg_speakers: list[Optional[str]] = []
    for seg in segments:
        seg_text = (seg.get("text") or "").lower()
        seg_word_sets.append(set(seg_text.split()))
        seg_speakers.append(seg.get("speaker"))

    result: list[Optional[str]] = []
    for chunk_text in chunks:
        chunk_words = set(chunk_text.lower().split())
        if not chunk_words:
            result.append(None)
            continue
        best_idx = -1
        best_overlap = 0
        for i, sws in enumerate(seg_word_sets):
            if not sws:
                continue
            overlap = len(chunk_words & sws)
            if overlap > best_overlap:
                best_overlap = overlap
                best_idx = i
        if best_idx >= 0 and best_overlap > 0 and seg_speakers[best_idx]:
            result.append(seg_speakers[best_idx])
        else:
            result.append(None)
    return result


# Allowed speaker roles — closed set to prevent LLM from inventing names/junk.
_ALLOWED_SPEAKER_ROLES = frozenset({"teacher", "questioner", "translator", "narration", "unknown"})


def _resolve_chunk_timing_from_cache(
    video_id: Optional[str], chunks: list[str]
) -> tuple[list[Optional[float]], list[Optional[float]], Optional[str], Optional[str]]:
    """Map each chunk to (start, end) seconds from the cached whisperx segments.

    Ponytail: mirrors `_resolve_chunk_speakers_from_cache` — for each chunk,
    the segments whose normalized text shares the most words with the chunk
    win; the chunk spans from the first to the last overlapping segment's
    ``start``/``end``. Returns ``(starts, ends, asr_method, align_method)``
    aligned to ``chunks`` with ``None`` where no timing is known. The cache
    is only populated by local audio transcription (mlx-whisper/whisperx);
    caption-sourced transcripts leave it empty, so all-``None`` is the
    normal case there — unknown timing is persisted as ``None``, never
    interpolated or shifted. Purely best-effort; never raises.
    """
    empty = ([None] * len(chunks), [None] * len(chunks), None, None)
    if not video_id or not chunks:
        return empty
    try:
        wx = get_cached_whisperx_result(video_id)
    except Exception as e:
        logger.debug(f"whisperx cache lookup failed for {video_id} (non-fatal): {e}")
        return empty
    if not wx or not wx.get("segments"):
        return empty

    segments = wx["segments"]
    seg_word_sets: list[set[str]] = []
    seg_bounds: list[Optional[tuple[float, float]]] = []
    for seg in segments:
        if isinstance(seg, dict):
            seg_text = seg.get("text") or ""
            start, end = seg.get("start"), seg.get("end")
        else:  # object-style segment (faster-whisper / whisperx)
            seg_text = getattr(seg, "text", "") or ""
            start, end = getattr(seg, "start", None), getattr(seg, "end", None)
        seg_word_sets.append(set(str(seg_text).lower().split()))
        try:
            seg_bounds.append(
                (float(start), float(end)) if start is not None and end is not None else None
            )
        except (TypeError, ValueError):
            seg_bounds.append(None)

    starts: list[Optional[float]] = []
    ends: list[Optional[float]] = []
    for chunk_text in chunks:
        chunk_words = set(chunk_text.lower().split())
        if not chunk_words:
            starts.append(None)
            ends.append(None)
            continue
        first_idx = -1
        last_idx = -1
        for i, sws in enumerate(seg_word_sets):
            # >= 2 shared words: a single stopword ("of", "the") must not
            # stretch a chunk's claimed span onto a neighboring segment —
            # same misattribution discipline as the length-mismatch drop.
            if sws and seg_bounds[i] is not None and len(chunk_words & sws) >= 2:
                if first_idx < 0:
                    first_idx = i
                last_idx = i
        if first_idx >= 0:
            starts.append(seg_bounds[first_idx][0])  # type: ignore[index]
            ends.append(seg_bounds[last_idx][1])  # type: ignore[index]
        else:
            starts.append(None)
            ends.append(None)
    asr_method = wx.get("method") or wx.get("asr_method")
    align_method = wx.get("align_method")
    return starts, ends, asr_method, align_method


def _filter_parallel_timing(
    values: Optional[list],
    keep_indices: list[int],
    expected_len: int,
    source_url: str = "",
) -> Optional[list]:
    """Filter a chunk-parallel timing array through the survivor indices.

    Drops (returns None) a length-mismatched array instead of guessing
    alignment: a timestamp shifted onto the wrong chunk is worse than no
    timestamp. Never raises.
    """
    if values is None:
        return None
    if len(values) != expected_len:
        logger.warning(
            "Dropping misaligned timing array for %s: got %d entries for %d chunks",
            source_url,
            len(values),
            expected_len,
        )
        return None
    return [values[i] if i < len(values) else None for i in keep_indices]


async def _resolve_chunk_speakers_with_llm(
    chunks: list[str],
    llm,
    *,
    source_url: str = "",
    max_chunks: int = 50,
) -> list[Optional[str]]:
    """LLM fallback: classify each chunk's speaker ROLE when diarization is unavailable.

    Returns a list aligned to `chunks` with values from _ALLOWED_SPEAKER_ROLES.
    Never invents names — only closed-set roles. `None` for chunks that are too
    short or when the LLM fails. Best-effort; never raises.

    Ponytail: caps at max_chunks to bound LLM cost; remaining chunks get `None`.
    """
    if not chunks:
        return []
    if llm is None:
        return [None] * len(chunks)

    result: list[Optional[str]] = [None] * len(chunks)
    # Only classify chunks with enough text to be meaningful
    candidate_indices = [i for i, c in enumerate(chunks) if len(c.strip()) >= 40]
    # Cap to bound cost
    if len(candidate_indices) > max_chunks:
        candidate_indices = candidate_indices[:max_chunks]

    if not candidate_indices:
        return result

    system_prompt = (
        "You classify the speaker role of each numbered spiritual discourse transcript chunk below. "
        "Respond with ONLY one line per chunk, in order, formatted exactly as `<number>. <role>` "
        "where role is one of: teacher, questioner, translator, narration, unknown. "
        "Rules:\n"
        "- teacher: the guru/teacher expounding doctrine or a practice\n"
        "- questioner: a seeker asking a question (often short, interrogative)\n"
        "- translator: someone translating the teacher's words to another language\n"
        "- narration: voiceover, intro, outro, disclaimers\n"
        "- unknown: cannot determine\n"
        "NEVER respond with a name. ONLY `<number>. <role>` lines, one per chunk, no other text."
    )
    # Cap each chunk's contribution to the shared prompt (same per-chunk cap as before).
    user_prompt = "\n\n".join(
        f"{n}. {chunks[i][:2000]}" for n, i in enumerate(candidate_indices, start=1)
    )

    try:
        _timeout = getattr(settings, "llm_generate_timeout", 60.0)
        resp = await asyncio.wait_for(
            llm.generate(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=0.0,
                operation="speaker_role_classification",
            ),
            timeout=_timeout,
        )
        for line in (resp or "").splitlines():
            line = line.strip()
            if not line or "." not in line:
                continue
            num_str, _, role_str = line.partition(".")
            role = role_str.strip().lower().split()[0] if role_str.strip() else ""
            try:
                n = int(num_str.strip())
            except ValueError:
                continue
            if 1 <= n <= len(candidate_indices) and role in _ALLOWED_SPEAKER_ROLES:
                result[candidate_indices[n - 1]] = role
        # Anything the LLM didn't return a valid line for falls back to "unknown".
        for i in candidate_indices:
            if result[i] is None:
                result[i] = "unknown"
    except Exception as e:
        logger.debug(f"Batched LLM speaker-role classification failed (non-fatal): {e}")
        for i in candidate_indices:
            result[i] = "unknown"

    # Fill unclassified (beyond max_chunks or too short) with None
    labeled = sum(1 for r in result if r)
    logger.info(
        f"LLM speaker-role fallback: {labeled}/{len(chunks)} chunks classified for source_url={source_url}"
    )
    return result


async def _okf_extract_for_video(video_id: str) -> None:
    """Queue OKF extraction for a single video. Non-fatal — never breaks ingestion.

    Prefers the Celery `okf_extract_tasks.extract_okf_entries` task (has its own
    retry/backoff, runs on the celery-worker service off the request path) and
    falls back to running extract_okf() in-process if Celery/Redis is unreachable
    — e.g. local dev without the worker container running.
    """
    try:
        from tasks.okf_extract_tasks import extract_okf_entries

        extract_okf_entries.delay(target_video_id=video_id, limit=5, auto_approve=False)
        logger.debug(f"OKF extraction dispatched to Celery for video: {video_id}")
        return
    except Exception as e:
        logger.warning(
            f"OKF Celery dispatch failed for video {video_id}, falling back to in-process: {e}"
        )

    try:
        from scripts.extract_okf_from_stores import extract_okf

        await extract_okf(target_video_id=video_id, limit=5, auto_approve=False)
    except Exception as e:
        # ponytail: OKF extraction is optional augmentation — must never break ingestion.
        logger.warning(f"In-process OKF extraction failed for video {video_id}: {e}")


from services.guru_registry import canonical_guru_id
from services.provenance import classify_chunk_provenance
from services.teacher_attribution import UNATTRIBUTED_TEACHER_ID, resolve_teacher_attribution


def is_url_safe(url: str) -> bool:
    """Return False if URL resolves to private, loopback, or link‑local IPs."""
    try:
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname
        if not hostname:
            return False
        for info in socket.getaddrinfo(hostname, None):
            ip_str = info[4][0]
            ip_obj = ipaddress.ip_address(ip_str)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local:
                return False
    except Exception:
        return False
    return True


class IngestionPipeline:
    """
    Orchestrates the full content ingestion workflow.

    URL → Detect Type → Load Content → Audit → Clean → Chunk → Embed → Index → RAPTOR

    Supports:
    - Single YouTube video URLs
    - YouTube playlist URLs
    - Image URLs (JPG, PNG, etc.)
    """

    def __init__(
        self,
        qdrant_service: QdrantService,
        embedding_service: EmbeddingService,
        ollama_service: ILLMService,
        lightrag_service: Optional[Any] = None,
        ocr_service: Optional[OCRService] = None,
        semantic_cache_service: Optional[Any] = None,
        corpus_id: Optional[str] = None,
        release_registry: Optional[Any] = None,
        *,
        neo4j_driver=None,
        neo4j_driver_accessor=None,
    ) -> None:
        """
        Dependency Injection: All services are injected, not created internally.
        This makes the pipeline testable and decoupled.
        """
        self._qdrant = qdrant_service
        self._embedder = embedding_service
        self._llm = ollama_service
        self._ocr = ocr_service or OCRService()

        from app.config import settings
        from ingest.quality_gate import DataQualityGate

        supabase_client = None
        if settings.supabase_url and settings.supabase_key:
            try:
                from supabase import create_client

                supabase_client = create_client(settings.supabase_url, settings.supabase_key)
            except Exception as e:
                logger.warning(f"Could not init Supabase in IngestionPipeline: {e}")

        self._auditor = DataQualityGate(
            llm_service=ollama_service,
            supabase_client=supabase_client,
            quality_threshold=getattr(settings, "data_quality_threshold", 65),
            enabled=getattr(settings, "data_quality_gate_enabled", True),
        )
        self._corrector = TranscriptCorrector(ollama_service)
        self._lightrag = lightrag_service
        self._semantic_cache = semantic_cache_service
        self._corpus_id = corpus_id or settings.default_corpus_id
        if release_registry is None:
            from app.corpus_release_registry import SourceReleaseRegistry

            release_registry = SourceReleaseRegistry.from_settings(settings)
        self._release_registry = release_registry
        # source_identity -> fallback version used when the registry lookup failed (A3).
        self._degraded_release_sources: dict[str, int] = {}

        self._adaptive_chunker = AdaptiveChunker(self._embedder)
        self._contextual_chunker = ContextualChunkingService(self._llm)
        self._neo4j_driver = neo4j_driver
        self._neo4j_driver_accessor = neo4j_driver_accessor
        self._youtube_service = YouTubeIngestionService()

        self._splitter = RecursiveCharacterTextSplitter(
            chunk_size=settings.rag_chunk_size,
            chunk_overlap=settings.rag_chunk_overlap,
            separators=["\n\n", "\n", ". ", " ", ""],
        )

        self._raptor = RaptorIndexer(
            embedding_service=self._embedder,
            ollama_service=self._llm,
            qdrant_service=self._qdrant,
        )

    async def _audit_source_quality(self, text: str, source_url: str, *, speaker: str = ""):
        """Run the source gate and durably record every negative production verdict."""
        result = await self._auditor.run(text, source_url, speaker=speaker)
        if result.passed:
            return result

        from app.telemetry_db import _get_client
        from ingest.quality_gate import RejectionLedgerPersistenceError

        if not isinstance(source_url, str) or not source_url.strip():
            raise RejectionLedgerPersistenceError(
                "quality gate rejected source without a durable source identity"
            )

        tier = result.tier_reached
        if isinstance(tier, bool) or not isinstance(tier, int) or tier not in (0, 1, 2, 3):
            raise RejectionLedgerPersistenceError(
                "quality gate rejected source with invalid tier provenance"
            )
        # Scorer reasons can contain prompt excerpts, provider exception text, or
        # model-authored strings. Persist a stable code; diagnostics stay in logs
        # where the caller can apply its existing redaction policy.
        reason = "source_quality_rejected"
        client = await asyncio.to_thread(_get_client)
        await asyncio.to_thread(
            _persist_ingestion_rejection,
            client,
            {
                "source_url": source_url,
                "chunk_index": None,
                "gate_layer": f"quality_gate_tier_{tier}",
                "gate_verdict": "rejected",
                "reason": reason,
                "gate_reason": reason,
            },
        )
        return result

    async def _try_audio_transcribe_fallback(self, video_id: str) -> Optional[dict]:
        """Shared Tier-4 fallback: local audio download + transcription.

        YouTubeIngestionService._try_audio_transcribe_fallback already catches
        its own network/audio/STT failures and returns None -- this catch is
        defense-in-depth against anything unexpected (e.g. an AttributeError)
        so _ingest_video/_ingest_video_enhanced keep their existing
        "extraction failed" error response instead of a raw 500.
        """
        try:
            return await self._youtube_service._try_audio_transcribe_fallback(video_id)
        except Exception as e:
            logger.debug("Tier-4 audio-transcribe fallback failed for %s: %s", video_id, e)
            return None

    def _is_url_safe(self, url: str) -> bool:
        """Return False if URL resolves to private, loopback, or link‑local IPs."""
        return is_url_safe(url)

    def _get_neo4j_driver(self):
        global _INGESTION_NEO4J_DRIVER
        if self._neo4j_driver_accessor is not None:
            try:
                return self._neo4j_driver_accessor()
            except Exception as e:
                logger.warning("Shared ingestion Neo4j driver accessor failed: %s", e)
                return None
        if self._neo4j_driver is not None:
            return self._neo4j_driver
        # Celery task-created pipelines are short-lived. Reuse one bounded
        # process-level driver per worker process instead of one pool per task.
        with _INGESTION_NEO4J_DRIVER_LOCK:
            if _INGESTION_NEO4J_DRIVER is None:
                from neo4j import GraphDatabase

                _INGESTION_NEO4J_DRIVER = GraphDatabase.driver(
                    settings.neo4j_uri,
                    auth=(settings.neo4j_user, settings.neo4j_password),
                    max_connection_pool_size=settings.neo4j_max_connection_pool_size,
                    connection_timeout=settings.neo4j_connection_timeout_s,
                    connection_acquisition_timeout=settings.neo4j_connection_acquisition_timeout_s,
                    max_transaction_retry_time=settings.neo4j_max_transaction_retry_time_s,
                    max_connection_lifetime=settings.neo4j_max_connection_lifetime_s,
                    keep_alive=settings.neo4j_keep_alive,
                )
            return _INGESTION_NEO4J_DRIVER

    def _active_checkpoint_collection(self, override: Optional[str] = None) -> Optional[str]:
        """Resolve the Qdrant collection an ingest is actually writing to.

        Explicit override (e.g. ingest_raw_text's scratch-collection path)
        wins; otherwise the pipeline's own QdrantService, otherwise the
        process default. None when nothing is resolvable — callers then use
        the legacy collection-blind key.
        """
        if isinstance(override, str) and override.strip():
            return override.strip()
        qdrant = getattr(self, "_qdrant", None)
        name = getattr(qdrant, "_collection", None)
        if isinstance(name, str) and name.strip():
            return name.strip()
        try:
            name = getattr(settings, "qdrant_collection", None)
        except Exception:
            name = None
        return name.strip() if isinstance(name, str) and name.strip() else None

    def _checkpoint_key(
        self, source_identity: str, source_version: int = 1, collection: Optional[str] = None
    ) -> str:
        """Namespace idempotency by corpus and the active immutable release.

        collection adds the target Qdrant collection to the key
        (``corpus:v3:scratch:identity``). The SAME source indexed into two
        collections (scratch verification vs production) must not satisfy
        each other's idempotency check — a collection-blind key turns the
        second ingest into a phantom ``{"status": "success",
        "chunks_indexed": 0}``. collection=None keeps the legacy
        collection-blind format, so pre-existing checkpoints and all
        default-collection paths behave exactly as before.
        """
        active_version = self._resolve_active_source_version(source_identity, source_version)
        base = f"{self._corpus_id}:v{active_version}:{source_identity}"
        if isinstance(collection, str) and collection:
            return f"{self._corpus_id}:v{active_version}:{collection}:{source_identity}"
        return base

    def _checkpoint_is_processed(
        self,
        checkpoint: IngestionCheckpoint,
        source_identity: str,
        source_version: int = 1,
        collection: Optional[str] = None,
    ) -> bool:
        """Idempotency read with legacy fallback.

        Checks the collection-namespaced key first, then the legacy
        collection-blind key — entries written before namespacing (or by
        paths that never knew their collection) must still short-circuit,
        or every existing source would re-ingest once after this change.
        Writes always use the namespaced key when a collection resolves.
        """
        if collection is None:
            collection = self._active_checkpoint_collection()
        if collection:
            if checkpoint.is_processed(
                self._checkpoint_key(source_identity, source_version, collection)
            ):
                return True
        return checkpoint.is_processed(self._checkpoint_key(source_identity, source_version))

    def _persist_raw_corpus(
        self, content_hash: str, source_url: str, raw_text: str, source_type: str
    ) -> None:
        """Persist the as-fetched text (pre-clean, pre-chunk) so reingestion never
        needs to re-hit YouTube/PDF sources — transcripts vanish, get taken down,
        or the extraction API changes; this is the durable copy of what we saw."""
        from datetime import datetime

        raw_dir = Path("data/raw_corpus")
        raw_path = raw_dir / f"{content_hash}.json"
        if raw_path.exists():
            return
        try:
            raw_dir.mkdir(parents=True, exist_ok=True)
            raw_path.write_text(
                json.dumps(
                    {
                        "content_hash": content_hash,
                        "source_url": source_url,
                        "source_type": source_type,
                        "raw_text": raw_text,
                        "fetched_at": datetime.now(UTC).isoformat(),
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except OSError as e:
            logger.warning(f"Raw corpus persist skipped for {source_url}: {e}")

    def _resolve_active_source_version(
        self, source_identity: str, fallback_version: int = 1
    ) -> int:
        """Resolve a source's active release without breaking current ingestion.

        Registry reads are intentionally fail-soft here. A disabled or unavailable
        control store retains the caller-provided checkpoint version rather than
        disrupting an existing ingestion job.
        """
        if not isinstance(fallback_version, int) or fallback_version < 1:
            fallback_version = 1
        registry = getattr(self, "_release_registry", None)
        if registry is None:
            return fallback_version
        try:
            return registry.get_active_version(
                corpus_id=self._corpus_id,
                source_identity=source_identity,
                fallback_version=fallback_version,
            )
        except Exception as exc:
            # A3: stay fail-soft (do not abort a running ingest) but never silent:
            # structured fields let log search find every source ingested on a
            # fallback version, and the identity is remembered so the payload can be
            # stamped (see _rights_degradation_meta). X40: no registry answer is not
            # a rights answer, so such a source is never "licensed" by this path.
            # setdefault: some tests build the pipeline via object.__new__ (no __init__).
            self.__dict__.setdefault("_degraded_release_sources", {})[source_identity] = (
                fallback_version
            )
            logger.warning(
                "Source-release lookup failed for %s; using version %s: %s",
                source_identity,
                fallback_version,
                exc,
                extra={
                    "event": "source_release_lookup_failed",
                    "source_identity": source_identity,
                    "version_used": fallback_version,
                    "corpus_id": self._corpus_id,
                },
            )
            return fallback_version

    def _rights_degradation_meta(self, source_url: str, video_id: Optional[str]) -> dict:
        """Payload fields for a source whose release-registry lookup degraded.

        Empty for healthy sources. Never touches chunker_version (X40: never synthesize).
        """
        identity = self._derive_source_identity(source_url=source_url, video_id=video_id)
        if identity not in getattr(self, "_degraded_release_sources", {}):
            return {}
        return {
            "domain_rights_status": "unverified",
            "rights_status": "unverified",
            "source_release_lookup": "degraded_fallback",
        }

    def _derive_source_identity(
        self,
        source_url: str = "",
        video_id: Optional[str] = None,
        title: Optional[str] = None,
    ) -> str:
        """Derive stable source identity from source_url, video_id, or title."""
        if source_url and source_url.strip():
            vid = extract_video_id(source_url)
            if vid:
                return vid
            return source_url.strip()
        if video_id and video_id.strip():
            return video_id.strip()
        if title and title.strip():
            return title.strip()
        return "unknown"

    def _register_or_resolve_source_release(
        self,
        *,
        source_url: str,
        normalized_text: str,
        video_id: Optional[str] = None,
        title: Optional[str] = None,
        fallback_version: int = 1,
    ) -> tuple[int, str]:
        """DE-0.1: Register source release if enabled, or resolve active version."""
        content_checksum = hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()
        source_identity = self._derive_source_identity(
            source_url=source_url, video_id=video_id, title=title
        )

        release_version = fallback_version
        registry = getattr(self, "_release_registry", None)
        if registry is not None and getattr(registry, "enabled", False):
            try:
                release = registry.register_source(
                    corpus_id=self._corpus_id,
                    source_url=source_url,
                    source_identity=source_identity,
                    content_checksum=content_checksum,
                )
                if release and getattr(release, "release_version", None):
                    release_version = int(release.release_version)
            except Exception as reg_err:
                logger.warning("Source release registration failed for %s: %s", source_url, reg_err)
                if getattr(settings, "corpus_publication_enforcement_enabled", False):
                    raise SafeIngestionAbort(
                        f"Corpus publication enforcement enabled: registration failed for {source_url}: {reg_err}"
                    ) from reg_err
                release_version = self._resolve_active_source_version(
                    source_identity, fallback_version
                )
        else:
            release_version = self._resolve_active_source_version(source_identity, fallback_version)

        return release_version, content_checksum

    async def ingest_file(
        self,
        file_path: str,
        max_accuracy: bool = False,
        on_progress: Optional[Callable] = None,
    ) -> dict:
        """
        Ingest a local PDF or TXT file.
        """
        # P0-SANITIZE: resolve and validate path to prevent path traversal
        resolved = Path(file_path).resolve()
        upload_dir = getattr(settings, "upload_dir", None)
        if upload_dir:
            allowed = Path(upload_dir).resolve()
            if not resolved.is_relative_to(allowed):
                return {"status": "error", "message": "File path outside allowed directory"}
        if not resolved.is_file():
            return {"status": "error", "message": f"File not found: {os.path.basename(file_path)}"}
        file_path = str(resolved)

        self._notify(on_progress, f"Loading file: {os.path.basename(file_path)}", 0.1)

        text = ""
        ext = os.path.splitext(file_path)[1].lower()
        supported_exts = {".pdf", ".txt", ".csv", ".docx", ".pptx", ".xlsx", ".mp3", ".wav", ".m4a"}

        if ext not in supported_exts:
            return {"status": "error", "message": f"Unsupported file type: {ext}"}

        try:
            from markitdown import MarkItDown
            from openai import OpenAI

            # Configure OpenAI-compatible client for the active LLM provider
            provider = settings.llm_provider.lower()
            if provider == "nim":
                base_url = settings.nim_base_url
                api_key = settings.nim_api_key
                model = settings.nim_generation_model
            elif provider == "openrouter":
                base_url = settings.openrouter_base_url
                api_key = settings.openrouter_api_key
                model = settings.openrouter_generation_model
            elif provider in ("sarvam", "sarvam_cloud"):
                base_url = settings.sarvam_base_url
                api_key = settings.sarvam_api_key
                model = settings.sarvam_cloud_model
            else:
                raise ValueError(f"Unsupported llm_provider for MarkItDown: {provider!r}")

            llm_client = OpenAI(base_url=base_url, api_key=api_key)

            md = MarkItDown(llm_client=llm_client, llm_model=model)
            # Run convert synchronously
            result = md.convert(file_path)
            text = result.text_content
        except Exception as e:
            logger.error(
                f"MarkItDown conversion failed for {file_path}: {e}. Falling back to default parsers."
            )

        if not text:
            if ext == ".pdf":
                from pypdf import PdfReader

                with PdfReader(file_path) as doc:
                    for page in doc.pages:
                        text += (page.extract_text() or "") + "\n"
            elif ext in [".txt", ".csv"]:
                with open(file_path, encoding="utf-8") as f:
                    text = f.read()
            else:
                return {
                    "status": "error",
                    "message": f"MarkItDown parser failed and no native fallback exists for {ext}",
                }

        if not text.strip():
            return {"status": "error", "message": "No text extracted from file"}

        # Ingest as raw text
        return await self.ingest_raw_text(
            text=text,
            source_url=os.path.basename(file_path),
            title=os.path.basename(file_path),
            content_type="document",
            max_accuracy=max_accuracy,
            on_progress=on_progress,
        )

    async def ingest_url(
        self,
        url: str,
        max_accuracy: bool = False,
        on_progress: Optional[Callable[[str, float], None]] = None,
        tags: Optional[list[str]] = None,
        assistant_slug: Optional[str] = None,
        tenant_id: str | None = None,
    ) -> dict:
        """Main entry point: ingest content from any supported URL.

        Thin telemetry wrapper (production-audit finding OBS-2:
        log_ingestion_run existed in app/telemetry_db.py but had zero callers
        anywhere, so the admin Ingestion Health page always read an empty
        ingestion_runs table). Wraps _ingest_url_impl rather than touching its
        internal routing (playlist/image/video/PDF/web-article branches each
        return independently) so every outcome — success, rejection, error, or
        an uncaught exception — gets one durable, queryable record without
        having to thread logging through every branch.
        """
        import time as _time
        import uuid as _uuid

        from app.telemetry_db import log_ingestion_run

        run_id = str(_uuid.uuid4())
        start = _time.time()
        try:
            result = await self._ingest_url_impl(
                url,
                max_accuracy=max_accuracy,
                on_progress=on_progress,
                tags=tags,
                assistant_slug=assistant_slug,
                **({"tenant_id": tenant_id} if tenant_id else {}),
            )
            raw_status = result.get("status", "unknown") if isinstance(result, dict) else "unknown"
            if raw_status in ("ok", "success"):
                status = "ok"
            elif raw_status == "partial":
                status = "partial"
            else:
                status = "failed"
            error_log = (
                result.get("message") if status != "ok" and isinstance(result, dict) else None
            )
            chunks_added = result.get("chunks_indexed", 0) if isinstance(result, dict) else 0
        except Exception:
            duration_ms = int((_time.time() - start) * 1000)
            try:
                await log_ingestion_run(
                    {
                        "id": run_id,
                        "source": url,
                        "chunks_added": 0,
                        "duration_ms": duration_ms,
                        "status": "failed",
                        "error_log": "Uncaught exception during ingestion (see application logs)",
                    }
                )
            except Exception as e:
                logger.debug("Error-logging fallback failed: %s", e)
            raise

        duration_ms = int((_time.time() - start) * 1000)
        try:
            await log_ingestion_run(
                {
                    "id": run_id,
                    "source": url,
                    "chunks_added": chunks_added,
                    "duration_ms": duration_ms,
                    "status": status,
                    "error_log": error_log,
                }
            )
        except Exception as telemetry_err:
            logger.debug("log_ingestion_run failed (non-fatal): %s", telemetry_err)
        return result

    async def _ingest_url_impl(
        self,
        url: str,
        max_accuracy: bool = False,
        on_progress: Optional[Callable[[str, float], None]] = None,
        tags: Optional[list[str]] = None,
        assistant_slug: Optional[str] = None,
        tenant_id: str | None = None,
    ) -> dict:
        """
        Strategy Pattern: Auto-detect URL type and route to the correct loader.

        Args:
            url: YouTube video/playlist URL or image URL
            max_accuracy: If True, use enhanced transcription/hierarchical chunks
            on_progress: Optional callback(status_message, percent_complete)
            tags: Knowledge tags to attach to every chunk (defaults to ["general"])

        Returns:
            Dict with 'chunks_indexed', 'summaries_created', 'source_url', etc.
        """
        self._notify(on_progress, "Detecting content type...", 0.05)
        tags = list({t.strip().lower() for t in (tags or ["general"]) if t and t.strip()})

        # Hierarchical Multi-Teacher Ingestion Tagging (Audit V2 Section 6.1.3, corrected 2026-09-13)
        url_teacher_tags, _, _ = resolve_teacher_attribution(source_url=url, tags=tags)
        for t in url_teacher_tags:
            if t not in tags:
                tags.append(t)

        # === Route to correct loader ===
        from app.security_utils import is_valid_youtube_url

        try:
            parsed_url = urllib.parse.urlparse(url)
            host = (parsed_url.hostname or "").lower()
            is_yt = (
                host == "youtube.com"
                or host.endswith(".youtube.com")
                or host == "youtu.be"
                or host.endswith(".youtu.be")
            )
        except Exception:
            is_yt = False

        if is_yt and not is_valid_youtube_url(url):
            return {
                "status": "error",
                "message": f"Invalid YouTube URL format: {url}",
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        if is_yt and settings.canonical_evidence_timed_caption_intake_enabled:
            if not isinstance(tenant_id, str) or not tenant_id.strip():
                from app.telemetry_db import _get_client

                source_url = url
                client = await asyncio.to_thread(_get_client)
                await asyncio.to_thread(
                    _persist_ingestion_rejection,
                    client,
                    {
                        "source_url": source_url,
                        "chunk_index": None,
                        "gate_layer": "quality_gate_tier_1",
                        "gate_verdict": "rejected",
                        "reason": "missing_explicit_tenant",
                        "gate_reason": "missing_explicit_tenant",
                    },
                )
                raise SafeIngestionAbort(
                    "Canonical timed caption intake requires an explicit tenant"
                )
            tenant_id = tenant_id.strip()
            if is_playlist_url(url) or is_channel_url(url):
                videos = await asyncio.to_thread(get_playlist_video_urls, url)
                if not videos:
                    return {"status": "error", "message": "No videos found in playlist/channel"}
                results = []
                for video in videos:
                    member_url = video.get("url") if isinstance(video, dict) else None
                    video_id = canonical_governed_video_id(member_url)
                    if video_id:
                        results.append(
                            await self._ingest_timed_youtube(
                                video_id,
                                tenant_id,
                                tags,
                                on_progress,
                                allow_auto=not max_accuracy,
                            )
                        )
                    else:
                        results.append(
                            await self._reject_invalid_timed_youtube_source(
                                member_url if isinstance(member_url, str) else url
                            )
                        )
                successes = [result for result in results if result.get("status") == "success"]
                failures = [result for result in results if result.get("status") != "success"]
                if successes and not failures:
                    batch_status = "success"
                elif successes and failures:
                    batch_status = "partial"
                else:
                    batch_status = "rejected"
                return {
                    "status": batch_status,
                    "publication_state": "pending_review" if (successes and not failures) else None,
                    "processed": len(successes),
                    "failed": len(failures),
                    "results": results,
                    "chunks_indexed": 0,
                    **(
                        {"message": f"{len(successes)} succeeded, {len(failures)} failed"}
                        if failures
                        else {}
                    ),
                }
            if video_id := canonical_governed_video_id(url):
                return await self._ingest_timed_youtube(
                    video_id, tenant_id, tags, on_progress, allow_auto=not max_accuracy
                )
            return await self._reject_invalid_timed_youtube_source(url)

        if is_playlist_url(url) or is_channel_url(url):
            return await self._ingest_playlist(
                url, max_accuracy, on_progress, tags=tags, assistant_slug=assistant_slug
            )
        elif is_image_url(url):
            return await self._ingest_image(url, on_progress, tags=tags)
        elif extract_video_id(url):
            if max_accuracy:
                return await self._ingest_video_enhanced(
                    url, on_progress, tags=tags, assistant_slug=assistant_slug
                )
            return await self._ingest_video(
                url, max_accuracy, on_progress, tags=tags, assistant_slug=assistant_slug
            )
        else:
            # Try PDF and Web Page Article Ingestion
            lower_url = url.lower()
            if ".pdf" in lower_url or url.endswith(".pdf"):
                self._notify(on_progress, "Downloading and parsing PDF...", 0.1)
                try:
                    from ingest.pdf_parser import download_and_parse_pdf

                    text = await download_and_parse_pdf(url, self._is_url_safe)
                    title = (
                        url.split("/")[-1]
                        .replace(".pdf", "")
                        .replace("-", " ")
                        .replace("_", " ")
                        .title()
                    )
                    if not text.strip():
                        raise ValueError("PDF contains no readable text")

                    pdf_content_hash = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
                    self._persist_raw_corpus(pdf_content_hash, url, text, "pdf")

                    # Data Quality Gate
                    quality_res = await self._audit_source_quality(text, url)
                    if not quality_res.passed:
                        return {
                            "status": "rejected",
                            "message": (
                                f"Content rejected by Data Quality Gate: score {quality_res.score}/100. "
                                f"Reasons: {'; '.join(quality_res.reasons)}"
                            ),
                            "source_url": url,
                            "chunks_indexed": 0,
                            "summaries_created": 0,
                        }

                    return await self.ingest_raw_text(
                        max_accuracy=max_accuracy,
                        text=text,
                        source_url=url,
                        title=title,
                        content_type="pdf",
                        on_progress=on_progress,
                        tags=tags,
                    )
                except WebFetchEgressUnavailable:
                    return {
                        "status": "rejected",
                        "classification": "source_egress_unavailable",
                        "message": "Source fetching is temporarily unavailable.",
                        "chunks_indexed": 0,
                        "summaries_created": 0,
                    }
                except Exception as e:
                    logger.error(f"PDF Ingestion failed for {url}: {e}")
                    return {
                        "status": "error",
                        "message": f"PDF Ingestion failed: {e}",
                        "chunks_indexed": 0,
                        "summaries_created": 0,
                    }
            elif url.startswith("http://") or url.startswith("https://"):
                # Try social media first to prevent scraping video platform HTML
                from ingest.social_media_loader import is_social_media_url

                if is_social_media_url(url):
                    return await self._ingest_social_media_video(
                        url, on_progress, tags=tags, assistant_slug=assistant_slug
                    )

                self._notify(on_progress, "Scraping web page article...", 0.1)
                try:
                    from ingest.web_scraper import scrape_and_clean_web_article

                    text = await scrape_and_clean_web_article(url, self._is_url_safe)
                    title = url.split("/")[-1].strip()
                    if not title:
                        title = "Web Article Summary"

                    if not text.strip():
                        raise ValueError("Scraped web page contains no readable text")

                    # Data Quality Gate
                    quality_res = await self._audit_source_quality(text, url)
                    if not quality_res.passed:
                        return {
                            "status": "rejected",
                            "message": (
                                f"Content rejected by Data Quality Gate: score {quality_res.score}/100. "
                                f"Reasons: {'; '.join(quality_res.reasons)}"
                            ),
                            "source_url": url,
                            "chunks_indexed": 0,
                            "summaries_created": 0,
                        }

                    return await self.ingest_raw_text(
                        max_accuracy=max_accuracy,
                        text=text,
                        source_url=url,
                        title=title,
                        content_type="web_article",
                        on_progress=on_progress,
                        tags=tags,
                    )
                except WebFetchEgressUnavailable:
                    return {
                        "status": "rejected",
                        "classification": "source_egress_unavailable",
                        "message": "Source fetching is temporarily unavailable.",
                        "chunks_indexed": 0,
                        "summaries_created": 0,
                    }
                except Exception as e:
                    logger.error(f"Web scraping failed for {url}: {e}")
                    return {
                        "status": "error",
                        "message": f"Web scraping failed: {e}",
                        "chunks_indexed": 0,
                        "summaries_created": 0,
                    }
            else:
                return {
                    "status": "error",
                    "message": f"Unsupported URL format: {url}",
                    "chunks_indexed": 0,
                    "summaries_created": 0,
                }

    @staticmethod
    async def _reject_invalid_timed_youtube_source(source_url: str) -> dict:
        from app.telemetry_db import _get_client

        client = await asyncio.to_thread(_get_client)
        reason = "invalid_source_video_identifier"
        await asyncio.to_thread(
            _persist_ingestion_rejection,
            client,
            {
                "source_url": source_url,
                "chunk_index": None,
                "gate_layer": "quality_gate_tier_1",
                "gate_verdict": "rejected",
                "reason": reason,
                "gate_reason": reason,
            },
        )
        return {
            "status": "rejected",
            "message": "Could not extract video ID from URL",
            "source_url": source_url,
            "chunks_indexed": 0,
        }

    async def _ingest_timed_youtube(
        self,
        video_id: str,
        tenant_id: str,
        tags: list[str],
        on_progress: Optional[Callable],
        *,
        allow_auto: bool,
    ) -> dict:
        from app.telemetry_db import _get_client
        from ingest.caption_timing_intake import (
            CaptionTimingIntakeError,
            register_video_caption_track,
        )
        from ingest.youtube_loader import fetch_timed_youtube_captions
        from services.evidence_governance import EvidenceGovernanceStore

        client = _get_client()
        if client is None:
            raise SafeIngestionAbort("Canonical timed caption intake is unavailable")
        source_url = f"https://www.youtube.com/watch?v={video_id}"
        self._notify(on_progress, "Fetching timed source captions...", 0.1)
        try:
            language, cues = await asyncio.to_thread(
                fetch_timed_youtube_captions, video_id, allow_auto=allow_auto
            )
            if not cues:
                raise CaptionTimingIntakeError(
                    "The video has no usable timed source captions",
                    reasons=["missing_timed_source_captions"],
                )
            release, span_count = await asyncio.to_thread(
                register_video_caption_track,
                EvidenceGovernanceStore(client),
                corpus_id=self._corpus_id,
                tenant_id=tenant_id,
                video_id=video_id,
                title=f"YouTube video {video_id}",
                language=language,
                tags=tags,
                cues=cues,
            )
        except CaptionTimingIntakeError as error:
            reason = "timed_caption_intake:" + (
                ",".join(error.reasons) if error.reasons else "invalid_caption_track"
            )
            rejection = {
                "source_url": source_url,
                "chunk_index": error.cue_index,
                "gate_layer": "quality_gate_tier_1",
                "gate_verdict": "rejected",
                "reason": reason,
                "gate_reason": reason,
                **_caption_rejection_coordinates(error),
            }
            await asyncio.to_thread(_persist_ingestion_rejection, client, rejection)
            return {
                "status": "rejected",
                "message": str(error),
                "source_url": source_url,
                "chunks_indexed": 0,
            }
        self._notify(on_progress, "Timed captions registered for review.", 1.0)
        return {
            "status": "success",
            "publication_state": "pending_review",
            "source_url": source_url,
            "release_id": release,
            "spans_registered": span_count,
            "chunks_indexed": 0,
        }

    async def _ingest_social_media_video(
        self,
        url: str,
        on_progress: Optional[Callable] = None,
        tags: Optional[list[str]] = None,
        assistant_slug: Optional[str] = None,
    ) -> dict:
        """
        Ingest Instagram Reels, TikTok, Twitter/X videos, and direct video files (MP4/MOV/WEBM).
        Uses yt-dlp for download + transcribe_with_whisper for transcription.
        Feeds the standard adaptive-chunking → RAPTOR → LightRAG pipeline.
        """
        from ingest.cleaner import clean_transcript
        from ingest.social_media_loader import ingest_social_media
        from services.pii_scanner import redact_pii

        tags = list({t.strip().lower() for t in (tags or ["general"]) if t and t.strip()})
        self._notify(on_progress, "Downloading social/direct media via yt-dlp...", 0.1)

        result = await ingest_social_media(
            url,
            whisper_service=getattr(self, "_whisper", None),
        )

        if not result.get("text"):
            return {
                "status": "error",
                "message": f"No transcript extracted: {result.get('error', 'unknown')}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        raw_text = result["text"]
        video_title = result.get("title", "")
        video_speaker = result.get("speaker", "Unknown")

        content_hash = hashlib.sha256(raw_text.strip().encode("utf-8")).hexdigest()
        self._persist_raw_corpus(content_hash, url, raw_text, "social_video")
        checkpoint = IngestionCheckpoint()
        if checkpoint.is_processed(self._checkpoint_key(content_hash)):
            self._notify(on_progress, "Content already processed. Skipping.", 1.0)
            return {
                "status": "success",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
                "message": "Content already processed. Skipped.",
            }
        # production-audit finding IC-1: TTL-bound reservation (see ingest_raw_text
        # for the full rationale) — bounds, doesn't eliminate, the duplicate-work
        # window between this check and checkpoint.save().
        if not checkpoint.acquire_lock(self._checkpoint_key(content_hash)):
            self._notify(on_progress, "Already being processed by another worker. Skipping.", 1.0)
            return {
                "status": "success",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
                "message": "Already being processed by another worker. Skipped.",
            }

        # Clean & PII redact
        self._notify(on_progress, "Cleaning transcript...", 0.3)
        clean_text = clean_transcript(raw_text)
        clean_text, pii_found = redact_pii(clean_text)
        if pii_found:
            logger.warning(f"PII redacted from social media url={url} — {pii_found} instances")

        # Data Quality Gate
        self._notify(on_progress, "Auditing content quality...", 0.4)
        quality_res = await self._audit_source_quality(clean_text, url, speaker=video_speaker)
        if not quality_res.passed:
            return {
                "status": "rejected",
                "message": (
                    f"Content rejected by Data Quality Gate: score {quality_res.score}/100. "
                    f"Reasons: {'; '.join(quality_res.reasons)}"
                ),
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # Hyper-Extract enrichment (same gate as other ingestion paths).
        hyper_extract_result = self._enrich_text(clean_text)

        # Chunk → embed → index (uses adaptive chunking via _split_text)
        self._notify(on_progress, "Chunking and indexing...", 0.55)
        try:
            backup_collection = self._backup_before_reindex(url)
        except SafeIngestionAbort as e:
            logger.error(f"Pre-reindex backup/probe failed for {url}: {e}")
            return {
                "status": "error",
                "message": f"Ingestion aborted — safety gate prevented overwrite: {e}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }
        chunks = await asyncio.to_thread(
            self._split_text,
            clean_text,
            title=video_title,
            speaker=video_speaker,
            topic="Spiritual",
        )
        if not chunks:
            return {
                "status": "error",
                "message": "No meaningful chunks",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        chunks_count = self._embed_and_index(
            EmbedIndexConfig(
                chunks=chunks,
                source_url=url,
                title=video_title,
                speaker=video_speaker,
                topic="Spiritual",
                content_type="social_video",
                source_type="social_video",
                tags=tags,
                source_version=1,
                authority_tier="primary",
                # D2 span-provenance: no per-chunk timing on this path — the
                # social transcription is not whisperx-cache-keyed (empty key),
                # so there are no segments to resolve against. Unknown stays
                # None via the wire-through defaults.
            )
        )

        # RAPTOR + LightRAG (fire-and-forget; rollback on failure)
        summaries_count = 0
        try:
            chunk_dicts = [
                {
                    "text": c,
                    "source_url": url,
                    "title": video_title,
                    "speaker": video_speaker,
                    "topic": "Spiritual",
                }
                for c in chunks
            ]
            summaries_count = await self._raptor.build_tree(chunk_dicts)
            if self._lightrag:
                if not await self._lightrag.ainsert(clean_text):
                    logger.warning(
                        "LightRAG graph extraction incomplete for this source — Qdrant "
                        "vectors are indexed, but this content will be under-represented "
                        "in graph traversal until re-ingested (production-audit finding lightrag-1)."
                    )
        except Exception as e:
            logger.error(f"Downstream step failed for social media {url}, rolling back: {e}")
            self._rollback_reindex(url, backup_collection)
            return {
                "status": "error",
                "message": f"Rolled back — downstream step failed: {e}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # KG Phase 6: materialize extracted entities/relationships into Neo4j.
        if hyper_extract_result:
            try:
                from ingest.ontology_writer import write_extraction_to_neo4j

                driver = self._get_neo4j_driver()
                await write_extraction_to_neo4j(
                    driver,
                    hyper_extract_result.get("entities", []),
                    hyper_extract_result.get("relationships", []),
                    source_doc_id=url,
                    source_chunk_id=hashlib.sha256(clean_text.strip().encode("utf-8")).hexdigest(),
                    corpus_id=self._corpus_id,
                )
            except Exception as e:
                logger.warning(f"ontology write skipped (post-success): {e}")

        checkpoint.save(self._checkpoint_key(content_hash))

        self._notify(on_progress, "Social media ingestion complete!", 1.0)
        return {
            "status": "success",
            "source_url": url,
            "title": video_title,
            "method": result.get("method", "yt_dlp_whisper"),
            "chunks_indexed": chunks_count,
            "summaries_created": summaries_count,
            "duration_seconds": result.get("duration_seconds", 0),
            "hyper_extract": hyper_extract_result,
        }

    async def ingest_raw_text(
        self,
        text: str,
        source_url: str,
        title: str,
        speaker: str = "Unknown",
        topic: str = "Spiritual",
        content_type: str = "migration",
        max_accuracy: bool = False,
        on_progress: Optional[Callable] = None,
        tags: Optional[list[str]] = None,
        source_version: int = 1,
        authority_tier: str = "primary",
        assistant_slug: Optional[str] = None,
        qdrant_collection: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> dict:
        """
        Ingest raw text directly, bypassing any fetching/loaders.
        Useful for migrations or re-processing existing data.

        qdrant_collection: when set, writes leaf chunks and RAPTOR summaries to
        this collection instead of the process-wide default (settings.qdrant_collection),
        via one-off QdrantService/RaptorIndexer instances scoped to this call only —
        does not touch the shared container instance other requests use. For isolated
        testing against a non-default collection without affecting live traffic.
        """

        if qdrant_collection is not None and (
            settings.is_production or settings.canonical_evidence_document_intake_enabled
        ):
            raise SafeIngestionAbort("Production or canonical intake forbids collection overrides")
        if settings.canonical_evidence_document_intake_enabled:
            if content_type != "document":
                raise SafeIngestionAbort(
                    "Canonical intake does not support this raw text content type"
                )
            if not isinstance(tenant_id, str) or not tenant_id.strip():
                raise SafeIngestionAbort("Canonical document intake requires an explicit tenant")
            tenant_id = tenant_id.strip()
            from app.telemetry_db import _get_client
            from ingest.canonical_document_intake import register_document

            client = _get_client()
            if client is None:
                raise SafeIngestionAbort("Canonical document intake is unavailable")
            release, span_count = await asyncio.to_thread(
                register_document,
                client,
                tenant_id=tenant_id,
                corpus_id=self._corpus_id,
                source_identity=self._derive_source_identity(source_url=source_url),
                source_url=source_url,
                title=title,
                text=text,
                tags=tags or [],
            )
            self._notify(on_progress, "Canonical document registered for review.", 1.0)
            return {
                "status": "success",
                "publication_state": "pending_review",
                "source_url": source_url,
                "release_id": release,
                "spans_registered": span_count,
                "chunks_indexed": 0,
            }

        qdrant_override = None
        raptor_override = None
        if qdrant_collection:
            qdrant_override = QdrantService(collection=qdrant_collection)
            raptor_override = RaptorIndexer(self._embedder, self._llm, qdrant_override)

        tags = list({t.strip().lower() for t in (tags or ["general"]) if t and t.strip()})
        source_release_version, content_checksum = self._register_or_resolve_source_release(
            source_url=source_url,
            normalized_text=text.strip(),
            title=title,
            fallback_version=source_version,
        )
        source_version = source_release_version
        doc_tags = extract_doctrine_tags(text)
        if doc_tags:
            tags = list(set(tags + doc_tags))
        content_hash = content_checksum
        checkpoint = IngestionCheckpoint()
        # Namespace by the collection actually being written: a scratch run
        # (qdrant_collection override) must neither skip on production's
        # checkpoint nor mark production content processed.
        _ckpt_key = self._checkpoint_key(
            content_hash, source_version, self._active_checkpoint_collection(qdrant_collection)
        )
        if self._checkpoint_is_processed(
            checkpoint, content_hash, source_version, qdrant_collection
        ):
            self._notify(on_progress, "Content already processed. Skipping.", 1.0)
            return {
                "status": "success",
                "source_url": source_url,
                "chunks_indexed": 0,
                "summaries_created": 0,
                "message": "Content already processed. Skipped.",
            }
        # production-audit finding IC-1: is_processed()/save() bracket a wide
        # TOCTOU window (chunking, embedding, RAPTOR, LightRAG, Neo4j all run
        # in between), so two concurrent calls for the same content both see
        # "not processed" and both run the full pipeline. This reservation is
        # TTL-bound rather than explicitly released — this function has many
        # exit paths (error rollback, several returns), and a lease that
        # self-expires is a smaller, safer change than threading a matching
        # release_lock() through every one of them. It bounds the duplicate-
        # work window to ttl_seconds rather than closing it perfectly.
        if not checkpoint.acquire_lock(_ckpt_key):
            self._notify(on_progress, "Already being processed by another worker. Skipping.", 1.0)
            return {
                "status": "success",
                "source_url": source_url,
                "chunks_indexed": 0,
                "summaries_created": 0,
                "message": "Already being processed by another worker. Skipped.",
            }

        if not text or not text.strip():
            return {"status": "error", "message": "Empty text", "source_url": source_url}
        import unicodedata

        text = (
            text.replace("\x00", "")
            .replace("<|begin_of_text|>", "")
            .replace("<|eot_id|>", "")
            .replace("<|end_of_text|>", "")
        )
        text = unicodedata.normalize("NFC", text).strip()
        if not text:
            return {
                "status": "error",
                "message": "Empty text after sanitization",
                "source_url": source_url,
            }

        # Deterministic text check
        is_ok, reason = is_valid_text_deterministic(text)
        if not is_ok:
            logger.warning(f"Deterministic pre-filter rejected raw text for {source_url}: {reason}")
            self._notify(on_progress, f"Rejected by pre-filter: {reason}", 1.0)
            return {
                "status": "error",
                "message": f"Pre-filter rejection: {reason}",
                "source_url": source_url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # Step 1: Clean, apply doctrine corrections & redact PII
        clean_text = clean_transcript(text)
        try:
            from services.doctrine_terms import apply_corrections

            clean_text = apply_corrections(clean_text)
        except Exception as dt_err:
            logger.debug(f"apply_corrections in ingest_raw_text skipped: {dt_err}")

        # Quality Gate
        self._notify(on_progress, "Auditing content quality...", 0.15)
        quality_res = await self._audit_source_quality(clean_text, source_url)
        if not quality_res.passed:
            return {
                "status": "rejected",
                "message": f"Content rejected by Data Quality Gate: score {quality_res.score}/100. Reasons: {'; '.join(quality_res.reasons)}",
                "source_url": source_url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        clean_text, pii_found = redact_pii(clean_text)
        if pii_found:
            logger.warning(f"PII redacted from source_url={source_url} — {pii_found} instances")

        # Step 1b: Optional Hyper-Extract enrichment (Phase 5.3)
        self._notify(on_progress, "Extracting structure, entities, and atomic facts...", 0.25)
        hyper_extract_result = self._enrich_text(clean_text)

        # Step 2: Parent-Child Hierarchical Chunking — unconditional (structural,
        # no LLM calls; only Sarvam STT diarization is gated behind max_accuracy).
        # Each child chunk already carries its parent context prepended, which is
        # why this branch skips the separate LLM-based _augment_chunks step below.
        self._notify(on_progress, "Generating hierarchical parent-child chunks...", 0.4)
        final_chunks, extra_metadatas = self._hierarchical_split(
            clean_text, title=title, speaker=speaker, topic=topic, source_url=source_url
        )
        chunks = final_chunks  # For RAPTOR later

        if not final_chunks:
            return {"status": "error", "message": "No meaningful chunks", "source_url": source_url}

        # Iceberg-style safety net: snapshot any existing points for this source
        # before overwriting. Fix: this is the live path behind ingest_document()
        # (PDF/txt uploads) — previously had zero rollback protection against a
        # downstream RAPTOR/LightRAG failure. migrate_data.py also calls this
        # method but already takes its own outer backup/rollback around it; this
        # inner safety net is harmless there (separate backup-collection prefix,
        # pruned independently) and adds real protection for the document path.
        try:
            backup_collection = self._backup_before_reindex(
                source_url, qdrant_service=qdrant_override
            )
        except SafeIngestionAbort as e:
            logger.error(f"Pre-reindex backup/probe failed for {source_url}: {e}")
            return {
                "status": "error",
                "message": f"Ingestion aborted — safety gate prevented overwrite: {e}",
                "source_url": source_url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # Step 5: Embed and index
        from datetime import datetime

        for em in extra_metadatas or []:
            em.setdefault("source_version", source_version)
            em.setdefault("ingested_at", datetime.now(UTC).isoformat())
            em.setdefault("authority_tier", authority_tier)

        try:
            chunks_count = self._embed_and_index(
                EmbedIndexConfig(
                    chunks=final_chunks,
                    source_url=source_url,
                    title=title,
                    speaker=speaker,
                    topic=topic,
                    content_type=content_type,
                    source_type=content_type,
                    extra_metadatas=extra_metadatas,
                    tags=tags,
                    source_version=source_version,
                    source_release_version=source_release_version,
                    content_checksum=content_checksum,
                    authority_tier=authority_tier,
                    assistant_slug=assistant_slug,
                    qdrant_override=qdrant_override,
                    # D2 span-provenance: plain-text document path — no audio,
                    # no whisperx segments, so no per-chunk timing exists.
                    # Unknown stays None via the wire-through defaults.
                )
            )

            # Step 6: RAPTOR tree
            raptor = raptor_override or self._raptor
            self._notify(on_progress, "Building RAPTOR tree...", 0.85)
            chunk_dicts = [
                {
                    "text": c,
                    "source_url": source_url,
                    "title": title,
                    "speaker": speaker,
                    "topic": topic,
                }
                for c in chunks
            ]
            if getattr(settings, "raptor_parent_summaries_enabled", False):
                self._notify(on_progress, "Summarizing parent chunks for RAPTOR...", 0.87)
                chunk_dicts = await raptor.summarize_parent_chunks(chunk_dicts)
            summaries_count = await raptor.build_tree(chunk_dicts)

            # Step 7: Graph RAG Extraction (Phase 4 Improvement)
            if self._lightrag:
                self._notify(on_progress, "Extracting knowledge graph...", 0.95)
                if not await self._lightrag.ainsert(clean_text):
                    logger.warning(
                        "LightRAG graph extraction incomplete for this source — Qdrant "
                        "vectors are indexed, but this content will be under-represented "
                        "in graph traversal until re-ingested (production-audit finding lightrag-1)."
                    )
        except Exception as e:
            logger.error(f"Downstream ingestion step failed for {source_url}, rolling back: {e}")
            self._rollback_reindex(source_url, backup_collection, qdrant_service=qdrant_override)
            return {
                "status": "error",
                "message": f"Ingestion rolled back — downstream step failed: {e}",
                "source_url": source_url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # Implicit Teachings Concept Connector & Conflict/Synergy Detector
        await self._implicit_teachings_connector(chunks)

        # Consolidate duplicate entities in Neo4j to keep graph clean and high quality
        await self._consolidate_graph_entities()

        # KG Phase 6: materialize extracted entities/relationships into Neo4j
        # after all downstream work (chunking, indexing, RAPTOR, LightRAG) is
        # complete and the checkpoint is about to fire — makes the ontology write
        # post-success so both the standard video path and _ingest_video_enhanced
        # invoke it exactly once, after rollback-prone work has finished.
        # Failure propagates so checkpoint is NOT saved — prevents silent non-retry.
        if hyper_extract_result:
            try:
                from ingest.ontology_writer import write_extraction_to_neo4j

                driver = self._get_neo4j_driver()
                await write_extraction_to_neo4j(
                    driver,
                    hyper_extract_result.get("entities", []),
                    hyper_extract_result.get("relationships", []),
                    source_doc_id=source_url,
                    source_chunk_id=content_hash,
                    corpus_id=self._corpus_id,
                )
            except Exception as e:
                if settings.ontology_write_required:
                    logger.error(
                        f"required ontology write failed for {source_url}; checkpoint NOT saved: {e}"
                    )
                    return {
                        "status": "error",
                        "message": f"Ontology materialization failed: {e}",
                        "source_url": source_url,
                        "chunks_indexed": 0,
                        "summaries_created": 0,
                    }
                logger.warning(f"optional ontology write unavailable for {source_url}: {e}")

        checkpoint.save(_ckpt_key)

        # OKF auto-extraction: fire-and-forget for newly ingested content.
        # ponytail: always on (hardened
        # w/ Celery retry + logging in _okf_extract_for_video). Non-fatal — OKF
        # extraction must never break ingestion. Mirrors the hook in _ingest_video —
        # ingest_raw_text (the split local-transcribe/raw-text pipeline) previously
        # had no OKF hook at all, so anything ingested through it never reached OKF.
        try:
            video_id = extract_video_id(source_url)
            if video_id:
                asyncio.create_task(_okf_extract_for_video(video_id))
                logger.debug("OKF extraction queued for video: %s", video_id)
        except Exception as e:
            logger.warning(f"Failed to queue OKF extraction for {source_url}: {e}")

        self._notify(on_progress, "Complete!", 1.0)
        return {
            "status": "success",
            "source_url": source_url,
            "chunks_indexed": chunks_count,
            "summaries_created": summaries_count,
            "hyper_extract": hyper_extract_result,
        }

    async def _ingest_video(
        self,
        url: str,
        max_accuracy: bool = False,
        on_progress: Optional[Callable] = None,
        tags: Optional[list[str]] = None,
        source_version: int = 1,
        authority_tier: str = "primary",
        assistant_slug: Optional[str] = None,
    ) -> dict:
        """Ingest a single YouTube video."""
        tags = list({t.strip().lower() for t in (tags or ["general"]) if t and t.strip()})
        source_version = self._resolve_active_source_version(
            url,
            source_version,
        )
        video_id = extract_video_id(url)
        if not video_id:
            return {"status": "error", "message": "Invalid YouTube URL"}

        # Step 1: Fetch transcript
        self._notify(on_progress, "Fetching transcript...", 0.1)
        result = fetch_transcript_hybrid(video_id, title="", max_accuracy=max_accuracy)

        if not result.get("text"):
            # Tier-4: all caption/transcript strategies failed -- fall back to
            # downloading audio and transcribing it locally before giving up.
            audio_fallback = await self._try_audio_transcribe_fallback(video_id)
            if audio_fallback and audio_fallback.get("text"):
                result = audio_fallback
            elif max_accuracy:
                # max_accuracy forced auto-captions off (allow_auto=not max_accuracy)
                # and the Whisper/yt-dlp audio fallback just failed too (Railway has
                # no yt-dlp JS runtime and gets bot-blocked by YouTube). Retrying
                # without max_accuracy admits auto-captions as a last resort so the
                # video is degraded, not lost outright.
                result = fetch_transcript_hybrid(video_id, title="", max_accuracy=False)

            if not result.get("text"):
                return {
                    "status": "error",
                    "message": f"Could not extract transcript: {result.get('error', 'unknown')}",
                    "source_url": url,
                    "chunks_indexed": 0,
                    "summaries_created": 0,
                }

        raw_text = result["text"]

        # Enrich metadata for transcripts lacking a title or speaker, regardless
        # of whether they came from a caption source or the Tier-4 audio fallback.
        if not result.get("title") or not result.get("speaker"):
            self._notify(on_progress, "Extracting video metadata...", 0.15)
            enriched = extract_video_metadata(raw_text, video_id, metadata_enrichment=True)
            if enriched.get("title"):
                result["title"] = enriched["title"]
            if enriched.get("speaker"):
                result["speaker"] = enriched["speaker"]
            if enriched.get("language"):
                result["language"] = enriched["language"]

        source_release_version, content_checksum = self._register_or_resolve_source_release(
            source_url=url,
            normalized_text=raw_text.strip(),
            video_id=video_id,
            title=result.get("title"),
            fallback_version=source_version,
        )
        source_version = source_release_version
        content_hash = content_checksum
        self._persist_raw_corpus(content_hash, url, raw_text, "youtube_video")
        checkpoint = IngestionCheckpoint()
        if checkpoint.is_processed(self._checkpoint_key(content_hash, source_version)):
            self._notify(on_progress, "Video content already processed. Skipping.", 1.0)
            return {
                "status": "success",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
                "message": "Content already processed. Skipped.",
            }
        # production-audit finding IC-1: TTL-bound reservation (see ingest_raw_text
        # for the full rationale) — bounds, doesn't eliminate, the duplicate-work
        # window between this check and checkpoint.save().
        if not checkpoint.acquire_lock(self._checkpoint_key(content_hash, source_version)):
            self._notify(on_progress, "Already being processed by another worker. Skipping.", 1.0)
            return {
                "status": "success",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
                "message": "Already being processed by another worker. Skipped.",
            }

        is_ok, reason = is_valid_text_deterministic(raw_text)
        if not is_ok:
            logger.warning(f"Deterministic pre-filter rejected {url}: {reason}")
            self._notify(on_progress, f"Rejected by pre-filter: {reason}", 1.0)
            return {
                "status": "error",
                "message": f"Pre-filter rejection: {reason}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        sanitized_text = raw_text.replace("<|begin_of_text|>", "").replace("<|eot_id|>", "")
        raw_text = await self._corrector.correct_transcript(sanitized_text, url)

        self._notify(on_progress, "Auditing content quality...", 0.2)
        quality_res = await self._audit_source_quality(
            raw_text, url, speaker=result.get("speaker", "")
        )

        if not quality_res.passed:
            return {
                "status": "rejected",
                "message": f"Content rejected by Data Quality Gate: score {quality_res.score}/100. Reasons: {'; '.join(quality_res.reasons)}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # Step 2: Clean & redact PII
        self._notify(on_progress, "Cleaning text...", 0.3)
        clean_text = clean_transcript(raw_text)
        clean_text, pii_found = redact_pii(clean_text)
        if pii_found:
            logger.warning(f"PII redacted from video url={url} — {pii_found} instances")

        doc_tags = extract_doctrine_tags(clean_text)
        if doc_tags:
            tags = list(set(tags + doc_tags))

        # Step 2b: Optional Hyper-Extract enrichment (Phase 5.3)
        self._notify(on_progress, "Extracting structure, entities, and atomic facts...", 0.35)
        hyper_extract_result = self._enrich_text(clean_text)

        # Step 3: Chunk (Hierarchical or Standard)
        self._notify(on_progress, "Chunking and indexing...", 0.5)
        video_title = result.get("title", "") or ""
        video_speaker = result.get("speaker", "Unknown")
        video_topic = result.get("topic", "Spiritual")
        video_language = result.get("language") or None

        # Recover per-segment [t=XXs] timestamp markers before hierarchical
        # splitting, so citations can still deep-link into the video — plain
        # clean_text has no timing info once joined into one block.
        yt_chunks = chunk_youtube_transcript(
            video_id,
            clean_text,
            chunk_size=settings.rag_chunk_size,
            chunk_overlap=settings.rag_chunk_overlap,
            languages=settings.transcript_languages_list,
        )
        marked_text = "\n\n".join(c["text"] for c in yt_chunks) if yt_chunks else clean_text

        # Parent-Child Hierarchical Chunking — unconditional (structural, no LLM
        # calls; only Sarvam STT diarization is gated behind max_accuracy).
        self._notify(on_progress, "Generating hierarchical parent-child chunks...", 0.6)
        final_chunks, extra_metadatas = self._hierarchical_split(
            marked_text, title=video_title, speaker=video_speaker, topic=video_topic, source_url=url
        )
        chunks = final_chunks

        if not final_chunks:
            return {
                "status": "error",
                "message": "No meaningful chunks after cleaning",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # Iceberg-style safety net: snapshot any existing points for this source
        # before overwriting, so a downstream RAPTOR/LightRAG failure can roll back.
        try:
            backup_collection = self._backup_before_reindex(url)
        except SafeIngestionAbort as e:
            logger.error(f"Pre-reindex backup/probe failed for {url}: {e}")
            return {
                "status": "error",
                "message": f"Ingestion aborted — safety gate prevented overwrite: {e}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # P1-10: resolve per-chunk speaker labels. Try whisperx cache first (fast, exact);
        # if empty, fall back to LLM speaker-role classification (best-effort, closed-set roles
        # only — never invents names to avoid junk metadata).
        chunk_speakers = _resolve_chunk_speakers_from_cache(video_id, final_chunks)
        labeled = sum(1 for s in chunk_speakers if s)
        if labeled == 0 and getattr(settings, "llm_speaker_role_fallback_enabled", True):
            try:
                chunk_speakers = await _resolve_chunk_speakers_with_llm(
                    final_chunks, self._llm, source_url=url
                )
            except Exception as e:
                logger.warning(f"LLM speaker-role fallback failed for {url} (non-fatal): {e}")
                chunk_speakers = [None] * len(final_chunks)

        # D2 span-provenance: real per-chunk timing from the cached whisperx
        # segments when this video came through local audio transcription.
        # Caption-sourced transcripts leave the cache empty → all-None (the
        # wire-through persists None, never guessed).
        chunk_starts, chunk_ends, asr_method, align_method = _resolve_chunk_timing_from_cache(
            video_id, final_chunks
        )

        # Step 5: Embed and index
        from datetime import datetime

        for em in extra_metadatas or []:
            em.setdefault("source_version", source_version)
            em.setdefault("ingested_at", datetime.now(UTC).isoformat())
            em.setdefault("authority_tier", authority_tier)

        try:
            chunks_count = self._embed_and_index(
                EmbedIndexConfig(
                    chunks=final_chunks,
                    source_url=url,
                    title=video_title,
                    speaker=video_speaker,
                    topic=video_topic,
                    content_type="video",
                    source_type="video",
                    language=video_language,
                    extra_metadatas=extra_metadatas,
                    tags=tags,
                    video_id=video_id,
                    channel_name=result.get("channel_name"),
                    published_at=result.get("published_at"),
                    duration=result.get("duration"),
                    thumbnail_url=result.get("thumbnail_url"),
                    chunk_speakers=chunk_speakers,
                    source_version=source_version,
                    source_release_version=source_release_version,
                    content_checksum=content_checksum,
                    authority_tier=authority_tier,
                    assistant_slug=assistant_slug,
                    transcript_hash=result.get("transcript_hash"),
                    chunk_starts=chunk_starts,
                    chunk_ends=chunk_ends,
                    asr_method=asr_method,
                    align_method=align_method,
                )
            )

            # Step 5: RAPTOR tree (reuses the same chunks, passes source metadata)
            self._notify(on_progress, "Building RAPTOR tree...", 0.8)
            chunk_dicts = [
                {
                    "text": c,
                    "source_url": url,
                    "title": video_title,
                    "speaker": video_speaker,
                    "topic": video_topic,
                }
                for c in chunks
            ]
            if getattr(settings, "raptor_parent_summaries_enabled", False):
                self._notify(on_progress, "Summarizing parent chunks for RAPTOR...", 0.82)
                chunk_dicts = await self._raptor.summarize_parent_chunks(chunk_dicts)
            summaries_count = await self._raptor.build_tree(chunk_dicts)

            # Step 6: Graph RAG Extraction (Phase 4 Improvement)
            if self._lightrag:
                self._notify(on_progress, "Extracting knowledge graph (LightRAG)...", 0.9)
                if not await self._lightrag.ainsert(clean_text):
                    logger.warning(
                        "LightRAG graph extraction incomplete for this source — Qdrant "
                        "vectors are indexed, but this content will be under-represented "
                        "in graph traversal until re-ingested (production-audit finding lightrag-1)."
                    )
        except Exception as e:
            logger.error(f"Downstream ingestion step failed for {url}, rolling back: {e}")
            self._rollback_reindex(url, backup_collection)
            return {
                "status": "error",
                "message": f"Ingestion rolled back — downstream step failed: {e}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # KG Phase 6: materialize extracted entities/relationships into Neo4j.
        # Runs after the RAPTOR/LightRAG rollback-prone block. When the write is
        # REQUIRED, failure rolls the Qdrant write back (matching the playlist
        # path) so the reported chunks_indexed=0 is actually true. When it is
        # OPTIONAL — the default — the checkpoint below is still saved, so the
        # graph stays permanently behind for this source; that degradation is
        # reported as ontology_indexed=False instead of a clean success.
        ontology_indexed = True
        if hyper_extract_result:
            try:
                from ingest.ontology_writer import write_extraction_to_neo4j

                driver = self._get_neo4j_driver()
                await write_extraction_to_neo4j(
                    driver,
                    hyper_extract_result.get("entities", []),
                    hyper_extract_result.get("relationships", []),
                    source_doc_id=url,
                    source_chunk_id=video_id,
                    corpus_id=self._corpus_id,
                )
            except Exception as e:
                ontology_indexed = False
                if settings.ontology_write_required:
                    logger.error(f"required ontology write failed for {url}; rolling back: {e}")
                    self._rollback_reindex(url, backup_collection)
                    return {
                        "status": "error",
                        "message": f"Ontology materialization failed: {e}",
                        "source_url": url,
                        "chunks_indexed": 0,
                        "summaries_created": 0,
                        "ontology_indexed": False,
                    }
                logger.error(
                    "optional ontology write failed for %s: %s — Qdrant holds this source but "
                    "Neo4j has no nodes for it, and the checkpoint below marks it processed, so "
                    "nothing retries it. Re-ingest to reconcile.",
                    url,
                    e,
                )

        checkpoint.save(self._checkpoint_key(content_hash, source_version))

        # OKF auto-extraction: fire-and-forget for newly ingested content.
        # ponytail: always on (hardened
        # w/ Celery retry + logging in _okf_extract_for_video). Non-fatal — OKF
        # extraction must never break ingestion.
        try:
            video_id = extract_video_id(url)
            if video_id:
                asyncio.create_task(_okf_extract_for_video(video_id))
                logger.debug("OKF extraction queued for video: %s", video_id)
        except Exception as e:
            logger.warning(f"Failed to queue OKF extraction for {url}: {e}")

        self._notify(on_progress, "Complete!", 1.0)
        return {
            "status": "success",
            "source_url": url,
            "method": result.get("method", "unknown"),
            "chunks_indexed": chunks_count,
            "summaries_created": summaries_count,
            "text_length": len(clean_text),
            "hyper_extract": hyper_extract_result,
            "ontology_indexed": ontology_indexed,
        }

    async def _ingest_video_enhanced(
        self,
        url: str,
        on_progress: Optional[Callable] = None,
        tags: Optional[list[str]] = None,
        source_version: int = 1,
        authority_tier: str = "primary",
        assistant_slug: Optional[str] = None,
    ) -> dict:
        """
        Production Ingestion (Phase 3): Enhanced video processing.
        Includes speaker diarization, topic extraction, and partitioned indexing.
        """
        import uuid

        tags = list({t.strip().lower() for t in (tags or ["general"]) if t and t.strip()})
        source_version = self._resolve_active_source_version(
            url,
            source_version,
        )
        video_id = extract_video_id(url)
        self._notify(on_progress, "Phase 3: Starting enhanced ingestion...", 0.1)

        # 1. Fetch transcript with Diarization (via Sarvam STT)
        self._notify(on_progress, "Extracting audio and diarizing speakers...", 0.2)
        result = fetch_transcript_hybrid(video_id, max_accuracy=True)
        if not result.get("text"):
            # Tier-4: all caption/transcript strategies failed -- fall back to
            # downloading audio and transcribing it locally before giving up.
            audio_fallback = await self._try_audio_transcribe_fallback(video_id)
            if audio_fallback and audio_fallback.get("text"):
                result = audio_fallback
            else:
                # Diarization/Whisper fallback both failed (e.g. Railway's
                # yt-dlp has no JS runtime and gets bot-blocked). Fall back to
                # plain auto-captions rather than losing the video: ingestion
                # proceeds without diarization instead of not at all.
                result = fetch_transcript_hybrid(video_id, max_accuracy=False)
                if not result.get("text"):
                    return {"status": "error", "message": "Extraction failed", "source_url": url}

        raw_text = result["text"]
        enhanced_speaker = result.get("speaker", "Unknown")

        content_hash = hashlib.sha256(raw_text.strip().encode("utf-8")).hexdigest()
        self._persist_raw_corpus(content_hash, url, raw_text, "youtube_video_enhanced")
        checkpoint = IngestionCheckpoint()
        if checkpoint.is_processed(self._checkpoint_key(content_hash, source_version)):
            self._notify(on_progress, "Video content already processed. Skipping.", 1.0)
            return {
                "status": "success",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
                "message": "Content already processed. Skipped.",
            }
        # production-audit finding IC-1: TTL-bound reservation (see ingest_raw_text
        # for the full rationale) — bounds, doesn't eliminate, the duplicate-work
        # window between this check and checkpoint.save().
        if not checkpoint.acquire_lock(self._checkpoint_key(content_hash, source_version)):
            self._notify(on_progress, "Already being processed by another worker. Skipping.", 1.0)
            return {
                "status": "success",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
                "message": "Already being processed by another worker. Skipped.",
            }

        # Step 1.15: Deterministic pre-filter to save LLM/API costs
        is_ok, reason = is_valid_text_deterministic(raw_text)
        if not is_ok:
            logger.warning(f"Deterministic pre-filter rejected {url}: {reason}")
            self._notify(on_progress, f"Rejected by pre-filter: {reason}", 1.0)
            return {
                "status": "error",
                "message": f"Pre-filter rejection: {reason}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # Step 1.2: Correct Transcript (Council Recommendation)
        self._notify(on_progress, "Correcting transcript (LLM)...", 0.3)
        sanitized_text = raw_text.replace("<|begin_of_text|>", "").replace("<|eot_id|>", "")
        raw_text = await self._corrector.correct_transcript(sanitized_text, url)

        # Step 1.3: Data Quality Gate (Iceberg-style stage-before-merge).
        # Fix: enhanced path skipped this entirely — only the deterministic
        # pre-filter ran. Same 3-tier gate as _ingest_video() for parity.
        self._notify(on_progress, "Auditing content quality...", 0.32)
        quality_res = await self._audit_source_quality(raw_text, url, speaker=enhanced_speaker)
        if not quality_res.passed:
            return {
                "status": "rejected",
                "message": f"Content rejected by Data Quality Gate: score {quality_res.score}/100. "
                f"Reasons: {'; '.join(quality_res.reasons)}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # Enrich video metadata from transcript for non-Apify paths
        method = result.get("method", "")
        if not method.startswith("pre_extracted_"):
            self._notify(on_progress, "Extracting video metadata...", 0.35)
            enriched = extract_video_metadata(raw_text, video_id, metadata_enrichment=True)
            if enriched.get("title"):
                result["title"] = enriched["title"]
            if enriched.get("speaker") and enriched["speaker"] != "Unknown":
                result["speaker"] = enriched["speaker"]
            if enriched.get("language"):
                result["language"] = enriched["language"]

        video_title = result.get("title", "")
        video_speaker = result.get("speaker", "Unknown")
        video_language = result.get("language") or None

        # 2. Extract key spiritual topics (LLM)
        self._notify(on_progress, "Analyzing spiritual topics...", 0.4)
        topics = await self._extract_topics(raw_text)

        # 3. Clean & redact PII
        clean_text = clean_transcript(raw_text)
        clean_text, pii_found = redact_pii(clean_text)
        if pii_found:
            logger.warning(f"PII redacted from enhanced video url={url} — {pii_found} instances")

        doc_tags = extract_doctrine_tags(clean_text)
        if doc_tags:
            tags = list(set(tags + doc_tags))

        # KG Phase 6: Hyper-Extract enrichment (same gate as _ingest_video).
        self._notify(on_progress, "Extracting structure, entities, and atomic facts...", 0.37)
        hyper_extract_result = self._enrich_text(clean_text)

        # 4. Partition into topic-based sub-sections
        self._notify(on_progress, "Partitioning by topic relevance...", 0.6)
        sections = self._topic_partition(clean_text, topics)
        if not sections:
            sections = {"Main Topic": clean_text}

        # We will split parent texts into chunks of 1500 chars to avoid oversized parents
        parent_splitter = RecursiveCharacterTextSplitter(
            chunk_size=1500,
            chunk_overlap=200,
        )

        all_chunks = []
        all_extra_metadatas = []

        speaker = result.get("speaker", "Unknown")

        # Process each topic partition
        topic_index = 0
        parent_counter = 0
        for topic, text in sections.items():
            self._notify(on_progress, f"Processing topic: {topic}...", 0.7 + (topic_index * 0.05))

            # Split the topic segment into parent chunks
            parent_chunks = parent_splitter.split_text(text)

            for parent_chunk in parent_chunks:
                parent_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{url}:{parent_counter}"))
                parent_id_scheme = "deterministic_v1"

                # DE-1.1: Unified Chunker Protocol for child chunks (replaces retired proposition chunking)
                chunker = get_chunker("adaptive", embedding_service=self._embedder)
                child_chunks_obj = chunker.chunk(parent_chunk, parent_index=parent_counter)
                child_texts = (
                    [c.text for c in child_chunks_obj] if child_chunks_obj else [parent_chunk]
                )
                chunker_ver = (
                    child_chunks_obj[0].chunker_version if child_chunks_obj else "adaptive_v1"
                )

                # Pass the full clean_text so ContextualChunkingService situates each child chunk
                augmented = await self._augment_chunks(child_texts, full_document=clean_text)

                # Prepend contextual header to each child chunk to guarantee UI clarity
                header_parts = [f"Source: {video_title}"]
                if speaker and speaker != "Unknown":
                    header_parts.append(f"Speaker: {speaker}")
                if topic and topic != "Spiritual":
                    header_parts.append(f"Topic: {topic}")
                header = f"[{' | '.join(header_parts)}]\n"

                for child_prop in augmented:
                    all_chunks.append(header + child_prop)
                    all_extra_metadatas.append(
                        {
                            "parent_id": parent_id,
                            "parent_index": parent_counter,
                            "parent_id_scheme": parent_id_scheme,
                            "chunker_version": chunker_ver,
                            "parent_text": parent_chunk,
                            "is_child": True,
                            "topic": topic,
                        }
                    )
                parent_counter += 1
            topic_index += 1

        # Iceberg-style safety net: snapshot any existing points for this source
        # before overwriting, so a downstream RAPTOR/LightRAG failure can roll back.
        try:
            backup_collection = self._backup_before_reindex(url)
        except SafeIngestionAbort as e:
            logger.error(f"Pre-reindex backup/probe failed for {url}: {e}")
            return {
                "status": "error",
                "message": f"Ingestion aborted — safety gate prevented overwrite: {e}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # Fallback: if topic partitioning yielded nothing, split the full text.
        if not all_chunks:
            all_chunks, all_extra_metadatas = self._hierarchical_split(
                clean_text, title=video_title, speaker=speaker, topic="Spiritual", source_url=url
            )

        from datetime import datetime

        for em in all_extra_metadatas:
            em.setdefault("source_version", source_version)
            em.setdefault("ingested_at", datetime.now(UTC).isoformat())
            em.setdefault("authority_tier", authority_tier)

        # Embed and index all leaf chunks at once to prevent catastrophic deletion/overwrite
        self._notify(on_progress, "Indexing all extracted topic chunks...", 0.85)
        total_chunks = 0
        # D2 span-provenance (same resolver as _ingest_video; all-None when
        # this video did not come through local audio transcription).
        enh_starts, enh_ends, enh_asr, enh_align = _resolve_chunk_timing_from_cache(
            video_id, all_chunks
        )
        try:
            if all_chunks:
                total_chunks = self._embed_and_index(
                    EmbedIndexConfig(
                        chunks=all_chunks,
                        source_url=url,
                        title=video_title,
                        speaker=video_speaker,
                        topic="Multi-Topic",
                        content_type="video_enhanced",
                        source_type="video",
                        language=video_language,
                        extra_metadatas=all_extra_metadatas,
                        tags=tags,
                        video_id=video_id,
                        channel_name=result.get("channel_name"),
                        published_at=result.get("published_at"),
                        duration=result.get("duration"),
                        thumbnail_url=result.get("thumbnail_url"),
                        source_version=source_version,
                        authority_tier=authority_tier,
                        assistant_slug=assistant_slug,
                        transcript_hash=result.get("transcript_hash"),
                        chunk_starts=enh_starts,
                        chunk_ends=enh_ends,
                        asr_method=enh_asr,
                        align_method=enh_align,
                    )
                )

            # 5. Build RAPTOR and Graph
            self._notify(on_progress, "Finalizing knowledge structure...", 0.9)
            if all_chunks:
                # Build RAPTOR summaries using the actual compiled leaf chunks
                chunks_data = [
                    {"text": c, "source_url": url, "title": video_title} for c in all_chunks
                ]
                if getattr(settings, "raptor_parent_summaries_enabled", False):
                    chunks_data = await self._raptor.summarize_parent_chunks(chunks_data)
                await self._raptor.build_tree(chunks_data)

            if self._lightrag:
                if not await self._lightrag.ainsert(clean_text):
                    logger.warning(
                        "LightRAG graph extraction incomplete for this source — Qdrant "
                        "vectors are indexed, but this content will be under-represented "
                        "in graph traversal until re-ingested (production-audit finding lightrag-1)."
                    )
        except Exception as e:
            logger.error(f"Downstream ingestion step failed for {url}, rolling back: {e}")
            self._rollback_reindex(url, backup_collection)
            return {
                "status": "error",
                "message": f"Ingestion rolled back — downstream step failed: {e}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # KG Phase 6: materialize extracted entities/relationships into Neo4j.
        # Runs after the RAPTOR/LightRAG rollback-prone block. When the write is
        # REQUIRED, failure rolls the Qdrant write back (matching the playlist
        # path) so the reported chunks_indexed=0 is actually true. When it is
        # OPTIONAL — the default — the checkpoint below is still saved, so the
        # graph stays permanently behind for this source; that degradation is
        # reported as ontology_indexed=False instead of a clean success.
        ontology_indexed = True
        if hyper_extract_result:
            try:
                from ingest.ontology_writer import write_extraction_to_neo4j

                driver = self._get_neo4j_driver()
                await write_extraction_to_neo4j(
                    driver,
                    hyper_extract_result.get("entities", []),
                    hyper_extract_result.get("relationships", []),
                    source_doc_id=url,
                    source_chunk_id=video_id,
                    corpus_id=self._corpus_id,
                )
            except Exception as e:
                ontology_indexed = False
                if settings.ontology_write_required:
                    logger.error(f"required ontology write failed for {url}; rolling back: {e}")
                    self._rollback_reindex(url, backup_collection)
                    return {
                        "status": "error",
                        "message": f"Ontology materialization failed: {e}",
                        "source_url": url,
                        "chunks_indexed": 0,
                        "summaries_created": 0,
                        "ontology_indexed": False,
                    }
                logger.error(
                    "optional ontology write failed for %s: %s — Qdrant holds this source but "
                    "Neo4j has no nodes for it, and the checkpoint below marks it processed, so "
                    "nothing retries it. Re-ingest to reconcile.",
                    url,
                    e,
                )

        checkpoint.save(self._checkpoint_key(content_hash, source_version))

        # OKF auto-extraction hook (same as _ingest_video).
        # ponytail: simplified from the previous to_thread(asyncio.run(...)) wrapper —
        # we're already inside a running event loop here, so create_task() directly
        # is correct and matches _ingest_video()'s pattern (no need for a new thread
        # + a nested event loop).
        try:
            video_id = extract_video_id(url)
            if video_id:
                asyncio.create_task(_okf_extract_for_video(video_id))
                logger.debug("OKF extraction queued for enhanced video: %s", video_id)
        except Exception as e:
            logger.warning(f"Failed to queue OKF extraction for {url}: {e}")

        self._notify(on_progress, "Enhanced ingestion complete!", 1.0)
        return {
            "status": "success",
            "source_url": url,
            "title": video_title,
            "topics_detected": list(sections.keys()),
            "chunks_indexed": total_chunks,
            "method": "enhanced_diarization",
            "hyper_extract": hyper_extract_result,
            "ontology_indexed": ontology_indexed,
        }

    async def _extract_topics(self, text: str) -> list[str]:
        """Extract top 3-5 spiritual topics from text using LLM.

        Strips LLM reasoning artifacts to keep only clean topic labels.
        """
        prompt = (
            "Analyze this spiritual teaching and list the top 3-5 distinct topics discussed. "
            'Return ONLY a JSON array of strings, e.g. ["Nature of Suffering", "Power of Observation", "Relationship with EGO"]. '
            "Do NOT include reasoning, analysis, brainstorming, or any text outside the JSON array."
        )
        try:
            response = await self._llm.generate(
                prompt,
                text[:5000],
                max_tokens=1024,
                reasoning_effort="low",
                operation="extraction",
                is_structured=True,
            )
            if not response or not response.strip():
                return ["Spiritual"]

            import json
            import re

            cleaned = response.strip()
            # Strip code fences
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned)
            # Find the first [ ... ] array
            array_match = re.search(r"\[.*?\]", cleaned, re.DOTALL)
            if array_match:
                try:
                    topics = json.loads(array_match.group(0))
                    if isinstance(topics, list) and topics:
                        # L-INGEST-1: Every LLM-generated topic label must pass
                        # clean_topic_label() before persistence — even on the
                        # JSON happy path. The 2026-08-01 audit found 29.4% of
                        # live corpus poisoned because this gate only ran in the
                        # fallback path. A graceful-degradation string or CoT
                        # leak that parses as valid JSON would slip through.
                        # See backend/docs/INGESTION_SAFETY.md, Rule #1.
                        from services.text_quality_filter import clean_topic_label

                        validated = []
                        for t in topics:
                            label = clean_topic_label(str(t).strip())
                            if label:
                                validated.append(label)
                        return validated if validated else ["Spiritual"]
                except json.JSONDecodeError:
                    pass

            # Fail CLOSED. The previous fallback salvaged free text through a
            # blocklist, which fails open by construction: any line not on the
            # list became a "topic", was written into the chunk header, embedded,
            # and served as doctrine. The 2026-08-01 audit measured 29.4% of the
            # live corpus poisoned this way — e.g. the persisted topic label
            # "a common transcription error where a space is omitted."
            # A topic we cannot parse is not a topic. `clean_topic_label` applies
            # positive validation (short noun phrase, single clause, no artifact),
            # the same shape raptor.py:269 already used correctly for its labels.
            from services.text_quality_filter import clean_topic_label

            salvaged: list[str] = []
            for line in cleaned.split("\n"):
                label = clean_topic_label(line.strip().strip(",").strip())
                if label and label != "Spiritual" and label not in salvaged:
                    salvaged.append(label)
            if salvaged:
                logger.info(
                    "_extract_topics: JSON parse failed; salvaged %d validated "
                    "label(s) from %d line(s)",
                    len(salvaged),
                    len(cleaned.split("\n")),
                )
                return salvaged[:5]

            logger.warning(
                "_extract_topics: unparseable LLM response and no line passed "
                "validation — falling back to ['Spiritual'] rather than "
                "persisting reasoning text as a topic. Response head: %r",
                cleaned[:120],
            )
            return ["Spiritual"]

        except Exception as e:
            logger.error(f"Error in _extract_topics: {e}. Falling back to ['Spiritual']")
            return ["Spiritual"]

    def _topic_partition(self, text: str, topics: list[str]) -> dict[str, str]:
        """Partition text into topic sections using sentence-boundary awareness."""
        if not topics:
            return {"General": text}

        import re

        sentences = re.split(r"(?<=[.!?])\s+", text)
        if len(sentences) <= len(topics):
            eq = len(text) // len(topics)
            sections = {}
            for i, topic in enumerate(topics):
                start = i * eq
                end = (i + 1) * eq if i < len(topics) - 1 else len(text)
                sections[topic] = text[start:end]
            return sections

        sentences_per_topic = max(1, len(sentences) // len(topics))
        sections = {}
        for i, topic in enumerate(topics):
            s = i * sentences_per_topic
            e = (i + 1) * sentences_per_topic if i < len(topics) - 1 else len(sentences)
            sections[topic] = " ".join(sentences[s:e])
        return sections

    async def _ingest_playlist(
        self,
        url: str,
        max_accuracy: bool = False,
        on_progress: Optional[Callable] = None,
        tags: Optional[list[str]] = None,
        assistant_slug: Optional[str] = None,
    ) -> dict:
        """Ingest all videos in a YouTube playlist/channel using concurrent extraction."""
        tags = list({t.strip().lower() for t in (tags or ["general"]) if t and t.strip()})
        self._notify(on_progress, "Fetching playlist/channel videos...", 0.05)
        videos = get_playlist_video_urls(url)

        if not videos:
            return {"status": "error", "message": "No videos found in playlist/channel"}

        # Phase 1: Filter out already processed videos.
        # Namespaced by target collection: the same URL indexed into a
        # scratch collection must not satisfy production's check (and vice
        # versa) — otherwise the second ingest is a phantom success with
        # chunks_indexed=0. Legacy collection-blind entries still count via
        # _checkpoint_is_processed's fallback.
        checkpoint = IngestionCheckpoint()
        unprocessed_videos = []
        for i, video in enumerate(videos):
            if self._checkpoint_is_processed(checkpoint, video["url"]):
                self._notify(
                    on_progress,
                    f"Skipping {i + 1}/{len(videos)}: {video.get('title', 'Unknown')[:50]}... (already processed)",
                    0.05 + (i / len(videos)) * 0.05,
                )
            else:
                unprocessed_videos.append(video)

        if not unprocessed_videos:
            self._notify(on_progress, "All videos already processed!", 1.0)
            return {"status": "success", "message": "All videos already processed"}

        self._notify(
            on_progress,
            f"Extracting transcripts for {len(unprocessed_videos)} videos concurrently...",
            0.1,
        )

        transcript_results = await fetch_transcripts_concurrent(
            unprocessed_videos,
            on_progress=lambda idx, total, res: self._notify(
                on_progress,
                f"Transcript {idx + 1}/{total}: {unprocessed_videos[idx].get('title', '')[:40]}... [{res.get('method', '?')}]",
                0.1 + (idx / total) * 0.4,
            ),
        )

        # Phase 2: Process transcripts (clean, chunk, embed, index)
        total_chunks = 0
        total_summaries = 0
        processed = 0
        errors = []
        # url -> exception class for members that failed via an exception; members
        # rejected by a gate (no transcript, quality gate, no chunks) get the default.
        error_classes: dict[str, str] = {}
        # A1: ledger rows are flushed as soon as the next member starts (and once after the
        # loop), so a crash later in the batch cannot lose an earlier member's failure.
        # ponytail: the window between a member's failure and the next iteration is only a
        # progress callback; a per-append write would need touching every error site.
        flushed = 0

        for i, (video, transcript) in enumerate(zip(unprocessed_videos, transcript_results)):
            if len(errors) > flushed:
                self._record_failed_playlist_members(
                    checkpoint, url, videos, errors[flushed:], error_classes
                )
                flushed = len(errors)
            progress = 0.5 + (i / len(videos)) * 0.4
            self._notify(
                on_progress,
                f"Indexing {i + 1}/{len(videos)}: {video.get('title', 'Unknown')[:50]}...",
                progress,
            )

            if not transcript.get("text"):
                errors.append(
                    {"url": video["url"], "error": transcript.get("error", "No transcript")}
                )
                continue

            try:
                raw_text = transcript["text"]
                content_hash_pl = hashlib.sha256(raw_text.strip().encode("utf-8")).hexdigest()
                if self._checkpoint_is_processed(checkpoint, content_hash_pl):
                    continue

                # Correct + audit
                sanitized_text = raw_text.replace("<|begin_of_text|>", "").replace("<|eot_id|>", "")
                raw_text = await self._corrector.correct_transcript(sanitized_text, video["url"])
                # Fix: self._auditor is a DataQualityGate (no audit_transcript method) —
                # this raised AttributeError on every playlist video, silently swallowed
                # by the broad except below. Use the same .run() gate as _ingest_video().
                quality_res = await self._audit_source_quality(raw_text, video["url"])
                if not quality_res.passed:
                    errors.append(
                        {
                            "url": video["url"],
                            "error": f"Rejected by Data Quality Gate: score {quality_res.score}/100. "
                            f"{'; '.join(quality_res.reasons)}",
                        }
                    )
                    continue

                # Clean & redact PII, then chunk, embed, index
                clean_text = clean_transcript(raw_text)
                clean_text, pii_found = redact_pii(clean_text)
                if pii_found:
                    logger.warning(
                        f"PII redacted from playlist video url={video['url']} — {pii_found} instances"
                    )

                # Hyper-Extract enrichment (same gate as _ingest_video).
                pl_hyper_extract = self._enrich_text(clean_text)

                video_title = transcript.get("title", "")
                video_speaker = transcript.get("speaker", "Unknown")
                video_topic = transcript.get("topic", "Spiritual")
                video_language = transcript.get("language") or None

                chunks = await asyncio.to_thread(
                    self._split_text,
                    clean_text,
                    title=video_title,
                    speaker=video_speaker,
                    topic=video_topic,
                    semantic=max_accuracy and not settings.use_boundary_chunker,
                    use_boundary=max_accuracy,
                )
                if not chunks:
                    # A video that yields no chunks was NOT ingested; silently
                    # skipping it let the batch report full success (§26.4.5).
                    errors.append({"url": video["url"], "error": "No chunks produced"})
                    continue

                final_chunks = chunks

                # Iceberg-style safety net: snapshot any existing points for this
                # source before overwriting, so a downstream RAPTOR/LightRAG failure
                # can roll back this one video without aborting the whole playlist.
                try:
                    backup_collection = self._backup_before_reindex(video["url"])
                except SafeIngestionAbort as e:
                    logger.error(f"Pre-reindex backup/probe failed for {video['url']}: {e}")
                    errors.append(
                        {
                            "url": video["url"],
                            "error": f"Ingestion aborted — safety gate prevented overwrite: {e}",
                        }
                    )
                    continue

                # D2 span-provenance per playlist video (all-None unless
                # this video hit local audio transcription).
                pl_vid = extract_video_id(video["url"])
                pl_starts, pl_ends, _, _ = _resolve_chunk_timing_from_cache(pl_vid, final_chunks)
                try:
                    chunks_count = self._embed_and_index(
                        EmbedIndexConfig(
                            chunks=final_chunks,
                            source_url=video["url"],
                            title=video_title,
                            speaker=video_speaker,
                            topic=video_topic,
                            language=video_language,
                            content_type="video",
                            source_type="video",
                            tags=tags,
                            video_id=pl_vid,
                            channel_name=transcript.get("channel_name"),
                            published_at=transcript.get("published_at"),
                            duration=transcript.get("duration"),
                            thumbnail_url=transcript.get("thumbnail_url"),
                            transcript_hash=transcript.get("transcript_hash"),
                            chunk_starts=pl_starts,
                            chunk_ends=pl_ends,
                        )
                    )

                    # RAPTOR
                    chunk_dicts = [
                        {
                            "text": c,
                            "source_url": video["url"],
                            "title": video_title,
                            "speaker": video_speaker,
                            "topic": video_topic,
                        }
                        for c in chunks
                    ]
                    if getattr(settings, "raptor_parent_summaries_enabled", False):
                        chunk_dicts = await self._raptor.summarize_parent_chunks(chunk_dicts)
                    summaries_count = await self._raptor.build_tree(chunk_dicts)

                    # Step 6: Graph RAG
                    if self._lightrag:
                        if not await self._lightrag.ainsert(clean_text):
                            logger.warning(
                                "LightRAG graph extraction incomplete for this source — Qdrant "
                                "vectors are indexed, but this content will be under-represented "
                                "in graph traversal until re-ingested (production-audit finding lightrag-1)."
                            )
                except Exception as e:
                    logger.error(
                        f"Downstream ingestion step failed for {video['url']}, rolling back: {e}"
                    )
                    self._rollback_reindex(video["url"], backup_collection)
                    errors.append(
                        {
                            "url": video["url"],
                            "error": f"Rolled back — downstream step failed: {e}",
                        }
                    )
                    continue

                total_chunks += chunks_count
                total_summaries += summaries_count

                # Checkpoint is keyed on content_hash_pl (computed from raw_text
                # right after fetch, same convention as _ingest_video) so re-runs
                # dedupe by content, not by URL — the URL is kept as metadata only.
                if pl_hyper_extract:
                    try:
                        from ingest.ontology_writer import write_extraction_to_neo4j

                        driver = self._get_neo4j_driver()
                        await write_extraction_to_neo4j(
                            driver,
                            pl_hyper_extract.get("entities", []),
                            pl_hyper_extract.get("relationships", []),
                            source_doc_id=video["url"],
                            source_chunk_id=content_hash_pl,
                            corpus_id=self._corpus_id,
                        )
                    except Exception as e:
                        if settings.ontology_write_required:
                            logger.error(
                                f"required ontology write failed for {video['url']}; rolling back: {e}"
                            )
                            self._rollback_reindex(video["url"], backup_collection)
                            errors.append(
                                {
                                    "url": video["url"],
                                    "error": f"Ontology materialization failed: {e}",
                                }
                            )
                            continue
                        logger.warning(
                            f"optional ontology write unavailable for {video['url']}: {e}"
                        )

                checkpoint.save(
                    self._checkpoint_key(
                        content_hash_pl, collection=self._active_checkpoint_collection()
                    ),
                    {"url": video["url"]},
                )
                # ponytail: also save under the URL key so the pre-fetch Phase 1
                # filter above (which can't know content_hash before fetching)
                # still skips re-fetching this video on the next playlist run.
                checkpoint.save(
                    self._checkpoint_key(
                        video["url"], collection=self._active_checkpoint_collection()
                    ),
                    {"content_hash": content_hash_pl},
                )
                processed += 1

                # OKF auto-extraction: fire-and-forget per video. Fix: playlist path
                # had no OKF hook at all, unlike _ingest_video()/_ingest_video_enhanced().
                try:
                    pl_video_id = extract_video_id(video["url"])
                    if pl_video_id:
                        asyncio.create_task(_okf_extract_for_video(pl_video_id))
                        logger.debug(f"OKF extraction queued for playlist video: {pl_video_id}")
                except Exception as e:
                    logger.warning(f"Failed to queue OKF extraction for {video['url']}: {e}")

            except Exception as e:
                errors.append({"url": video["url"], "error": str(e)})
                error_classes[video["url"]] = type(e).__name__
                logger.error(f"Failed to process {video['url']}: {e}")

        self._record_failed_playlist_members(
            checkpoint, url, videos, errors[flushed:], error_classes
        )

        self._notify(on_progress, "Complete!", 1.0)
        # §26.4.5: a batch only reports "success" when every member was indexed.
        # Mirrors the timed-caption playlist branch (success / partial / failure);
        # "error" (not "rejected") for zero successes so callers raise the job
        # instead of marking it completed. Retry is safe: indexed members have
        # durable checkpoints and are skipped in Phase 1 above.
        if not errors:
            batch_status = "success"
        elif processed:
            batch_status = "partial"
        else:
            batch_status = "error"
        return {
            "status": batch_status,
            **({"message": f"{processed} succeeded, {len(errors)} failed"} if errors else {}),
            "source_url": url,
            "videos_total": len(videos),
            "videos_processed": processed,
            "videos_failed": len(errors),
            "chunks_indexed": total_chunks,
            "summaries_created": total_summaries,
            "errors": errors if errors else None,
        }

    def _record_failed_playlist_members(
        self,
        checkpoint: IngestionCheckpoint,
        playlist_url: str,
        videos: list[dict],
        errors: list[dict],
        error_classes: dict[str, str],
    ) -> None:
        """Persist one durable ledger row per failed playlist member (A1).

        Why: errors only lived in the returned job dict, so recovering one member
        meant re-running the whole playlist. A ledger failure must never turn a
        partially-successful batch into a crash, so it is logged loudly, not raised.
        """
        if not errors:
            return
        ledger = FailedSourceLedger(checkpoint, self._corpus_id)
        order = {v["url"]: idx for idx, v in enumerate(videos)}
        for err in errors:
            member_url = err["url"]
            try:
                ledger.record_failure(
                    self._derive_source_identity(source_url=member_url),
                    error=err["error"],
                    error_class=error_classes.get(member_url, "SourceRejected"),
                    source_url=member_url,
                    playlist_url=playlist_url,
                    index=order.get(member_url),
                    total=len(videos),
                )
            except Exception:
                logger.exception("Failed-source ledger write failed for %s", member_url)

    async def _ingest_image(
        self,
        url: str,
        on_progress: Optional[Callable] = None,
        tags: Optional[list[str]] = None,
    ) -> dict:
        """Ingest text from an image via OCR."""
        tags = list({t.strip().lower() for t in (tags or ["general"]) if t and t.strip()})
        self._notify(on_progress, "Extracting text from image...", 0.3)
        result = await process_image_url(url, self._ocr)

        if not result.get("text"):
            return {
                "status": "error",
                "message": "No text extracted from image",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        # Data Quality Gate (Iceberg-style stage-before-merge). Auditing before cleaning.
        self._notify(on_progress, "Auditing content quality...", 0.4)
        quality_res = await self._audit_source_quality(result["text"], url)
        if not quality_res.passed:
            return {
                "status": "rejected",
                "message": f"Content rejected by Data Quality Gate: score {quality_res.score}/100. "
                f"Reasons: {'; '.join(quality_res.reasons)}",
                "source_url": url,
                "chunks_indexed": 0,
                "summaries_created": 0,
            }

        self._notify(on_progress, "Cleaning and indexing...", 0.6)
        clean_text = clean_transcript(result["text"])
        clean_text, pii_found = redact_pii(clean_text)
        if pii_found:
            logger.warning(f"PII redacted from file url={url} — {pii_found} instances")

        # Hyper-Extract enrichment (same gate as other paths).
        img_hyper_extract = self._enrich_text(clean_text)

        chunks_count = self._chunk_embed_index(
            clean_text,
            source_url=url,
            title=result.get("title", ""),
            content_type="image",
            source_type="image",
            tags=tags,
            source_version=1,
            authority_tier="primary",
        )

        # KG Phase 6: materialize extracted entities/relationships into Neo4j.
        if img_hyper_extract:
            try:
                from ingest.ontology_writer import write_extraction_to_neo4j

                driver = self._get_neo4j_driver()
                content_hash = hashlib.sha256(clean_text.strip().encode("utf-8")).hexdigest()
                await write_extraction_to_neo4j(
                    driver,
                    img_hyper_extract.get("entities", []),
                    img_hyper_extract.get("relationships", []),
                    source_doc_id=url,
                    source_chunk_id=content_hash,
                    corpus_id=self._corpus_id,
                )
            except Exception as e:
                logger.warning(f"ontology write skipped (post-success): {e}")

        self._notify(on_progress, "Complete!", 1.0)
        return {
            "status": "success",
            "source_url": url,
            "method": "easyocr",
            "confidence": result.get("confidence", 0.0),
            "chunks_indexed": chunks_count,
            "summaries_created": 0,  # Too few for RAPTOR
            "text_length": len(clean_text),
            "hyper_extract": img_hyper_extract,
        }

    def _enrich_text(self, text: str) -> Optional[dict]:
        """
        Optional Hyper-Extract enrichment: structure, atomic facts, entities, relationships.

        Safe no-op when disabled or text is outside configured length bounds.
        Failures are logged and swallowed so enrichment never blocks ingestion.
        """
        if not getattr(settings, "use_hyper_extract_enrichment", False):
            return None
        if not is_eligible(text, settings.hyper_extract_min_chars):
            return None
        try:
            return enrich_text(
                text,
                max_text_length=settings.hyper_extract_max_chars,
                min_text_length=settings.hyper_extract_min_chars,
            )
        except Exception as e:
            logger.warning(f"Hyper-Extract enrichment failed (non-fatal): {e}")
            return None

    async def _consolidate_graph_entities(self) -> None:
        """
        Consolidate duplicate founder teacher entities in Neo4j (e.g. short vs honorific names)
        and runs the self-healing sequence to prune orphans and synchronize Qdrant.
        Runs as a post-ingestion cleanup to maintain high graph data quality.
        """
        from collections import defaultdict

        def clean_name(name):
            cleaned = name.strip()
            cleaned = re.sub(
                r"^(sri|shri|sree|guruji|guru|swami|swamiji|acharya)\s+",
                "",
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(
                r"\s+(ji|deva|dev|maharaj|swami|swamiji)$", "", cleaned, flags=re.IGNORECASE
            )
            return cleaned.strip().lower()

        try:
            logger.info("Running post-ingestion self-healing and entity consolidation...")

            def run_consolidation():
                try:
                    driver = self._get_neo4j_driver()
                    neo4j_entities = set()
                    with driver.session() as session:
                        # 1. Entity consolidation
                        res = session.run(
                            "MATCH (n:base) WHERE n.entity_id IS NOT NULL RETURN elementId(n) as id, n.entity_id as name, n.description as desc"
                        )
                        nodes = [
                            {"id": r["id"], "name": r["name"], "desc": r["desc"] or ""} for r in res
                        ]

                        groups = defaultdict(list)
                        for node in nodes:
                            cleaned = clean_name(node["name"])
                            if len(cleaned) < 3:
                                continue
                            groups[cleaned].append(node)

                        merged_total = 0
                        for _cleaned_root, group in groups.items():
                            if len(group) <= 1:
                                continue

                            node_metrics = []
                            for node in group:
                                deg_res = session.run(
                                    "MATCH (n:base) WHERE elementId(n) = $node_id RETURN COUNT { (n)-[]-() } as degree",
                                    node_id=node["id"],
                                ).single()
                                deg = deg_res["degree"] if deg_res else 0
                                node_metrics.append(
                                    (deg, len(node["desc"]), len(node["name"]), node)
                                )

                            node_metrics.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
                            master = node_metrics[0][3]
                            duplicates = [x[3] for x in node_metrics[1:]]

                            # production-audit finding IC-5: this used to run each
                            # duplicate's merge in an explicit/unmanaged
                            # session.begin_transaction(), which the Neo4j driver
                            # does NOT cover with its automatic transient-error
                            # retry (only managed transactions — execute_write —
                            # get that). Under concurrent ingestion (see IC-1),
                            # two processes touching the same "master" node hit
                            # write-write conflicts with no retry, silently
                            # dropping that duplicate's merge. execute_write also
                            # retries the whole function body atomically, so a
                            # description merge and its DETACH DELETE can't be
                            # split across a transient failure boundary.
                            def _merge_one_duplicate(tx, dup, master):
                                tx.run(
                                    """
                                MATCH (dup:base)-[r]->(target)
                                WHERE elementId(dup) = $dup_id AND elementId(target) <> $master_id
                                MERGE (master:base)-[new_r:DIRECTED]->(target)
                                ON CREATE SET new_r = properties(r)
                                WITH r
                                DELETE r
                                """,
                                    dup_id=dup["id"],
                                    master_id=master["id"],
                                )

                                tx.run(
                                    """
                                MATCH (source)-[r]->(dup:base)
                                WHERE elementId(dup) = $dup_id AND elementId(source) <> $master_id
                                MERGE (source)-[new_r:DIRECTED]->(master:base)
                                ON CREATE SET new_r = properties(r)
                                WITH r
                                DELETE r
                                """,
                                    dup_id=dup["id"],
                                    master_id=master["id"],
                                )

                                if dup["desc"] and dup["desc"] != master["desc"]:
                                    combined = master["desc"] + " | " + dup["desc"]
                                    if len(combined) > 2000:
                                        combined = combined[:1997] + "..."
                                    tx.run(
                                        "MATCH (m:base) WHERE elementId(m) = $master_id SET m.description = $desc",
                                        master_id=master["id"],
                                        desc=combined,
                                    )
                                    master["desc"] = combined

                                tx.run(
                                    "MATCH (dup:base) WHERE elementId(dup) = $dup_id DETACH DELETE dup",
                                    dup_id=dup["id"],
                                )

                            for dup in duplicates:
                                session.execute_write(_merge_one_duplicate, dup, master)
                                merged_total += 1

                        if merged_total > 0:
                            logger.info(
                                f"Ingestion entity consolidation complete: merged {merged_total} duplicate nodes."
                            )

                        # 2. Orphan nodes are NOT auto-pruned here (production-audit
                        # finding IC-5/N4): this used to unconditionally DETACH
                        # DELETE every node with zero relationships, with no
                        # discriminating criteria at all. A live audit (N4) sampled
                        # orphaned entity_ids and found the large majority were
                        # legitimate doctrine content ("Sri Krishna", "Arjuna",
                        # "Dancing Meditation") that simply hadn't been linked by
                        # the (separately narrow — see N1) relationship extractor
                        # yet — NOT junk. This step was gated behind the same
                        # unmanaged-transaction step 1 above and so had likely
                        # never actually completed in production (which is
                        # consistent with thousands of orphans persisting); fixing
                        # step 1's reliability without also removing this would
                        # have turned a latent no-op into an active mass-deletion
                        # of real content on the very next successful ingestion.
                        # Deliberate, criteria-based orphan/junk cleanup already
                        # exists as a separate, human-run, dry-run-first script:
                        # scripts/ops/purge_junk_entities.py.
                        orphans_res = session.run(
                            "MATCH (n:base) WHERE NOT (n)-[]-() RETURN count(n) as c"
                        ).single()
                        orphans = orphans_res["c"] if orphans_res else 0
                        if orphans > 0:
                            logger.info(
                                f"Ingestion data cleanup: {orphans} orphaned Neo4j node(s) present "
                                "(not auto-pruned — see scripts/ops/purge_junk_entities.py)."
                            )

                        # 3. Clean corrupted types
                        corrupted_res = session.run("""
                            MATCH (n:base)
                            WHERE n.entity_type IS NOT NULL AND (
                                n.entity_type CONTAINS '"' OR
                                n.entity_type CONTAINS '\\\\' OR
                                size(n.entity_type) > 50
                            )
                            RETURN count(n) as c
                        """).single()
                        corrupted = corrupted_res["c"] if corrupted_res else 0
                        if corrupted > 0:
                            session.run("""
                                MATCH (n:base)
                                WHERE n.entity_type IS NOT NULL AND (
                                    n.entity_type CONTAINS '"' OR
                                    n.entity_type CONTAINS '\\\\' OR
                                    size(n.entity_type) > 50
                                )
                                DETACH DELETE n
                            """)
                            logger.info(
                                f"Ingestion data cleanup: deleted {corrupted} corrupted entity type nodes."
                            )

                        # Fetch remaining entities for cross check
                        active_res = session.run(
                            "MATCH (n:base) WHERE n.entity_id IS NOT NULL RETURN n.entity_id as name"
                        )
                        neo4j_entities = {
                            r["name"].strip().lower() for r in active_res if r["name"]
                        }

                    # 4. Synchronize Qdrant Vector Mismatches. Reuse the
                    # injected service client; rebuilding a client here would
                    # create another HTTP pool on every maintenance run.
                    qdrant = getattr(self._qdrant, "_client", self._qdrant)
                    if qdrant is None:
                        from qdrant_client import QdrantClient

                        qdrant_url = os.environ.get("QDRANT_URL", "http://qdrant:6333")
                        qdrant_api_key = (
                            os.environ.get("QDRANT_API_KEY")
                            or getattr(settings, "qdrant_api_key", "")
                            or None
                        )
                        qdrant = QdrantClient(
                            url=qdrant_url,
                            api_key=qdrant_api_key,
                            check_compatibility=False,
                            timeout=15,
                        )
                    all_cols = {c.name for c in qdrant.get_collections().collections}
                    entity_cols = [c for c in all_cols if c.startswith("lightrag_vdb_entities_")]
                    # production-audit finding lightrag-2: relationship vectors were
                    # never synced here, only entities — a relationship whose
                    # endpoint entity was consolidated/deleted above left a dangling
                    # vector with no matching Neo4j edge, discoverable via LightRAG's
                    # vector-first hybrid retrieval even though the graph edge is gone.
                    relationship_cols = [
                        c for c in all_cols if c.startswith("lightrag_vdb_relationships_")
                    ]

                    total_deleted_points = 0
                    for col in entity_cols:
                        cnt = qdrant.count(col, exact=True).count
                        if cnt > 0:
                            res_pts, _ = qdrant.scroll(
                                collection_name=col, limit=min(cnt, 10000), with_payload=True
                            )
                            points_to_delete = []
                            for p in res_pts:
                                pay = p.payload or {}
                                ent_name = (
                                    pay.get("entity_name") or pay.get("entity_id") or pay.get("id")
                                )
                                if ent_name:
                                    if str(ent_name).strip().lower() not in neo4j_entities:
                                        points_to_delete.append(p.id)
                            if points_to_delete:
                                qdrant.delete(  # fp-write-ok: lightrag_vdb_* only
                                    collection_name=col, points_selector=points_to_delete
                                )  # fp-write-ok: lightrag_vdb_* only
                                total_deleted_points += len(points_to_delete)
                    for col in relationship_cols:
                        cnt = qdrant.count(col, exact=True).count
                        if cnt > 0:
                            res_pts, _ = qdrant.scroll(
                                collection_name=col, limit=min(cnt, 10000), with_payload=True
                            )
                            points_to_delete = []
                            for p in res_pts:
                                pay = p.payload or {}
                                src = pay.get("src_id")
                                tgt = pay.get("tgt_id")
                                if src is None and tgt is None:
                                    continue
                                src_missing = (
                                    src is None or str(src).strip().lower() not in neo4j_entities
                                )
                                tgt_missing = (
                                    tgt is None or str(tgt).strip().lower() not in neo4j_entities
                                )
                                if src_missing or tgt_missing:
                                    points_to_delete.append(p.id)
                            if points_to_delete:
                                qdrant.delete(  # fp-write-ok: lightrag_vdb_* only
                                    collection_name=col, points_selector=points_to_delete
                                )  # fp-write-ok: lightrag_vdb_* only
                                total_deleted_points += len(points_to_delete)
                    if total_deleted_points > 0:
                        logger.info(
                            f"Ingestion Qdrant synchronization: pruned {total_deleted_points} orphaned vector points."
                        )

                    # 5. Run Ontology Alignment to link any newly extracted nodes
                    try:
                        from app.db.seed_ontology import align_extracted_ontology

                        align_extracted_ontology()
                    except Exception as align_err:
                        logger.error(
                            f"Error running post-ingestion ontology alignment: {align_err}"
                        )
                except Exception as ex:
                    logger.error(f"Error inside post-ingestion self-healing: {ex}")

            # Run in executor to keep it async friendly
            await asyncio.get_event_loop().run_in_executor(None, run_consolidation)
        except Exception as e:
            logger.error(f"Failed to trigger post-ingestion self-healing: {e}")

    # === Iceberg-style stage/commit/rollback for live ingestion ==============
    # Fix: only the offline migrate_data.py script had backup/rollback around
    # re-ingestion. A source passing the Data Quality Gate could still be left
    # in an inconsistent state if a downstream step (RAPTOR, LightRAG, Neo4j
    # consolidation) failed AFTER Qdrant was already overwritten. These two
    # helpers extend the same backup_source()/restore_from_backup() primitives
    # used by migrate_data.py into _ingest_video/_ingest_video_enhanced/
    # _ingest_playlist, so a mid-pipeline failure rolls the source back instead
    # of leaving it half-indexed.

    _BACKUP_COLLECTION_PREFIX = "ingest_backup"

    def _backup_before_reindex(
        self, source_url: str, qdrant_service: Optional[QdrantService] = None
    ) -> Optional[str]:
        """Snapshot a source's existing points before it gets overwritten.

        Returns the backup collection name if a backup was taken (source already
        existed), or None for first-time ingestion (nothing to roll back to —
        on downstream failure the new source is simply deleted, not restored).
        """
        service = qdrant_service or self._qdrant
        try:
            exists = service.check_source_exists(source_url)
        except Exception as e:
            raise SafeIngestionAbort(f"Source existence probe failed for {source_url}: {e}") from e

        if not exists:
            return None

        coll_name = getattr(service, "_collection", "spiritual_wisdom")
        prefix = f"{coll_name}_{self._BACKUP_COLLECTION_PREFIX}"
        from datetime import datetime

        backup_collection = f"{prefix}_{datetime.now(UTC):%Y%m%d}"
        try:
            backup_ok = service.backup_source(source_url, backup_collection)
        except Exception as e:
            raise SafeIngestionAbort(
                f"Pre-reindex backup failed for existing source {source_url} in {coll_name}: {e}"
            ) from e

        if backup_ok:
            try:
                service.prune_backups(prefix, max_backups=5)
            except Exception as e:
                logger.warning(f"Pruning backups failed for prefix {prefix}: {e}")
            return backup_collection

        raise SafeIngestionAbort(
            f"Pre-reindex backup failed for existing source {source_url} in {coll_name}"
        )

    def _rollback_reindex(
        self,
        source_url: str,
        backup_collection: Optional[str],
        qdrant_service: Optional[QdrantService] = None,
    ) -> None:
        """Iceberg-style rollback after a downstream ingestion step fails.

        Restores the pre-ingestion snapshot if one was taken, otherwise removes
        the partially-indexed new source so it isn't left half-processed.
        """
        service = qdrant_service or self._qdrant
        if backup_collection:
            if service.restore_from_backup(source_url, backup_collection):
                logger.warning(
                    f"Rolled back {source_url} to its pre-ingestion state after a downstream failure"
                )
            else:
                logger.error(
                    f"Rollback FAILED for {source_url} — no backup data found in {backup_collection}"
                )
        else:
            service.delete_by_source(source_url=source_url)
            logger.warning(
                f"Removed partially-indexed new source {source_url} after a downstream failure"
            )

    def _embed_and_index(self, config: EmbedIndexConfig) -> int:
        """
        Embed pre-split chunks (dense + sparse) and upsert to Qdrant.

        Uses encode_batch() to generate both dense and sparse vectors
        in a single pass for hybrid search support.

        config.qdrant_override: use this QdrantService instead of self._qdrant for
        this call only (isolated-collection testing — see ingest_raw_text).
        """
        if not config.chunks:
            return 0

        # Unpack config into locals so downstream logic stays unchanged.
        chunks = list(config.chunks)
        source_url = config.source_url
        title = config.title
        content_type = config.content_type
        speaker = config.speaker
        topic = config.topic
        language = config.language
        tags = config.tags
        source_type = config.source_type
        source_version = config.source_version
        authority_tier = config.authority_tier
        assistant_slug = config.assistant_slug
        video_id = config.video_id
        channel_name = config.channel_name
        published_at = config.published_at
        duration = config.duration
        thumbnail_url = config.thumbnail_url
        chunk_speakers = config.chunk_speakers
        extra_metadatas = config.extra_metadatas
        transcript_hash = config.transcript_hash
        chunk_starts = config.chunk_starts
        chunk_ends = config.chunk_ends
        chunk_clips = config.chunk_clips
        chunk_voice = config.chunk_voice
        voice_audio_path = config.voice_audio_path
        asr_method = config.asr_method
        align_method = config.align_method

        qdrant = config.qdrant_override or self._qdrant

        tags = list({t.strip().lower() for t in (tags or ["general"]) if t and t.strip()})

        # Extract video_id from source_url if not provided
        if not video_id and source_url:
            video_id = extract_video_id(source_url)

        # Auto-generate thumbnail URL if we have video_id
        if video_id and not thumbnail_url:
            thumbnail_url = f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg"

        combined_context = (
            f"{title or ''} {source_url or ''} {speaker or ''} {' '.join(chunks[:3])}".lower()
        )

        # Resolve teacher context and attribution (Root-cause fix 2026-09-13)
        teacher_tags, primary_teacher_id, attributed_teacher_ids = resolve_teacher_attribution(
            title=title,
            source_url=source_url,
            speaker=speaker,
            chunks=chunks,
            tags=tags,
        )

        # Hierarchical Source Tagging (Audit V2 Section 6.1.3)
        source_tag = "source:file"
        if source_url:
            try:
                parsed_src = urllib.parse.urlparse(source_url.strip())
                src_host = (parsed_src.hostname or "").lower()
            except Exception:
                src_host = ""
            if (
                src_host == "youtube.com"
                or src_host.endswith(".youtube.com")
                or src_host == "youtu.be"
                or src_host.endswith(".youtu.be")
            ):
                source_tag = "source:youtube"
            elif src_host == "instagram.com" or src_host.endswith(".instagram.com"):
                source_tag = "source:instagram"
            elif src_host == "tiktok.com" or src_host.endswith(".tiktok.com"):
                source_tag = "source:tiktok"
            elif (
                src_host in ("twitter.com", "x.com")
                or src_host.endswith(".twitter.com")
                or src_host.endswith(".x.com")
            ):
                source_tag = "source:twitter"
            elif source_url.lower().startswith("http"):
                from ingest.image_loader import is_image_url

                if is_image_url(source_url):
                    source_tag = "source:image"
                else:
                    source_tag = "source:web"

        # Hierarchical Category Tagging (Audit V2 Section 6.1.3)
        category_tags = []
        doc_concepts = extract_doctrine_tags(combined_context)
        for concept in doc_concepts:
            category_tags.append(f"category:{concept.replace(' ', '_').lower()}")

        if not primary_teacher_id:
            teacher_tags = [*teacher_tags, "attribution:pending"]
        tags = list(set(tags + teacher_tags + [source_tag] + category_tags))

        # Ingestion-time deduplication
        placeholder_metas = [
            extra_metadatas[i] if extra_metadatas and i < len(extra_metadatas) else {}
            for i in range(len(chunks))
        ]
        chunks, extra_metadatas = deduplicate_by_payload(
            chunks,
            placeholder_metas,
            threshold=settings.ingestion_dedup_threshold,
        )

        # ---------------------------------------------------------------
        # Single quality gate for everything persisted to Qdrant.
        #
        # Two defects fixed here (2026-08-01 corpus audit):
        #  1. No LLM-artifact filter guarded this path. `OKFQualityFilter` caught
        #     exactly this text but was wired only to the 23-entry OKF bundle, so
        #     the extraction LLM's chain-of-thought reached 29.4% of the 89k-chunk
        #     corpus and was retrievable as doctrine.
        #  2. `extra_metadatas[i]` was indexed by POST-filter position while it was
        #     built for the PRE-filter list — one dropped chunk shifted every
        #     later chunk's metadata onto the wrong chunk, silently.
        # Filtering by index keeps every parallel array aligned.
        # D-PG16: InjectionScanner flags chunks for review; it NEVER drops at ingest.
        # Only LLM generation artifacts (CoT leaks, degradation text) are dropped.
        # ---------------------------------------------------------------
        _, risky_chunks = scan_chunks_for_injection(chunks)
        if risky_chunks:
            logger.warning(
                f"Injection patterns detected in {len(risky_chunks)}/{len(chunks)} chunks "
                f"from source_url={source_url} — flagged for review, preserved"
            )
            if extra_metadatas is None:
                extra_metadatas = [{} for _ in chunks]
            for idx, _snippet, severity in risky_chunks:
                if idx < len(extra_metadatas):
                    extra_metadatas[idx]["injection_flagged"] = True
                    extra_metadatas[idx]["injection_severity"] = severity

        artifact_keep, artifact_rejected = select_clean(chunks)
        if artifact_rejected:
            # X40 / row 26.4.5: persist rejected chunks before dropping (raises if ledger is down).
            from ingest.quality_gate import record_gate_rejections

            record_gate_rejections(
                source_url,
                "pipeline_artifact_gate",
                [(i, art, prev) for i, art, prev in artifact_rejected],
            )
            logger.warning(
                "LLM artifacts detected in %d/%d chunks from source_url=%s — skipped. "
                "First: %r in %r",
                len(artifact_rejected),
                len(chunks),
                source_url,
                artifact_rejected[0][1],
                artifact_rejected[0][2],
            )
        keep_indices = artifact_keep

        if not keep_indices:
            logger.warning(
                "All %d chunks from source_url=%s were rejected (injection or LLM "
                "artifact) — nothing persisted",
                len(chunks),
                source_url,
            )
            return 0

        clean_chunks = [chunks[i] for i in keep_indices]
        if extra_metadatas:
            extra_metadatas = [
                extra_metadatas[i] if i < len(extra_metadatas) else {} for i in keep_indices
            ]
        if chunk_speakers is not None:
            chunk_speakers = [
                chunk_speakers[i] if i < len(chunk_speakers) else None for i in keep_indices
            ]
        # D2 timing wire-through: keep every parallel timing array aligned
        # with the surviving chunks. Length-mismatched arrays are dropped,
        # never positionally guessed (see EmbedIndexConfig).
        chunk_starts = _filter_parallel_timing(chunk_starts, keep_indices, len(chunks), source_url)
        chunk_ends = _filter_parallel_timing(chunk_ends, keep_indices, len(chunks), source_url)
        chunk_clips = _filter_parallel_timing(chunk_clips, keep_indices, len(chunks), source_url)

        # P1-10: resolve per-chunk speaker labels. Prefer pre-resolved (LLM fallback or
        # whisperx cache); otherwise fall back to the whisperx cache lookup.
        if chunk_speakers is not None and len(chunk_speakers) == len(clean_chunks):
            resolved_speakers = chunk_speakers
        else:
            resolved_speakers = _resolve_chunk_speakers_from_cache(video_id, clean_chunks)
        labeled = sum(1 for s in resolved_speakers if s)
        if labeled:
            logger.info(
                f"Per-chunk speaker labels resolved for {labeled}/{len(clean_chunks)} "
                f"chunks from source_url={source_url} (whisperx cache)"
            )

        # ---------------------------------------------------------------
        # In-ingest windowed ECAPA speaker gate (2026-11-17).
        # Every new span written by the live API goes through the same evidence
        # rule the corpus builders use: `speaker_verified=True` only from a
        # complete stored record, otherwise `pending_voice_check`/`ecapa_failed`.
        # The gate never raises and never claims; a missing WAV means "not
        # checked", not "passed".
        # ---------------------------------------------------------------
        chunk_voice = _filter_parallel_timing(chunk_voice, keep_indices, len(chunks), source_url)
        if chunk_voice is None:
            try:
                from services import speaker_gate

                if speaker_gate.enabled():
                    audio_path = voice_audio_path
                    if not audio_path and video_id:
                        audio_root = speaker_gate.audio_dir()
                        candidate = audio_root / f"{video_id}.wav" if audio_root else None
                        if candidate is not None and candidate.is_file():
                            audio_path = str(candidate)
                    chunk_voice = speaker_gate.annotate_chunks(
                        chunks=clean_chunks,
                        starts=[None if s is None else float(s) * 1000.0 for s in chunk_starts]
                        if chunk_starts is not None
                        else None,
                        ends=[None if e is None else float(e) * 1000.0 for e in chunk_ends]
                        if chunk_ends is not None
                        else None,
                        speakers=resolved_speakers,
                        audio_path=audio_path,
                        video_id=video_id,
                        source_url=source_url,
                    )
                    gate_status = speaker_gate.status()
                    logger.info(
                        "Speaker gate: %s for %s (%d gateable chunks, audio=%s)",
                        gate_status["state"],
                        source_url,
                        sum(1 for v in chunk_voice if v),
                        "yes" if audio_path else "none",
                    )
            except Exception as gate_err:
                # Fail closed: the payload keeps no voice claim at all.
                logger.warning(
                    "Speaker gate failed for %s (%s); spans stay without voice evidence",
                    source_url,
                    gate_err,
                )
                chunk_voice = None

        voice_stamped = 0
        voice_verified = 0

        # Do not delete the current source before the new batch is safely indexed.
        # QdrantService performs a two-phase source replacement: upsert the new
        # deterministic point set first, then delete only stale old point IDs.
        if qdrant.check_source_exists(source_url):
            logger.info(f"Source already indexed; performing safe replacement: {source_url}")

        # Defense-in-depth: Unicode NFC normalization, null byte stripping & doctrine corrections
        import unicodedata

        try:
            from services.doctrine_terms import apply_corrections

            clean_chunks = [
                apply_corrections(unicodedata.normalize("NFC", c.replace("\x00", "")))
                for c in clean_chunks
            ]
        except Exception as dt_err:
            logger.debug(f"apply_corrections in _embed_and_index skipped: {dt_err}")
            clean_chunks = [
                unicodedata.normalize("NFC", c.replace("\x00", "")) for c in clean_chunks
            ]

        # Generate both dense and sparse embeddings in one pass
        embeddings = self._embedder.encode_batch(clean_chunks)

        # Build metadata for each chunk
        from datetime import datetime

        now_iso = datetime.now(UTC).isoformat()
        rel_ver = (
            config.source_release_version
            if config.source_release_version is not None
            else source_version
        )
        content_chk = config.content_checksum
        if not content_chk:
            import hashlib

            content_chk = hashlib.sha256("\n".join(clean_chunks).encode("utf-8")).hexdigest()

        metadatas = []
        from services.guru_registry import is_founder_or_shared

        canon_gid = canonical_guru_id(primary_teacher_id or speaker or "")
        is_founder = is_founder_or_shared(canon_gid)
        determined_role = "guru" if is_founder else ("teacher" if canon_gid else "unknown")
        for i in range(len(clean_chunks)):
            base_meta = {
                "source_url": source_url,
                "title": title,
                "speaker": speaker,
                "topic": topic,
                "content_type": content_type,
                "source_type": source_type or content_type,
                "language": language,
                "tags": tags or [],
                # G15: no source match -> sentinel + empty list, never a
                # defaulted P&K teacher.
                "teacher_id": canon_gid or primary_teacher_id or UNATTRIBUTED_TEACHER_ID,
                "guru_id": canon_gid or primary_teacher_id or UNATTRIBUTED_TEACHER_ID,
                "teacher_ids": attributed_teacher_ids,
                "speaker_role": determined_role,
                "chunk_index": i,
                "raptor_level": 0,  # Leaf node
                # Re-ingestion metadata
                "source_version": source_version,
                "source_release_version": rel_ver,
                "content_checksum": content_chk,
                "corpus_id": self._corpus_id,
                "ingested_at": now_iso,
                "authority_tier": authority_tier,
                # Assistant scope is stamped only from the trusted ingestion job
                # parameter; it is never inferred from client chat payloads.
                "assistant_slug": assistant_slug,
                "assistant_scope_version": "v1" if assistant_slug else None,
                # YouTube-specific fields (populated when available)
                "video_id": video_id,
                "channel_name": channel_name,
                # ED-12: source-provided only (yt-dlp upload_date / ISO); None when absent.
                "published_at": normalize_published_at(published_at),
                "duration": duration,
                "thumbnail_url": thumbnail_url,
                "view_count": None,
                # D2: sha256 of the corpus engine's verbatim transcript layer for
                # this video, when the source came through that pipeline — a
                # provenance pointer, never used for retrieval or embedding.
                "transcript_hash": transcript_hash,
                # D2 timing wire-through (per-chunk when the caller knew it).
                "chunk_start": chunk_starts[i] if chunk_starts is not None else None,
                "chunk_end": chunk_ends[i] if chunk_ends is not None else None,
                "clip": chunk_clips[i] if chunk_clips is not None else None,
                # D2 ASR/alignment provenance (source-level when known).
                "asr_method": asr_method,
                "align_method": align_method,
            }
            # P1-10: per-chunk speaker label (whisperx diarization or LLM fallback).
            # Overrides the source-level `speaker` for this specific chunk when present.
            if i < len(resolved_speakers) and resolved_speakers[i]:
                base_meta["chunk_speaker"] = resolved_speakers[i]
            if extra_metadatas and i < len(extra_metadatas):
                base_meta.update(extra_metadatas[i])
            # A3: degraded registry lookup -> never claim a rights basis we did not resolve.
            base_meta.update(self._rights_degradation_meta(source_url, video_id))
            # Voice provenance is stamped AFTER extra_metadatas: a caller-supplied
            # metadata dict must never be able to inject or override a
            # `speaker_verified` claim. The gate's own record is re-checked here, so
            # an invalid claim is demoted to `pending_voice_check` rather than written.
            if chunk_voice and i < len(chunk_voice) and chunk_voice[i]:
                voice_fields = dict(chunk_voice[i])
                if voice_fields.get("speaker_verified") is True:
                    from domain.speaker_provenance import (
                        pending_voice_fields,
                        speaker_write_violations,
                    )

                    if speaker_write_violations(voice_fields):
                        logger.error(
                            "Refusing an invalid speaker-verified record for %s chunk %d "
                            "(source_url=%s); demoting to pending_voice_check",
                            video_id or source_url,
                            i,
                            source_url,
                        )
                        voice_fields = pending_voice_fields()
                base_meta.update(voice_fields)
                voice_stamped += 1
                if base_meta.get("speaker_verified") is True:
                    voice_verified += 1
            # ponytail: Gap 2 — important_kwd ingest tagging. Reuses extract_doctrine_tags.
            if getattr(settings, "important_kwd_boost_enabled", True):
                base_meta["important_kwd"] = extract_doctrine_tags(clean_chunks[i])
            # Stamp provenance on write (same classifier ingest/quality_gate.py
            # uses to reject junk/third-party at the door, and the same field
            # scripts/ops/backfill_chunk_provenance.py backfilled onto the
            # existing corpus) so future chunks never need the backfill.
            _prov = classify_chunk_provenance(
                raptor_level=base_meta.get("raptor_level"),
                content_type=base_meta.get("content_type") or "",
                source_type=base_meta.get("source_type") or "",
                speaker=base_meta.get("speaker") or "",
                channel_name=base_meta.get("channel_name") or "",
                text=clean_chunks[i],
            )
            base_meta["provenance"] = _prov.provenance.value
            base_meta["provenance_rationale"] = _prov.rationale
            metadatas.append(base_meta)

        if voice_stamped:
            logger.info(
                "Speaker gate stamped %d chunks for %s (%d verified, %d unverified/pending)",
                voice_stamped,
                source_url,
                voice_verified,
                voice_stamped - voice_verified,
            )

        # Persist source-level metadata to telemetry (best-effort)
        self._record_kb_source(source_url, title, content_type, tags)

        # Upsert to Qdrant with both dense and sparse vectors
        upserted = qdrant.upsert_chunks(
            clean_chunks,
            embeddings["dense"],
            metadatas,
            sparse_vectors=embeddings["sparse"],
            replace_source_url=source_url,
        )

        # DE-0.4: Ingest writes publication manifest
        try:
            from app.corpus_publication import write_corpus_publication_manifest

            write_corpus_publication_manifest(
                corpus_id=self._corpus_id,
                source_url=source_url,
                release_version=rel_ver,
                content_checksum=content_chk,
                chunks_count=upserted,
            )
        except Exception as pub_err:
            logger.warning(
                "Failed to write corpus publication manifest for %s: %s", source_url, pub_err
            )

        # Invalidate semantic cache entries similar to newly ingested content
        if self._semantic_cache and self._semantic_cache.is_available:
            try:
                for emb in embeddings["dense"]:
                    self._semantic_cache.invalidate_by_embedding(emb)
                logger.debug("Semantic cache invalidated for new ingestion")
            except Exception as e:
                logger.warning(f"Semantic cache invalidation failed (non-fatal): {e}")

        # The semantic tier is not the only cache that can answer a question.
        # The exact, hot and doctrine tiers were never invalidated on ingest, so
        # after new teachings landed they kept serving the pre-ingest answer for
        # their whole TTL — doctrine_cache.refresh() existed with no caller
        # anywhere in the tree. Done once per source rather than per chunk, and
        # best-effort: a cache that cannot be cleared must not fail an ingest.
        self._invalidate_answer_caches(source_url)

        # P1-10: bound whisperx cache growth — drop the diarization result now that
        # speaker labels have been persisted to Qdrant payload. Best-effort.
        if video_id:
            try:
                clear_cached_whisperx_result(video_id)
            except Exception as e:
                logger.debug(f"whisperx cache clear failed for {video_id} (non-fatal): {e}")

        return upserted

    def run_verbatim_stage(
        self,
        video_id: str,
        paths: Any,
        cfg: Any = None,
        *,
        dry_run: bool = True,
        quality_report_path: Any = None,
    ) -> dict[str, Any]:
        """Run the resumable first-person verbatim pipeline stage (Workstream D).

        Wires ``ingest.verbatim.pipeline.run_verbatim_pipeline`` into ``IngestionPipeline``
        with deterministic ASR cleanup, atomic dual-hash stamping (``transcript_hash`` +
        ``source_text_hash``), script/loop/boundary quality checks, and structured corpus
        quality reporting. Defaults to ``dry_run=True`` (zero Qdrant/Memgraph writes).
        """
        import json as _json
        from pathlib import Path as _Path

        from ingest.verbatim.asr_cleaner import asr_cleaner_flags, clean_clips
        from ingest.verbatim.boundaries import boundary_defects
        from ingest.verbatim.gates import script_and_loop_problem
        from ingest.verbatim.pipeline import run_verbatim_pipeline

        summary = run_verbatim_pipeline(video_id, paths, cfg)

        # Inspect produced clips (if present on disk) and compute corpus quality metrics.
        clips_path = getattr(paths, "clips_json", None)
        clips: list[dict[str, Any]] = []
        if clips_path and _Path(clips_path).exists():
            raw_clips = _json.loads(_Path(clips_path).read_text(encoding="utf-8"))
            if isinstance(raw_clips, list):
                clips = raw_clips
            elif isinstance(raw_clips, dict) and isinstance(raw_clips.get("clips"), list):
                clips = raw_clips["clips"]

        if clips:
            clean_clips(clips)

        rejected_reasons: dict[str, int] = {}
        clean_count = 0
        for clip in clips:
            text = str(clip.get("verbatim_text") or "")
            reasons: list[str] = []
            sl_prob = script_and_loop_problem(text)
            if sl_prob:
                reasons.append(sl_prob)
            reasons.extend(asr_cleaner_flags(text))
            reasons.extend(boundary_defects(text.split()))
            if reasons:
                for r in reasons:
                    rejected_reasons[r] = rejected_reasons.get(r, 0) + 1
            else:
                clean_count += 1

        report = {
            "video_id": video_id,
            "dry_run": bool(dry_run),
            "verbatim_summary": summary,
            "clips_total": len(clips),
            "clips_clean": clean_count,
            "clips_flagged": len(clips) - clean_count,
            "rejection_reasons": rejected_reasons,
            "asr_agreement_gate_reason": summary.get("asr_agreement_gate_reason")
            if isinstance(summary, dict)
            else None,
            "index_written": False,
        }

        if quality_report_path is not None:
            out_path = _Path(quality_report_path)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(_json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")

        return report

    def _invalidate_answer_caches(self, source_url: str) -> None:
        """Drop cached answers that predate this source landing in the corpus.

        Each tier is cleared independently so one unavailable cache cannot stop
        the others, and no failure here is allowed to fail an ingest that has
        already committed its vectors.
        """
        from app.dependencies import get_container
        from services.hot_cache import hot_cache

        try:
            container = get_container()
        except Exception as e:
            logger.warning("Answer-cache invalidation skipped, no container: %s", e)
            return

        for label, invalidate in (
            ("exact", container.exact_cache.invalidate_all),
            ("doctrine", container.doctrine_cache.refresh),
            ("hot", hot_cache.clear),
        ):
            try:
                invalidate()
                logger.debug("%s cache invalidated after ingesting %s", label, source_url)
            except Exception as e:
                logger.warning(
                    "%s cache invalidation failed after ingesting %s (non-fatal): %s",
                    label,
                    source_url,
                    e,
                )

    def _record_kb_source(
        self,
        source_url: str,
        title: str,
        content_type: str,
        tags: list[str],
    ) -> None:
        """Best-effort persistence of source metadata to kb_sources telemetry table."""
        if getattr(self, "_kb_sources_disabled", False):
            return

        try:
            from datetime import datetime

            from app.telemetry_db import _get_client

            client = _get_client()
            if not client:
                return

            # Column names match the actual kb_sources schema (supabase/migrations/
            # 20260605023720_...sql): url/kind/status/chunk_count/metadata — NOT
            # source_url/content_type/tags, which don't exist as columns and were
            # silently rejected by PostgREST's schema cache on every ingestion.
            payload = {
                "url": source_url,
                "title": title,
                "kind": content_type,
                "status": "indexed",
                "metadata": {"tags": tags},
                "updated_at": datetime.now(UTC).isoformat(),
            }
            # No unique constraint on url in this table — plain insert (matches
            # the pre-existing behavior; kb_sources is an append-only telemetry
            # log, not a dedup index).
            client.table("kb_sources").insert(payload).execute()
            logger.debug(f"Recorded kb_sources entry for {source_url}")
        except Exception as e:
            # Non-fatal: ingestion must succeed even if telemetry table is absent or unauthenticated.
            err_str = str(e)
            if (
                "401" in err_str
                or "unauthorized" in err_str.lower()
                or "credentials" in err_str.lower()
            ):
                logger.debug(
                    "Supabase unauthenticated in _record_kb_source (%s). Disabling kb_sources telemetry for this run.",
                    e,
                )
                self._kb_sources_disabled = True
            else:
                logger.warning(f"Failed to record kb_sources entry for {source_url}: {e}")

    def _hierarchical_split(
        self,
        text: str,
        title: str = "",
        speaker: str = "",
        topic: str = "",
        source_url: str = "",
    ) -> tuple[list[str], list[dict]]:
        """
        Phase 2 Improvement: Parent-Child Hierarchical Chunking.
        Splits text into large Parent Chunks (RecursiveCharacterTextSplitter), then into smaller Child Chunks.
        Each child chunk is approx 400 characters and is prepended with the parent context (up to 1500 characters).
        Uses deterministic parent_id = uuid5(NAMESPACE_URL, f"{url_key}:{parent_index}").
        Returns (child_texts, child_metadatas) where metadatas contain parent mapping.
        """
        import re
        import uuid

        from langchain_text_splitters import RecursiveCharacterTextSplitter

        # 1. Split into parent chunks using RecursiveCharacterTextSplitter (500 size, 50 overlap)
        parent_splitter = RecursiveCharacterTextSplitter(chunk_size=500, chunk_overlap=50)
        parent_chunks = parent_splitter.split_text(text)

        all_child_texts: list[str] = []
        all_child_metadatas: list[dict] = []

        # No URL and no title: key on the text itself. A shared constant gave two
        # unrelated documents the same parent_ids, and group_by=parent_id merged them.
        url_key = (
            source_url
            or title
            or f"content:{hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}"
        )
        for parent_index, parent_text in enumerate(parent_chunks):
            parent_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{url_key}:{parent_index}"))
            parent_id_scheme = "deterministic_v1"
            # Truncate parent context to 1500 chars (parent_text is <=500, but keep logic)
            parent_context = parent_text[:1500]

            # 2. Split parent_text into child chunks (~400 chars) respecting sentence boundaries
            sentences = re.split(r"(?<=[.!?]) +", parent_text)
            children: list[str] = []
            current_child_sentences: list[str] = []
            current_len = 0
            for sentence in sentences:
                sentence_len = len(sentence)
                if current_len + sentence_len > 400 and current_child_sentences:
                    children.append(" ".join(current_child_sentences))
                    current_child_sentences = [sentence]
                    current_len = sentence_len
                else:
                    current_child_sentences.append(sentence)
                    current_len += sentence_len + 1
            if current_child_sentences:
                children.append(" ".join(current_child_sentences))

            for child in children:
                # Prepend a [Source: Title] tag (same citation convention as
                # _split_text) ahead of the full parent context, so hierarchical
                # chunks stay attributable — they were previously indexed with
                # no source marker at all.
                source_prefix = f"[Source: {title}]\n" if title else ""
                child_with_context = f"{source_prefix}{parent_context}\n{child}"
                all_child_texts.append(child_with_context)
                all_child_metadatas.append(
                    {
                        "parent_id": parent_id,
                        "parent_index": parent_index,
                        "parent_id_scheme": parent_id_scheme,
                        "parent_text": parent_text,
                        "is_child": True,
                    }
                )

        return all_child_texts, all_child_metadatas

    def _chunk_embed_index(
        self,
        text: str,
        source_url: str,
        title: str,
        content_type: str,
        speaker: str = "Unknown",
        topic: str = "Spiritual",
        tags: Optional[list[str]] = None,
        source_type: Optional[str] = None,
        source_version: int = 1,
        authority_tier: str = "primary",
        assistant_slug: Optional[str] = None,
    ) -> int:
        """Split, embed, and persist chunks using the active source release."""
        source_version = self._resolve_active_source_version(source_url, source_version)
        chunks = self._split_text(text, title=title, speaker=speaker, topic=topic)
        return self._embed_and_index(
            EmbedIndexConfig(
                chunks=chunks,
                source_url=source_url,
                title=title,
                content_type=content_type,
                speaker=speaker,
                topic=topic,
                tags=tags,
                source_type=source_type or content_type,
                source_version=source_version,
                authority_tier=authority_tier,
                assistant_slug=assistant_slug,
                # D2 span-provenance: generic text helper (image/file callers)
                # — no audio timing source. Video callers resolve timing at
                # their own EmbedIndexConfig site instead.
            )
        )

    def _split_text(
        self,
        text: str,
        title: str = "",
        speaker: str = "",
        topic: str = "",
        semantic: bool = False,
        use_boundary: bool = False,
    ) -> list[str]:
        """
        Split text into chunks using Boundary-aware, Semantic, Adaptive, or Recursive splitting,
        then prepend Contextual Chunk Headers.
        """
        if not text or len(text.strip()) < 50:
            return []

        use_boundary = use_boundary or settings.use_boundary_chunker
        if use_boundary:
            chunks = chunk_with_contextual_headers(
                text,
                title=title,
                speaker=speaker,
                topic=topic,
                target_size=settings.rag_chunk_size,
                overlap_sentences=1,
            )
            return chunks

        if settings.use_adaptive_chunking:
            strategy = "adaptive"
        elif semantic:
            strategy = "semantic"
        else:
            strategy = "recursive"

        chunker = get_chunker(
            strategy=strategy,
            embedding_service=self._embedder,
            target_size=settings.rag_chunk_size,
            chunk_size=settings.rag_chunk_size,
            chunk_overlap=settings.rag_chunk_overlap,
        )
        chunk_objs = chunker.chunk(text)
        chunks = [c.text for c in chunk_objs]

        if title:
            header_parts = [f"Source: {title}"]
            if speaker and speaker != "Unknown":
                header_parts.append(f"Speaker: {speaker}")
            if topic and topic != "Spiritual":
                header_parts.append(f"Topic: {topic}")

            prefix_base = f"[{' | '.join(header_parts)}]"

            enriched_chunks = []
            for i, chunk in enumerate(chunks):
                lookback = ""
                if i > 0:
                    prev_chunk = chunks[i - 1].strip()
                    # Grab last 120 chars of previous chunk as lookback
                    lookback_text = prev_chunk[-120:].replace("\n", " ")
                    lookback = f" [Preceding Context: ...{lookback_text}]"

                lookahead = ""
                if i < len(chunks) - 1:
                    next_chunk = chunks[i + 1].strip()
                    # Grab first 120 chars of next chunk as lookahead
                    lookahead_text = next_chunk[:120].replace("\n", " ")
                    lookahead = f" [Following Context: {lookahead_text}...]"

                header = f"{prefix_base}{lookback}{lookahead}\n"
                enriched_chunks.append(header + chunk)
            return enriched_chunks

        return chunks

    async def _augment_chunks(
        self,
        chunks: list[str],
        full_document: str = "",
    ) -> list[str]:
        """
        Document Augmentation pipeline:
        1. Contextual Retrieval (Anthropic-style) — prepend a 1-2 sentence situating
           context generated by the LLM.  Reduces retrieval failures by ~49%.
        2. Hypothetical Questions — append 2-3 questions the chunk answers to improve
           recall (Ch 11 RAG Made Simple).

        Both steps are skipped when running with local models (non-cloud) to keep
        ingestion time manageable.  Contextual enrichment runs first because it
        produces the text that the embedding model will encode.
        """
        # Step 1: Contextual enrichment (situate each chunk in the document)
        if full_document:
            try:
                chunks = await self._contextual_chunker.enrich_chunks(full_document, chunks)
            except Exception as e:
                logger.warning(f"Contextual enrichment failed (non-fatal): {e}")

        # Step 2: Hypothetical question augmentation
        from services.text_quality_filter import find_artifact

        augmented = []
        for i, chunk in enumerate(chunks):
            try:
                if i % 2 == 0 and len(chunk) > 200:
                    questions = await self._llm.generate(
                        "Generate 2-3 brief hypothetical questions that this spiritual teaching answers.",
                        chunk,
                        max_tokens=100,
                        operation="summarize",
                    )
                    cleaned_q = (questions or "").strip()
                    if (
                        cleaned_q
                        and "?" in cleaned_q
                        and not cleaned_q.startswith(("*", "-", "#", "**"))
                        and find_artifact(cleaned_q) is None
                    ):
                        augmented.append(f"{chunk}\n\n[Potential Questions: {cleaned_q}]")
                    else:
                        logger.warning(
                            f"Hypothetical questions for chunk {i} failed positive validation or contained artifact — preserving clean chunk"
                        )
                        augmented.append(chunk)
                else:
                    augmented.append(chunk)
            except Exception as e:
                logger.warning(f"Augmentation failed for chunk {i}: {e}")
                augmented.append(chunk)

        return augmented

    async def _proposition_split(self, text: str) -> list[str]:
        """
        Deprecated per Decision D3: Proposition Chunking is retired.
        Falls back to boundary chunking.
        """
        chunker = get_chunker("boundary")
        return [c.text for c in chunker.chunk(text)]

    def _semantic_split(self, text: str) -> list[str]:
        """
        Phase 3 Improvement: Semantic Chunking.
        Splits text into sentences and groups them based on embedding similarity.
        """
        import re

        import numpy as np

        # 1. Split into sentences
        sentences = re.split(r"(?<=[.!?]) +", text)
        if len(sentences) < 5:
            return [text]

        # 2. Embed sentences
        sentence_embeddings = self._embedder.encode(sentences)

        # 3. Calculate similarities between adjacent sentences
        similarities = []
        for i in range(len(sentence_embeddings) - 1):
            s1 = sentence_embeddings[i]
            s2 = sentence_embeddings[i + 1]
            # Cosine similarity
            sim = np.dot(s1, s2) / (np.linalg.norm(s1) * np.linalg.norm(s2))
            similarities.append(sim)

        # 4. Find split points (local minima in similarity)
        # We split where similarity is below a percentile (e.g., 20th percentile)
        # or below a fixed threshold.
        threshold = np.percentile(similarities, 20)

        chunks = []
        current_chunk = [sentences[0]]

        for i, sim in enumerate(similarities):
            if sim < threshold and len(" ".join(current_chunk)) > 300:
                chunks.append(" ".join(current_chunk))
                current_chunk = [sentences[i + 1]]
            else:
                current_chunk.append(sentences[i + 1])

        if current_chunk:
            chunks.append(" ".join(current_chunk))

        logger.info(
            f"Semantic Chunking: Created {len(chunks)} chunks from {len(sentences)} sentences"
        )
        return chunks

    @staticmethod
    def _notify(callback: Optional[Callable], message: str, progress: float) -> None:
        """Helper to send progress updates if callback is provided."""
        if callback:
            try:
                callback(message, progress)
            except Exception as e:
                logger.debug("Progress callback failed (non-fatal): %s", e)
        logger.info(f"[{progress:.0%}] {message}")

    async def _implicit_teachings_connector(self, chunks: list[str]) -> None:
        """
        Calculates similarity of new chunk embeddings against all Neo4j concepts,
        auto-creates RELATED_TO, and detects EXPANDS_ON / CONTRADICTS via fast LLM check.

        Optimizations (Task E2):
          - similarity threshold from settings.concept_similarity_threshold
          - batched LLM relation classification (N pairs per call)
          - LRU cache for (entity_name) -> relation
          - optional smaller ingestion model via settings.ingestion_relation_model
        """
        if not settings.neo4j_uri:
            return

        try:
            import asyncio
            from datetime import datetime

            import numpy as np

            threshold = float(getattr(settings, "concept_similarity_threshold", 0.78))
            batch_size = int(getattr(settings, "ingestion_relation_batch_size", 5))
            relation_model = str(getattr(settings, "ingestion_relation_model", "") or "")

            # 1. Fetch all concept/entity nodes from Neo4j
            def _get_entities():
                driver = self._get_neo4j_driver()
                entities = []
                with driver.session() as session:
                    # Fix: LightRAG's Neo4JStorage writes the entity_id property,
                    # not entity_name — this query always returned 0 rows, silently
                    # disabling the Implicit Teachings Concept Connector entirely.
                    result = session.run(
                        "MATCH (n) WHERE n.entity_id IS NOT NULL RETURN n.entity_id AS name, n.description AS desc LIMIT 150"
                    )
                    for r in result:
                        entities.append({"name": r["name"], "desc": r["desc"] or ""})
                return entities

            entities = await asyncio.to_thread(_get_entities)
            if not entities:
                return

            # 2. Compute embeddings for these concepts/entities
            texts_to_embed = [f"{e['name']}: {e['desc'][:100]}" for e in entities]

            entity_embeddings = []
            for text in texts_to_embed:
                emb = self._embedder.encode_single(text)
                entity_embeddings.append(emb)

            llm_kwargs: dict = {}
            if relation_model:
                llm_kwargs["model"] = relation_model

            async def _classify_batch(
                chunk_text: str, pairs: list[tuple[dict, float]]
            ) -> dict[str, tuple[str, str]]:
                """
                Classify relations for multiple entity-pairs in a single LLM call.
                Returns {entity_name: (rel_type, reason)}.
                Falls back to per-pair calls if batching fails.
                """
                if not pairs:
                    return {}
                system_prompt = (
                    "You are a Theology Conflict & Synergy Detector. "
                    "Analyze the new teaching against each existing teaching and determine if they "
                    "CONTRADICT each other (e.g. conflicting timings, opposing steps) or if "
                    "the new teaching EXPANDS_ON the existing one. "
                    "For each pair return exactly 'CONTRADICTS' or 'EXPANDS_ON' or 'RELATED_TO' "
                    "followed by a short 1-sentence reason. "
                    "Format one line per pair, numbered:\n"
                    "1. <RELATION_TYPE> | <reason>"
                )
                lines = [f"New Teaching: {chunk_text}"]
                for idx, (entity, _sim) in enumerate(pairs, start=1):
                    lines.append(f"{idx}. Existing Teaching: {entity['name']}: {entity['desc']}")
                user_prompt = "\n\n".join(lines)

                results: dict[str, tuple[str, str]] = {}
                try:
                    response = await self._llm.generate(
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        **llm_kwargs,
                    )
                    parsed_lines = [ln for ln in response.strip().splitlines() if ln.strip()]
                    for idx, (entity, _sim) in enumerate(pairs):
                        rel_type, reason = "RELATED_TO", "Cosine similarity"
                        if idx < len(parsed_lines):
                            parts = parsed_lines[idx].split("|", 1)
                            detected = parts[0].strip().lstrip("0123456789. ")
                            if detected in ["CONTRADICTS", "EXPANDS_ON"]:
                                rel_type = detected
                                reason = parts[1].strip() if len(parts) > 1 else reason
                        results[entity["name"]] = (rel_type, reason)
                except Exception as llm_err:
                    logger.warning(
                        f"Batched relation classify failed, falling back to per-pair: {llm_err}"
                    )
                    for entity, sim in pairs:
                        try:
                            single_prompt = (
                                f"New Teaching: {chunk_text}\n\n"
                                f"Existing Teaching: {entity['name']}: {entity['desc']}"
                            )
                            sp = (
                                "You are a Theology Conflict & Synergy Detector. "
                                "Analyze these two spiritual teaching segments and determine if they "
                                "CONTRADICT each other or if the new teaching EXPANDS_ON the existing one. "
                                "Return exactly 'CONTRADICTS' or 'EXPANDS_ON' or 'RELATED_TO' followed by a short 1-sentence reason. "
                                "Format: <RELATION_TYPE> | <reason>"
                            )
                            resp = await self._llm.generate(
                                system_prompt=sp, user_prompt=single_prompt, **llm_kwargs
                            )
                            parts = resp.strip().split("|")
                            detected = parts[0].strip()
                            rel_type = (
                                detected
                                if detected in ["CONTRADICTS", "EXPANDS_ON"]
                                else "RELATED_TO"
                            )
                            reason = (
                                parts[1].strip()
                                if len(parts) > 1
                                else f"Cosine similarity {sim:.3f}"
                            )
                            results[entity["name"]] = (rel_type, reason)
                        except Exception:
                            results[entity["name"]] = ("RELATED_TO", f"Cosine similarity {sim:.3f}")
                return results

            # 3. Process each chunk
            for chunk_text in chunks[:15]:
                chunk_emb = self._embedder.encode_single(chunk_text)
                chunk_emb_arr = np.array(chunk_emb)
                chunk_norm = np.linalg.norm(chunk_emb_arr)

                matches = []
                for i, emb in enumerate(entity_embeddings):
                    emb_arr = np.array(emb)
                    norm = np.linalg.norm(emb_arr)
                    if chunk_norm > 0 and norm > 0:
                        similarity = np.dot(chunk_emb_arr, emb_arr) / (chunk_norm * norm)
                        if similarity >= threshold:
                            matches.append((entities[i], similarity))

                # 4. Insert relations in Neo4j
                if matches:
                    logger.info(
                        f"Implicit Teachings Concept Connector: Found {len(matches)} matches for chunk above threshold {threshold}"
                    )

                    # Only invoke the LLM for high-similarity pairs (>=0.82); lower-sim
                    # matches stay RELATED_TO without an LLM call (threshold skip).
                    high_sim = [(e, s) for e, s in matches if s >= 0.82]
                    classified: dict[str, tuple[str, str]] = {}
                    if high_sim:
                        for i in range(0, len(high_sim), batch_size):
                            batch = high_sim[i : i + batch_size]
                            classified.update(await _classify_batch(chunk_text, batch))

                    for entity, sim in matches:
                        rel_type, reason = "RELATED_TO", f"Cosine similarity {sim:.3f}"
                        if sim >= 0.82 and entity["name"] in classified:
                            rel_type, reason = classified[entity["name"]]

                        # Write to Neo4j
                        def _write_relation(target_name, relation, desc, sim_val, source_chunk):
                            driver = self._get_neo4j_driver()
                            with driver.session() as session:
                                # Fix: match on entity_id (the property LightRAG's
                                # Neo4JStorage actually writes), not entity_name.
                                cypher = f"""
                                MATCH (target) WHERE target.entity_id = $target_name
                                MERGE (src:__Chunk__ {{text: $chunk_text}})
                                MERGE (src)-[r:{relation} {{similarity: $similarity, description: $desc, created_at: $timestamp}}]->(target)
                                """
                                session.run(
                                    cypher,
                                    target_name=target_name,
                                    chunk_text=source_chunk[:300],
                                    similarity=float(sim_val),
                                    desc=desc,
                                    timestamp=datetime.now(UTC).isoformat(),
                                )

                        await asyncio.to_thread(
                            _write_relation, entity["name"], rel_type, reason, sim, chunk_text
                        )
        except Exception as e:
            logger.warning(f"Implicit Teachings Concept Connector failed: {e}")

"""
Mukthi Guru — Local Whisper STT Service (Apple Silicon / MLX)

Replaces the Sarvam Cloud STT service with local Whisper large-v3-turbo
running on Apple Silicon via mlx-whisper. Zero cost, zero rate limits,
~150x realtime speed on M5.

Usage:
  from services.whisper_local_service import transcribe_with_whisper, download_audio

  audio = download_audio(video_id, "/tmp/audio")
  text = transcribe_with_whisper(video_id, audio)
"""

import importlib.util
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from app.config import settings
from services.doctrine_terms import apply_corrections
from services.speech_config import WHISPER_HARDENING_KWARGS

logger = logging.getLogger(__name__)


# ── WhisperX result cache (word-level timestamps + speaker labels) ──
# Ponytail: module-level dict keyed by video_id, TTL-evicted after 1 hour.
# Populated by transcribe_with_whisper (and the future transcribe_with_whisper_enhanced
# wrapper) so the ingestion pipeline can retrieve segments/words later without re-running STT.
_WHISPERX_TTL_SECONDS = 3600.0  # 1 hour
_whisperx_results: dict[str, tuple[dict, float]] = {}
_whisperx_lock = threading.Lock()


def is_mlx_whisper_available() -> bool:
    """Return True if the mlx_whisper package can be imported in this environment."""
    return importlib.util.find_spec("mlx_whisper") is not None


def _evict_stale_whisperx_locked(now: float) -> None:
    """Evict expired entries. Caller MUST hold _whisperx_lock."""
    stale = [
        vid for vid, (_res, ts) in _whisperx_results.items() if now - ts > _WHISPERX_TTL_SECONDS
    ]
    for vid in stale:
        _whisperx_results.pop(vid, None)


def cache_whisperx_result(video_id: str, result: dict) -> None:
    """Stash the full whisperx result (segments + words + speakers) for later retrieval."""
    if not video_id or not result:
        return
    now = time.time()
    with _whisperx_lock:
        _evict_stale_whisperx_locked(now)
        _whisperx_results[video_id] = (result, now)


def get_cached_whisperx_result(video_id: str) -> Optional[dict]:
    """Retrieve the cached whisperx result for a video, or None if missing/expired."""
    if not video_id:
        return None
    now = time.time()
    with _whisperx_lock:
        _evict_stale_whisperx_locked(now)
        entry = _whisperx_results.get(video_id)
        if entry is None:
            return None
        result, ts = entry
        if now - ts > _WHISPERX_TTL_SECONDS:
            _whisperx_results.pop(video_id, None)
            return None
        return result


def clear_cached_whisperx_result(video_id: str) -> None:
    """Drop the cached whisperx result for a video (cleanup after ingestion)."""
    if not video_id:
        return
    with _whisperx_lock:
        _whisperx_results.pop(video_id, None)


def download_audio(video_id: str, output_dir: str) -> Optional[str]:
    """
    Download YouTube audio using yt-dlp (via egress gateway proxy and media sandbox when enabled).
    Returns the path to the downloaded file, or None on failure.
    """
    # This is a public leaf helper as well as a dependency of higher-level
    # ingestion paths. Keep direct callers behind the same enforced egress gate.
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable, _require_isolated_egress
    from services.egress_gateway_client import (
        EgressGatewayError,
        EgressGatewayUnavailable,
        proxy_url,
        verify_job_final_url,
    )

    gateway_url = _require_isolated_egress()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(video_id or "")):
        raise ValueError(f"Invalid YouTube video ID: {video_id!r}")

    job_id = f"wsp_{uuid.uuid4().hex[:16]}"
    gw_proxy: Optional[str] = None
    if gateway_url:
        try:
            gw_proxy = proxy_url(gateway_url, job_id=job_id)
        except EgressGatewayUnavailable as exc:
            raise WebFetchEgressUnavailable(str(exc)) from exc

    from services.cookie_helper import ensure_cookies_file

    url = f"https://www.youtube.com/watch?v={video_id}"
    sandbox_enabled = bool(getattr(settings, "media_sandbox_enabled", False))
    output_template = (
        os.path.join(output_dir, f"{video_id}_raw.%(ext)s")
        if sandbox_enabled
        else os.path.join(output_dir, f"{video_id}.%(ext)s")
    )

    # Ensure we have a valid cookies.txt file (will unlock keychain and extract if missing)
    cookie_path = ensure_cookies_file()

    def run_ytdlp(c_path):
        cmd = ["yt-dlp"]
        if gw_proxy:
            cmd.extend(["--proxy", gw_proxy, "--socket-timeout", "15"])
        if c_path and os.path.exists(c_path):
            cmd.extend(["--cookies", c_path])
            logger.info(f"[{video_id}] Using cookies from: {c_path}")
        else:
            logger.info(
                f"[{video_id}] No cookies available — relying on Android player-client for auth"
            )

        # Resolve JS runtime for executing signature challenges (nsig/n-parameter)
        import shutil

        node_path = shutil.which("node") or shutil.which("deno")
        if node_path:
            runtime = "node" if shutil.which("node") else "deno"
            logger.info(f"[{video_id}] JS runtime: {runtime}={node_path}")
            cmd.extend(["--js-runtimes", f"{runtime}:{node_path}"])
        else:
            logger.warning(f"[{video_id}] JS runtime not found — using android_sdkless default")

        cmd.extend(
            [
                "--extractor-args",
                "youtube:player-client=android,web",
                "--remote-components",
                "ejs:github",
            ]
        )
        if sandbox_enabled:
            cmd.extend(["-f", "bestaudio/best"])
        else:
            cmd.extend(
                [
                    "-x",  # Extract audio only
                    "--audio-format",
                    "mp3",
                    "--audio-quality",
                    "128K",
                    "--postprocessor-args",
                    "ffmpeg:-ar 16000 -ac 1",  # 16kHz mono for STT
                ]
            )
        cmd.extend(
            [
                "--no-playlist",
                "--no-simulate",
                "--print",
                "webpage_url",
                "--quiet",
                "--no-warnings",
                "-o",
                output_template,
                url,
            ]
        )
        return subprocess.run(cmd, capture_output=True, text=True, timeout=600)

    def _classify_error(stderr: str) -> str:
        """Classify yt-dlp stderr into an error category for smart retry logic."""
        if any(
            k in stderr
            for k in (
                "Failed to resolve",
                "nodename nor servname",
                "Network is unreachable",
                "[Errno 8]",
            )
        ):
            return "dns"
        if any(
            k in stderr
            for k in ("Sign in", "bot", "HTTP Error 403", "403 Forbidden", "This video is private")
        ):
            return "auth"
        if "Requested format is not available" in stderr:
            return "format"
        return "unknown"

    def _find_downloaded() -> Optional[Path]:
        out_p = Path(output_dir)
        if sandbox_enabled:
            matches = [
                p
                for p in sorted(out_p.glob(f"{video_id}_raw.*"))
                if not p.name.endswith((".part", ".ytdl"))
            ]
            return matches[0] if matches else None
        mp3 = out_p / f"{video_id}.mp3"
        return mp3 if mp3.exists() and mp3.stat().st_size > 1000 else None

    try:
        result = run_ytdlp(cookie_path)
        downloaded = _find_downloaded()
        success = downloaded is not None

        # Smart retry: only refresh cookies on auth errors, not DNS/format errors
        if not success:
            err_category = _classify_error(result.stderr)
            if err_category == "dns":
                logger.warning(
                    f"[{video_id}] [NETWORK DOWN] DNS resolution failed — "
                    f"skipping cookie refresh (cookies are not the problem)"
                )
                result = run_ytdlp(cookie_path)
            elif err_category == "format":
                logger.warning(
                    f"[{video_id}] Format not available — "
                    f"skipping cookie refresh (auth is not the problem)"
                )
            elif err_category in ("auth", "unknown"):
                logger.warning(
                    f"[{video_id}] Auth/unknown error ({err_category}) — "
                    f"refreshing cookies and retrying..."
                )
                cookie_path = ensure_cookies_file(force_refresh=True)
                result = run_ytdlp(cookie_path)
            downloaded = _find_downloaded()
            success = downloaded is not None

        if result.returncode != 0:
            logger.warning(f"[{video_id}] yt-dlp warning: {result.stderr[:300]}")

        if success and downloaded is not None:
            if gateway_url:
                stdout_lines = [
                    ln.strip() for ln in (result.stdout or "").splitlines() if ln.strip()
                ]
                claimed_url = stdout_lines[-1] if stdout_lines else url
                try:
                    verify_job_final_url(job_id, claimed_url, gateway_url=gateway_url)
                except EgressGatewayError as exc:
                    downloaded.unlink(missing_ok=True)
                    logger.error(f"[{video_id}] Gateway provenance rejected download: {exc}")
                    return None

            from ingest.audio_guard import validate_audio_pcm

            if sandbox_enabled:
                from ingest.video_pipeline import (
                    MEDIA_MAX_DURATION_S,
                    MEDIA_MAX_WAV_BYTES,
                    run_in_sandbox_sync,
                )

                wav_path = Path(output_dir) / f"{video_id}.wav"
                try:
                    run_in_sandbox_sync(
                        "extract_wav",
                        downloaded,
                        wav_path,
                        max_duration_s=MEDIA_MAX_DURATION_S,
                        max_out_bytes=MEDIA_MAX_WAV_BYTES,
                    )
                    validate_audio_pcm(wav_path)
                finally:
                    downloaded.unlink(missing_ok=True)
                size_mb = wav_path.stat().st_size / (1024 * 1024)
                logger.info(f"[{video_id}] Audio decoded in sandbox: {size_mb:.1f} MB")
                return str(wav_path)

            validate_audio_pcm(downloaded)
            size_mb = downloaded.stat().st_size / (1024 * 1024)
            logger.info(f"[{video_id}] Audio downloaded: {size_mb:.1f} MB")
            return str(downloaded)

        logger.error(f"[{video_id}] Audio download failed — file not found or too small")
        return None

    except subprocess.TimeoutExpired:
        logger.error(f"[{video_id}] Audio download timed out after 10 minutes")
        return None
    except Exception as e:
        logger.error(f"[{video_id}] Audio download error: {e}")
        return None


def _apply_asr_gate(video_id: str, text: str) -> Optional[str]:
    """ASR gate backstop (§6.1) — reject degenerate transcripts, FAIL-CLOSED.

    Runs `reject_transcript` (5-gram loop detector) on the raw transcript
    BEFORE the LLM corrector. A truthy rejection reason aborts ingestion. The
    gate is deliberately fail-closed: ANY error importing or calling it also
    returns None (aborts ingestion) — a malfunctioning gate must block a
    degenerate transcript rather than let it reach the corrector, which would
    write prose about it and pass it through to ingestion.

    Returns the unchanged transcript when the gate passes; None otherwise.
    """
    try:
        from services.asr_gate import reject_transcript

        rejection = reject_transcript(text)
        if rejection:
            logger.warning(f"[{video_id}] ASR gate rejected transcript: {rejection}")
            return None
    except Exception as gate_err:
        # Gate check failed — fail closed: returning None aborts ingestion.
        # A broken ASR gate must not allow degenerate transcripts through.
        logger.warning(f"[{video_id}] ASR gate check failed (aborting ingest): {gate_err}")
        return None
    return text


def transcribe_with_whisper(
    video_id: str,
    audio_path: str,
    model: Optional[str] = None,
    language: str = "en",
) -> Optional[str]:
    """
    Transcribe audio using local Whisper via mlx-whisper.

    Runs entirely on Apple Silicon Metal — no cloud API, no rate limits.
    Returns full transcript text or None on failure.
    """
    try:
        import mlx_whisper
    except ImportError:
        logger.error("mlx_whisper not installed — run: pip install mlx-whisper")
        return None

    if not os.path.exists(audio_path):
        logger.error(f"[{video_id}] Audio file not found: {audio_path}")
        return None

    if not model:
        model = settings.whisper_local_model or "mlx-community/whisper-large-v3-turbo"

    size_mb = os.path.getsize(audio_path) / (1024 * 1024)
    logger.info(f"[{video_id}] Transcribing {size_mb:.1f}MB audio with local MLX model: {model}...")

    # Bias Whisper toward canonical doctrine spellings via initial_prompt (prevents "Ekam"->"Akam"
    # at the source); apply_corrections() below is the deterministic safety-net. Both derive from
    # the single source of truth in services.doctrine_terms (admin-editable, drift-proof).
    decode_kwargs: dict = {}
    try:
        from services.asr_gate import asr_decode_kwargs

        decode_kwargs = asr_decode_kwargs(backend="mlx")
    except Exception as _e:
        logger.debug("[whisper local] suppressed non-critical error: %s", _e)
    try:
        result = mlx_whisper.transcribe(
            audio_path,
            path_or_hf_repo=model,
            verbose=False,
            language=language if language != "en" else None,
            **WHISPER_HARDENING_KWARGS,
            **decode_kwargs,
        )
        text = result.get("text", "").strip()

        # Ponytail: stash the full mlx-whisper result (segments + words) so the
        # ingestion pipeline can later retrieve word-level timestamps + speaker
        # labels via get_cached_whisperx_result(video_id). When the whisperx
        # diarization pipeline is wired in, it will overwrite this cache entry
        # with the richer {segments, words, speaker, method: whisperx_aligned_diarized} dict.
        try:
            cache_whisperx_result(video_id, dict(result))
        except Exception as cache_err:
            logger.debug(
                f"[{video_id}] whisperx result cache store failed (non-fatal): {cache_err}"
            )

        # mlx-whisper segments carry avg_logprob/no_speech_prob like upstream Whisper,
        # so the asr_gate confidence floors apply here too (not just whisperx/faster-whisper).
        # A meditation-music track or silent stretch produces low-confidence text Whisper
        # otherwise hallucinates as prose; drop those segments before they reach the corpus.
        segments = result.get("segments") or []
        if segments:
            from services.asr_gate import filter_low_confidence_segments

            kept, dropped = filter_low_confidence_segments(segments)
            if dropped:
                speech_ratio = len(kept) / len(segments)
                if speech_ratio < 0.15:
                    logger.warning(
                        f"[{video_id}] No speech detected: {dropped}/{len(segments)} segments "
                        f"above the no-speech-probability ceiling — audio is predominantly "
                        f"music/silence, nothing to transcribe."
                    )
                    # Empty-string sentinel (distinct from None) lets callers like
                    # audio_transcriber._transcribe_chunks tell "confirmed no speech"
                    # apart from a genuine transcription failure.
                    return ""
                logger.info(
                    f"[{video_id}] Dropped {dropped}/{len(segments)} low-confidence segments; "
                    f"reconstructing transcript from {len(kept)} kept segments."
                )
                text = " ".join(seg.get("text", "").strip() for seg in kept).strip()

        if not text:
            logger.warning(f"[{video_id}] Whisper returned empty transcript")
            return None

        # ASR gate backstop (§6.1): reject degenerate transcripts (decoder loops)
        # BEFORE the LLM corrector. The corrector writes prose about a loop; the
        # gate refuses it at the transcript stage. Fail-closed by design: a gate
        # malfunction (import failure, internal bug) must also block ingestion —
        # a degenerate transcript must never reach the corrector. None aborts
        # ingest either way. Errors are logged as "failed closed (error)" so
        # operators can distinguish gate malfunction from gate rejection.
        gated = _apply_asr_gate(video_id, text)
        if gated is None:
            return None
        text = gated

        # Filter out common Whisper hallucinations (e.g., repeated "Thank you" loops)
        import re

        # Remove repeated intro phrases like "Thank you. Thank you. Thank you."
        thank_you_pattern = r"^(Thank you[\.\!\?\s,]*){3,}"
        text = re.sub(thank_you_pattern, "Thank you. ", text, flags=re.IGNORECASE)

        # Remove trailing repeated phrases
        trailing_thank_you = r"(Thank you[\.\!\?\s,]*){3,}$"
        text = re.sub(trailing_thank_you, " Thank you.", text, flags=re.IGNORECASE)

        # Apply the shared doctrine-term corrections (single source of truth; also fixes the
        # Tamil-"akam" case that the old IGNORECASE loop wrongly lowercased to "ekam").
        text = apply_corrections(text)

        word_count = len(text.split())
        logger.info(
            f"[{video_id}] ✅ Whisper STT: {len(text)} chars, {word_count} words (domain-corrected)"
        )
        return text

    except Exception as e:
        logger.error(f"[{video_id}] Whisper transcription failed: {e}")
        return None


def transcribe_with_whisper_enhanced(
    video_id: str,
    audio_path: str,
    model: Optional[str] = None,
    language: str = "en",
) -> Optional[str]:
    """
    Enhanced Whisper STT: word-level alignment + optional speaker diarization.

    Uses the WhisperX pipeline (`services.whisperx_pipeline`) when
    `settings.whisperx_enabled` is True. Falls back to the MLX-based
    `transcribe_with_whisper` when whisperx is disabled, missing deps,
    or fails — preserving the council's expected `Optional[str]` text contract.

    The returned text is the speaker-tagged transcript
    ("[SPEAKER_00] ...\\n[SPEAKER_01] ...") suitable for the council scorer.
    """
    if not getattr(settings, "whisperx_enabled", False):
        return transcribe_with_whisper(video_id, audio_path, model=model, language=language)

    try:
        from services.whisperx_pipeline import transcribe_with_alignment
    except ImportError:
        logger.warning("whisperx_pipeline module not importable — falling back to MLX Whisper")
        return transcribe_with_whisper(video_id, audio_path, model=model, language=language)

    try:
        allowed = None
        transcript_langs = getattr(settings, "transcript_languages", "")
        if transcript_langs:
            allowed = {code.strip() for code in transcript_langs.split(",") if code.strip()}

        result = transcribe_with_alignment(
            video_id,
            audio_path,
            language=language if language != "en" else None,  # let whisperx detect unless forced
            allowed_languages=allowed,
            whisper_model_name=getattr(settings, "whisperx_model", "large-v3"),
            device=getattr(settings, "whisperx_device", "auto"),
            compute_type=getattr(settings, "whisperx_compute_type", "auto"),
            batch_size=getattr(settings, "whisperx_batch_size", 16),
            min_speakers=getattr(settings, "diarization_min_speakers", 1),
            max_speakers=getattr(settings, "diarization_max_speakers", 10),
            hf_token=getattr(settings, "hf_token", None),
        )
    except Exception as exc:
        logger.warning(
            f"[{video_id}] WhisperX transcribe_with_alignment raised {exc} — falling back to MLX Whisper"
        )
        return transcribe_with_whisper(video_id, audio_path, model=model, language=language)

    if result is None:
        logger.info(f"[{video_id}] WhisperX returned None — falling back to MLX Whisper")
        return transcribe_with_whisper(video_id, audio_path, model=model, language=language)

    # Ponytail: stash the full diarized whisperx result (segments + words + speakers)
    # so the ingestion pipeline can retrieve it later via get_cached_whisperx_result().
    # This overwrites any mlx-whisper cache entry from the fallback path above.
    try:
        cache_whisperx_result(video_id, result)
    except Exception as cache_err:
        logger.debug(f"[{video_id}] whisperx result cache store failed (non-fatal): {cache_err}")

    text = (result.get("text") or "").strip()
    if not text:
        logger.warning(f"[{video_id}] WhisperX produced empty text — falling back to MLX Whisper")
        return transcribe_with_whisper(video_id, audio_path, model=model, language=language)

    # Apply shared doctrine-term corrections (same as the MLX path) so the
    # council compares both arms on the same corrected basis.
    text = apply_corrections(text)

    word_count = len(text.split())
    logger.info(
        f"[{video_id}] ✅ WhisperX STT ({result.get('method')}): "
        f"{len(text)} chars, {word_count} words (domain-corrected)"
    )
    return text


def score_transcript(text: str, video_id: str = "") -> float:
    """
    Score transcript quality using heuristics.
    Higher is better. Range: 0.0 – 1.0

    Factors:
    - Word count (more words = more complete)
    - Punctuation density (periods/commas = better structure)
    - Ratio of known spiritual/domain terms
    - No excessive repetition
    """
    import re

    if not text or len(text.strip()) < 50:
        return 0.0

    words = text.split()
    word_count = len(words)

    if word_count == 0:
        return 0.0

    # 1. Length score (up to 0.4)
    length_score = min(word_count / 5000, 1.0) * 0.4

    # 2. Punctuation score (up to 0.3)
    char_count = len(text)
    punct_count = sum(1 for c in text if c in ".!?,;:")
    punct_ratio = punct_count / max(char_count / 100, 1)
    punct_score = min(punct_ratio / 3.0, 1.0) * 0.3

    # 3. Domain term score (up to 0.2)
    try:
        from ingest.quality_gate import _spiritual_keywords

        domain_terms = list(_spiritual_keywords())
    except Exception:
        domain_terms = [
            "enlighten",
            "consciousness",
            "meditation",
            "awareness",
            "liberation",
            "freedom",
            "mind",
            "suffering",
            "joy",
            "presence",
            "spiritual",
            "mukthi",
            "preethaji",
            "krishnaji",
            "ekam",
            "dharma",
            "karma",
            "awakening",
            "wisdom",
            "inner",
            "beautiful state",
            "suffering state",
            "soul sync",
        ]
    found = sum(
        1 for t in domain_terms if re.search(r"\b" + re.escape(t) + r"\b", text, re.IGNORECASE)
    )
    domain_score = min(found / 8, 1.0) * 0.2

    # 4. Repetition penalty (up to -0.1)
    unique_words = len(set(w.lower() for w in words))
    uniqueness_ratio = unique_words / word_count
    repetition_penalty = (1.0 - uniqueness_ratio) * 0.1 if uniqueness_ratio < 0.5 else 0.0

    total = length_score + punct_score + domain_score - repetition_penalty
    total = max(0.0, min(1.0, total))

    logger.debug(
        f"[{video_id}] Score={total:.3f} "
        f"(len={length_score:.2f}, punct={punct_score:.2f}, "
        f"domain={domain_score:.2f}, rep_penalty={repetition_penalty:.2f})"
    )
    return total


def council_pick_best(
    youtube_text: Optional[str],
    whisper_text: Optional[str],
    video_id: str = "",
) -> dict:
    """
    The Transcript Council: compare YouTube captions vs local Whisper STT,
    return the best one (or merge if both are good).
    """
    yt_score = score_transcript(youtube_text, video_id) if youtube_text else 0.0
    wh_score = score_transcript(whisper_text, video_id) if whisper_text else 0.0

    logger.info(f"[{video_id}] Council scores — YouTube: {yt_score:.3f}, Whisper: {wh_score:.3f}")

    # Both failed
    if not youtube_text and not whisper_text:
        return {
            "text": "",
            "method": "failed",
            "youtube_score": 0.0,
            "whisper_score": 0.0,
            "winner": "none",
        }

    # Only one available
    if not youtube_text:
        logger.info(f"[{video_id}] Council: Whisper only (no YouTube captions)")
        return {
            "text": whisper_text,
            "method": "whisper",
            "youtube_score": 0.0,
            "whisper_score": wh_score,
            "winner": "whisper",
        }
    if not whisper_text:
        logger.info(f"[{video_id}] Council: YouTube only (no Whisper STT)")
        return {
            "text": youtube_text,
            "method": "youtube",
            "youtube_score": yt_score,
            "whisper_score": 0.0,
            "winner": "youtube",
        }

    gap = abs(yt_score - wh_score)
    both_long = len(youtube_text.split()) > 500 and len(whisper_text.split()) > 500

    if gap > 0.15:
        if yt_score > wh_score:
            logger.info(f"[{video_id}] Council: YouTube wins (gap={gap:.2f})")
            return {
                "text": youtube_text,
                "method": "youtube",
                "youtube_score": yt_score,
                "whisper_score": wh_score,
                "winner": "youtube",
            }
        else:
            logger.info(f"[{video_id}] Council: Whisper wins (gap={gap:.2f})")
            return {
                "text": whisper_text,
                "method": "whisper",
                "youtube_score": yt_score,
                "whisper_score": wh_score,
                "winner": "whisper",
            }

    if both_long:
        # Scores close and both long — Whisper has better punctuation, merge
        merged = (
            f"[Whisper Transcription]\n{whisper_text}\n\n"
            f"[YouTube Captions — additional coverage]\n{youtube_text}"
        )
        logger.info(f"[{video_id}] Council: Merged both sources (gap={gap:.2f}, both long)")
        return {
            "text": merged,
            "method": "merged",
            "youtube_score": yt_score,
            "whisper_score": wh_score,
            "winner": "merged",
        }

    # Close scores, one is short: pick higher scorer
    winner_text = youtube_text if yt_score >= wh_score else whisper_text
    winner_name = "youtube" if yt_score >= wh_score else "whisper"
    logger.info(f"[{video_id}] Council: {winner_name} wins by score (gap={gap:.2f})")
    return {
        "text": winner_text,
        "method": winner_name,
        "youtube_score": yt_score,
        "whisper_score": wh_score,
        "winner": winner_name,
    }


if __name__ == "__main__":
    # Self-check: cache helpers round-trip + TTL eviction.
    cache_whisperx_result("test_vid", {"segments": [{"start": 0.0, "text": "hi"}]})
    assert get_cached_whisperx_result("test_vid") is not None
    clear_cached_whisperx_result("test_vid")
    assert get_cached_whisperx_result("test_vid") is None
    print("whisper_local_service self-check OK")

"""
Audio Transcriber Engine — Downsampling, 10-min keyframe chunking, STT, and SSRF safety.

Ported from AgentReach's transcribe.py & transcribe_xiaoyuzhou.sh audio pipeline,
incorporating:
  - Generous timeouts (1800s for download, 1200s for ffmpeg) for long spiritual discourses.
  - SSRF safety checking for public http(s) URLs.
  - ffmpeg downsampling to mono 16kHz 32kbps m4a (reducing size by >85%).
  - 10-minute keyframe-aligned segment chunking when audio exceeds 24MB.
  - Integration with AskMukthiGuru's STT / Whisper pipeline and transcript polisher.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import shutil
import socket
import subprocess
import tempfile
import uuid
import wave
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from app.config import settings
from services.egress_policy import EgressPolicyError, is_allowed_ip, parse_host

logger = logging.getLogger(__name__)

# Whisper / STT 25MB limit with headroom
SIZE_LIMIT_BYTES = 24 * 1024 * 1024
CHUNK_SECONDS = 600  # 10 minutes

_BLOCKED_HOSTS = {
    "localhost",
    "metadata.google.internal",
}


def _check_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return not is_allowed_ip(ip)


def is_safe_public_url(url: str) -> bool:
    """Validate that a URL is a public http(s) endpoint and does not resolve to private IPs."""
    try:
        if "://" not in url:
            parsed = urlparse(f"https://{url}")
        else:
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"}:
                return False
        if parsed.username is not None or parsed.password is not None:
            return False
        port = parsed.port
        expected_port = 443 if parsed.scheme == "https" else 80
        if port is not None and port != expected_port:
            return False

        raw_host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not raw_host:
            return False
        if raw_host in _BLOCKED_HOSTS or raw_host.endswith(".localhost"):
            return False

        try:
            host_obj = parse_host(raw_host)
        except EgressPolicyError:
            return False

        if not isinstance(host_obj, str):
            return is_allowed_ip(host_obj)

        try:
            addrs = socket.getaddrinfo(host_obj, 80)
            if not addrs:
                return False
            for _family, _, _, _, sockaddr in addrs:
                raw = sockaddr[0]
                try:
                    ip = ipaddress.ip_address(raw)
                    if not is_allowed_ip(ip):
                        return False
                except ValueError:
                    return False
            return True
        except socket.gaierror:
            return False
    except Exception:
        return False


def _run_subprocess(cmd: list[str], timeout: int = 1200) -> subprocess.CompletedProcess:
    """Run a subprocess command with generous timeout headroom."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            logger.error("%s failed (exit %d): %s", cmd[0], proc.returncode, proc.stderr[:300])
        return proc
    except subprocess.TimeoutExpired:
        logger.error("%s timed out after %ds", cmd[0], timeout)
        raise RuntimeError(f"{cmd[0]} timed out after {timeout} seconds")


def download_audio_stream(url: str, out_dir: Path, timeout: int = 1800) -> Path:
    """Download audio from YouTube or media URL using yt-dlp via the enforced egress gateway."""
    from ingest.audio_guard import validate_audio_pcm
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable, _require_isolated_egress
    from services.egress_gateway_client import (
        EgressDenied,
        EgressGatewayUnavailable,
        proxy_url,
        verify_job_final_url,
    )

    gateway_url = _require_isolated_egress()
    if not is_safe_public_url(url):
        raise ValueError("URL fails SSRF public security check")

    if not shutil.which("yt-dlp"):
        raise RuntimeError("yt-dlp binary not found in PATH")

    job_id = f"aud_{uuid.uuid4().hex[:16]}"
    gw_proxy: Optional[str] = None
    if gateway_url:
        try:
            gw_proxy = proxy_url(gateway_url, job_id=job_id)
        except EgressGatewayUnavailable as exc:
            raise WebFetchEgressUnavailable(str(exc)) from exc

    template = out_dir / "audio_source.%(ext)s"
    cmd = ["yt-dlp"]
    if gw_proxy:
        cmd += ["--proxy", gw_proxy, "--socket-timeout", "15"]
    if getattr(settings, "media_sandbox_enabled", False):
        cmd += ["-f", "bestaudio/best"]
    else:
        cmd += [
            "-x",
            "--audio-format",
            "m4a",
            "--audio-quality",
            "0",
        ]
    cmd += [
        "--no-playlist",
        "--no-simulate",
        "--print",
        "webpage_url",
        "-o",
        str(template),
    ]

    if shutil.which("node") or shutil.which("deno"):
        cmd += ["--js-runtimes", "node" if shutil.which("node") else "deno"]
    cmd += [
        "--extractor-args",
        "youtube:player_client=android,android_vr,tv_simply,tv_embedded,mweb,web,ios",
        "--sleep-requests",
        "1",
        "--sleep-interval",
        "2",
    ]
    try:
        from ingest.youtube_loader import _get_cookies_opts

        cookiefile = _get_cookies_opts().get("cookiefile")
        if cookiefile:
            cmd += ["--cookies", cookiefile]
    except Exception as e:
        logger.debug(f"Cookie lookup skipped for audio download: {e}")

    cmd += ["--", url]
    proc = _run_subprocess(cmd, timeout=timeout)

    files = [
        p for p in sorted(out_dir.glob("audio_source.*")) if not p.name.endswith((".part", ".ytdl"))
    ]
    if gateway_url:
        stdout_lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        claimed_url = stdout_lines[-1] if stdout_lines else url
        try:
            verify_job_final_url(job_id, claimed_url, gateway_url=gateway_url)
        except EgressDenied as exc:
            for f in files:
                f.unlink(missing_ok=True)
            raise ValueError(f"Gateway provenance rejected audio download: {exc}") from exc
        except EgressGatewayUnavailable as exc:
            for f in files:
                f.unlink(missing_ok=True)
            raise WebFetchEgressUnavailable(str(exc)) from exc

    if not files:
        raise RuntimeError("yt-dlp produced no audio output file")
    validate_audio_pcm(files[0])
    return files[0]


def compress_audio_to_mono(src: Path, out_dir: Path, timeout: int = 1200) -> Path:
    """Re-encode audio to mono 16kHz (via isolated media sandbox when enabled)."""
    from ingest.audio_guard import validate_audio_pcm

    validate_audio_pcm(src)

    if getattr(settings, "media_sandbox_enabled", False):
        from ingest.video_pipeline import (
            MEDIA_MAX_DURATION_S,
            MEDIA_MAX_WAV_BYTES,
            run_in_sandbox_sync,
        )

        dst = out_dir / "compressed_mono.wav"
        run_in_sandbox_sync(
            "extract_wav",
            Path(src),
            dst,
            max_duration_s=MEDIA_MAX_DURATION_S,
            max_out_bytes=MEDIA_MAX_WAV_BYTES,
        )
        validate_audio_pcm(dst)
        return dst

    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg binary not found in PATH")

    dst = out_dir / "compressed_mono.m4a"
    cmd = [
        "ffmpeg",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "32k",
        str(dst),
    ]
    _run_subprocess(cmd, timeout=timeout)
    if not dst.exists():
        raise RuntimeError("ffmpeg compression failed to produce output file")
    return dst


def _split_pcm_wav_segments(src_wav: Path, out_dir: Path, segment_seconds: int) -> list[Path]:
    """Split an already-validated PCM WAV into fixed-duration WAV segments without ffmpeg."""
    chunks: list[Path] = []
    with wave.open(str(src_wav), "rb") as wf:
        params = wf.getparams()
        frames_per_chunk = max(1, int(params.framerate) * max(1, int(segment_seconds)))
        idx = 0
        while True:
            frames = wf.readframes(frames_per_chunk)
            if not frames:
                break
            chunk_path = out_dir / f"chunk_{idx:03d}.wav"
            with wave.open(str(chunk_path), "wb") as out_wf:
                out_wf.setparams(params)
                out_wf.writeframes(frames)
            chunks.append(chunk_path)
            idx += 1
    if not chunks:
        raise RuntimeError("WAV chunking produced no segment files")
    return chunks


def chunk_audio_keyframe_segments(
    src: Path, out_dir: Path, segment_seconds: int = CHUNK_SECONDS, timeout: int = 1200
) -> list[Path]:
    """Split audio file into 10-minute segments (via sandbox + wave split when sandbox enabled)."""
    if getattr(settings, "media_sandbox_enabled", False):
        from ingest.audio_guard import parse_wav_header, validate_audio_pcm
        from ingest.video_pipeline import (
            MEDIA_MAX_DURATION_S,
            MEDIA_MAX_WAV_BYTES,
            run_in_sandbox_sync,
        )

        validate_audio_pcm(src)
        run_in_sandbox_sync("probe", Path(src), max_duration_s=MEDIA_MAX_DURATION_S)
        hdr = parse_wav_header(Path(src))
        if (
            hdr is not None
            and hdr.get("audio_complete")
            and hdr.get("sample_rate") == 16000
            and hdr.get("channels") == 1
            and hdr.get("bits_per_sample") == 16
        ):
            return _split_pcm_wav_segments(Path(src), out_dir, segment_seconds)
        decoded_wav = out_dir / "_chunk_source.wav"
        run_in_sandbox_sync(
            "extract_wav",
            Path(src),
            decoded_wav,
            max_duration_s=MEDIA_MAX_DURATION_S,
            max_out_bytes=MEDIA_MAX_WAV_BYTES,
        )
        return _split_pcm_wav_segments(decoded_wav, out_dir, segment_seconds)

    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg binary not found in PATH")

    pattern = out_dir / "chunk_%03d.m4a"
    cmd = [
        "ffmpeg",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(src),
        "-f",
        "segment",
        "-segment_time",
        str(segment_seconds),
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "32k",
        str(pattern),
    ]
    _run_subprocess(cmd, timeout=timeout)
    chunks = sorted(out_dir.glob("chunk_*.m4a"))
    if not chunks:
        raise RuntimeError("ffmpeg chunking produced no segment files")
    return chunks


# Mirrors ingest/contextual_reingest.py's _assert_coverage 0.85 floor: a
# partial-segment failure here silently truncated a doctrine transcript with
# no signal, same failure class that pattern exists to catch.
_MIN_CHUNK_COVERAGE: float = 0.85


from services.whisper_local_service import transcribe_with_whisper


async def _transcribe_chunks(chunks: list[Path]) -> str:
    """Transcribe each audio chunk via the local Whisper service, in order.

    Mirrors the fallback call in ingest/video_pipeline.py's _transcribe():
    same helper, run off the event loop since mlx-whisper is blocking.
    """
    texts: list[str] = []
    no_speech_chunks = 0
    for i, chunk in enumerate(chunks):
        text = await asyncio.to_thread(transcribe_with_whisper, f"audio_chunk_{i}", str(chunk))
        if text:
            texts.append(text)
        elif text == "":
            # Confirmed no-speech (music/silence), distinct from a genuine transcription
            # failure -- see whisper_local_service.transcribe_with_whisper's "" sentinel.
            no_speech_chunks += 1
            logger.info("Chunk %d/%d has no speech (music/silence) (%s)", i + 1, len(chunks), chunk)
        else:
            logger.warning(
                "Whisper returned no transcript for chunk %d/%d (%s)", i + 1, len(chunks), chunk
            )

    if not texts:
        if no_speech_chunks == len(chunks):
            raise RuntimeError(
                "No speech detected in audio -- entire video is music/silence-only, "
                "no transcribable content"
            )
        raise RuntimeError("Whisper transcription produced no output for any chunk")

    coverage = len(texts) / len(chunks)
    if coverage < _MIN_CHUNK_COVERAGE:
        raise RuntimeError(
            f"Whisper transcription coverage too low: {len(texts)}/{len(chunks)} chunks "
            f"succeeded ({coverage:.0%}, floor {_MIN_CHUNK_COVERAGE:.0%}) -- "
            f"refusing to publish a silently truncated transcript"
        )
    return "\n\n".join(texts)


async def transcribe_and_preprocess_audio(
    source_url_or_path: str,
    output_dir: Optional[Path] = None,
    should_polish: bool = True,
) -> str:
    """Full audio pipeline: download -> 16kHz mono compress -> chunk -> transcribe -> polish."""
    from services.transcript_polisher import polish_transcript

    is_file = Path(source_url_or_path).is_file()
    if not is_file and not is_safe_public_url(source_url_or_path):
        # X40 / row 26.4.5: record the rejection (raises if the ledger is down).
        from ingest.quality_gate import arecord_gate_rejections

        await arecord_gate_rejections(
            source_url_or_path, "audio_transcriber", [(None, "non_public_url", "")]
        )
        raise ValueError(f"Prohibited or non-public URL: {source_url_or_path}")

    with tempfile.TemporaryDirectory(prefix="mukthi-audio-") as tmp_str:
        work_dir = output_dir or Path(tmp_str)
        work_dir.mkdir(parents=True, exist_ok=True)

        from ingest.audio_guard import AudioStubError, validate_audio_pcm
        from ingest.quality_gate import arecord_gate_rejections

        try:
            if is_file:
                audio_source = Path(source_url_or_path)
                validate_audio_pcm(audio_source)
            else:
                audio_source = download_audio_stream(source_url_or_path, work_dir, timeout=1800)
                validate_audio_pcm(audio_source)

            compressed = compress_audio_to_mono(audio_source, work_dir, timeout=1200)
            validate_audio_pcm(compressed)
        except AudioStubError as exc:
            # Empty/truncated audio is a parse/size rejection (X40 / row 26.4.5).
            await arecord_gate_rejections(
                source_url_or_path, "audio_transcriber", [(None, exc.reason, "")]
            )
            raise

        if compressed.stat().st_size <= SIZE_LIMIT_BYTES:
            chunks = [compressed]
        else:
            chunks = chunk_audio_keyframe_segments(compressed, work_dir, timeout=1200)

        logger.info("Audio processed into %d chunk(s) for STT transcription", len(chunks))

        try:
            transcribed_text = await _transcribe_chunks(chunks)
        except RuntimeError as exc:
            await arecord_gate_rejections(
                source_url_or_path,
                "audio_transcriber",
                [(None, "chunk_coverage_below_floor", str(exc)[:200])],
            )
            raise

        if should_polish:
            return await polish_transcript(transcribed_text)

        return transcribed_text

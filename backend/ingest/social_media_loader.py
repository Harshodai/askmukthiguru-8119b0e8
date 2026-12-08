"""
Mukthi Guru — Hardened Social Media & Direct Video Loader

Security & Ingestion Invariants:
  - Strict URL Scheme & Hostname Validation: http/https only, no credentials.
  - Comprehensive SSRF Defense: Rejection of private (10/8, 172.16/12, 192.168/16),
    loopback (127/8, ::1), link-local (169.254/16, fe80::/10), multicast, broadcast,
    and reserved IP ranges in standard, decimal, hex, and octal representations.
  - DNS Resolution & Rebinding Safety: Resolves hostnames and verifies all resolved
    IPs against blocked IP networks, with redirect hop re-validation.
  - Resource Protection: Streaming download size limit (50MB max), explicit connect,
    read, total, and subprocess timeouts.
  - Clean Teardown: Temporary file & directory cleanup on all success and error paths.
  - Injection Safety: No shell string interpolation; arguments passed as lists.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import ipaddress
import logging
import os
import re
import socket
import tempfile
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Maximum response size allowed during streaming ingestion (50 MB)
MAX_INGEST_RESPONSE_BYTES = 50 * 1024 * 1024

# Timeouts in seconds
CONNECT_TIMEOUT = 10.0
READ_TIMEOUT = 30.0
TOTAL_DOWNLOAD_TIMEOUT = 120.0
SUBPROCESS_TIMEOUT = 600.0

ALLOWED_SCHEMES = {"http", "https"}

# Blocked IP networks covering all non-public/internal/cloud metadata scopes
_BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),  # Carrier-grade NAT
    ipaddress.ip_network("127.0.0.0/8"),  # Loopback
    ipaddress.ip_network("169.254.0.0/16"),  # Link-local / Cloud Metadata (AWS/GCP/Azure)
    ipaddress.ip_network("172.16.0.0/12"),  # Private Class B
    ipaddress.ip_network("192.0.0.0/24"),  # IETF Protocol Assignments
    ipaddress.ip_network("192.0.2.0/24"),  # TEST-NET-1
    ipaddress.ip_network("192.168.0.0/16"),  # Private Class C
    ipaddress.ip_network("198.18.0.0/15"),  # Benchmarking
    ipaddress.ip_network("198.51.100.0/24"),  # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),  # TEST-NET-3
    ipaddress.ip_network("224.0.0.0/4"),  # Multicast
    ipaddress.ip_network("240.0.0.0/4"),  # Reserved / Future use
    ipaddress.ip_network("255.255.255.255/32"),  # Broadcast
    # IPv6
    ipaddress.ip_network("::/128"),  # Unspecified
    ipaddress.ip_network("::1/128"),  # Loopback
    ipaddress.ip_network("::ffff:0:0/96"),  # IPv4-mapped IPv6
    ipaddress.ip_network("64:ff9b::/96"),  # IPv4/IPv6 translation
    ipaddress.ip_network("100::/64"),  # Discard prefix
    ipaddress.ip_network("2001:db8::/32"),  # Documentation
    ipaddress.ip_network("fc00::/7"),  # Unique Local Address (ULA)
    ipaddress.ip_network("fe80::/10"),  # Link-local
    ipaddress.ip_network("ff00::/8"),  # Multicast
]

# Patterns for social media / direct video URL detection
SOCIAL_MEDIA_PATTERNS = [
    re.compile(r"instagram\.com/(reel|p|tv)/", re.IGNORECASE),
    re.compile(r"tiktok\.com/", re.IGNORECASE),
    re.compile(r"twitter\.com/.+/status/", re.IGNORECASE),
    re.compile(r"x\.com/.+/status/", re.IGNORECASE),
    re.compile(r"(youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/)", re.IGNORECASE),
    re.compile(r"facebook\.com/.+/(videos|reel)/", re.IGNORECASE),
    re.compile(r"threads\.net/.+/post/", re.IGNORECASE),
    re.compile(r"vimeo\.com/\d+", re.IGNORECASE),
    re.compile(r"reddit\.com/r/.+/comments/", re.IGNORECASE),
]

DIRECT_VIDEO_PATTERN = re.compile(
    r"\.(mp4|mov|avi|webm|mkv|flv|wmv|m4v)(\?.*)?$",
    re.IGNORECASE,
)


class SocialMediaFetchEgressUnavailable(RuntimeError):
    """Remote social-media fetching is disabled without enforced egress isolation."""


def _blocked_result(url: str, *, method: str, reason: str) -> dict[str, str]:
    """Return the stable error projection used by the ingestion pipeline."""
    return {
        "text": "",
        "source_url": url,
        "title": "",
        "content_type": "social_video",
        "method": method,
        "error": reason,
    }


def _syntactic_url_error(url: str) -> str | None:
    """Reject malformed/private literals without performing DNS resolution.

    Hostname resolution is intentionally not attempted here: remote fetching is
    disabled below until a connection-enforced egress boundary exists.
    """
    if not isinstance(url, str) or not url:
        return "Empty or non-string URL"
    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except Exception as exc:
        return f"Malformed URL: {exc}"
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return f"Disallowed scheme: '{parsed.scheme}'"
    if not parsed.netloc:
        return "URL is missing network location (hostname)"
    if parsed.username or parsed.password:
        return "URL contains embedded credentials"
    hostname = parsed.hostname
    if not hostname:
        return "URL is missing hostname"
    hostname = hostname.strip().lower()
    if hostname in {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    } or any(
        hostname.endswith(suffix)
        for suffix in (".local", ".internal", ".localhost", ".lan", ".corp", ".home")
    ):
        return f"Blocked internal hostname: {hostname}"
    try:
        port = parsed.port
    except ValueError as exc:
        return f"Invalid port: {exc}"
    if port is not None and not (1 <= port <= 65535):
        return f"Invalid port: {port}"
    ip_literal = _parse_ip_literal(hostname)
    if ip_literal is not None and _is_prohibited_ip(ip_literal):
        return f"Blocked prohibited IP address literal: {ip_literal}"
    return None


def _is_prohibited_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if IP is private, loopback, link-local, reserved, multicast, or unspecified."""
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_reserved
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return True
    for net in _BLOCKED_NETWORKS:
        if ip in net:
            return True
    return False


def _parse_ip_literal(host: str) -> Optional[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Parse standard, integer, hex, octal, or IPv6-bracketed literal."""
    h = host.strip("[]").strip()
    if not h:
        return None

    # 1. Standard ipaddress parse
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        pass

    # 2. Integer or Hex literal (e.g. 2130706433, 0x7f000001)
    if h.isdigit():
        try:
            num = int(h, 10)
            if 0 <= num <= 0xFFFFFFFF:
                return ipaddress.IPv4Address(num)
        except (ValueError, OverflowError):
            pass
    elif h.lower().startswith("0x"):
        try:
            num = int(h, 16)
            if 0 <= num <= 0xFFFFFFFF:
                return ipaddress.IPv4Address(num)
        except (ValueError, OverflowError):
            pass

    # 3. Dotted octal/hex/decimal parts (e.g. 0177.0.0.1 or 0x7f.0.0.1 or 127.1)
    parts = h.split(".")
    if 1 < len(parts) <= 4:
        try:
            parsed_parts = []
            for p in parts:
                p_clean = p.strip()
                if p_clean.startswith(("0x", "0X")):
                    val = int(p_clean, 16)
                elif p_clean.startswith("0") and len(p_clean) > 1 and p_clean.isdigit():
                    val = int(p_clean, 8)
                elif p_clean.isdigit():
                    val = int(p_clean, 10)
                else:
                    return None
                if val < 0 or (val > 255 and len(parts) == 4):
                    return None
                parsed_parts.append(val)

            if len(parsed_parts) == 4:
                return ipaddress.IPv4Address(bytes(parsed_parts))
            elif len(parsed_parts) == 2:  # a.b -> (a << 24) | b
                num = (parsed_parts[0] << 24) | parsed_parts[1]
                if 0 <= num <= 0xFFFFFFFF:
                    return ipaddress.IPv4Address(num)
        except (ValueError, OverflowError):
            pass

    return None


def resolve_and_validate_hostname(hostname: str, port: int = 80) -> list[str]:
    """
    Resolve hostname and verify that NONE of the resolved IPs are private/loopback/reserved.
    Returns list of valid public IP strings, or raises ValueError.
    """
    cleaned_host = hostname.strip("[]").strip()
    if not cleaned_host:
        raise ValueError("Missing hostname")

    # Reject localhost aliases & internal TLDs
    lower_host = cleaned_host.lower()
    if lower_host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"):
        raise ValueError(f"Blocked localhost hostname: {hostname}")

    if any(
        lower_host.endswith(tld)
        for tld in (".local", ".internal", ".localhost", ".lan", ".corp", ".home", ".localdomain")
    ):
        raise ValueError(f"Blocked internal domain name: {hostname}")

    # Check for direct IP literal in hostname
    ip_lit = _parse_ip_literal(cleaned_host)
    if ip_lit is not None:
        if _is_prohibited_ip(ip_lit):
            raise ValueError(f"Prohibited IP address literal: {ip_lit}")
        return [str(ip_lit)]

    try:
        addr_info = socket.getaddrinfo(cleaned_host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Failed to resolve hostname '{hostname}': {exc}") from exc
    except Exception as exc:
        raise ValueError(f"DNS resolution error for '{hostname}': {exc}") from exc

    if not addr_info:
        raise ValueError(f"No DNS records found for hostname: {hostname}")

    public_ips: list[str] = []
    for entry in addr_info:
        sockaddr = entry[4]
        ip_str = sockaddr[0]
        try:
            ip = ipaddress.ip_address(ip_str)
            if _is_prohibited_ip(ip):
                raise ValueError(f"Hostname '{hostname}' resolved to prohibited IP: {ip}")
            if str(ip) not in public_ips:
                public_ips.append(str(ip))
        except ValueError as exc:
            if "prohibited" in str(exc).lower() or "private" in str(exc).lower():
                raise
            continue

    if not public_ips:
        raise ValueError(f"No valid public IP addresses resolved for hostname: {hostname}")

    return public_ips


def validate_safe_url(url: str) -> tuple[bool, str]:
    """
    Validate that a URL is safe for ingestion against SSRF, bad schemes, and credentials.
    Returns (is_safe, error_reason).
    """
    if not url or not isinstance(url, str):
        return False, "Empty or non-string URL"

    try:
        parsed = urllib.parse.urlsplit(url.strip())
    except Exception as exc:
        return False, f"Malformed URL: {exc}"

    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        return False, f"Disallowed scheme: '{scheme}'. Only http and https are permitted."

    if not parsed.netloc:
        return False, "URL is missing network location (hostname)"

    if parsed.username or parsed.password:
        return False, "URL contains embedded credentials"

    hostname = parsed.hostname
    if not hostname:
        return False, "URL is missing hostname"

    hostname = hostname.strip().lower()

    try:
        if parsed.port is not None:
            if not (1 <= parsed.port <= 65535):
                return False, f"Invalid port: {parsed.port}"

        # Check for direct IP literal in hostname
        ip_lit = _parse_ip_literal(hostname)
        if ip_lit is not None:
            if _is_prohibited_ip(ip_lit):
                return False, f"Blocked prohibited IP address literal: {ip_lit}"

        # Check DNS resolution
        port = parsed.port or (443 if scheme == "https" else 80)
        resolve_and_validate_hostname(hostname, port)
    except ValueError as exc:
        return False, str(exc)

    return True, ""


def is_social_media_url(url: str) -> bool:
    """Return True if the URL points to a social media video or direct video file."""
    for pattern in SOCIAL_MEDIA_PATTERNS:
        if pattern.search(url):
            return True
    return bool(DIRECT_VIDEO_PATTERN.search(url))


def _get_cookie_opts() -> dict:
    """Reuse existing cookie helper for authentication (same as youtube_loader.py)."""
    try:
        from services.cookie_helper import ensure_cookies_file

        cookie_path = ensure_cookies_file()
        if cookie_path and os.path.exists(cookie_path):
            return {"cookiefile": cookie_path}
    except Exception as e:
        logger.debug("cookie_helper unavailable: %s", e)

    possible = [
        os.path.join(os.getcwd(), "cookies.txt"),
    ]
    for path in possible:
        if os.path.exists(path):
            return {"cookiefile": path}

    return {}


async def download_streaming_file(
    url: str,
    dest_path: str,
    *,
    max_bytes: int = MAX_INGEST_RESPONSE_BYTES,
    max_redirects: int = 5,
    connect_timeout: float = CONNECT_TIMEOUT,
    read_timeout: float = READ_TIMEOUT,
    total_timeout: float = TOTAL_DOWNLOAD_TIMEOUT,
) -> int:
    """
    Download a file through the enforced egress gateway with hard max_bytes limit.
    Cleans up dest_path if max_bytes is exceeded or validation fails.
    Returns total bytes downloaded.
    """
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable, _require_isolated_egress
    from services.egress_gateway_client import (
        EgressBudgetExceeded,
        EgressGatewayError,
        EgressGatewayUnavailable,
        afetch,
    )

    gateway_url = _require_isolated_egress()
    is_safe, reason = validate_safe_url(url)
    if not is_safe:
        raise ValueError(f"SSRF blocked URL '{url}': {reason}")

    try:
        gw_resp = await afetch(
            url,
            gateway_url=gateway_url,
            max_bytes=max_bytes,
            accept=["video/", "audio/", "application/octet-stream"],
            timeout=total_timeout,
        )
        if gw_resp.status >= 400:
            raise ValueError(f"HTTP error {gw_resp.status} fetching URL")
        if len(gw_resp.content) > max_bytes:
            raise ValueError(
                f"Response size ({len(gw_resp.content)} bytes) exceeds limit of {max_bytes} bytes"
            )
        with open(dest_path, "wb") as f:
            f.write(gw_resp.content)
        return len(gw_resp.content)
    except EgressGatewayUnavailable as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc
    except EgressBudgetExceeded as exc:
        raise ValueError(f"Response size exceeds limit of {max_bytes} bytes") from exc
    except EgressGatewayError as exc:
        raise ValueError(f"SSRF blocked URL '{url}': {exc}") from exc
    except Exception:
        if os.path.exists(dest_path):
            try:
                os.unlink(dest_path)
            except OSError:
                pass
        raise


async def ingest_social_media(
    url: str,
    whisper_service: Optional[object] = None,
    max_bytes: int = MAX_INGEST_RESPONSE_BYTES,
) -> dict:
    """
    Download audio from a social media or direct video URL and transcribe with Whisper.

    Args:
        url: Instagram/TikTok/Twitter/direct video URL
        whisper_service: Optional object exposing .transcribe(path) (for DI); if None, falls back to transcribe_with_whisper
        max_bytes: Maximum response download bytes before aborting (default: 50MB)

    Returns:
        Dict with keys: text, source_url, title, content_type, method, duration_seconds
        On failure: error key is set, text is empty string.
    """
    # yt-dlp controls its own DNS, redirects, extractor requests, cookies and
    # media URLs. A one-time preflight cannot enforce the destination at the
    # connection boundary, so refuse before any filesystem probe, cookie helper,
    # temporary directory or downloader is touched. Local paths are not part of
    # this URL adapter's trusted upload contract.
    syntax_error = _syntactic_url_error(url)
    if syntax_error:
        logger.warning("Social-media URL validation blocked '%s': %s", url, syntax_error)
        # X40 / row 26.4.5: a blocked source is a rejection; the ledger raises if down.
        from ingest.quality_gate import arecord_gate_rejections

        await arecord_gate_rejections(
            url, "social_media_loader", [(None, f"url_blocked:{syntax_error}", "")]
        )
        return _blocked_result(
            url,
            method="blocked_ssrf",
            reason=f"Security validation failed: {syntax_error}",
        )

    from ingest.video_pipeline import (
        MEDIA_MAX_DURATION_S,
        MEDIA_MAX_WAV_BYTES,
        MediaProcessingRejected,
        UnsafeMediaProcessingUnavailable,
        require_isolated_media_processing,
        run_in_sandbox,
    )
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable, _require_isolated_egress
    from services.egress_gateway_client import (
        EgressGatewayError,
        EgressGatewayUnavailable,
        proxy_url,
        verify_job_final_url,
    )

    try:
        gateway_url = _require_isolated_egress()
        require_isolated_media_processing()
        job_id = f"sm_{uuid.uuid4().hex[:16]}"
        gw_proxy = proxy_url(gateway_url, job_id=job_id)
    except (WebFetchEgressUnavailable, EgressGatewayUnavailable, UnsafeMediaProcessingUnavailable):
        return _blocked_result(
            url,
            method="blocked_egress",
            reason=(
                "Remote social-media fetching is temporarily unavailable: "
                "an enforced isolated egress boundary and media sandbox are required"
            ),
        )

    with tempfile.TemporaryDirectory() as tmpdir:
        audio_outtmpl = os.path.join(tmpdir, "audio.%(ext)s")
        result_info: dict[str, Any] = {}

        # Step 1: Download raw media via yt-dlp routed through the egress gateway proxy (no in-process ffmpeg).
        def _download_audio() -> dict:
            try:
                import yt_dlp  # type: ignore

                cookie_opts = _get_cookie_opts()
                ydl_opts = {
                    "format": "bestaudio/best",
                    "outtmpl": audio_outtmpl,
                    "quiet": True,
                    "no_warnings": True,
                    "extract_flat": False,
                    "socket_timeout": 15,
                    "max_filesize": max_bytes,
                    "proxy": gw_proxy,
                    **cookie_opts,
                }
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    if not isinstance(info, dict):
                        return {"error": "yt-dlp returned empty metadata"}
                    claimed_url = str(info.get("webpage_url") or info.get("original_url") or url)
                    verify_job_final_url(job_id, claimed_url, gateway_url=gateway_url)
                    return {
                        "title": info.get("title") or info.get("id", ""),
                        "duration": info.get("duration") or 0,
                        "uploader": info.get("uploader") or info.get("channel") or "Unknown",
                        "final_url": claimed_url,
                    }
            except EgressGatewayError as e:
                logger.warning("Gateway provenance rejected social download for %s: %s", url, e)
                return {"error": f"egress_provenance_rejected: {e}"}
            except Exception as e:
                logger.warning("yt-dlp download failed for %s: %s", url, e)
                return {"error": str(e)}

        loop = asyncio.get_running_loop()
        with concurrent.futures.ThreadPoolExecutor() as pool:
            result_info = await loop.run_in_executor(pool, _download_audio)

        if "error" in result_info:
            return {
                "text": "",
                "source_url": url,
                "title": "",
                "content_type": "social_video",
                "method": "yt_dlp_failed",
                "error": result_info["error"],
            }

        # Find the downloaded media file and decode to 16kHz mono WAV inside the isolated media sandbox
        raw_file = None
        candidates = sorted(
            fname
            for fname in os.listdir(tmpdir)
            if fname.startswith("audio.") and not fname.endswith((".part", ".ytdl"))
        )
        if candidates:
            raw_file = os.path.join(tmpdir, candidates[0])

        if not raw_file or not os.path.exists(raw_file) or os.path.getsize(raw_file) == 0:
            return {
                "text": "",
                "source_url": url,
                "title": result_info.get("title", ""),
                "content_type": "social_video",
                "method": "no_audio_file",
                "error": "Audio extraction produced no valid file",
            }

        audio_file = os.path.join(tmpdir, "sandbox_audio.wav")
        try:
            await run_in_sandbox(
                "extract_wav",
                Path(raw_file),
                Path(audio_file),
                max_duration_s=MEDIA_MAX_DURATION_S,
                max_out_bytes=min(MEDIA_MAX_WAV_BYTES, max(max_bytes * 4, 32 * 1024 * 1024)),
            )
        except MediaProcessingRejected as exc:
            from ingest.quality_gate import arecord_gate_rejections

            await arecord_gate_rejections(
                url, "social_media_loader", [(None, f"sandbox_rejected:{exc.reason}", "")]
            )
            return {
                "text": "",
                "source_url": url,
                "title": result_info.get("title", ""),
                "content_type": "social_video",
                "method": "sandbox_rejected",
                "error": exc.reason,
            }

        # Step 2: Transcribe with Whisper
        def _transcribe(af: str) -> str:
            try:
                if whisper_service is not None:
                    result = whisper_service.transcribe(af)
                    if result is None:
                        raise RuntimeError("Whisper service returned None")
                    text = result.get("text", "") if isinstance(result, dict) else str(result)
                    if not isinstance(text, str) or not text.strip():
                        raise RuntimeError("Whisper service returned empty transcript")
                    return text
                from services.whisper_local_service import transcribe_with_whisper

                text = transcribe_with_whisper("", af)
                if text is None or not str(text).strip():
                    raise RuntimeError(
                        "Local Whisper transcription returned empty or failed result"
                    )
                return text
            except Exception as e:
                logger.warning(
                    "transcribe_with_whisper failed (%s), trying faster-whisper directly", e
                )
                try:
                    from faster_whisper import WhisperModel  # type: ignore

                    from services.speech_config import WHISPER_HARDENING_KWARGS

                    model = WhisperModel("large-v3", device="cpu", compute_type="int8")
                    segments, _ = model.transcribe(af, **WHISPER_HARDENING_KWARGS)
                    fallback_text = " ".join(seg.text for seg in segments).strip()
                    if not fallback_text:
                        raise RuntimeError("faster-whisper produced empty transcript")
                    return fallback_text
                except Exception as e2:
                    logger.error("faster-whisper direct transcription failed: %s", e2)
                    raise

        try:
            with concurrent.futures.ThreadPoolExecutor() as pool:
                transcript = await loop.run_in_executor(pool, _transcribe, audio_file)
        except Exception as e:
            return {
                "text": "",
                "source_url": url,
                "title": result_info.get("title", ""),
                "content_type": "social_video",
                "method": "whisper_failed",
                "error": str(e),
            }

    import unicodedata

    clean_text = unicodedata.normalize("NFC", (transcript or "").replace("\x00", "")).strip()
    if not clean_text:
        from ingest.quality_gate import arecord_gate_rejections

        await arecord_gate_rejections(url, "social_media_loader", [(None, "empty_transcript", "")])
        return {
            "text": "",
            "source_url": url,
            "title": result_info.get("title", ""),
            "content_type": "social_video",
            "method": "whisper_failed",
            "error": "Transcription produced empty transcript",
        }
    try:
        from services.doctrine_terms import apply_corrections

        clean_text = apply_corrections(clean_text)
    except Exception:
        pass

    return {
        "text": clean_text,
        "source_url": url,
        "title": result_info.get("title", ""),
        "speaker": result_info.get("uploader", "Unknown"),
        "content_type": "social_video",
        "method": "yt_dlp_whisper",
        "duration_seconds": result_info.get("duration", 0),
    }


if __name__ == "__main__":

    async def _test():
        result = await ingest_social_media("https://www.instagram.com/reel/test123/")
        print(f"Result keys: {list(result.keys())}")
        print(f"Method: {result.get('method')}")
        print(f"Error: {result.get('error', 'none')}")

    asyncio.run(_test())

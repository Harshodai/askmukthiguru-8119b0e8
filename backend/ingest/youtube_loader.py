"""
Mukthi Guru — YouTube Content Loader (Multi-Strategy + Transcript Council)

Design Patterns:
  - Chain of Responsibility: 3-backend transcript cascade
    1. Watch page HTML scrape (ytInitialPlayerResponse → captions)
    2. yt-dlp subtitle download (7-client rotation)
    3. youtube-transcript-api (last resort, blocked on some cloud IPs)
  - Council Pattern: Local Whisper STT runs in parallel for quality comparison
  - Adapter Pattern: Wraps youtube-transcript-api, yt-dlp, and local Whisper

Transcript Council (per video, when enable_transcript_council=True):
  - Fetches captions via 3-backend cascade above
  - ALSO downloads audio and runs local Whisper STT
  - Scores both results on quality heuristics
  - Ingests the best result (or merges both if both are long and close in quality)

Supports both single videos and playlists with sequential extraction (rate-limit safe).
"""

import asyncio
import logging
import os
import re
import tempfile
import time
import uuid
from collections.abc import Callable
from typing import Optional
from urllib.parse import urlsplit

from app.config import settings
from services.egress_policy import is_allowed_ip, parse_host
from services.source_dates import normalize_published_at

logger = logging.getLogger(__name__)

# Pre-extracted transcript staleness thresholds (in seconds)
PRE_EXTRACTED_MAX_AGE_WARN = getattr(
    settings, "pre_extracted_max_age_warn", 7 * 24 * 60 * 60
)  # 7 days — warn but use
PRE_EXTRACTED_MAX_AGE_SKIP = getattr(
    settings, "pre_extracted_max_age_skip", 30 * 24 * 60 * 60
)  # 30 days — skip, re-fetch from YouTube


def _require_youtube_egress() -> str:
    # Only an enforced connection-level boundary can re-enable fetches.
    from ingestion.web_ingest_pipeline import _require_isolated_egress

    return _require_isolated_egress()


_UNTRUSTED_QUEUE = "ingest_untrusted"
_WORKER_CHECK_TTL_S = 10.0
_worker_check_ok_until = 0.0


def _require_untrusted_ingest_worker() -> None:
    """Dispatch-side gate (OPEN-ENG-37): the API never fetches, so it needs no egress of its own.

    This is a liveness check only: queue membership does not establish isolation. The task also
    checks gateway health and selected direct-egress canaries, while network configuration remains
    responsible for the boundary. No consumer or an inspect error refuses dispatch.
    """
    import time

    global _worker_check_ok_until
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable

    if time.monotonic() < _worker_check_ok_until:
        return
    try:
        from celery_config import celery_app

        replies = celery_app.control.inspect(timeout=1.5).active_queues() or {}
    except Exception as exc:  # broker down/unreachable: refuse, do not guess
        raise WebFetchEgressUnavailable(
            f"ingest worker check failed: {type(exc).__name__}"
        ) from exc
    if not any(q.get("name") == _UNTRUSTED_QUEUE for queues in replies.values() for q in queues):
        raise WebFetchEgressUnavailable("no worker is consuming ingest_untrusted")
    _worker_check_ok_until = time.monotonic() + _WORKER_CHECK_TTL_S


def _build_youtube_transcript_api(gateway_url: str | None, *, job_id: str | None = None):
    import inspect

    from youtube_transcript_api import YouTubeTranscriptApi

    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable
    from services.egress_gateway_client import EgressGatewayUnavailable, proxy_url

    if gateway_url:
        try:
            gw_proxy = proxy_url(gateway_url, job_id=job_id)
        except EgressGatewayUnavailable as exc:
            raise WebFetchEgressUnavailable(str(exc)) from exc
        import requests

        session = requests.Session()
        session.trust_env = False
        session.proxies = {"http": gw_proxy, "https": gw_proxy}
        if "http_client" in inspect.signature(YouTubeTranscriptApi).parameters:
            return YouTubeTranscriptApi(http_client=session)
        raise WebFetchEgressUnavailable("YouTubeTranscriptApi does not support http_client proxy")
    raise WebFetchEgressUnavailable("EGRESS_GATEWAY_URL is not configured")


def fetch_youtube_title(video_id: str) -> Optional[str]:
    """Fetch YouTube video title via oEmbed API through the enforced egress gateway."""
    gateway_url = _require_youtube_egress()
    import json

    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable
    from services.egress_gateway_client import EgressGatewayError, EgressGatewayUnavailable, fetch

    url = (
        f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={video_id}&format=json"
    )
    try:
        gw_resp = fetch(
            url,
            gateway_url=gateway_url,
            max_bytes=512 * 1024,
            accept=["application/json"],
            timeout=10.0,
        )
        if gw_resp.status == 200:
            data = json.loads(gw_resp.content.decode("utf-8"))
            return data.get("title")
    except EgressGatewayUnavailable as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc
    except (EgressGatewayError, ValueError, OSError) as e:
        logger.debug(f"[{video_id}] Failed to fetch YouTube title via oEmbed: {e}")
    return None


def _get_cookies_opts() -> dict:
    """Get yt-dlp cookie options.

    Priority:
    1. YOUTUBE_COOKIES_B64 env var (base64-encoded cookies.txt)
    2. cookie_helper auto-extraction (macOS Darwin only)
    3. Known filesystem paths

    Returns empty dict if no cookies found.
    """
    import base64
    import platform
    import tempfile

    cookies_b64 = os.environ.get("YOUTUBE_COOKIES_B64", "").strip()
    if cookies_b64:
        try:
            decoded = base64.b64decode(cookies_b64).decode("utf-8")
            tmp = os.path.join(tempfile.gettempdir(), "youtube_cookies.txt")
            with open(tmp, "w") as f:
                f.write(decoded)
            return {"cookiefile": tmp}
        except Exception as e:
            logger.warning(f"Failed to decode YOUTUBE_COOKIES_B64: {e}")

    cookie_file = os.environ.get("YOUTUBE_COOKIES_FILE", "").strip()
    if cookie_file and os.path.exists(cookie_file):
        return {"cookiefile": cookie_file}

    if platform.system() == "Darwin":
        try:
            from services.cookie_helper import ensure_cookies_file

            cookie_path = ensure_cookies_file()
            if cookie_path and os.path.exists(cookie_path):
                return {"cookiefile": cookie_path}
        except Exception as e:
            logger.warning(f"Failed to use cookie_helper: {e}")

    possible_paths = [
        os.path.join(os.getcwd(), "cookies.txt"),
        os.path.join("/app", "cookies.txt"),
    ]
    for path in possible_paths:
        if os.path.exists(path):
            return {"cookiefile": path}
    return {}


def _get_js_runtime_opts() -> dict:
    """
    Return yt-dlp Python API options for JavaScript runtime support.

    Required to solve YouTube's nsig (n-parameter) signature challenge.
    Without this, yt-dlp cannot decode download URLs and returns
    'Requested format is not available'.
    Falls back to android_sdkless client when no JS runtime is available
    (yt-dlp >= 2026.01.29 default).
    """
    import shutil

    node_path = shutil.which("node") or shutil.which("deno")
    opts: dict = {}
    if node_path:
        runtime = "node" if shutil.which("node") else "deno"
        opts["remote_components"] = ["ejs:github"]
        opts["js_runtimes"] = {runtime: {"path": node_path}}
        logger.debug(f"JS runtime: {runtime}={node_path}")
    else:
        logger.warning("JS runtime not found — using android_sdkless default")
    return opts


def _apply_proxy(gateway_url: str | None = None, *, job_id: str | None = None) -> None:
    """Deprecated no-op, deliberately NOT mutating os.environ.

    It used to export HTTP(S)_PROXY process-wide and never restore it, so every later
    client in the worker (including non-ingest ones) silently inherited the gateway.
    Every remote path here already passes its own proxy (requests.Session.proxies,
    yt-dlp ``proxy``, ``proxy_url`` for httpx). Kept only because three owned-elsewhere
    tests monkeypatch this name; delete it together with those patches.
    """
    return None


# ============================================================
# URL Utilities
# ============================================================


def extract_video_id(url: str) -> Optional[str]:
    """Extract YouTube video ID from various URL formats."""
    patterns = [
        r"(?:v=|/)([0-9A-Za-z_-]{11})(?:\?|&|$)",
        r"(?:youtu\.be/)([0-9A-Za-z_-]{11})",
        r"(?:embed/)([0-9A-Za-z_-]{11})",
        r"(?:shorts/)([0-9A-Za-z_-]{11})",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None


def is_playlist_url(url: str) -> bool:
    """True only for an explicit playlist request (a ``list`` id and no single video id).

    Bulk dispatch: ``watch?v=X&list=Y`` names ONE video that merely carries playlist
    context, so it must not fan out into every member of Y (an unrequested bulk fetch of
    attacker-chosen size). Only ``/playlist?list=Y`` style URLs fan out.
    """
    from urllib.parse import parse_qs, urlsplit

    try:
        has_list = bool(parse_qs(urlsplit(url).query).get("list"))
    except ValueError:
        return False
    return has_list and extract_video_id(url) is None


def is_channel_url(url: str) -> bool:
    """Check if URL is a YouTube channel."""
    channel_patterns = [
        r"youtube\.com/@",
        r"youtube\.com/channel/",
        r"youtube\.com/c/",
        r"youtube\.com/user/",
    ]
    return any(re.search(p, url) for p in channel_patterns)


# ============================================================
# Playlist / Channel Extraction
# ============================================================


def get_playlist_video_urls(playlist_url: str) -> list[dict]:
    """
    Extract all video URLs from a YouTube playlist or channel using yt-dlp via the egress gateway.

    Returns list of dicts with 'url', 'title', 'video_id'.
    Uses flat extraction (no download) for speed.
    """
    gateway_url = _require_youtube_egress()
    import yt_dlp

    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable
    from services.egress_gateway_client import (
        EgressGatewayError,
        EgressGatewayUnavailable,
        proxy_url,
        verify_job_final_url,
    )

    job_id = f"ytpl_{uuid.uuid4().hex[:16]}"
    try:
        gw_proxy = proxy_url(gateway_url, job_id=job_id)
    except EgressGatewayUnavailable as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc

    ydl_opts = {
        "quiet": True,
        "extract_flat": True,
        "no_warnings": True,
        "proxy": gw_proxy,
        "socket_timeout": 15,
    }
    ydl_opts.update(_get_cookies_opts())
    # extract_flat=True doesn't need signature solving, but add JS opts for
    # age-restricted / region-locked playlists that need full info extraction
    ydl_opts.update(_get_js_runtime_opts())

    videos = []
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        try:
            result = ydl.extract_info(playlist_url, download=False)
            if isinstance(result, dict):
                claimed = str(
                    result.get("webpage_url") or result.get("original_url") or playlist_url
                )
                verify_job_final_url(job_id, claimed, gateway_url=gateway_url)
        except EgressGatewayUnavailable as exc:
            raise WebFetchEgressUnavailable(str(exc)) from exc
        except EgressGatewayError as e:
            logger.error(f"Playlist extraction gateway/provenance check failed: {e}")
            return []
        except Exception as e:
            logger.error(f"Failed to extract playlist/channel info: {e}")
            return []

        if result and "entries" in result:
            for entry in result["entries"]:
                if entry:
                    try:
                        videos.append(
                            {
                                "url": f"https://www.youtube.com/watch?v={entry.get('id', '')}",
                                "title": entry.get("title", "Unknown"),
                                "video_id": entry.get("id", ""),
                                "speaker": entry.get("uploader")
                                or entry.get("channel")
                                or "Unknown",
                                "topic": (
                                    entry.get("categories") or entry.get("tags") or ["Spiritual"]
                                )[0]
                                if (entry.get("categories") or entry.get("tags"))
                                else "Spiritual",
                            }
                        )
                    except Exception as e:
                        logger.warning(f"Skipping playlist entry: {e}")

    logger.info(f"Playlist/Channel: found {len(videos)} videos")
    return videos


# ============================================================
# Cascade: Multi-Backend Transcript Fetcher
# Three backends with independent rate-limit pools:
#   1. watch HTML scrape (ytInitialPlayerResponse → captions)
#   2. yt-dlp subtitle download (7-client rotation)
#   3. youtube-transcript-api (last resort)
# ============================================================


def _validate_youtube_caption_url(base_url: str) -> bool:
    try:
        parts = urlsplit(str(base_url or "").strip())
    except ValueError:
        return False
    if parts.scheme.lower() != "https" or parts.username is not None or parts.password is not None:
        return False
    if parts.port not in (None, 443):
        return False
    try:
        host_obj = parse_host(parts.hostname or "")
    except ValueError:
        return False
    if not isinstance(host_obj, str):
        return is_allowed_ip(host_obj) and False  # IP literals not allowed for caption XML
    return (
        host_obj == "youtube.com"
        or host_obj.endswith(".youtube.com")
        or host_obj.endswith(".googlevideo.com")
    )


def _fetch_watch_page_captions(
    video_id: str, languages: list[str], allow_auto: bool = True
) -> Optional[str]:
    """
    Backend 1: Extract captions from YouTube watch page HTML via the egress gateway.
    """
    gateway_url = _require_youtube_egress()
    import html as html_module
    import json

    import defusedxml.ElementTree as ElementTree

    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable
    from services.egress_gateway_client import EgressGatewayError, EgressGatewayUnavailable, fetch

    url = f"https://www.youtube.com/watch?v={video_id}"

    try:
        resp = fetch(
            url,
            gateway_url=gateway_url,
            max_bytes=5 * 1024 * 1024,
            accept=["text/html", "text/plain"],
            timeout=15.0,
        )
        if resp.status != 200:
            logger.debug(f"[{video_id}] Watch page returned {resp.status}")
            return None

        html_text = resp.content.decode("utf-8", errors="replace")
        match = re.search(r"ytInitialPlayerResponse\s*=\s*({.*?});", html_text, re.DOTALL)
        if not match:
            logger.debug(f"[{video_id}] No ytInitialPlayerResponse found in watch page")
            return None

        data = json.loads(match.group(1))

        captions = data.get("captions", {})
        player_response = captions.get("playerCaptionsTracklistRenderer", {})
        tracks = player_response.get("captionTracks", [])

        if not tracks:
            logger.debug(f"[{video_id}] No caption tracks in player response")
            return None

        preferred = None
        fallback = None
        for track in tracks:
            kind = track.get("kind", "")
            if not allow_auto and kind == "asr":
                continue
            lang = track.get("languageCode", "")
            if languages and lang in languages:
                preferred = track
            if fallback is None:
                fallback = track

        selected = preferred or fallback
        if not selected:
            logger.debug(f"[{video_id}] No matching caption tracks after filtering")
            return None

        base_url = selected.get("baseUrl", "")
        if not base_url or not _validate_youtube_caption_url(base_url):
            return None

        captions_resp = fetch(
            base_url,
            gateway_url=gateway_url,
            max_bytes=5 * 1024 * 1024,
            accept=["application/xml", "text/xml", "text/plain"],
            timeout=10.0,
        )
        if captions_resp.status != 200:
            return None

        root = ElementTree.fromstring(captions_resp.content)
        texts = []
        ns = "{http://www.w3.org/2005/11/its}"
        for text_elem in root.iter(f"{ns}text"):
            texts.append(text_elem.text or "")
        if not texts:
            for text_elem in root.iter("text"):
                texts.append(text_elem.text or "")

        result = html_module.unescape(" ".join(texts)).strip()
        if result:
            logger.info(f"[{video_id}] ✅ Watch page captions: {len(result)} chars")
            return result

    except EgressGatewayUnavailable as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc
    except (EgressGatewayError, Exception) as e:
        logger.debug(f"[{video_id}] Watch page scrape failed: {e}")

    return None


def _fetch_youtube_captions_api(
    video_id: str, languages: list[str], allow_auto: bool = True
) -> Optional[str]:
    """
    Backend 3: Fetch captions using youtube-transcript-api v1.x instance-based API via gateway.
    """
    gateway_url = _require_youtube_egress()
    try:
        api = _build_youtube_transcript_api(gateway_url, job_id=f"ytt_{video_id[:16]}")
    except ImportError:
        logger.error("youtube-transcript-api not installed")
        return None
    max_retries = 3

    for attempt in range(max_retries):
        try:
            transcript_list = api.list(video_id)

            # Try manual captions first (highest quality)
            try:
                manual = transcript_list.find_manually_created_transcript(languages)
                fetched = manual.fetch()
                text = " ".join(
                    [
                        getattr(s, "text", s.get("text", "") if isinstance(s, dict) else str(s))
                        for s in fetched
                    ]
                )
                if text.strip():
                    logger.info(f"[{video_id}] ✅ Manual captions: {len(text)} chars")
                    return text.strip()
            except Exception as _e:
                logger.debug("[youtube loader] suppressed non-critical error: %s", _e)

            # Try auto-generated captions
            if allow_auto:
                try:
                    auto = transcript_list.find_generated_transcript(languages)
                    fetched = auto.fetch()
                    text = " ".join(
                        [
                            getattr(s, "text", s.get("text", "") if isinstance(s, dict) else str(s))
                            for s in fetched
                        ]
                    )
                    if text.strip():
                        logger.info(f"[{video_id}] ✅ Auto captions: {len(text)} chars")
                        return text.strip()
                except Exception as _e:
                    logger.debug("[youtube loader] suppressed non-critical error: %s", _e)

            # No transcripts found for requested languages
            logger.debug(f"[{video_id}] No captions for languages: {languages}")
            return None

        except Exception as e:
            err_str = str(e)
            if "429" in err_str or "Too Many Requests" in err_str:
                wait = 2 ** (attempt + 1)  # 2s, 4s, 8s
                logger.warning(
                    f"[{video_id}] Rate limited. Retry {attempt + 1}/{max_retries} in {wait}s"
                )
                time.sleep(wait)
                continue
            # TranscriptsDisabled, NoTranscriptFound, or other permanent errors
            logger.debug(f"[{video_id}] YouTube captions unavailable: {type(e).__name__}")
            return None

    return None


# ============================================================
# Tier 3: yt-dlp Subtitle Download + VTT Parsing
# ============================================================


def fetch_timed_youtube_captions(video_id: str, *, allow_auto: bool) -> tuple[str, list[dict]]:
    """Fetch source timing from the captions API before any transcript cleaning."""
    gateway_url = _require_youtube_egress()
    from decimal import ROUND_HALF_UP, Decimal

    from youtube_transcript_api import NoTranscriptFound, TranscriptsDisabled

    from ingest.caption_timing_intake import CaptionTimingIntakeError

    languages = settings.transcript_languages_list
    try:
        transcripts = _build_youtube_transcript_api(
            gateway_url, job_id=f"ytt_{video_id[:16]}"
        ).list(video_id)
        try:
            selected = transcripts.find_manually_created_transcript(languages)
        except NoTranscriptFound:
            if not allow_auto:
                return "", []
            selected = transcripts.find_generated_transcript(languages)
    except (NoTranscriptFound, TranscriptsDisabled):
        return "", []

    cues = []
    for index, snippet in enumerate(selected.fetch()):
        # Keep any independently recoverable source coordinates on a rejection.  In
        # particular, do not use int()/float() on arbitrary provider values (or bools).
        start = Decimal(str(snippet.start)) if type(snippet.start) in (int, float) else None
        duration = (
            Decimal(str(snippet.duration)) if type(snippet.duration) in (int, float) else None
        )
        start_valid = start is not None and start.is_finite() and start >= 0
        duration_valid = duration is not None and duration.is_finite() and duration > 0
        start_ms = (
            int((start * 1000).to_integral_value(rounding=ROUND_HALF_UP)) if start_valid else None
        )
        end_ms = (
            int(((start + duration) * 1000).to_integral_value(rounding=ROUND_HALF_UP))
            if start_valid and duration_valid
            else None
        )
        if not start_valid or not duration_valid:
            raise CaptionTimingIntakeError(
                "Invalid source caption timing",
                reasons=["invalid_cue_timing"],
                cue_index=index,
                cue_start_time_ms=start_ms,
                cue_end_time_ms=end_ms,
            )
        text = snippet.text
        if not isinstance(text, str):
            raise CaptionTimingIntakeError(
                "Invalid source caption text",
                reasons=["invalid_cue_text"],
                cue_index=index,
                cue_start_time_ms=start_ms,
                cue_end_time_ms=end_ms,
            )
        if text.strip():
            cues.append(
                {
                    "start_time_ms": start_ms,
                    "end_time_ms": end_ms,
                    "text": text,
                }
            )
    return selected.language_code, cues


def _tier3_ytdlp_subtitles(
    video_id: str, languages: list[str], meta: Optional[dict] = None
) -> Optional[str]:
    """
    Download subtitles via yt-dlp routed through the egress gateway proxy and parse VTT/SRT format.

    ``meta`` (optional out-param): receives the yt-dlp info dict's raw ``upload_date`` when present
    (ED-12), so the caller can stamp a source-provided publication date.
    """
    gateway_url = _require_youtube_egress()
    import glob

    import yt_dlp

    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable
    from services.egress_gateway_client import (
        EgressGatewayUnavailable,
        proxy_url,
        verify_job_final_url,
    )

    job_id = f"ytsub_{uuid.uuid4().hex[:16]}"
    try:
        gw_proxy = proxy_url(gateway_url, job_id=job_id)
    except EgressGatewayUnavailable as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc

    url = f"https://www.youtube.com/watch?v={video_id}"

    def run_download():
        with tempfile.TemporaryDirectory() as tmp_dir:
            ydl_opts = {
                "skip_download": True,
                "writesubtitles": True,
                "writeautomaticsub": True,
                "subtitleslangs": languages,
                "subtitlesformat": "vtt/srt/best",
                "outtmpl": f"{tmp_dir}/subs",
                "quiet": True,
                "no_warnings": True,
                "proxy": gw_proxy,
                "socket_timeout": 15,
                "extractor_args": {
                    "youtube": {
                        "player_client": [
                            "android",
                            "android_vr",
                            "tv_simply",
                            "tv_embedded",
                            "mweb",
                            "web",
                            "ios",
                        ]
                    }
                },
            }
            ydl_opts.update(_get_cookies_opts())
            ydl_opts.update(_get_js_runtime_opts())

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if isinstance(info, dict):
                    if meta is not None and info.get("upload_date"):
                        meta["upload_date"] = info["upload_date"]
                    claimed = str(info.get("webpage_url") or info.get("original_url") or url)
                    verify_job_final_url(job_id, claimed, gateway_url=gateway_url)

            sub_files = glob.glob(f"{tmp_dir}/subs*.vtt") + glob.glob(f"{tmp_dir}/subs*.srt")
            if sub_files:
                return _parse_subtitle_file(sub_files[0])
            return None

    try:
        text = run_download()
        if text and text.strip():
            logger.info(f"[{video_id}] ✅ Tier 3 yt-dlp subtitles: {len(text)} chars")
            return text.strip()

        # If failed, refresh cookies once and retry
        logger.warning(
            f"[{video_id}] Tier 3 yt-dlp download failed or yielded no files. Refreshing cookies and retrying..."
        )
        try:
            from services.cookie_helper import ensure_cookies_file

            ensure_cookies_file(force_refresh=True)
        except Exception as e:
            logger.warning(f"Failed to refresh cookies: {e}")

        text = run_download()
        if text and text.strip():
            logger.info(f"[{video_id}] ✅ Tier 3 yt-dlp subtitles (retry): {len(text)} chars")
            return text.strip()

        return None
    except Exception as e:
        logger.warning(f"[{video_id}] Tier 3 yt-dlp download failed: {e}")
        return None


def _parse_subtitle_file(filepath: str) -> Optional[str]:
    """Parse VTT or SRT subtitle file into text with millisecond timestamps preserved and rolling-window deduplication."""
    try:
        with open(filepath, encoding="utf-8") as f:
            content = f.read()
    except Exception as e:
        logger.error(f"Failed to read subtitle file: {e}")
        return None

    def parse_time_to_ms(t_str: str) -> int:
        try:
            parts = t_str.strip().replace(",", ".").split(":")
            if len(parts) == 3:
                h = float(parts[0])
                m = float(parts[1])
                s = float(parts[2])
                return int((h * 3600 + m * 60 + s) * 1000)
            elif len(parts) == 2:
                m = float(parts[0])
                s = float(parts[1])
                return int((m * 60 + s) * 1000)
        except Exception:
            pass
        return 0

    lines_out = []
    rolling_window: list[tuple[str, int, int]] = []  # (text, start_ms, end_ms)

    current_start_ms = 0
    current_end_ms = 0

    for line in content.split("\n"):
        if line.startswith("WEBVTT") or line.startswith("NOTE") or line.startswith("STYLE"):
            continue
        if re.match(r"^\d+$", line.strip()):
            continue
        if "-->" in line:
            parts = line.split("-->")
            if len(parts) == 2:
                current_start_ms = parse_time_to_ms(parts[0])
                current_end_ms = parse_time_to_ms(parts[1].split()[0])
            continue
        if not line.strip():
            continue

        clean = re.sub(r"<[^>]+>", "", line)
        clean = re.sub(r"\{[^}]+\}", "", clean)
        clean = re.sub(r"#.*$", "", clean)
        clean = clean.strip()
        if not clean:
            continue

        # Check rolling window: distance > 3 lines or duration > 10s (10000ms)
        is_duplicate = False
        for idx, (prev_text, prev_start, _prev_end) in enumerate(reversed(rolling_window)):
            distance = idx + 1  # 1-based distance from most recent
            time_diff = abs(current_start_ms - prev_start)
            if clean.lower() == prev_text.lower():
                if distance <= 3 or time_diff < 10000:
                    is_duplicate = True
                    break

        if not is_duplicate:
            ts_sec = current_start_ms / 1000.0
            hours = int(ts_sec // 3600)
            minutes = int((ts_sec % 3600) // 60)
            seconds = ts_sec % 60
            ts_str = f"{hours:02d}:{minutes:02d}:{seconds:06.3f}"

            lines_out.append(f"[{ts_str}] {clean}")
            rolling_window.append((clean, current_start_ms, current_end_ms))
            if len(rolling_window) > 20:
                rolling_window.pop(0)

    return "\n".join(lines_out) if lines_out else None


# ============================================================
# Cascade Fetcher: three backends with independent rate-limit pools
# ============================================================


def _fetch_youtube_captions(
    video_id: str,
    languages: list[str],
    allow_auto: bool = True,
    meta: Optional[dict] = None,
) -> Optional[str]:
    """
    Fetch captions via multi-backend cascade.

    Backend 1: watch HTML scrape (ytInitialPlayerResponse → captions)
    Backend 2: yt-dlp subtitle download (7-client rotation)
    Backend 3: youtube-transcript-api (last resort)
    """
    _require_youtube_egress()
    text = _fetch_watch_page_captions(video_id, languages, allow_auto=allow_auto)
    if text:
        return text

    text = _tier3_ytdlp_subtitles(video_id, languages, meta)
    if text:
        return text

    return _fetch_youtube_captions_api(video_id, languages, allow_auto=allow_auto)


# ============================================================
# Main Transcript Fetcher + Council Logic
def fetch_transcript_hybrid(
    video_id: str,
    title: str = "",
    max_accuracy: bool = False,
    speaker: str = "Unknown",
    topic: str = "Spiritual",
) -> dict:
    """
    Robust transcript fetcher with optional Transcript Council.

    Tries 3 distinct tiers:
     1. Direct API manual captions
     2. Direct API auto-generated captions
     3. yt-dlp subtitle download + VTT parsing (fallback when API rate-limited)

    If Transcript Council is enabled:
    - ALSO runs local Whisper large-v3-turbo STT
    - Compares Quality (using punctuations, lengths)
    - Returns the best transcript (winner)

    Returns:
        Dict with 'text', 'source_url', 'title', 'speaker', 'topic', 'method', optionally 'error'
        and 'council' info (youtube_score, sarvam_score, winner)
    """
    import json
    import os
    import time

    # Helper: check pre-extracted file staleness
    def _check_staleness(path: str, source: str) -> tuple[bool, bool]:
        """Returns (warn, skip) based on file age and YouTube metadata drift."""
        try:
            mtime = os.path.getmtime(path)
            age = time.time() - mtime
            warn = age > PRE_EXTRACTED_MAX_AGE_WARN
            skip = age > PRE_EXTRACTED_MAX_AGE_SKIP
            if warn or skip:
                logger.warning(
                    f"[{video_id}] Pre-extracted {source} age: {age / 86400:.1f} days — {'WARN' if warn else 'OK'}, {'SKIP' if skip else 'USE'}"
                )

            return warn, skip
        except Exception:
            return False, False

    source_url = f"https://www.youtube.com/watch?v={video_id}"
    languages = settings.transcript_languages_list

    # ── Step 0: Check Pre-extracted Transcripts (Tier 0) ──
    # Check transcripts/transcripts.json across container and host layouts
    transcripts_candidates = [
        "/app/transcripts/transcripts.json",
        os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "transcripts",
            "transcripts.json",
        ),
        os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "transcripts",
            "transcripts.json",
        ),
        os.path.join(os.getcwd(), "transcripts", "transcripts.json"),
        os.path.join(os.getcwd(), "..", "transcripts", "transcripts.json"),
    ]
    transcripts_json_path = next(
        (p for p in transcripts_candidates if os.path.exists(p)), transcripts_candidates[0]
    )
    if os.path.exists(transcripts_json_path):
        try:
            warn, skip = _check_staleness(transcripts_json_path, "transcripts.json")
            if not skip:
                with open(transcripts_json_path, encoding="utf-8") as f:
                    data = json.load(f)
                    if video_id in data and data[video_id].get("captions"):
                        logger.info(
                            f"[{video_id}] Found pre-extracted transcript in transcripts.json!"
                        )
                        json_title = (
                            data[video_id].get("title") or data[video_id].get("videoId") or title
                        )
                        return {
                            "text": data[video_id]["captions"],
                            "source_url": source_url,
                            "title": json_title,
                            "speaker": data[video_id].get("channelName", "Unknown"),
                            "topic": topic,
                            "language": data[video_id].get("language_code"),
                            "method": "pre_extracted_json",
                            "video_id": video_id,
                            "channel_name": data[video_id].get("channelName"),
                            "published_at": data[video_id].get("published_at"),
                            "duration": data[video_id].get("duration"),
                            "thumbnail_url": f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
                            "view_count": data[video_id].get("view_count"),
                        }
        except Exception as e:
            logger.warning(f"[{video_id}] Error reading transcripts.json: {e}")

    # Check local pre-extracted transcript markdown files (transcripts/{video_id}.md, scripts/ingestion/corpus/{video_id}/transcript.md)
    root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    candidate_md_paths = [
        os.path.join(root_dir, "transcripts", f"{video_id}.md"),
        os.path.join(root_dir, "scripts", "ingestion", "corpus", video_id, "transcript.md"),
        os.path.join(root_dir, "scripts", "ingestion", "transcripts", f"{video_id}.md"),
    ]
    for transcript_md_path in candidate_md_paths:
        if not os.path.exists(transcript_md_path):
            continue
        try:
            warn, skip = _check_staleness(transcript_md_path, f"{video_id}.md")
            if skip:
                continue
            with open(transcript_md_path, encoding="utf-8") as f:
                content = f.read()
            if "## Transcript" not in content:
                continue
            parts = content.split("## Transcript")
            transcript_text = parts[1].strip()
            if not transcript_text:
                continue

            logger.info(f"[{video_id}] Found pre-extracted transcript in {video_id}.md!")
            # extract title if possible
            parsed_title = title
            parsed_speaker = ""
            parsed_language = ""
            parsed_transcript_hash = ""
            for line in content.split("\n"):
                if line.startswith("# "):
                    parsed_title = line[2:].strip()
                elif line.startswith("**Channel:**"):
                    parsed_speaker = line.split("**Channel:**", 1)[1].strip().strip("`")
                elif line.startswith("**Language:**"):
                    parsed_language = line.split("**Language:**", 1)[1].strip().strip("`")
                elif line.startswith("**Transcript Hash:**"):
                    parsed_transcript_hash = (
                        line.split("**Transcript Hash:**", 1)[1].strip().strip("`")
                    )
            return {
                "text": transcript_text,
                "source_url": source_url,
                "title": parsed_title or title,
                "speaker": parsed_speaker or speaker,
                "topic": topic,
                "language": parsed_language or None,
                "method": "pre_extracted_md",
                "video_id": video_id,
                "channel_name": parsed_speaker or None,
                "published_at": None,  # Not typically in .md files
                "duration": None,
                "thumbnail_url": f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
                "view_count": None,
                "transcript_hash": parsed_transcript_hash or None,
            }
        except Exception as e:
            logger.warning(f"[{video_id}] Error reading {transcript_md_path}: {e}")

    # Local transcript paths above remain usable without network access.
    _require_youtube_egress()  # gate only
    # No process-wide proxy env: each remote client below carries its own gateway proxy.
    # ── Step 1: YouTube Captions (Tier 1 + Tier 2) ──
    youtube_text = None
    yt_meta: dict = {}  # ED-12: filled by Tier 3 with yt-dlp upload_date when it ran

    if os.environ.get("WHISPER_ONLY", "false").lower() == "true":
        logger.info(f"[{video_id}] WHISPER_ONLY mode: skipping YouTube captions")
    else:
        logger.info(f"[{video_id}] Fetching YouTube captions...")
        youtube_text = _fetch_youtube_captions(
            video_id, languages, allow_auto=(not max_accuracy), meta=yt_meta
        )

    # ── Step 2: Council / Whisper Fallback ──
    if (
        settings.enable_transcript_council
        or os.environ.get("WHISPER_ONLY", "false").lower() == "true"
    ):
        logger.info(f"[{video_id}] Running local Whisper large-v3-turbo STT...")
        whisper_text = _run_whisper_stt(video_id)

        # Fallback: if Whisper STT fails (e.g. audio download blocked) and we skipped YouTube captions,
        # fetch YouTube captions now so we don't fail the ingestion entirely.
        if not whisper_text and os.environ.get("WHISPER_ONLY", "false").lower() == "true":
            logger.warning(
                f"[{video_id}] ⚠️ Local Whisper STT failed/blocked. "
                f"Falling back to YouTube captions API..."
            )
            youtube_text = _fetch_youtube_captions(
                video_id, languages, allow_auto=True, meta=yt_meta
            )

        from services.whisper_local_service import council_pick_best

        council_result = council_pick_best(youtube_text, whisper_text, video_id)

        chosen_text = council_result["text"]
        method = f"council_{council_result['method']}"
        council_info = {
            "youtube_score": council_result["youtube_score"],
            "whisper_score": council_result.get("whisper_score", 0.0),
            "winner": council_result["winner"],
        }

        if not chosen_text:
            logger.error(f"[{video_id}] ❌ Council: Both sources failed.")
            return {
                "text": "",
                "source_url": source_url,
                "title": title,
                "speaker": speaker,
                "topic": topic,
                "language": None,
                "method": "failed",
                "error": "All transcript extraction methods failed",
                "council": council_info,
                "video_id": video_id,
                "channel_name": None,
                "published_at": None,
                "duration": None,
                "thumbnail_url": f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
                "view_count": None,
            }

        logger.info(
            f"[{video_id}] ✅ Council complete: {method} "
            f"(YT={council_result['youtube_score']:.2f}, WH={council_result.get('whisper_score', 0.0):.2f})"
        )
        return {
            "text": chosen_text,
            "source_url": source_url,
            "title": title,
            "speaker": speaker,
            "topic": topic,
            "language": None,
            "method": method,
            "council": council_info,
            "video_id": video_id,
            "channel_name": None,
            "published_at": normalize_published_at(yt_meta.get("upload_date")),
            "duration": None,
            "thumbnail_url": f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
            "view_count": None,
        }

    # ── No council: use YouTube only ──
    if youtube_text:
        return {
            "text": youtube_text,
            "source_url": source_url,
            "title": title,
            "speaker": speaker,
            "topic": topic,
            "language": None,
            "method": "youtube_captions",
            "video_id": video_id,
            "channel_name": None,
            "published_at": normalize_published_at(yt_meta.get("upload_date")),
            "duration": None,
            "thumbnail_url": f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
            "view_count": None,
        }

    logger.error(f"[{video_id}] ❌ All transcript extraction methods failed.")
    return {
        "text": "",
        "source_url": source_url,
        "title": title,
        "speaker": speaker,
        "topic": topic,
        "language": None,
        "method": "failed",
        "error": "All transcript extraction methods failed",
        "video_id": video_id,
        "channel_name": None,
        "published_at": None,
        "duration": None,
        "thumbnail_url": f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg",
        "view_count": None,
    }


def _run_whisper_stt(video_id: str) -> Optional[str]:
    """Download audio and transcribe via local Whisper STT. Returns text or None."""
    _require_youtube_egress()
    try:
        from services.whisper_local_service import (
            download_audio,
            transcribe_with_whisper_enhanced,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            audio_path = download_audio(video_id, tmp_dir)
            if not audio_path:
                logger.warning(f"[{video_id}] Whisper STT: audio download failed")
                return None

            # Enhanced wrapper auto-falls back to MLX Whisper when whisperx is
            # disabled or unavailable — council gets the best available text.
            return transcribe_with_whisper_enhanced(video_id, audio_path)
    except Exception as e:
        logger.error(f"[{video_id}] Whisper STT error: {e}")
        return None


# ============================================================
# Concurrent Playlist Extraction (Sequential, Rate-Limit Safe)
# ============================================================


class AdaptiveConcurrencyThrottle:
    """Shrinks effective concurrency when recent failure rate spikes.

    A static semaphore bound only caps peak concurrency — it does nothing once
    YouTube starts 429ing mid-run. This tracks a sliding window of outcomes and
    lowers the number of held permits when the failure rate in that window
    crosses a threshold. Bounded above by the original `max_permits` — this
    only ever throttles down, never above the operator-configured concurrency.

    Shrink behavior is hysteresis-gated: at most ONE permit is removed per
    "failure episode" (a stretch where the window's failure rate stays at or
    above the threshold). The episode flag resets only when the rate drops
    back below the threshold (window cools / recovery observed), so a later
    hot episode may shrink once more — but a sustained burst never drains
    permits one-by-one within a single episode.
    """

    def __init__(self, max_permits: int, window_size: int = 10, failure_threshold: float = 0.4):
        self._max_permits = max(1, max_permits)
        self._window_size = window_size
        self._failure_threshold = failure_threshold
        self._outcomes: list[bool] = []  # True = success
        self._current_permits = self._max_permits
        self._semaphore = asyncio.Semaphore(self._current_permits)
        self._lock = asyncio.Lock()
        self._shrunken_this_episode = False

    async def acquire(self):
        await self._semaphore.acquire()

    def release(self):
        self._semaphore.release()

    async def record_outcome(self, success: bool, holds_permit: bool = True) -> bool:
        """Record an outcome; returns retain_permit — True only when THIS
        caller performed the shrink and must keep its permit (skip release).

        The shrink never awaits while holding `_lock`: the retained permit
        comes from the calling worker (it simply does not release), so no
        semaphore acquire is needed and no deadlock is possible. A caller
        without a permit (`holds_permit=False`) can never retain one, so it
        never performs a shrink — a later permit-holding worker will.
        """
        shrink = False
        async with self._lock:
            self._outcomes.append(success)
            if len(self._outcomes) > self._window_size:
                self._outcomes.pop(0)

            if len(self._outcomes) < self._window_size:
                return False

            failure_rate = 1 - (sum(self._outcomes) / len(self._outcomes))
            if failure_rate < self._failure_threshold:
                # Window cooled / recovery observed — a new failure episode may
                # shrink concurrency once more.
                self._shrunken_this_episode = False
                return False

            if self._shrunken_this_episode or self._current_permits <= 1 or not holds_permit:
                # Already shrank during this hot episode: no further draining
                # while the window stays at/above the threshold. Or the caller
                # holds no permit to retain — defer the shrink to a caller
                # that does.
                return False

            # Shrink by one permit: the caller keeps its permit for the rest
            # of the run, removing it from circulation without touching the
            # semaphore (no separate release path for a "removed" permit).
            self._shrunken_this_episode = True
            self._current_permits -= 1
            shrink = True
            logger.warning(
                f"AdaptiveConcurrencyThrottle: failure_rate={failure_rate:.2f} "
                f"over last {self._window_size} — reducing concurrency to {self._current_permits}"
            )
        return shrink


async def fetch_transcripts_concurrent(
    video_list: list[dict],
    max_workers: Optional[int] = None,
    on_progress: Optional[Callable] = None,
) -> list[dict]:
    """
    Fetch transcripts for multiple videos concurrently to speed up playlist extraction,
    using an adaptive concurrency throttle to bound concurrency and, on sustained
    failures, shrink it further to avoid tripping YouTube rate limits mid-run.

    Args:
        video_list: List of dicts with 'video_id', 'title', 'url'
        max_workers: Max concurrent requests. Default is settings.ingestion_concurrency (5)
        on_progress: Optional callback(video_index, total, result)

    Returns:
        List of transcript result dicts
    """
    from app.config import settings

    limit = getattr(settings, "transcript_concurrent_workers", 1)
    concurrency = max_workers or getattr(settings, "ingestion_concurrency", 5)
    concurrency = min(concurrency, limit)
    throttle = AdaptiveConcurrencyThrottle(max_permits=concurrency)
    total = len(video_list)
    results = [None] * total

    async def fetch_single_video(index: int, video: dict):
        video_id = video.get("video_id", extract_video_id(video.get("url", "")))
        title = video.get("title", "Unknown")

        if not video_id:
            res = {"text": "", "method": "failed", "error": "No video ID"}
            await throttle.record_outcome(False, holds_permit=False)
        else:
            await throttle.acquire()
            try:
                res = await asyncio.to_thread(
                    fetch_transcript_hybrid,
                    video_id,
                    title,
                    False,  # allow auto-captions
                    video.get("speaker", "Unknown"),
                    video.get("topic", "Spiritual"),
                )
            except Exception as e:
                logger.error(f"Error fetching transcript for {video_id}: {e}", exc_info=True)
                res = {"text": "", "method": "failed", "error": str(e)}
            retain_permit = False
            try:
                retain_permit = await throttle.record_outcome(
                    bool(res and res.get("method") != "failed")
                )
            finally:
                # Release unless this call performed the shrink — the retained
                # permit stays held, keeping the pool at the reduced level.
                if not retain_permit:
                    throttle.release()
        results[index] = res
        if on_progress:
            try:
                on_progress(index, total, res)
            except Exception as _e:
                logger.debug("[youtube loader] suppressed non-critical error: %s", _e)

    tasks = [fetch_single_video(i, video) for i, video in enumerate(video_list)]
    await asyncio.gather(*tasks)

    success = sum(1 for r in results if r and r.get("method") != "failed")
    logger.info(f"Extraction complete: {success}/{total} videos successful")

    return results


async def extract_channel_transcripts(channel_url: str) -> list[dict]:
    """Extract transcripts from all videos in a YouTube channel."""
    logger.info(f"Extracting videos from channel: {channel_url}")
    videos = get_playlist_video_urls(channel_url)

    if not videos:
        logger.warning(f"No videos found for channel: {channel_url}")
        return []

    logger.info(f"Found {len(videos)} videos. Starting extraction...")
    return await fetch_transcripts_concurrent(videos)

"""Production code paths run INSIDE the egress drill's `app` container (gwnet only).

Invoked by test_egress_drill_disposable.py as ``python -m tests.integration.egress_drill_app_cases
<case>``; prints one JSON object. Nothing here reaches the real internet: the container's only
route is the gateway, and every origin is a fixture on an internal drill network.

What is REAL: the egress attestation gate (not stubbed), yt-dlp, the youtube_loader functions,
OCRService.extract_text_from_url, the scheduler entry point and the ingest_playlist Celery task
body. What is adapted, and why:
  * The drill CA is added to the trust store used by yt-dlp/requests (``certifi.where`` -> a file
    containing the drill CA). That is the test CLIENT's trust root, the same thing D10 does for
    Chromium via an NSS db; the gateway is not relaxed.
  * The drill DNS maps the production hostname www.youtube.com to the in-drill fixture, so
    hard-coded YouTube URLs run unmodified. The fixture is not YouTube: extractors that need a
    real YouTube page stop at parsing, after the request has crossed the gateway.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from typing import Any

CA_PATH = "/tmp/drill-ca.pem"
_LOG: list[str] = []


def _trust_drill_ca() -> None:
    with open(CA_PATH, "w") as fh:
        fh.write(os.environ["DRILL_CA_PEM"])
    import certifi

    certifi.where = lambda: CA_PATH  # before requests/yt-dlp build their SSL contexts


class _Capture(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        _LOG.append(record.getMessage())


def _capture_logs(*names: str) -> None:
    for n in names:
        lg = logging.getLogger(n)
        lg.setLevel(logging.DEBUG)
        lg.addHandler(_Capture())


def attest() -> dict[str, Any]:
    # The real gate: healthz + policy_version match + direct canary probes must all fail.
    from ingest import youtube_loader
    from services import egress_attestation as ea

    ea.clear_cache()
    return {
        "gate_url": youtube_loader._require_youtube_egress(),
        "check": ea.check().to_public_dict(),
    }


def ytdlp_allowed() -> dict[str, Any]:
    from ingest.youtube_loader import get_playlist_video_urls

    videos = get_playlist_video_urls("https://pub.drill.test/feed.xml")
    return {"count": len(videos), "titles": [v["title"] for v in videos], "log": _LOG}


def ytdlp_refused() -> dict[str, Any]:
    from ingest.youtube_loader import get_playlist_video_urls

    out = {}
    for name, url in {
        "private_literal": "https://10.231.77.10/f",
        "metadata_literal": "https://169.254.169.254/f",
        "ipv6_loopback": "https://[::1]/f",
        "ipv6_ula": "https://[fd00:ec2::254]/f",
        "ipv6_mapped": "https://[::ffff:127.0.0.1]/f",
        "private_name": "https://priv.drill.test/f",
        "metadata_name": "https://meta.drill.test/f",
        "redirect_to_private": "https://pub.drill.test/to-private",
        "redirect_to_meta": "https://pub.drill.test/to-meta",
    }.items():
        _LOG.clear()
        out[name] = {"videos": get_playlist_video_urls(url), "log": list(_LOG)}
    return out


def ytdlp_direct() -> dict[str, Any]:
    # Same library WITHOUT the proxy: must have no route / no resolver.
    import yt_dlp

    out = {}
    for name, url in {
        "by_name": "https://pub.drill.test/feed.xml",
        "by_ip": "https://45.200.200.10/feed.xml",
    }.items():
        try:
            with yt_dlp.YoutubeDL(
                {"quiet": True, "no_warnings": True, "socket_timeout": 4, "proxy": ""}
            ) as y:
                y.extract_info(url, download=False)
            out[name] = "SUCCEEDED"
        except Exception as e:  # noqa: BLE001 - the error text is the evidence
            out[name] = type(e).__name__ + ": " + str(e)[:200]
    return out


def ytdlp_youtube_extractor() -> dict[str, Any]:
    # Real subtitle path with the real YouTube extractor against the YouTube-NAMED fixture.
    from ingest.youtube_loader import _tier3_ytdlp_subtitles

    try:
        res = _tier3_ytdlp_subtitles("DrillVid0001", ["en"])
        return {"result": res}
    except Exception as e:  # noqa: BLE001
        return {"error": type(e).__name__, "detail": str(e)[:300]}


def caption_watch_page() -> dict[str, Any]:
    from ingest.youtube_loader import _fetch_watch_page_captions

    return {"text": _fetch_watch_page_captions("DrillVid0001", ["en"])}


def caption_timed() -> dict[str, Any]:
    # Real fetch_timed_youtube_captions (youtube-transcript-api over the gateway proxy).
    from ingest.youtube_loader import fetch_timed_youtube_captions

    try:
        language, cues = fetch_timed_youtube_captions("DrillVid0001", allow_auto=True)
        return {"language": language, "cues": cues}
    except Exception as e:  # noqa: BLE001
        return {"error": type(e).__name__, "detail": str(e)[:300]}


def caption_direct() -> dict[str, Any]:
    import requests

    s = requests.Session()
    s.trust_env = False
    try:
        s.get("https://www.youtube.com/watch?v=DrillVid0001", timeout=4)
        return {"direct": "SUCCEEDED"}
    except requests.RequestException as e:
        return {"direct": type(e).__name__, "detail": str(e)[:200]}


def _ocr_service():
    from services import ocr_service

    svc = ocr_service.OCRService()
    # Only the OCR MODEL step (after the fetch boundary) is replaced: no model weights in drill.
    svc._extract_from_file = lambda path, url="": {  # type: ignore[method-assign]
        "text": "OCR-REACHED",
        "source_url": url,
        "content_type": "image",
        "confidence": 1.0,
        "bytes": os.path.getsize(path),
    }
    return ocr_service, svc


def ocr_allowed() -> dict[str, Any]:
    _, svc = _ocr_service()
    return asyncio.run(svc.extract_text_from_url("https://pub.drill.test/img.png"))


_OCR_TARGETS = {
    "ipv6_loopback": "http://[::1]/x.png",
    "ipv6_mapped": "http://[::ffff:127.0.0.1]/x.png",
    "ipv6_link_local": "http://[fe80::1]/x.png",
    "ipv6_ula": "http://[fc00::1]/x.png",
    "ipv6_metadata": "http://[fd00:ec2::254]/x.png",
    "private_literal": "http://10.231.77.10/x.png",
    "metadata_literal": "http://169.254.169.254/x.png",
    "private_name": "http://priv.drill.test/x.png",
    # http origins so hop 2 reaches the IP policy (an https origin trips the downgrade rule first)
    "redirect_to_private": "http://pub.drill.test/to-private",
    "redirect_to_private_ip": "http://pub.drill.test/to-private-ip",
    "redirect_to_meta": "http://pub.drill.test/to-meta",
    "redirect_https_to_http": "https://pub.drill.test/to-private",
}


def ocr_refused(neutralize_local_check: bool) -> dict[str, Any]:
    ocr_service, svc = _ocr_service()
    if neutralize_local_check:
        # Switch OFF the in-process literal pre-check so ONLY the gateway can refuse.
        ocr_service.parse_host = lambda h: h
    return {k: asyncio.run(svc.extract_text_from_url(u)) for k, u in _OCR_TARGETS.items()}


def ocr_direct() -> dict[str, Any]:
    import httpx

    try:
        httpx.get("https://pub.drill.test/img.png", timeout=4, trust_env=False)
        return {"direct": "SUCCEEDED"}
    except httpx.HTTPError as e:
        return {"direct": type(e).__name__, "detail": str(e)[:200]}


def scheduled_sync() -> dict[str, Any]:
    """Real scheduler entry -> real ingest_playlist task body -> real yt-dlp -> gateway."""
    os.environ.update(
        ENABLE_SCHEDULED_YOUTUBE_SYNC="true",
        SCHEDULED_YOUTUBE_SYNC_PLAYLIST_URL="https://www.youtube.com/playlist?list=PLDrillSched01",
        SCHEDULED_YOUTUBE_SYNC_TENANT_ID="drill-tenant",
        CANONICAL_EVIDENCE_TIMED_CAPTION_INTAKE_ENABLED="true",
        REDIS_URL="redis://unused:6379/0",
    )
    from infrastructure import scheduler
    from tasks.ingest_tasks import ingest_playlist

    class OneShotRedis:  # in-memory stand-in for the weekly dedupe claim only
        def __init__(self) -> None:
            self.kv: dict[str, str] = {}

        def ping(self):
            return True

        def set(self, k, v, nx=False, ex=None):
            if nx and k in self.kv:
                return None
            self.kv[k] = v
            return True

        def get(self, k):
            return self.kv.get(k)

        def eval(self, *_a, **_k):
            return 1

        def close(self):
            pass

    results: list[Any] = []

    def run_task_inline(args=(), kwargs=None, task_id=None, **_):
        # Same task body, executed in this process instead of a broker round trip.
        r = ingest_playlist.apply(args=args, kwargs=kwargs or {}, task_id=task_id)
        results.append(r.result)
        return r

    scheduler._get_scheduler_redis = lambda: OneShotRedis()
    # Only Celery's progress write to the (absent) Redis result backend is replaced; the task
    # body, its egress gate and its fetch are untouched.
    ingest_playlist.update_state = lambda *_a, **_k: None  # type: ignore[method-assign]
    ingest_playlist.apply_async = run_task_inline  # type: ignore[method-assign]
    asyncio.run(scheduler.sync_youtube_playlist())
    return {"task_results": results, "log": _LOG}


CASES = {
    "attest": attest,
    "ytdlp_allowed": ytdlp_allowed,
    "ytdlp_refused": ytdlp_refused,
    "ytdlp_direct": ytdlp_direct,
    "ytdlp_youtube_extractor": ytdlp_youtube_extractor,
    "caption_watch_page": caption_watch_page,
    "caption_timed": caption_timed,
    "caption_direct": caption_direct,
    "ocr_allowed": ocr_allowed,
    "ocr_refused_local": lambda: ocr_refused(False),
    "ocr_refused_gateway_only": lambda: ocr_refused(True),
    "ocr_direct": ocr_direct,
    "scheduled_sync": scheduled_sync,
}

if __name__ == "__main__":
    _trust_drill_ca()
    _capture_logs("ingest.youtube_loader", "tasks.ingest_tasks", "infrastructure.scheduler")
    print(json.dumps(CASES[sys.argv[1]](), default=str))

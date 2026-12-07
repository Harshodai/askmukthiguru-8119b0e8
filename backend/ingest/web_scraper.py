"""Web scraper helper module using Jina Reader (r.jina.ai), resource-isolated BeautifulSoup fallback, and gateway-fetched RSS parsing."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from services.egress_policy import is_allowed_ip, parse_host

logger = logging.getLogger(__name__)

_MAX_HTML_PARSE_BYTES = 5 * 1024 * 1024
_MAX_HTML_TEXT_CHARS = 2_000_000
_HTML_PARSE_MEMORY_BYTES = 512 * 1024 * 1024
_HTML_PARSE_TIMEOUT_S = 15


def _validate_gateway_target_url(url: str) -> str:
    """Validate scheme, credentials, port, and hostname/IP literal via egress_policy."""
    parts = urlsplit(str(url or "").strip())
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parts.scheme!r}")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Embedded credentials are not allowed in URL")
    port = parts.port
    expected_port = 443 if scheme == "https" else 80
    if port is not None and port != expected_port:
        raise ValueError(f"Non-standard port {port} is not allowed")
    host_obj = parse_host(parts.hostname or "")
    if not isinstance(host_obj, str) and not is_allowed_ip(host_obj):
        raise ValueError(f"Private/internal address denied: {host_obj}")
    return str(url).strip()


def _extract_html_text_worker_main() -> None:
    """Child-process BeautifulSoup HTML extractor (resource-limited for OPEN-ENG-04)."""
    from bs4 import BeautifulSoup

    raw = sys.stdin.buffer.read(_MAX_HTML_PARSE_BYTES + 1)
    if len(raw) > _MAX_HTML_PARSE_BYTES:
        sys.stdout.write(json.dumps({"error": f"HTML exceeds {_MAX_HTML_PARSE_BYTES} bytes"}))
        sys.exit(3)
    soup = BeautifulSoup(raw, "html.parser")
    for element in soup(["script", "style", "nav", "header", "footer", "iframe", "aside"]):
        element.decompose()
    text = soup.get_text(separator="\n")
    cleaned_lines = [line.strip() for line in text.splitlines() if line.strip()]
    joined = "\n".join(cleaned_lines)
    if len(joined) > _MAX_HTML_TEXT_CHARS:
        joined = joined[:_MAX_HTML_TEXT_CHARS]
    sys.stdout.write(json.dumps({"text": joined}))


def _limit_html_child(timeout_s: int) -> None:
    import resource

    cpu_limit = max(1, int(timeout_s) + 5)
    for which, value in (
        (resource.RLIMIT_AS, _HTML_PARSE_MEMORY_BYTES),
        (resource.RLIMIT_CPU, cpu_limit),
    ):
        try:
            resource.setrlimit(which, (value, value))
        except (ValueError, OSError):
            pass


def parse_html_isolated(content: bytes, *, timeout_s: int = _HTML_PARSE_TIMEOUT_S) -> str:
    """Parse untrusted HTML bytes in a resource-limited child process (OPEN-ENG-04)."""
    if not isinstance(content, (bytes, bytearray)):
        raise ValueError("HTML input must be bytes")
    raw = bytes(content)
    if len(raw) > _MAX_HTML_PARSE_BYTES:
        raise ValueError(f"Response size exceeds limit of {_MAX_HTML_PARSE_BYTES} bytes")
    backend_dir = str(Path(__file__).resolve().parents[1])
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from ingest.web_scraper import _extract_html_text_worker_main; "
        "_extract_html_text_worker_main()"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code, backend_dir],
            input=raw,
            capture_output=True,
            timeout=timeout_s,
            preexec_fn=lambda: _limit_html_child(timeout_s),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("HTML parsing timed out") from exc
    try:
        payload = json.loads(proc.stdout.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("HTML parsing failed under resource limits") from exc
    if proc.returncode != 0 or "text" not in payload:
        raise ValueError(str(payload.get("error", "HTML parsing failed")))
    return str(payload["text"])


async def fetch_web_article_jina(
    url: str,
    timeout: float = 30.0,
    max_bytes: int = 5 * 1024 * 1024,
) -> Optional[str]:
    """Fetch clean markdown content using Jina Reader (https://r.jina.ai/{url}) via egress gateway."""
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable, _require_isolated_egress
    from services.egress_gateway_client import (
        EgressGatewayError,
        EgressGatewayUnavailable,
        afetch,
    )

    gateway_url = _require_isolated_egress()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    _validate_gateway_target_url(url)

    jina_url = f"https://r.jina.ai/{url}"
    try:
        gw_resp = await afetch(
            jina_url,
            gateway_url=gateway_url,
            max_bytes=max_bytes,
            accept=["text/", "application/octet-stream"],
            timeout=timeout,
        )
    except EgressGatewayUnavailable as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc
    except EgressGatewayError as exc:
        logger.warning(
            "Jina Reader gateway fetch failed for %s: %s (falling back to BeautifulSoup)", url, exc
        )
        return None

    if gw_resp.status != 200:
        logger.warning("Jina Reader returned status %s for %s", gw_resp.status, url)
        return None
    if len(gw_resp.content) > max_bytes:
        logger.warning("Jina Reader response for %s exceeded limit of %s bytes", url, max_bytes)
        return None

    text = gw_resp.content.decode("utf-8", errors="replace").strip()
    if text and len(text) > 100:
        logger.info("Successfully fetched article via Jina Reader: %s (%d chars)", url, len(text))
        return text
    return None


async def _reject_web(url: str, reason: str) -> None:
    """Record a web-scrape rejection in the shared X40 ledger (row 26.4.5).

    Called right before the original ValueError is raised, so the caller still sees the
    same error; if the ledger itself is down this raises RejectionLedgerPersistenceError.
    """
    from ingest.quality_gate import arecord_gate_rejections

    await arecord_gate_rejections(url, "web_scraper", [(None, reason, "")])


async def scrape_and_clean_web_article(
    url: str,
    is_url_safe_func: Callable[[str], bool],
    timeout: float = 20.0,
    max_bytes: int = 5 * 1024 * 1024,
    use_jina: bool = True,
) -> str:
    """Scrape and extract clean text content from a web URL via the enforced egress gateway.

    Uses 2-Tier strategy:
      Tier 1: Jina Reader (https://r.jina.ai/{url}) via gateway
      Tier 2: Resource-isolated BeautifulSoup extraction via gateway
    """
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable, _require_isolated_egress
    from services.egress_gateway_client import (
        EgressBudgetExceeded,
        EgressGatewayError,
        EgressGatewayUnavailable,
        afetch,
    )

    gateway_url = _require_isolated_egress()
    _validate_gateway_target_url(url)
    if not is_url_safe_func(url):
        await _reject_web(url, "private_or_prohibited_ip")
        raise ValueError("URL resolves to a private or prohibited IP address")

    raw_text = ""
    if use_jina:
        jina_result = await fetch_web_article_jina(url, timeout=timeout, max_bytes=max_bytes)
        if jina_result:
            raw_text = jina_result

    if not raw_text:
        try:
            gw_resp = await afetch(
                url,
                gateway_url=gateway_url,
                max_bytes=max_bytes,
                accept=["text/html", "text/plain", "application/xhtml+xml"],
                timeout=timeout,
            )
        except EgressGatewayUnavailable as exc:
            raise WebFetchEgressUnavailable(str(exc)) from exc
        except EgressBudgetExceeded as exc:
            raise ValueError(f"Response size exceeds limit of {max_bytes} bytes") from exc
        except EgressGatewayError as exc:
            raise ValueError(f"Gateway refused web scrape for {url}: {exc}") from exc

        if gw_resp.status >= 400:
            await _reject_web(url, f"http_error_{gw_resp.status}")
            raise ValueError(f"HTTP error {gw_resp.status} fetching {url}")
        if len(gw_resp.content) > max_bytes:
            await _reject_web(url, "response_too_large")
            raise ValueError(f"Response size exceeds limit of {max_bytes} bytes")

        try:
            raw_text = await asyncio.to_thread(
                parse_html_isolated,
                gw_resp.content,
                timeout_s=max(1, min(int(timeout), _HTML_PARSE_TIMEOUT_S)),
            )
        except ValueError as exc:
            await _reject_web(url, f"html_parse_failed:{exc}")
            raise

    raw_text = (
        raw_text.replace("\x00", "")
        .replace("<|begin_of_text|>", "")
        .replace("<|eot_id|>", "")
        .replace("<|end_of_text|>", "")
    )
    raw_text = unicodedata.normalize("NFC", raw_text).strip()

    # Why no try/except: a failing doctrine-term correction used to be swallowed and the
    # uncorrected text shipped silently. Let it raise so the ingest job fails visibly.
    from services.doctrine_terms import apply_corrections

    return apply_corrections(raw_text)


def parse_rss_feed(
    feed_url: str,
    max_entries: int = 10,
) -> list[dict[str, Any]]:
    """Fetch RSS/Atom XML through the enforced egress gateway and parse locally.

    Never passes a URL directly to ``feedparser.parse(url)``.
    """
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable, _require_isolated_egress
    from services.egress_gateway_client import (
        EgressGatewayError,
        EgressGatewayUnavailable,
        fetch,
    )

    gateway_url = _require_isolated_egress()
    _validate_gateway_target_url(feed_url)
    try:
        import feedparser
    except ImportError:
        logger.warning("feedparser package not installed. Cannot parse RSS feed: %s", feed_url)
        return []

    try:
        gw_resp = fetch(
            feed_url,
            gateway_url=gateway_url,
            max_bytes=_MAX_HTML_PARSE_BYTES,
            accept=[
                "application/rss+xml",
                "application/atom+xml",
                "application/xml",
                "text/xml",
                "text/plain",
            ],
            timeout=20.0,
        )
    except EgressGatewayUnavailable as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc
    except EgressGatewayError as exc:
        raise ValueError(f"Gateway refused RSS feed {feed_url}: {exc}") from exc

    parsed = feedparser.parse(gw_resp.content)
    entries = []
    for entry in getattr(parsed, "entries", [])[:max_entries]:
        entries.append(
            {
                "title": getattr(entry, "title", "").strip(),
                "link": getattr(entry, "link", "").strip(),
                "published": getattr(entry, "published", getattr(entry, "updated", "")).strip(),
                "summary": getattr(entry, "summary", getattr(entry, "description", "")).strip(),
            }
        )
    return entries

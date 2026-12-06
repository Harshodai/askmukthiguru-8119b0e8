"""
Web content ingestion pipeline — feeds the doctrine corpus.

Skill applied: `playwright-scraper-skill`. Use this to ingest teaching pages,
transcripts, and blog posts that are JS-rendered or behind light anti-bot
protection, clean them, and hand structured chunks to your existing
`ingest/pipeline.py`.

Design (matches the skill's use-case matrix):
  * `fetch_static(url)`  — plain httpx for server-rendered pages (fast path).
  * `fetch_dynamic(url)` — Playwright headless Chromium for JS-heavy pages.
  * `fetch_stealth(url)` — Playwright with anti-bot hardening (real UA,
    navigator.webdriver hidden, human-like delays) for protected sources.
  * `extract_clean_text(html)` — readability-style main-content extraction.
  * `to_chunks(...)` — doctrine-ready chunks with provenance for GraphRAG
    grounding (every chunk carries source URL + retrieved_at so SHACL's
    "every teaching cites a source" rule holds).

Install once:
    pip install playwright httpx beautifulsoup4
    playwright install chromium

Run headless in your ingestion worker (Celery), not in the request path.
"""

from __future__ import annotations

import hashlib
import logging
import random
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse, urlsplit

from services.egress_policy import is_allowed_ip, parse_host

logger = logging.getLogger("web_ingest")


class SourceTooLargeError(ValueError):
    """The source exceeded a fetch limit and cannot be registered completely."""


class UnsafeSourceTargetError(ValueError):
    """A redirect target does not satisfy the source URL policy."""


class WebFetchEgressUnavailable(UnsafeSourceTargetError):
    """Web fetching is disabled until an enforced egress boundary is available."""


def _require_isolated_egress() -> str:
    """Verify runtime egress attestation and return the attested gateway URL."""
    from services.egress_attestation import EgressAttestationError, require_gateway_url

    try:
        return require_gateway_url()
    except EgressAttestationError as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc


# Approved source domains and YouTube channels
_ALLOWED_DOMAINS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "img.youtube.com",
}
_ALLOWED_CHANNEL_IDS = {
    "UCgpnCoXhTWbkblGdEGVHqGQ",  # Sri Preethaji
    "UCtnfOYa5C7jFBAz0mn1Zv1A",  # Sri Krishnaji
}
_ALLOWED_IMAGE_DOMAINS = {"img.youtube.com"}


def _extract_youtube_channel_id(url: str) -> Optional[str]:
    """Extract YouTube channel ID from various URL formats."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()

    # youtube.com/channel/UCxxx
    if host == "youtube.com" or host.endswith(".youtube.com"):
        path = parsed.path
        if path.startswith("/channel/"):
            return path.split("/channel/")[1].split("/")[0]
        if path.startswith("/c/") or path.startswith("/user/"):
            # Custom URLs need API resolution - reject for safety
            return None
        # Watch URLs: /watch?v=xxx&channel=UCxxx or extract from video page
        if path == "/watch":
            query = parse_qs(parsed.query)
            if "channel" in query:
                return query["channel"][0]
    # youtu.be/xxx - short URLs don't contain channel info directly
    return None


def _validate_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.port not in (None, 443):
        raise ValueError("Source URL must use HTTPS on port 443")
    if parsed.username or parsed.password:
        raise ValueError(f"Embedded credentials not allowed: {url}")
    host_obj = parse_host(parsed.hostname or "")
    if not isinstance(host_obj, str):
        if not is_allowed_ip(host_obj):
            raise ValueError(f"Private/internal address denied: {url}")
        raise ValueError(f"IP literals are not allowed: {host_obj}")
    host = host_obj
    # Domain allowlist check
    is_allowed_youtube = host == "youtube.com" or host.endswith(".youtube.com")
    if host not in _ALLOWED_DOMAINS and not is_allowed_youtube:
        raise ValueError(f"Domain not allowed: {host}")
    # YouTube channel ownership validation
    if is_allowed_youtube or host == "youtu.be" or host.endswith(".youtu.be"):
        channel_id = _extract_youtube_channel_id(url)
        if channel_id and channel_id not in _ALLOWED_CHANNEL_IDS:
            raise ValueError(f"YouTube channel not allowed: {channel_id}")
        if channel_id is None:
            # Cannot verify channel ownership - reject unverified URLs
            if is_allowed_youtube:
                path = parsed.path
                if (
                    path.startswith("/c/")
                    or path.startswith("/user/")
                    or (path == "/watch" and "channel" not in parse_qs(parsed.query))
                ):
                    raise ValueError(
                        "YouTube custom URL or watch URL without channel parameter not allowed; use /channel/UCxxx format"
                    )
            if host == "youtu.be" or host.endswith(".youtu.be"):
                raise ValueError(
                    "YouTube short URL (youtu.be) cannot be verified for channel ownership; use full /channel/UCxxx URL"
                )
    return url


_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


@dataclass
class IngestedDoc:
    url: str
    title: str
    text: str
    retrieved_at: float = field(default_factory=time.time)
    method: str = "static"

    @property
    def doc_id(self) -> str:
        return hashlib.sha256(self.url.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Static fetch (fast path)
# ---------------------------------------------------------------------------


async def fetch_static(url: str, *, timeout: float = 20.0) -> IngestedDoc:
    return await _fetch_static(url, timeout=timeout)


async def _fetch_static(url: str, *, timeout: float = 20.0) -> IngestedDoc:
    gateway_url = _require_isolated_egress()
    from app.config import settings as app_settings
    from services.egress_gateway_client import (
        EgressBudgetExceeded,
        EgressContentTypeRejected,
        EgressDenied,
        EgressGatewayUnavailable,
        EgressUpstreamError,
        afetch,
    )

    max_bytes = getattr(app_settings, "web_ingest_max_response_bytes", 5 * 1024 * 1024)
    max_chars = getattr(app_settings, "web_ingest_max_dom_chars", 500_000)
    request_timeout = getattr(app_settings, "web_ingest_request_timeout", 30)
    # Validate URL before any gateway request
    await _validate_and_normalize(url)
    try:
        gw_resp = await afetch(
            url,
            gateway_url=gateway_url,
            max_bytes=max_bytes,
            accept=["text/", "application/xhtml+xml", "application/xml"],
            timeout=min(float(timeout), float(request_timeout)),
        )
    except EgressGatewayUnavailable as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc
    except EgressBudgetExceeded as exc:
        raise SourceTooLargeError("Web response exceeds configured size limit") from exc
    except (EgressDenied, EgressContentTypeRejected) as exc:
        raise UnsafeSourceTargetError(str(exc)) from exc
    except EgressUpstreamError as exc:
        raise RuntimeError(f"Gateway upstream fetch failed: {exc}") from exc

    for hop in gw_resp.chain or []:
        if isinstance(hop, dict) and hop.get("url"):
            await _validate_redirect(str(hop["url"]))
    effective_url = await _validate_redirect(gw_resp.final_url)
    if len(gw_resp.content) > max_bytes:
        raise SourceTooLargeError("Web response exceeds configured size limit")
    content = _complete_dom(gw_resp.content.decode("utf-8", errors="replace"), max_chars)
    title, text = extract_clean_text(content)
    return IngestedDoc(url=effective_url, title=title, text=text, method="static")


# ---------------------------------------------------------------------------
# Dynamic fetch (Playwright, JS-rendered)
# ---------------------------------------------------------------------------

_PLAYWRIGHT_MAX_SUBRESOURCES = 150


def _is_browser_subresource_allowed(req_url: str) -> bool:
    """Validate every Playwright subresource/navigation URL against egress policy & allowlist."""
    try:
        parts = urlsplit(str(req_url or "").strip())
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https"):
        return False
    if parts.username is not None or parts.password is not None:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    expected_port = 443 if parts.scheme.lower() == "https" else 80
    if port is not None and port != expected_port:
        return False
    try:
        host_obj = parse_host(parts.hostname or "")
    except ValueError:
        return False
    if not isinstance(host_obj, str):
        return False
    if host_obj in _ALLOWED_DOMAINS or any(
        host_obj == dom or host_obj.endswith(f".{dom}") for dom in _ALLOWED_DOMAINS
    ):
        return True
    # Also permit official allowed domains if present
    from services.web_search_service import APPROVED_SOURCE_DOMAINS

    return any(host_obj == d or host_obj.endswith(f".{d}") for d in APPROVED_SOURCE_DOMAINS)


async def _install_playwright_route_guard(
    ctx,
    *,
    max_subresources: int = _PLAYWRIGHT_MAX_SUBRESOURCES,
) -> dict[str, Any]:
    """Intercept all browser subresources, enforcing host allowlist and request budget."""
    state: dict[str, Any] = {"count": 0, "blocked": [], "budget_exceeded": False}
    route_fn = getattr(ctx, "route", None)
    if not callable(route_fn):
        return state

    async def _on_route(route) -> None:
        req = route.request
        req_url = str(getattr(req, "url", "") or "")
        state["count"] = int(state["count"]) + 1
        if int(state["count"]) > max_subresources:
            state["budget_exceeded"] = True
            state["blocked"].append(req_url)
            await route.abort("blockedbyclient")
            return
        if not _is_browser_subresource_allowed(req_url):
            state["blocked"].append(req_url)
            await route.abort("blockedbyclient")
            return
        await route.continue_()

    await route_fn("**/*", _on_route)
    return state


async def fetch_dynamic(url: str, *, wait_ms: int = 4000) -> IngestedDoc:
    gateway_url = _require_isolated_egress()
    from playwright.async_api import async_playwright

    from app.config import settings as app_settings
    from services.egress_gateway_client import (
        EgressDenied,
        EgressGatewayUnavailable,
        proxy_url,
        verify_job_final_url,
    )

    page_timeout = getattr(app_settings, "web_ingest_page_timeout", 30_000)
    max_chars = getattr(app_settings, "web_ingest_max_dom_chars", 500_000)
    # Validate URL before any network request
    await _validate_and_normalize(url)
    job_id = f"pw_{uuid.uuid4().hex[:16]}"
    try:
        gw_proxy = proxy_url(gateway_url, job_id=job_id)
    except EgressGatewayUnavailable as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc
    gw_host = urlsplit(gw_proxy).hostname or "egress-gateway"
    launch_args = [
        f"--proxy-server={gw_proxy}",
        f"--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE {gw_host}",
        "--disable-quic",
        "--disable-webrtc",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    ]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=launch_args)
        try:
            ctx = await browser.new_context(
                user_agent=_UA,
                service_workers="block",
                proxy={"server": gw_proxy},
            )
            route_state = await _install_playwright_route_guard(ctx)
            page = await ctx.new_page()
            await page.goto(url, wait_until="networkidle", timeout=page_timeout)
            await page.wait_for_timeout(wait_ms)
            if route_state.get("budget_exceeded"):
                raise SourceTooLargeError("Browser subresource request budget exceeded")
            effective_url = await _validate_redirect(page.url)
            try:
                verify_job_final_url(job_id, effective_url, gateway_url=gateway_url)
            except EgressDenied as exc:
                raise UnsafeSourceTargetError(str(exc)) from exc
            except EgressGatewayUnavailable as exc:
                raise WebFetchEgressUnavailable(str(exc)) from exc
            html = _complete_dom(await page.content(), max_chars)
            if page.url != effective_url:
                raise UnsafeSourceTargetError("Source URL changed during document extraction")
        finally:
            await browser.close()
    title, text = extract_clean_text(html)
    return IngestedDoc(url=effective_url, title=title, text=text, method="dynamic")


# ---------------------------------------------------------------------------
# Stealth fetch (anti-bot hardened — from the skill's playbook)
# ---------------------------------------------------------------------------

_STEALTH_INIT = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3]});
window.chrome = { runtime: {} };
"""


async def fetch_stealth(url: str, *, wait_ms: int = 6000) -> IngestedDoc:
    gateway_url = _require_isolated_egress()
    from playwright.async_api import async_playwright

    from app.config import settings as app_settings
    from services.egress_gateway_client import (
        EgressDenied,
        EgressGatewayUnavailable,
        proxy_url,
        verify_job_final_url,
    )

    max_chars = getattr(app_settings, "web_ingest_max_dom_chars", 500_000)
    # Validate URL before any network request
    await _validate_and_normalize(url)
    job_id = f"pws_{uuid.uuid4().hex[:16]}"
    try:
        gw_proxy = proxy_url(gateway_url, job_id=job_id)
    except EgressGatewayUnavailable as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc
    gw_host = urlsplit(gw_proxy).hostname or "egress-gateway"
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=[
                f"--proxy-server={gw_proxy}",
                f"--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE {gw_host}",
                "--disable-quic",
                "--disable-webrtc",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        try:
            ctx = await browser.new_context(
                user_agent=_UA,
                locale="en-US",
                service_workers="block",
                proxy={"server": gw_proxy},
            )
            await ctx.add_init_script(_STEALTH_INIT)
            route_state = await _install_playwright_route_guard(ctx)
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            # human-like behavior: small random delays + a scroll
            await page.wait_for_timeout(wait_ms + random.randint(500, 2000))
            await page.mouse.wheel(0, random.randint(300, 900))
            await page.wait_for_timeout(random.randint(800, 1800))
            if route_state.get("budget_exceeded"):
                raise SourceTooLargeError("Browser subresource request budget exceeded")
            effective_url = await _validate_redirect(page.url)
            try:
                verify_job_final_url(job_id, effective_url, gateway_url=gateway_url)
            except EgressDenied as exc:
                raise UnsafeSourceTargetError(str(exc)) from exc
            except EgressGatewayUnavailable as exc:
                raise WebFetchEgressUnavailable(str(exc)) from exc
            html = _complete_dom(await page.content(), max_chars)
            if page.url != effective_url:
                raise UnsafeSourceTargetError("Source URL changed during document extraction")
        finally:
            await browser.close()
    title, text = extract_clean_text(html)
    return IngestedDoc(url=effective_url, title=title, text=text, method="stealth")


def _complete_dom(html: str, max_chars: int) -> str:
    if len(html) > max_chars:
        raise SourceTooLargeError("Web document exceeds configured DOM size limit")
    return html


# ---------------------------------------------------------------------------
# Clean-text extraction (readability-lite)
# ---------------------------------------------------------------------------

_BLOCK_TAGS = (
    "script",
    "style",
    "noscript",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "iframe",
    "svg",
)


def extract_clean_text(html: str) -> tuple[str, str]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string if soup.title and soup.title.string else "").strip()
    for tag in soup(_BLOCK_TAGS):
        tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.body or soup
    text = main.get_text(separator="\n")
    # collapse whitespace
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return title, text.strip()


# ---------------------------------------------------------------------------
# Chunking for the doctrine corpus (GraphRAG-grounded)
# ---------------------------------------------------------------------------


def to_chunks(doc: IngestedDoc, *, max_chars: int = 1200, overlap: int = 150) -> list[dict]:
    """Split into overlapping chunks, each carrying provenance. The `source`
    field is what the SHACL TeachingShape requires — no chunk without a source."""
    words = doc.text.split()
    chunks, i, n = [], 0, 0
    step = max(1, max_chars - overlap)
    advance = max(1, step // 5)
    while i < len(words):
        window = " ".join(words[i : i + max_chars // 5])  # ~5 chars/word
        if not window.strip():
            break
        chunks.append(
            {
                "chunk_id": f"{doc.doc_id}-{n}",
                "text": window,
                "source": doc.url,
                "title": doc.title,
                "retrieved_at": doc.retrieved_at,
                "method": doc.method,
            }
        )
        n += 1
        i += advance
    return chunks


async def _validate_and_normalize(url: str) -> str:
    try:
        _validate_url(url)
    except ValueError as exc:
        raise UnsafeSourceTargetError("Source URL violates source URL policy") from exc
    return url


async def _validate_redirect(url: str) -> str:
    try:
        _validate_url(url)
    except ValueError as exc:
        raise UnsafeSourceTargetError("Redirect target violates source URL policy") from exc
    return url


# Cap on followed redirect hops (OWASP SSRF: validate every hop, fail closed).
_MAX_REDIRECT_HOPS = 5


async def _redirect_guard(response) -> None:
    """httpx response event-hook: validate each redirect target per hop.

    Registered via ``event_hooks={"response": [_redirect_guard]}`` so it runs
    for every intermediate redirect response (httpx calls response hooks per
    hop since 0.19). Raising aborts the chain before the next request.
    """
    location = response.headers.get("location")
    if not location:
        return
    try:
        is_redirect = response.is_redirect
    except Exception:
        is_redirect = response.status_code in (301, 302, 303, 307, 308)
    if not is_redirect:
        return
    import httpx

    try:
        next_url = str(response.request.url.join(location))
    except (httpx.InvalidURL, ValueError) as exc:
        raise UnsafeSourceTargetError("Malformed redirect target") from exc
    await _validate_redirect(next_url)


async def fetch_document(url: str, *, mode: str = "auto") -> IngestedDoc:
    """Fetch and extract one complete source document without chunking it.

    Governed intake needs the exact extracted source text so its release hash
    and review spans describe the original page rather than a lossy join of
    overlapping retrieval chunks.
    """
    url = await _validate_and_normalize(url)
    doc: Optional[IngestedDoc] = None
    if mode in ("auto", "static"):
        try:
            doc = await fetch_static(url)
            if len(doc.text) < 400:
                mode = "dynamic"
        except (SourceTooLargeError, UnsafeSourceTargetError):
            raise
        except Exception as exc:
            logger.info("static fetch failed for %s (%s)", url, type(exc).__name__)
            if mode == "static":
                raise
            mode = "dynamic"
    if doc is None or len(doc.text) < 400:
        try:
            doc = await (fetch_stealth(url) if mode == "stealth" else fetch_dynamic(url))
        except (SourceTooLargeError, UnsafeSourceTargetError):
            raise
        except Exception as exc:
            logger.warning("%s fetch failed for %s (%s)", mode, url, type(exc).__name__)
            if mode != "stealth":
                doc = await fetch_stealth(url)
            else:
                raise
    return doc


async def ingest_url(url: str, *, mode: str = "auto") -> list[dict]:
    """One-call helper: fetch (auto-escalating) + chunk. `mode` ∈
    auto|static|dynamic|stealth. Auto tries static first, escalates on thin
    content or 403."""
    return to_chunks(await fetch_document(url, mode=mode))


# ---------------------------------------------------------------------------
# Self-test (extraction + chunking only; no network)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    html = (
        """<html><head><title>Breath Awareness — Ekam</title>
    <script>var x=1;</script><style>.a{}</style></head>
    <body><nav>menu</nav><main><h1>Breath Awareness</h1>
    <p>Observe the natural flow of breath without controlling it. """
        + " ".join(["word"] * 400)
        + """</p>
    </main><footer>footer</footer></body></html>"""
    )
    t, txt = extract_clean_text(html)
    assert t == "Breath Awareness — Ekam"
    assert "menu" not in txt and "footer" not in txt and "var x" not in txt
    doc = IngestedDoc(url="https://example.org/breath", title=t, text=txt)
    chunks = to_chunks(doc, max_chars=300)
    assert chunks and all(c["source"] == "https://example.org/breath" for c in chunks)
    print(f"web-ingest self-test OK — extracted {len(txt)} chars, {len(chunks)} chunks")

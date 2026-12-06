"""PDF parser helper module using the enforced egress gateway and resource-isolated pypdf parsing."""

from __future__ import annotations

import asyncio
import logging
import unicodedata
from collections.abc import Callable
from urllib.parse import urlsplit

from services.egress_policy import is_allowed_ip, parse_host

logger = logging.getLogger(__name__)


def _validate_pdf_url(url: str) -> str:
    parts = urlsplit(str(url or "").strip())
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parts.scheme!r}")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Embedded credentials are not allowed in PDF URL")
    port = parts.port
    expected_port = 443 if scheme == "https" else 80
    if port is not None and port != expected_port:
        raise ValueError(f"Non-standard port {port} is not allowed")
    host_obj = parse_host(parts.hostname or "")
    if not isinstance(host_obj, str) and not is_allowed_ip(host_obj):
        raise ValueError(f"Private/internal address denied: {host_obj}")
    return str(url).strip()


async def download_and_parse_pdf(
    url: str,
    is_url_safe_func: Callable[[str], bool],
    timeout: float = 30.0,
    max_bytes: int = 5 * 1024 * 1024,
) -> str:
    """Download via the enforced egress gateway and extract text in a resource-limited child process."""
    from ingest.canonical_pdf_intake import MAX_PDF_BYTES, parse_pdf_isolated
    from ingestion.web_ingest_pipeline import WebFetchEgressUnavailable, _require_isolated_egress
    from services.egress_gateway_client import (
        EgressBudgetExceeded,
        EgressGatewayError,
        EgressGatewayUnavailable,
        afetch,
    )

    gateway_url = _require_isolated_egress()
    _validate_pdf_url(url)
    if not is_url_safe_func(url):
        raise ValueError("URL resolves to a private or prohibited IP address")

    effective_max_bytes = min(int(max_bytes), MAX_PDF_BYTES)
    try:
        gw_resp = await afetch(
            url,
            gateway_url=gateway_url,
            max_bytes=effective_max_bytes,
            accept=["application/pdf", "application/octet-stream"],
            timeout=timeout,
        )
    except EgressGatewayUnavailable as exc:
        raise WebFetchEgressUnavailable(str(exc)) from exc
    except EgressBudgetExceeded as exc:
        raise ValueError(f"Response size exceeds limit of {effective_max_bytes} bytes") from exc
    except EgressGatewayError as exc:
        raise ValueError(f"Gateway refused PDF fetch for {url}: {exc}") from exc

    if gw_resp.status >= 400:
        raise ValueError(f"HTTP error {gw_resp.status} fetching PDF {url}")
    if len(gw_resp.content) > effective_max_bytes:
        raise ValueError(f"Response size exceeds limit of {effective_max_bytes} bytes")

    manifest = await asyncio.to_thread(
        parse_pdf_isolated,
        gw_resp.content,
        max(1, int(timeout)),
    )
    pages_text = [page.text.strip() for page in manifest.pages if page.text and page.text.strip()]
    raw_text = "\n\n".join(pages_text)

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

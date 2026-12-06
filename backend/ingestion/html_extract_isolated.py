"""Untrusted HTML -> (title, text) in a resource-limited child process (OPEN-ENG-04).

Why: BeautifulSoup/html.parser runs on attacker-controlled markup (pathological nesting,
huge attribute soup, parser bugs). Same containment as ``parse_pdf_isolated``: child process,
``-I`` interpreter, wall-clock timeout, RLIMIT_CPU/AS. The child is trusted only to parse:
the parent recomputes every hash and re-checks every size from the bytes it actually holds,
so a compromised child cannot attest identity or smuggle an oversized result.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# Mirrors the fetch-side budgets (web_ingest_max_response_bytes / _max_dom_chars defaults);
# enforced again here so this module is safe regardless of what the caller already checked.
MAX_HTML_BYTES = 8 * 1024 * 1024
MAX_TEXT_CHARS = 2_000_000
DEFAULT_TIMEOUT_S = 15

# Same block list the in-process extractor always used (behaviour is unchanged, only where it runs).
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


class HTMLParseIsolationError(ValueError):
    """The HTML could not be parsed safely (timeout, limit, malformed, oversized)."""


@dataclass(frozen=True)
class HTMLExtraction:
    source_sha256: str  # recomputed by the parent from the input bytes
    title: str
    text: str
    text_sha256: str  # recomputed by the parent from the returned text


def extract_clean_text_inline(html: str) -> tuple[str, str]:
    """The actual parse. Runs ONLY inside the child (or in tests of the child entrypoint)."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string if soup.title and soup.title.string else "").strip()
    for tag in soup(_BLOCK_TAGS):
        tag.decompose()
    main = soup.find("main") or soup.find("article") or soup.body or soup
    text = main.get_text(separator="\n")
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return str(title), text.strip()


def _worker_main() -> None:  # child process only
    try:
        title, text = extract_clean_text_inline(sys.stdin.buffer.read().decode("utf-8", "replace"))
        out, code = {"title": title, "text": text}, 0
    except Exception as exc:  # noqa: BLE001 - child boundary: any parser failure becomes a typed error
        # Only the exception class name crosses the boundary, never parser output or markup.
        out, code = {"error": type(exc).__name__}, 3
    sys.stdout.write(json.dumps(out))
    sys.exit(code)


def parse_html_isolated(html: bytes | str, timeout_s: int = DEFAULT_TIMEOUT_S) -> HTMLExtraction:
    data = html.encode("utf-8") if isinstance(html, str) else html
    if not isinstance(data, bytes) or len(data) > MAX_HTML_BYTES:
        raise HTMLParseIsolationError("HTML input is not bytes or exceeds the size limit")
    # Reuse the PDF child's limiter so both untrusted parsers share one RLIMIT policy.
    from ingest.canonical_pdf_intake import _limit_child

    backend_dir = str(Path(__file__).resolve().parents[1])
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from ingestion.html_extract_isolated import _worker_main; _worker_main()"
    )
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell, bytes via stdin
            [sys.executable, "-I", "-c", code, backend_dir],
            input=data,
            capture_output=True,
            timeout=timeout_s,
            preexec_fn=lambda: _limit_child(timeout_s),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTMLParseIsolationError("HTML parsing timed out") from exc
    try:
        payload = json.loads(proc.stdout.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        # Killed by a resource limit (OOM / SIGXCPU) or crashed before writing JSON.
        raise HTMLParseIsolationError("HTML parsing failed under resource limits") from exc
    if proc.returncode != 0 or not isinstance(payload, dict) or "text" not in payload:
        raise HTMLParseIsolationError(
            f"HTML parsing failed: {str(payload.get('error', 'unknown'))[:60]}"
        )
    title, text = payload.get("title"), payload["text"]
    if not isinstance(title, str) or not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
        raise HTMLParseIsolationError("HTML parser returned an invalid or oversized result")
    return HTMLExtraction(
        source_sha256=hashlib.sha256(data).hexdigest(),
        title=title,
        text=text,
        text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )

"""Extract a reviewable PDF manifest; this does not register or license evidence."""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass

import pypdf
from pypdf import PdfReader

MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_PAGES = 500
MAX_EXTRACTED_CHARS = 5_000_000


class PDFIntakeError(ValueError):
    """The PDF cannot safely produce a complete extraction manifest."""


@dataclass(frozen=True)
class PDFPage:
    page_number: int
    text: str
    text_sha256: str


@dataclass(frozen=True)
class PDFExtractionManifest:
    source_sha256: str
    extractor: str
    extractor_version: str
    pages: tuple[PDFPage, ...]


def _extract(content: bytes) -> tuple[str, ...]:
    try:
        with PdfReader(io.BytesIO(content), strict=True) as reader:
            if reader.is_encrypted:
                raise PDFIntakeError("Encrypted PDFs are not supported")
            if not 0 < len(reader.pages) <= MAX_PAGES:
                raise PDFIntakeError("PDF page count is empty or exceeds the limit")
            pages = []
            total = 0
            for page in reader.pages:
                text = page.extract_text()
                if not isinstance(text, str) or "\x00" in text:
                    raise PDFIntakeError("PDF extraction returned invalid text")
                total += len(text)
                if total > MAX_EXTRACTED_CHARS:
                    raise PDFIntakeError("PDF extracted text exceeds the limit")
                pages.append(text)
            if not any(text.strip() for text in pages):
                raise PDFIntakeError("PDF contains no extractable text")
            return tuple(pages)
    except PDFIntakeError:
        raise
    except Exception as exc:
        raise PDFIntakeError("PDF is malformed or could not be extracted") from exc


def extract_pdf_manifest(content: bytes) -> PDFExtractionManifest:
    """Extract twice from immutable bytes and refuse inconsistent results.

    Page numbers are one-based PDF page indexes, not printed page labels.
    Text is the extractor's output, not a claim of human-verified transcription.
    """
    if type(content) is not bytes:
        raise PDFIntakeError("PDF input must be immutable bytes")
    if not content or len(content) > MAX_PDF_BYTES or not content.startswith(b"%PDF-"):
        raise PDFIntakeError("PDF input is empty, oversized, or invalid")
    pages = _extract(content)
    if pages != _extract(content):
        raise PDFIntakeError("PDF extraction was inconsistent")
    return PDFExtractionManifest(
        source_sha256=hashlib.sha256(content).hexdigest(),
        extractor="pypdf",
        extractor_version=pypdf.__version__,
        pages=tuple(
            PDFPage(number, text, hashlib.sha256(text.encode("utf-8")).hexdigest())
            for number, text in enumerate(pages, start=1)
        ),
    )

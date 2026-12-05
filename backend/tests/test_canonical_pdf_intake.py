"""Hermetic checks for the unregistered PDF extraction manifest."""

import hashlib
import io

import pytest
from pypdf import PdfReader, PdfWriter
from test_pdf_extraction import _build_in_memory_pdf

from ingest import canonical_pdf_intake as intake


def _pdf(*texts: str, encrypted: bool = False) -> bytes:
    writer = PdfWriter()
    for text in texts:
        writer.add_page(PdfReader(io.BytesIO(_build_in_memory_pdf(text))).pages[0])
    if encrypted:
        writer.encrypt("secret")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_manifest_preserves_pages_provenance_and_retry_identity():
    content = _pdf(" First page  ", "Second page")
    manifest = intake.extract_pdf_manifest(content)
    assert manifest == intake.extract_pdf_manifest(content)
    assert manifest.source_sha256 == hashlib.sha256(content).hexdigest()
    assert manifest.extractor == "pypdf"
    assert manifest.extractor_version
    assert [(p.page_number, p.text) for p in manifest.pages] == [
        (1, " First page  "),
        (2, "Second page"),
    ]
    for page in manifest.pages:
        assert page.text_sha256 == hashlib.sha256(page.text.encode("utf-8")).hexdigest()
    assert intake.extract_pdf_manifest(_pdf("Changed", "Second page")).source_sha256 != (
        manifest.source_sha256
    )


@pytest.mark.parametrize(
    "content", [b"", b"not a pdf", b"%PDF-1.4\ninvalid", bytearray(b"%PDF-1.4")]
)
def test_invalid_or_mutable_input_is_refused(content):
    with pytest.raises(intake.PDFIntakeError):
        intake.extract_pdf_manifest(content)


def test_encrypted_and_empty_extraction_are_refused():
    for content in (_pdf("secret", encrypted=True), _pdf("   ")):
        with pytest.raises(intake.PDFIntakeError):
            intake.extract_pdf_manifest(content)


def test_limits_refuse_without_truncating(monkeypatch):
    content = _pdf("first", "second")
    monkeypatch.setattr(intake, "MAX_PDF_BYTES", len(content) - 1)
    with pytest.raises(intake.PDFIntakeError, match="oversized"):
        intake.extract_pdf_manifest(content)
    monkeypatch.setattr(intake, "MAX_PDF_BYTES", len(content))
    monkeypatch.setattr(intake, "MAX_PAGES", 1)
    with pytest.raises(intake.PDFIntakeError, match="page count"):
        intake.extract_pdf_manifest(content)
    monkeypatch.setattr(intake, "MAX_PAGES", 2)
    monkeypatch.setattr(intake, "MAX_EXTRACTED_CHARS", 3)
    with pytest.raises(intake.PDFIntakeError, match="text exceeds"):
        intake.extract_pdf_manifest(content)


def test_inconsistent_extraction_is_refused(monkeypatch):
    results = iter([("first",), ("changed",)])
    monkeypatch.setattr(intake, "_extract", lambda _: next(results))
    with pytest.raises(intake.PDFIntakeError, match="inconsistent"):
        intake.extract_pdf_manifest(_pdf("first"))


def test_extraction_does_not_use_network(monkeypatch):
    import socket

    def refuse_network(*args, **kwargs):
        raise AssertionError("network access is forbidden")

    monkeypatch.setattr(socket, "socket", refuse_network)
    assert intake.extract_pdf_manifest(_pdf("Local text")).pages[0].text == "Local text"

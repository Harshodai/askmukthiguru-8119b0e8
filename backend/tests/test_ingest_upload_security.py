"""F-SEC-1 item 9 after e4a3b0838: the legacy /api/ingest/upload path fails closed.

The legacy route used to parse untrusted PDF bytes with pypdf inside the API
process. It now refuses every upload with 503 unless governed, sandboxed intake
is enabled, so the bounded-read and magic-byte gates live only in
``ingest.canonical_pdf_intake`` (MAX_PDF_BYTES, ``%PDF-`` prefix).

These tests drive the real endpoint: every payload class that used to exercise
a gate (valid PDF, renamed JPEG, wrong magic, wrong suffix, empty, oversized)
must get 503 on the legacy path, and neither the in-process parser nor the
Celery dispatch may run.
"""

from __future__ import annotations

import io
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from ingest import canonical_pdf_intake

_PDF = b"%PDF-1.0\n1 0 obj<</Type /Catalog>>endobj\n%%EOF\n"
_PAYLOADS = {
    "valid_pdf": (_PDF, "test.pdf"),
    "jpeg_renamed": (b"\xff\xd8\xff\xe0" + b"\x00" * 100, "test.pdf"),
    "wrong_magic": (b"BEEF" + b"\x00" * 100, "test.pdf"),
    "non_pdf_suffix": (_PDF, "test.txt"),
    "empty": (b"", "test.pdf"),
    "oversized": (_PDF + b"\x00" * (canonical_pdf_intake.MAX_PDF_BYTES + 1), "test.pdf"),
}


@pytest.fixture(scope="module")
def client():
    from app.main import app
    from services.auth_service import require_aal2

    async def _admin():
        return {"id": "test-admin", "is_superuser": True}

    app.dependency_overrides[require_aal2] = _admin
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


@pytest.mark.parametrize("name", sorted(_PAYLOADS))
def test_legacy_upload_fails_closed_without_parsing(client, monkeypatch, name):
    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", False)
    monkeypatch.setattr(settings, "canonical_pdf_intake_enabled", False)
    content, filename = _PAYLOADS[name]
    with (
        patch("pypdf.PdfReader") as reader,
        patch("tasks.ingest_tasks.ingest_document_task.apply_async") as dispatch,
    ):
        resp = client.post(
            "/api/ingest/upload",
            files={"file": (filename, io.BytesIO(content), "application/pdf")},
            data={"max_accuracy": "false", "tags": "test"},
        )
    assert resp.status_code == 503
    assert "governed sandboxed intake" in resp.text
    reader.assert_not_called()
    dispatch.assert_not_called()


def test_governed_intake_keeps_size_and_magic_gates():
    """The gates removed from the legacy route must still exist where uploads now go."""
    assert canonical_pdf_intake.MAX_PDF_BYTES == 25 * 1024 * 1024
    with open(canonical_pdf_intake.__file__, encoding="utf-8") as handle:
        assert 'startswith(b"%PDF-")' in handle.read()

"""Governed PDF upload, end to end through the real pdf-sandbox container and disposable PostgreSQL.

Run via run_pdf_sandbox_disposable.sh. The upload handler is the real one; only the HTTP layer is
skipped (the handler is called directly). PDFs are generated here: no binary fixtures committed.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from postgrest import SyncPostgrestClient
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link

from app.api import ingest as ingest_api
from ingest import canonical_pdf_intake as intake

pytestmark = pytest.mark.skipif(
    os.getenv("PDF_SANDBOX_DISPOSABLE") != "1", reason="run via run_pdf_sandbox_disposable.sh"
)
CORPUS = "pdf-sandbox-corpus"
INBOX, OUTBOX = "/pdf-inbox", "/pdf-outbox"


def _pdf(*texts: str, hostile: bool = False, encrypt: bool = False) -> bytes:
    from test_pdf_extraction import _build_in_memory_pdf

    w = PdfWriter()
    for t in texts:
        w.add_page(PdfReader(io.BytesIO(_build_in_memory_pdf(t))).pages[0])
    if hostile:
        # why: active content the parser must ignore (JS on open + a URI link to a metadata IP).
        w.add_js("app.launchURL('http://169.254.169.254/latest/meta-data/');")
        w.add_annotation(0, Link(rect=(0, 0, 100, 100), url="http://169.254.169.254/"))
    if encrypt:
        w.encrypt("secret")
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


class _Upload:
    def __init__(self, content: bytes, filename: str = "Sandbox-Doc.pdf"):
        self._buf, self.filename = io.BytesIO(content), filename

    async def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)


@pytest.fixture
def db():
    with SyncPostgrestClient(os.environ["PDF_SOURCE_REST_URL"]) as client:
        yield client


@pytest.fixture
def governed(tmp_path, monkeypatch, db):
    s = ingest_api.settings
    monkeypatch.setattr(s, "canonical_evidence_document_intake_enabled", True)
    monkeypatch.setattr(s, "canonical_pdf_intake_enabled", True)
    monkeypatch.setattr(s, "canonical_pdf_storage_dir", str(tmp_path))
    monkeypatch.setattr(s, "canonical_pdf_sandbox_inbox_dir", INBOX)
    monkeypatch.setattr(s, "canonical_pdf_sandbox_outbox_dir", OUTBOX)
    monkeypatch.setattr(s, "default_corpus_id", CORPUS)
    monkeypatch.setattr(s, "canonical_pdf_parse_timeout_s", 30)

    def _no_inprocess_parse(*_a, **_k):
        raise AssertionError("sandbox is configured: the in-process child parse must not run")

    monkeypatch.setattr(intake, "parse_pdf_isolated", _no_inprocess_parse)
    return tmp_path


def _upload(db, content: bytes, tenant: str = "tenant-a"):
    user = {"is_superuser": True, "tenant_id": tenant}
    container = SimpleNamespace(supabase_client=db)
    return asyncio.run(ingest_api._governed_pdf_upload(_Upload(content), user, container))


def _rows(db, table: str, **eq):
    q = db.table(table).select("*")
    for k, v in eq.items():
        q = q.eq(k, v)
    return q.execute().data


def test_upload_parses_in_sandbox_and_registers_pending_unlicensed(governed, db):
    content = _pdf("Sandboxed alpha page", "Sandboxed beta page")
    sha = hashlib.sha256(content).hexdigest()
    resp = _upload(db, content)
    assert resp.status == "registered" and "unlicensed" in resp.message
    [rel] = _rows(db, "source_releases", content_checksum=sha)
    assert rel["status"] == "pending" and rel["rights_status"] != "licensed"
    ev = _rows(db, "canonical_evidence", release_id=rel["id"])
    assert sorted(e["page_number"] for e in ev) == [1, 2]
    assert {e["tenant_id"] for e in ev} == {"tenant-a"}
    assert all(e["verification_status"] == "unverified" for e in ev)
    assert (governed / "tenant-a" / sha[:2] / f"{sha}.pdf").read_bytes() == content
    assert _rows(db, "corpus_sync_outbox", release_id=rel["id"])
    # The exchange dir is reaped: nothing is left behind for the next job.
    assert list(Path(INBOX).iterdir()) == []


def test_multipart_http_route_registers_sandboxed_pdf(governed, db, monkeypatch):
    app = FastAPI()
    app.state.limiter = ingest_api.limiter
    app.include_router(ingest_api.router)
    app.dependency_overrides[ingest_api.require_aal2] = lambda: {
        "is_superuser": True,
        "tenant_id": "tenant-a",
    }
    app.dependency_overrides[ingest_api.get_container_async] = lambda: SimpleNamespace(
        supabase_client=db
    )
    app.dependency_overrides[ingest_api.set_tenant_from_request] = lambda: None
    monkeypatch.setattr(ingest_api.limiter, "enabled", False)
    content = _pdf("HTTP multipart sandboxed document")
    with TestClient(app) as http:
        response = http.post(
            "/ingest/upload", files={"file": ("test.pdf", content, "application/pdf")}
        )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "registered"
    [release] = _rows(db, "source_releases", content_checksum=hashlib.sha256(content).hexdigest())
    assert release["status"] == "pending" and release["rights_status"] != "licensed"


def test_hostile_active_content_is_inert_and_never_licensed(governed, db):
    content = _pdf("Hostile but parseable", hostile=True)
    sha = hashlib.sha256(content).hexdigest()
    # why markers, not the URL: pypdf writes the URL inside a compressed object stream, but the
    # /JavaScript and /URI action keys stay visible, so the hostile actions really are in the bytes.
    assert b"/JavaScript" in content and b"/URI" in content
    _upload(db, content)
    [rel] = _rows(db, "source_releases", content_checksum=sha)
    assert rel["status"] == "pending" and rel["rights_status"] != "licensed"


def test_retry_keeps_one_release_and_one_stored_object(governed, db):
    content = _pdf("Repeatable sandbox upload")
    sha = hashlib.sha256(content).hexdigest()
    first, second = _upload(db, content), _upload(db, content)
    assert first.source_url == second.source_url
    assert len(_rows(db, "source_releases", content_checksum=sha)) == 1
    assert len(_rows(db, "pdf_source_objects", source_sha256=sha)) == 1
    assert len(list(governed.rglob(f"{sha}.pdf"))) == 1
    assert not list(governed.rglob("*.part"))


def test_lost_database_response_keeps_bytes_and_retry_reuses_release(governed, db):
    content = _pdf("Committed before response loss")
    sha = hashlib.sha256(content).hexdigest()

    class LostResponseClient:
        def table(self, *args, **kwargs):
            return db.table(*args, **kwargs)

        def rpc(self, *args, **kwargs):
            call = db.rpc(*args, **kwargs)

            class LostResponse:
                def execute(self):
                    call.execute()
                    raise RuntimeError("response lost after commit")

            return LostResponse()

    with pytest.raises(RuntimeError, match="response lost"):
        _upload(LostResponseClient(), content)
    [release] = _rows(db, "source_releases", content_checksum=sha)
    stored = governed / "tenant-a" / sha[:2] / f"{sha}.pdf"
    assert stored.read_bytes() == content
    _upload(db, content)
    assert [row["id"] for row in _rows(db, "source_releases", content_checksum=sha)] == [
        release["id"]
    ]
    assert not list(governed.rglob("*.part"))


@pytest.mark.parametrize(
    "content",
    [
        _pdf("Truncated page")[:200],
        b"%PDF-1.7\n" + os.urandom(4000),
        _pdf("Secret page", encrypt=True),
    ],
    ids=["truncated", "garbage-after-header", "encrypted"],
)
def test_malformed_or_hostile_pdf_is_refused_with_a_rejection_row(governed, db, content):
    before = len(_rows(db, "corpus_gate_rejections", gate_layer="pdf_intake"))
    with pytest.raises(HTTPException) as exc:
        _upload(db, content)
    assert exc.value.status_code == 422
    assert len(_rows(db, "corpus_gate_rejections", gate_layer="pdf_intake")) == before + 1
    assert _rows(db, "source_releases", content_checksum=hashlib.sha256(content).hexdigest()) == []
    assert not list(governed.rglob("*.pdf")) and not list(governed.rglob("*.part"))


def test_dead_sandbox_refuses_and_never_falls_back(governed, db, monkeypatch, tmp_path):
    empty_in, empty_out = tmp_path / "in", tmp_path / "out"
    empty_in.mkdir()
    empty_out.mkdir()  # no heartbeat.json: as if the sandbox container were stopped
    s = ingest_api.settings
    monkeypatch.setattr(s, "canonical_pdf_sandbox_inbox_dir", str(empty_in))
    monkeypatch.setattr(s, "canonical_pdf_sandbox_outbox_dir", str(empty_out))
    content = _pdf("No sandbox, no parse")
    with pytest.raises(HTTPException) as exc:
        _upload(db, content)  # a fallback would trip _no_inprocess_parse (AssertionError)
    assert exc.value.status_code == 422 and "unavailable" in exc.value.detail
    assert _rows(db, "source_releases", content_checksum=hashlib.sha256(content).hexdigest()) == []


def test_half_configured_sandbox_is_a_misconfiguration(governed, db, monkeypatch):
    monkeypatch.setattr(ingest_api.settings, "canonical_pdf_sandbox_outbox_dir", "")
    with pytest.raises(HTTPException) as exc:
        _upload(db, _pdf("x"))
    assert exc.value.status_code == 503

"""Governed PDF upload: flag gating, atomic-registration contract, isolation and rejection.

The SQL RPC is faked here (it is exercised for real in the disposable PostgreSQL drill); these
tests pin what the Python caller sends and how it reacts, so mocks are labelled as such.
"""

import asyncio
import hashlib
import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request
from pypdf import PdfReader, PdfWriter
from test_pdf_extraction import _build_in_memory_pdf

from app.api import ingest as ingest_api
from ingest import canonical_pdf_intake as intake
from services.tenant_context import TenantContext


def _pdf(*texts: str, encrypted: bool = False) -> bytes:
    writer = PdfWriter()
    for text in texts:
        writer.add_page(PdfReader(io.BytesIO(_build_in_memory_pdf(text))).pages[0])
    if encrypted:
        writer.encrypt("secret")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class _Exec:
    def __init__(self, data=None):
        self.data = data

    def execute(self):
        return self


class FakeClient:
    """Mimics register_pdf_source idempotency on (tenant, sha) and records rejection inserts."""

    def __init__(self):
        self.rpcs, self.rejections, self._releases, self.leases = [], [], {}, []

    def rpc(self, name, params):
        if name == "begin_pdf_upload":  # uploader lease: monotonic, kept apart from registrations
            self.leases.append(params)
            return _Exec(len(self.leases))
        self.rpcs.append((name, params))
        key = (params["p_tenant_id"], params["p_source_sha256"])
        return _Exec(self._releases.setdefault(key, f"release-{len(self._releases) + 1}"))

    def table(self, name):
        assert name == "corpus_gate_rejections"
        return SimpleNamespace(insert=lambda row: (self.rejections.append(row), _Exec())[1])


class FakeUpload:
    def __init__(self, content: bytes, filename: str = "Doc-One.pdf"):
        self._buf, self.filename = io.BytesIO(content), filename

    async def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)


@pytest.fixture
def governed(tmp_path, monkeypatch):
    s = ingest_api.settings
    monkeypatch.setattr(s, "canonical_evidence_document_intake_enabled", True)
    monkeypatch.setattr(s, "canonical_pdf_intake_enabled", True)
    monkeypatch.setattr(s, "canonical_pdf_storage_dir", str(tmp_path))
    monkeypatch.setattr(s, "canonical_pdf_sandbox_inbox_dir", str(tmp_path / "inbox"))
    monkeypatch.setattr(s, "canonical_pdf_sandbox_outbox_dir", str(tmp_path / "outbox"))
    from ingest.pdf_sandbox_client import PdfSandboxClient

    def fake_sandbox(_self, content, timeout_s):
        manifest = intake.parse_pdf_isolated(content, timeout_s)
        return {
            "extractor": manifest.extractor,
            "extractor_version": manifest.extractor_version,
            "pages": [page.text for page in manifest.pages],
        }

    monkeypatch.setattr(PdfSandboxClient, "parse", fake_sandbox)
    return tmp_path


def test_missing_sandbox_fails_closed_before_reading_upload(governed, monkeypatch):
    monkeypatch.setattr(ingest_api.settings, "canonical_pdf_sandbox_inbox_dir", "")
    monkeypatch.setattr(ingest_api.settings, "canonical_pdf_sandbox_outbox_dir", "")
    with pytest.raises(HTTPException) as exc:
        _upload(_pdf("x"))
    assert exc.value.status_code == 503
    assert not list(governed.rglob("*.part"))


def _upload(content, tenant="tenant-a", client=None):
    client = client or FakeClient()
    user = {"is_superuser": True, "tenant_id": tenant}
    container = SimpleNamespace(supabase_client=client)
    return client, asyncio.run(
        ingest_api._governed_pdf_upload(FakeUpload(content), user, container)
    )


def test_flag_off_keeps_the_original_refusal(monkeypatch):
    s = ingest_api.settings
    monkeypatch.setattr(s, "canonical_evidence_document_intake_enabled", True)
    monkeypatch.setattr(s, "canonical_pdf_intake_enabled", False)
    endpoint = ingest_api.ingest_upload_endpoint.__wrapped__
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            endpoint(
                request=None,
                file=FakeUpload(_pdf("x")),
                max_accuracy=False,
                tags="general",
                user={"is_superuser": True},
                container=SimpleNamespace(supabase_client=FakeClient()),
                _tenant=None,
            )
        )
    assert exc.value.status_code == 503 and "unavailable" in exc.value.detail


def test_legacy_upload_cannot_parse_without_governance(monkeypatch):
    monkeypatch.setattr(ingest_api.settings, "canonical_evidence_document_intake_enabled", False)
    monkeypatch.setattr(ingest_api.settings, "canonical_pdf_intake_enabled", False)
    endpoint = ingest_api.ingest_upload_endpoint.__wrapped__
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            endpoint(
                request=None,
                file=FakeUpload(_pdf("x")),
                max_accuracy=False,
                tags="general",
                user={"is_superuser": True},
                container=SimpleNamespace(supabase_client=FakeClient()),
                _tenant=None,
            )
        )
    assert exc.value.status_code == 503


def test_flag_on_stores_content_addressed_and_registers_pending(governed):
    content = _pdf("First page text", "Second page text")
    client, resp = _upload(content)
    sha = hashlib.sha256(content).hexdigest()
    stored = governed / "tenant-a" / sha[:2] / f"{sha}.pdf"
    assert stored.read_bytes() == content
    assert stored.stat().st_mode & 0o777 == 0o600
    assert not list((governed / "tenant-a" / ".incoming").iterdir())
    [(name, params)] = client.rpcs
    assert name == "register_pdf_source"
    assert params["p_source_sha256"] == sha and params["p_byte_size"] == len(content)
    assert params["p_storage_key"] == f"tenant-a/{sha[:2]}/{sha}.pdf"
    assert [r["page_number"] for r in params["p_spans"]] == [1, 2]
    assert all(r["canonical_uri"] == f"pdf-source://tenant-a/{sha}" for r in params["p_spans"])
    assert all(
        r["pdf_page_locator"]["extraction"]["source_sha256"] == sha for r in params["p_spans"]
    )
    # The caller never carries a rights decision; SQL keeps pending/unverified.
    assert "rights_status" not in str(params) and "licensed" not in str(params)
    assert resp.status == "registered" and "unlicensed" in resp.message and client.rejections == []


def test_retry_is_idempotent_and_reuses_the_same_object(governed):
    content = _pdf("Same bytes")
    client = FakeClient()
    _, first = _upload(content, client=client)
    _, second = _upload(content, client=client)
    assert first.source_url == second.source_url
    assert len({r[1]["p_storage_key"] for r in client.rpcs}) == 1
    assert len(client._releases) == 1
    assert len(list(governed.rglob("*.pdf"))) == 1


def test_foreign_tenant_gets_separate_identity_and_storage(governed):
    content = _pdf("Shared bytes")
    client = FakeClient()
    _, a = _upload(content, tenant="tenant-a", client=client)
    _, b = _upload(content, tenant="tenant-b", client=client)
    assert a.source_url != b.source_url
    assert len(client._releases) == 2
    assert len(list(governed.rglob("*.pdf"))) == 2
    assert {p.relative_to(governed).parts[0] for p in governed.rglob("*.pdf")} == {
        "tenant-a",
        "tenant-b",
    }


@pytest.mark.parametrize("tenant", ["../evil", "a/b", "", "x" * 129, ".."])
def test_unsafe_tenant_is_refused_before_touching_disk(governed, tenant):
    with pytest.raises(HTTPException):
        _upload(_pdf("t"), tenant=tenant)
    assert not list(governed.rglob("*.part")) and not list(governed.rglob("*.pdf"))


@pytest.mark.parametrize(
    "content",
    [
        _pdf("secret", encrypted=True),
        b"%PDF-1.4\nnot really a pdf",
        b"not a pdf at all",
        b"",
        b"%PDF-" + b"0" * (intake.MAX_PDF_BYTES + 1),
    ],
    ids=["encrypted", "malformed", "wrong-magic", "empty", "oversized"],
)
def test_bad_pdfs_get_a_rejection_record_and_leave_no_bytes(governed, content):
    client = FakeClient()
    with pytest.raises(HTTPException) as exc:
        _upload(content, client=client)
    assert exc.value.status_code == 422
    assert client.rpcs == []
    [row] = client.rejections
    assert row["gate_layer"] == "pdf_intake" and row["source_url"].startswith(
        "pdf-source://tenant-a/"
    )
    assert row["gate_verdict"] == "rejected"
    assert row["gate_reason"] == row["reason"] and row["reason"]
    assert not list(governed.rglob("*.pdf")) and not list(governed.rglob("*.part"))


def test_rpc_failure_keeps_bytes_for_safe_retry(governed):
    content = _pdf("Atomic registration failure")

    class FailingRpcClient(FakeClient):
        def rpc(self, name, params):
            if name == "begin_pdf_upload":
                return super().rpc(name, params)
            raise RuntimeError("postgrest unavailable")

    with pytest.raises(RuntimeError, match="postgrest unavailable"):
        _upload(content, client=FailingRpcClient())
    [stored] = list(governed.rglob("*.pdf"))
    assert stored.read_bytes() == content and not list(governed.rglob("*.part"))
    client, response = _upload(content)
    assert response.status == "registered" and len(client.rpcs) == 1
    assert list(governed.rglob("*.pdf")) == [stored]


def test_storage_failure_prevents_registration_and_cleans_temp_file(governed, monkeypatch):
    content = _pdf("Promote failure")
    client = FakeClient()

    def _boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(intake.os, "link", _boom)
    with pytest.raises(OSError, match="disk full"):
        _upload(content, client=client)
    assert not list(governed.rglob("*.part")) and not list(governed.rglob("*.pdf"))
    assert client.rpcs == []


def test_existing_corrupt_object_is_never_registered(governed):
    content = _pdf("Object integrity")
    sha = hashlib.sha256(content).hexdigest()
    stored = governed / "tenant-a" / sha[:2] / f"{sha}.pdf"
    stored.parent.mkdir(parents=True)
    stored.write_bytes(b"corrupted")
    client = FakeClient()
    with pytest.raises(HTTPException) as exc:
        _upload(content, client=client)
    assert exc.value.status_code == 422
    assert client.rpcs == [] and stored.read_bytes() == b"corrupted"
    assert not list(governed.rglob("*.part"))


def test_tenant_mismatch_in_context_or_header_fails_closed(governed):
    content = _pdf("Tenant authority check")
    client = FakeClient()
    user = {"is_superuser": True, "tenant_id": "tenant-a"}
    container = SimpleNamespace(supabase_client=client)

    with TenantContext.scope("tenant-b"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ingest_api._governed_pdf_upload(FakeUpload(content), user, container))
        assert exc.value.status_code == 403

    bad_header_req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/ingest/upload",
            "headers": [(b"x-tenant-id", b"tenant-b")],
        }
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            ingest_api._governed_pdf_upload(
                FakeUpload(content), user, container, request=bad_header_req
            )
        )
    assert exc.value.status_code == 403

    # Even explicit default-tenant header must not disagree with the user claim.
    default_header_req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/ingest/upload",
            "headers": [(b"x-tenant-id", ingest_api.settings.default_tenant_id.encode("utf-8"))],
        }
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            ingest_api._governed_pdf_upload(
                FakeUpload(content), user, container, request=default_header_req
            )
        )
    assert exc.value.status_code == 403
    assert client.rpcs == []
    assert not list(governed.rglob("*.pdf")) and not list(governed.rglob("*.part"))


def test_matching_tenant_header_and_claim_binds_tenant_context(governed, monkeypatch):
    content = _pdf("Matching header")
    client = FakeClient()
    user = {"is_superuser": True, "tenant_id": "tenant-a"}
    container = SimpleNamespace(supabase_client=client)
    seen_contexts: list[str] = []

    orig_register = intake.register_pdf_upload

    def _spy_register(*args, **kwargs):
        seen_contexts.append(TenantContext.get())
        return orig_register(*args, **kwargs)

    monkeypatch.setattr(intake, "register_pdf_upload", _spy_register)
    ok_req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/ingest/upload",
            "headers": [(b"x-tenant-id", b"tenant-a")],
        }
    )
    resp = asyncio.run(
        ingest_api._governed_pdf_upload(FakeUpload(content), user, container, request=ok_req)
    )
    assert resp.status == "registered"
    assert seen_contexts == ["tenant-a"]
    assert TenantContext.get() == ingest_api.settings.default_tenant_id


def test_parse_pdf_isolated_enforces_size_and_page_bounds(governed, monkeypatch):
    assert intake.MAX_PDF_BYTES == 26_214_400
    assert intake.MAX_PAGES == 500

    # Oversized payload is refused before spawning a subprocess.
    with monkeypatch.context() as scoped:
        scoped.setattr(
            intake.subprocess, "run", lambda *a, **k: pytest.fail("subprocess must not run")
        )
        with pytest.raises(intake.PDFIntakeError, match="oversized"):
            intake.parse_pdf_isolated(b"%PDF-" + b"0" * intake.MAX_PDF_BYTES, timeout_s=10)

    # >500 pages is rejected and leaves no temp bytes on disk when registered.
    over_pages = _pdf(*["p" for _ in range(intake.MAX_PAGES + 1)])
    client = FakeClient()
    with pytest.raises(HTTPException) as exc:
        _upload(over_pages, client=client)
    assert exc.value.status_code == 422
    [row] = client.rejections
    assert row["gate_verdict"] == "rejected"
    assert "page count" in row["gate_reason"]
    assert not list(governed.rglob("*.pdf")) and not list(governed.rglob("*.part"))


def test_parse_timeout_is_a_rejection_not_a_hang(monkeypatch):
    monkeypatch.setattr(
        intake, "extract_pdf_manifest", lambda c: pytest.fail("parent must not parse")
    )
    # A zero timeout cannot finish interpreter start-up, so the child is killed and reported.
    with pytest.raises(intake.PDFIntakeError, match="timed out"):
        intake.parse_pdf_isolated(_pdf("slow"), timeout_s=0)


def test_isolated_parse_matches_in_process_manifest():
    content = _pdf(" First ", "Second")
    assert intake.parse_pdf_isolated(content, 60) == intake.extract_pdf_manifest(content)
    assert Path(intake.__file__).exists()


def test_lease_is_taken_before_publish_and_sent_with_registration(governed):
    content = _pdf("Lease ordering")

    class OrderedClient(FakeClient):
        def rpc(self, name, params):
            if name == "begin_pdf_upload":
                self.pdfs_at_lease = len(list(governed.rglob("*.pdf")))
            return super().rpc(name, params)

    client = OrderedClient()
    _upload(content, client=client)
    assert client.pdfs_at_lease == 0  # lease precedes the object
    [(_, params)] = client.rpcs
    assert params["p_upload_lease"] == 1


def test_lease_failure_publishes_nothing(governed):
    class NoLease(FakeClient):
        def rpc(self, name, params):
            if name == "begin_pdf_upload":
                raise RuntimeError("fence unavailable")
            return super().rpc(name, params)

    with pytest.raises(RuntimeError, match="fence unavailable"):
        _upload(_pdf("No lease"), client=NoLease())
    assert not list(governed.rglob("*.pdf")) and not list(governed.rglob("*.part"))

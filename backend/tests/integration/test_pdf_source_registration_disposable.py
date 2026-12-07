"""Disposable PostgreSQL replay of register_pdf_source (real SQL, synthetic PDF built in-test)."""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
from pathlib import Path

import pytest
from postgrest import APIError, SyncPostgrestClient
from pypdf import PdfReader, PdfWriter

from ingest import canonical_pdf_intake as intake
from services.evidence_governance import EvidenceGovernanceStore
from services.tenant_context import TenantScopeError

CORPUS = "pdf-source-corpus"


def _synthetic_pdf(*texts: str) -> bytes:
    from test_pdf_extraction import _build_in_memory_pdf

    writer = PdfWriter()
    for text in texts:
        writer.add_page(PdfReader(io.BytesIO(_build_in_memory_pdf(text))).pages[0])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _register(db, root: str, tenant: str, content: bytes, corpus: str = CORPUS) -> str:
    tmp = Path(root) / f"{tenant}.part"
    tmp.write_bytes(content)
    return intake.register_pdf_upload(
        db,
        tenant_id=tenant,
        corpus_id=corpus,
        tmp_path=tmp,
        source_sha256=hashlib.sha256(content).hexdigest(),
        size=len(content),
        storage_dir=root,
        title="Synthetic",
        timeout_s=60,
    )


def _count(db, table: str, **eq) -> int:
    q = db.table(table).select("*")
    for k, v in eq.items():
        q = q.eq(k, v)
    return len(q.execute().data)


@pytest.mark.skipif(
    os.getenv("PDF_PAGE_LOCATOR_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence PostgreSQL project",
)
def test_register_pdf_source_is_atomic_idempotent_tenant_scoped_and_never_licensed():
    content = _synthetic_pdf("Synthetic alpha page", "Synthetic beta page")
    sha = hashlib.sha256(content).hexdigest()
    with (
        SyncPostgrestClient(
            os.getenv("PDF_SOURCE_REST_URL", "http://editorial-integration-rest:3000")
        ) as db,
        tempfile.TemporaryDirectory() as root,
    ):
        release = _register(db, root, "tenant-a", content)
        [rel] = db.table("source_releases").select("*").eq("id", release).execute().data
        # Pending/unverified: the RPC must never set rights licensed.
        assert rel["rights_status"] != "licensed" and rel["status"] == "pending"
        assert rel["content_checksum"] == sha
        [obj] = db.table("pdf_source_objects").select("*").eq("release_id", release).execute().data
        assert (
            obj["tenant_id"] == "tenant-a" and obj["storage_key"] == f"tenant-a/{sha[:2]}/{sha}.pdf"
        )
        assert (Path(root) / obj["storage_key"]).read_bytes() == content
        evidence = (
            db.table("canonical_evidence")
            .select("page_number,pdf_page_text_sha256,tenant_id,verification_status")
            .eq("release_id", release)
            .execute()
            .data
        )
        assert sorted(e["page_number"] for e in evidence) == [1, 2]
        assert {e["tenant_id"] for e in evidence} == {"tenant-a"}
        assert all(
            e["pdf_page_text_sha256"] and e["verification_status"] == "unverified" for e in evidence
        )
        outbox = _count(db, "corpus_sync_outbox", release_id=release)
        assert outbox > 0

        # Idempotent retry: same release, no new evidence, outbox or object rows.
        assert _register(db, root, "tenant-a", content) == release
        assert _count(db, "canonical_evidence", release_id=release) == 2
        assert _count(db, "corpus_sync_outbox", release_id=release) == outbox
        assert _count(db, "pdf_source_objects", source_sha256=sha) == 1

        # Same bytes for another tenant are an independent, separately stored registration.
        other = _register(db, root, "tenant-b", content)
        assert other != release
        assert (Path(root) / f"tenant-b/{sha[:2]}/{sha}.pdf").exists()
        assert _count(db, "pdf_source_objects", source_sha256=sha) == 2
        store = EvidenceGovernanceStore(db)
        ids = [
            e["evidence_id"]
            for e in db.table("canonical_evidence")
            .select("evidence_id")
            .eq("release_id", release)
            .execute()
            .data
        ]
        assert store.resolve(ids, tenant_id="tenant-a", corpus_id=CORPUS) == {}  # unlicensed
        assert store.resolve(ids, tenant_id="tenant-b", corpus_id=CORPUS) == {}

        # Same tenant+bytes under a different corpus is refused, not silently re-homed,
        # and the failed retry cleans up its temp file without touching existing storage.
        with pytest.raises(APIError, match="different corpus"):
            _register(db, root, "tenant-a", content, corpus="other-corpus")
        assert not list(Path(root).glob("*.part"))
        assert (Path(root) / f"tenant-a/{sha[:2]}/{sha}.pdf").read_bytes() == content

        # A rejected registration can leave a private unregistered object for safe retry;
        # the source must never be registered without its object.
        bad = _synthetic_pdf("Atomicity probe page")
        bad_sha = hashlib.sha256(bad).hexdigest()
        bad_tmp = Path(root) / "atomicity-probe.part"
        bad_tmp.write_bytes(bad)
        with pytest.raises(TenantScopeError, match="corpus_id"):
            intake.register_pdf_upload(
                db,
                tenant_id="tenant-a",
                corpus_id="",
                tmp_path=bad_tmp,
                source_sha256=bad_sha,
                size=len(bad),
                storage_dir=root,
                title="Synthetic",
                timeout_s=60,
            )
        assert not bad_tmp.exists()
        assert (Path(root) / f"tenant-a/{bad_sha[:2]}/{bad_sha}.pdf").read_bytes() == bad

        bad_tmp.write_bytes(bad)
        with pytest.raises(intake.PDFIntakeError, match="changed during intake"):
            intake.register_pdf_upload(
                db,
                tenant_id="tenant-a",
                corpus_id=CORPUS,
                tmp_path=bad_tmp,
                source_sha256=bad_sha,
                size=0,
                storage_dir=root,
                title="Synthetic",
                timeout_s=60,
            )
        assert not bad_tmp.exists()
        assert (Path(root) / f"tenant-a/{bad_sha[:2]}/{bad_sha}.pdf").read_bytes() == bad
        assert _count(db, "pdf_source_objects", source_sha256=bad_sha) == 0
        assert _count(db, "source_releases", content_checksum=bad_sha) == 0

        with pytest.raises(APIError):
            db.rpc(
                "register_pdf_source",
                {
                    "p_corpus_id": CORPUS,
                    "p_tenant_id": "tenant-a",
                    "p_source_sha256": bad_sha,
                    "p_byte_size": len(bad),
                    "p_storage_key": f"tenant-a/{bad_sha[:2]}/{bad_sha}.pdf",
                    "p_spans": [{"evidence_id": "e", "original_text": "x"}],
                },
            ).execute()
        assert _count(db, "pdf_source_objects", source_sha256=bad_sha) == 0
        assert _count(db, "source_releases", content_checksum=bad_sha) == 0

        # Rejection lineage is a real row in the existing quality-rejection table with X40 fields.
        reason = "PDF input is empty, oversized, or invalid"
        intake.record_rejection(db, "tenant-a", None, reason)
        rows = (
            db.table("corpus_gate_rejections")
            .select("gate_layer,gate_verdict,reason,gate_reason")
            .eq("gate_layer", "pdf_intake")
            .eq("reason", reason)
            .execute()
            .data
        )
        assert rows == [
            {
                "gate_layer": "pdf_intake",
                "gate_verdict": "rejected",
                "reason": reason,
                "gate_reason": reason,
            }
        ]

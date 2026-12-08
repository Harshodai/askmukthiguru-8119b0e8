"""Disposable PostgreSQL replay for canonical, page-addressable PDF evidence."""

from __future__ import annotations

import hashlib
import os

import pytest
from postgrest import SyncPostgrestClient

from domain.evidence_contract import (
    CanonicalEvidenceRecord,
    PDFPageLocator,
    SourceType,
    make_evidence_id,
    make_source_id,
)
from services.evidence_governance import EvidenceGovernanceStore

TENANT = "pdf-locator-tenant"
CORPUS = "pdf-locator-corpus"
SOURCE_IDENTITY = "synthetic-pdf-locator-source"
SOURCE_URL = "https://example.invalid/synthetic/page-addressable.pdf"
REVIEWER = "00000000-0000-4000-8000-000000000081"


def _record(text: str, source_checksum: str, *, version: int) -> CanonicalEvidenceRecord:
    page_number = 3
    source_id = make_source_id(SOURCE_URL)
    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return CanonicalEvidenceRecord(
        evidence_id=make_evidence_id(
            source_id=source_id,
            source_version=str(version),
            segment_version="1",
            locator=f"p:{page_number}",
            text_hash=content_hash,
        ),
        source_id=source_id,
        source_type=SourceType.DOCUMENT,
        source_title="Synthetic PDF page locator fixture",
        canonical_uri=SOURCE_URL,
        original_text=text,
        page_number=page_number,
        source_version=str(version),
        content_hash=content_hash,
        pdf_page_locator=PDFPageLocator(
            page_number=page_number,
            text_sha256=content_hash,
            extraction={
                "extractor": "pypdf",
                "extractor_version": "fixture-1",
                "source_sha256": source_checksum,
            },
        ),
    )


def _register(db, text: str, *, source_bytes: bytes, version: int):
    checksum = hashlib.sha256(source_bytes).hexdigest()
    record = _record(text, checksum, version=version)
    release_id = EvidenceGovernanceStore(db).register_source(
        corpus_id=CORPUS,
        source_identity=SOURCE_IDENTITY,
        tenant_id=TENANT,
        source_checksum=checksum,
        spans=[record],
    )
    return release_id, record


def _license_and_activate(db, release_id: str):
    db.table("source_releases").update(
        {"rights_status": "licensed", "rights_basis_ref": "synthetic fixture only"}
    ).eq("id", release_id).execute()
    db.rpc(
        "approve_source_release",
        {"p_release_id": release_id, "p_approved_by": REVIEWER},
    ).execute()
    db.rpc("activate_source_release", {"p_release_id": release_id}).execute()


@pytest.mark.skipif(
    os.getenv("PDF_PAGE_LOCATOR_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence PostgreSQL project",
)
def test_registered_pdf_page_locator_survives_retry_correction_withdrawal_and_replay():
    with SyncPostgrestClient("http://editorial-integration-rest:3000") as db:
        store = EvidenceGovernanceStore(db)
        old_text = "Page three extracted text, exact whitespace.\n"
        old_bytes = b"synthetic pdf bytes version one"
        old_release, old_record = _register(db, old_text, source_bytes=old_bytes, version=1)

        # Same-source retry reuses the exact release and does not duplicate evidence or events.
        retry_release, _ = _register(db, old_text, source_bytes=old_bytes, version=1)
        assert retry_release == old_release
        [stored] = (
            db.table("canonical_evidence")
            .select(
                "evidence_id,release_id,page_number,pdf_page_text_sha256,"
                "pdf_extraction_provenance,provenance,speaker_verified,verification_status"
            )
            .eq("evidence_id", old_record.evidence_id)
            .execute()
            .data
        )
        assert stored["release_id"] == old_release
        assert stored["page_number"] == 3
        assert stored["pdf_page_text_sha256"] == hashlib.sha256(old_text.encode()).hexdigest()
        assert stored["pdf_extraction_provenance"] == {
            "extractor": "pypdf",
            "extractor_version": "fixture-1",
            "source_sha256": hashlib.sha256(old_bytes).hexdigest(),
        }
        assert stored["speaker_verified"] is False
        assert stored["verification_status"] == "unverified"
        assert (
            db.table("corpus_sync_outbox").select("id").eq("release_id", old_release).execute().data
            and len(
                db.table("corpus_sync_outbox")
                .select("id")
                .eq("release_id", old_release)
                .execute()
                .data
            )
            == 3
        )

        assert store.resolve([old_record.evidence_id], tenant_id=TENANT, corpus_id=CORPUS) == {}
        # The registered-but-unlicensed row is not eligible for a Qdrant projection.
        [delivery] = (
            db.rpc("claim_evidence_delivery", {"p_store": "qdrant", "p_lease_seconds": 60})
            .execute()
            .data
        )
        projection = (
            db.rpc(
                "read_evidence_qdrant_projection",
                {"p_id": delivery["id"], "p_token": delivery["delivery_token"]},
            )
            .execute()
            .data
        )
        if isinstance(projection, list):
            [projection] = projection
        # The RPC returns an envelope for a valid lease, but no candidate while
        # rights are unlicensed. The envelope itself is not a projection leak.
        assert projection["candidate"] is None
        assert (
            db.rpc(
                "complete_evidence_delivery",
                {"p_id": delivery["id"], "p_token": delivery["delivery_token"]},
            )
            .execute()
            .data
            is True
        )

        _license_and_activate(db, old_release)
        active = store.resolve([old_record.evidence_id], tenant_id=TENANT, corpus_id=CORPUS)
        assert active[old_record.evidence_id].provenance["pdf_page_locator"] == {
            "source_identity": SOURCE_IDENTITY,
            "release_id": old_release,
            "page_number": 3,
            "text_sha256": hashlib.sha256(old_text.encode()).hexdigest(),
            "extraction": stored["pdf_extraction_provenance"],
        }

        corrected_text = "Corrected page three extraction.\n"
        corrected_bytes = b"synthetic pdf bytes version two"
        new_release, new_record = _register(
            db, corrected_text, source_bytes=corrected_bytes, version=2
        )
        assert new_release != old_release
        _license_and_activate(db, new_release)
        assert store.resolve([old_record.evidence_id], tenant_id=TENANT, corpus_id=CORPUS) == {}
        corrected = store.resolve([new_record.evidence_id], tenant_id=TENANT, corpus_id=CORPUS)
        assert corrected[new_record.evidence_id].text == corrected_text
        assert corrected[new_record.evidence_id].source_version == "2"

        db.rpc(
            "withdraw_evidence_release",
            {"p_release_id": new_release, "p_reason": "synthetic fixture withdrawal"},
        ).execute()
        assert store.resolve([new_record.evidence_id], tenant_id=TENANT, corpus_id=CORPUS) == {}
        assert store.resolve(["never-registered"], tenant_id=TENANT, corpus_id=CORPUS) == {}

        # Replay every queued Qdrant event after withdrawal. Current canonical resolution
        # must deny each one, so a stale upsert can never be reconstructed from the outbox.
        while True:
            rows = (
                db.rpc("claim_evidence_delivery", {"p_store": "qdrant", "p_lease_seconds": 60})
                .execute()
                .data
            )
            if not rows:
                break
            event = rows[0]
            projection = (
                db.rpc(
                    "read_evidence_qdrant_projection",
                    {"p_id": event["id"], "p_token": event["delivery_token"]},
                )
                .execute()
                .data
            )
            if isinstance(projection, list):
                [projection] = projection
            assert projection["candidate"] is None
            assert (
                db.rpc(
                    "complete_evidence_delivery",
                    {"p_id": event["id"], "p_token": event["delivery_token"]},
                )
                .execute()
                .data
                is True
            )
        assert store.resolve([new_record.evidence_id], tenant_id=TENANT, corpus_id=CORPUS) == {}

"""Disposable PostgreSQL replay of register_pdf_source (real SQL, synthetic PDF built in-test)."""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from postgrest import APIError, SyncPostgrestClient
from pypdf import PdfReader, PdfWriter

from ingest import canonical_pdf_intake as intake
from ingest import pdf_reconciliation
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


def _rpc(db, name: str, **params):
    return db.rpc(name, params).execute().data


@pytest.mark.skipif(
    os.getenv("PDF_PAGE_LOCATOR_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence PostgreSQL project",
)
def test_orphan_deletion_fence_claim_delete_late_registration_and_fresh_reupload():
    content = _synthetic_pdf("Fence page one", "Fence page two")
    sha = hashlib.sha256(content).hexdigest()
    tenant = "tenant-fence"
    key = {"p_tenant_id": tenant, "p_source_sha256": sha}
    reg = {
        "p_corpus_id": CORPUS,
        "p_tenant_id": tenant,
        "p_source_sha256": sha,
        "p_byte_size": len(content),
        "p_storage_key": f"{tenant}/{sha[:2]}/{sha}.pdf",
        "p_spans": [{"evidence_id": "e", "original_text": "x"}],
    }
    with (
        SyncPostgrestClient(
            os.getenv("PDF_SOURCE_REST_URL", "http://editorial-integration-rest:3000")
        ) as db,
        tempfile.TemporaryDirectory() as root,
    ):
        assert _rpc(db, "pdf_orphan_fence_version") == 4
        old_lease = _rpc(db, "begin_pdf_upload", **key)  # an upload that published pre-claim
        assert _rpc(db, "begin_pdf_upload", **key) > old_lease  # leases are monotonic

        # claim: durable, generation-based, never expires; registration is refused while it stands.
        assert _rpc(db, "claim_pdf_orphan_deletion", **key) == "claimed:1"
        [claimed_row] = (
            db.table("pdf_orphan_deletions").select("*").eq("source_sha256", sha).execute().data
        )
        for params in (reg, {**reg, "p_upload_lease": old_lease}):
            with pytest.raises(APIError, match="fenced by orphan reclamation"):
                db.rpc("register_pdf_source", params).execute()

        # release: only with the matching generation; a released key advances deleted_seq and stays fenced.
        assert _rpc(db, "release_pdf_orphan_claim", **key, p_generation=99) is False
        assert _rpc(db, "release_pdf_orphan_claim", **key, p_generation=1) is True
        [released] = (
            db.table("pdf_orphan_deletions").select("*").eq("source_sha256", sha).execute().data
        )
        assert released["state"] == "available"
        assert released["deleted_seq"] > claimed_row["deleted_seq"] > old_lease
        with pytest.raises(APIError, match="fenced by orphan reclamation"):
            db.rpc("register_pdf_source", {**reg, "p_upload_lease": old_lease}).execute()
        assert _rpc(db, "claim_pdf_orphan_deletion", **key) == "claimed:2"

        # mark-deleted: wrong generation is a no-op, the right one leaves a tombstone.
        mark = {**key, "p_byte_size": len(content), "p_actor": "disposable-test"}
        assert _rpc(db, "mark_pdf_orphan_deleted", **mark, p_generation=7) is False
        assert _rpc(db, "mark_pdf_orphan_deleted", **mark, p_generation=2) is True
        [row] = db.table("pdf_orphan_deletions").select("*").eq("source_sha256", sha).execute().data
        assert row["state"] == "deleted" and row["deleted_seq"] > old_lease

        # late registration: no lease, or a lease taken before the deletion, stays refused.
        for params in (reg, {**reg, "p_upload_lease": old_lease}):
            with pytest.raises(APIError, match="fenced by orphan reclamation"):
                db.rpc("register_pdf_source", params).execute()
        assert _count(db, "pdf_source_objects", source_sha256=sha) == 0

        # a tombstone can be re-claimed (a fresh aged orphan), and is finalised again.
        assert _rpc(db, "claim_pdf_orphan_deletion", **key) == "claimed:3"
        assert _rpc(db, "mark_pdf_orphan_deleted", **mark, p_generation=3) is True

        # tombstone cleanup is operator-only and age-floored.
        with pytest.raises(APIError, match="cannot be released"):
            _rpc(db, "release_pdf_orphan_tombstone", **key, p_min_age_seconds=86400)
        with pytest.raises(APIError, match="fenced by orphan reclamation"):
            db.rpc("register_pdf_source", {**reg, "p_upload_lease": old_lease}).execute()

        # fresh re-upload: the real uploader path takes a newer lease, publishes and registers.
        release = _register(db, root, tenant, content)
        assert _count(db, "pdf_source_objects", source_sha256=sha) == 1
        [watermark] = (
            db.table("pdf_orphan_deletions").select("*").eq("source_sha256", sha).execute().data
        )
        assert watermark["state"] == "available" and watermark["deleted_seq"] > old_lease
        assert (Path(root) / reg["p_storage_key"]).read_bytes() == content

        # once registered, a claim is refused outright and the retry stays idempotent.
        assert _rpc(db, "claim_pdf_orphan_deletion", **key) == "registered"
        assert _register(db, root, tenant, content) == release


def _publish_aged_pdf(root: str, tenant: str, content: bytes) -> tuple[str, Path]:
    sha = hashlib.sha256(content).hexdigest()
    path = Path(root) / tenant / sha[:2] / f"{sha}.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (1, 1))
    return sha, path


def _reg_params(tenant: str, content: bytes, *, lease: int | None = None) -> dict:
    sha = hashlib.sha256(content).hexdigest()
    text = f"Valid canonical span {sha[:12]}"
    text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    params = {
        "p_corpus_id": CORPUS,
        "p_tenant_id": tenant,
        "p_source_sha256": sha,
        "p_byte_size": len(content),
        "p_storage_key": f"{tenant}/{sha[:2]}/{sha}.pdf",
        "p_spans": [
            {
                "evidence_id": f"ev-{sha[:16]}",
                "source_id": f"src-{sha[:16]}",
                "source_type": "document",
                "canonical_uri": f"pdf-source://{tenant}/{sha}",
                "original_text": text,
                "page_number": 1,
                "source_version": "1",
                "content_hash": text_hash,
            }
        ],
    }
    if lease is not None:
        params["p_upload_lease"] = lease
    return params


@pytest.mark.skipif(
    os.getenv("PDF_PAGE_LOCATOR_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence PostgreSQL project",
)
def test_service_role_direct_dml_is_denied_while_security_definer_rpcs_work():
    content = _synthetic_pdf("Grants isolation check")
    sha = hashlib.sha256(content).hexdigest()
    tenant = "tenant-grants"
    with (
        SyncPostgrestClient(
            os.getenv("PDF_SOURCE_REST_URL", "http://editorial-integration-rest:3000")
        ) as db,
        tempfile.TemporaryDirectory() as root,
    ):
        assert isinstance(
            db.table("pdf_orphan_deletions").select("*").limit(1).execute().data, list
        )
        assert isinstance(db.table("pdf_source_objects").select("*").limit(1).execute().data, list)

        with pytest.raises(APIError):
            db.table("pdf_orphan_deletions").insert(
                {"tenant_id": tenant, "source_sha256": sha, "state": "available", "deleted_seq": 1}
            ).execute()
        with pytest.raises(APIError):
            db.table("pdf_orphan_deletions").update({"state": "available"}).eq(
                "tenant_id", tenant
            ).execute()
        with pytest.raises(APIError):
            db.table("pdf_orphan_deletions").delete().eq("tenant_id", tenant).execute()

        with pytest.raises(APIError):
            db.table("pdf_source_objects").insert(
                {
                    "tenant_id": tenant,
                    "source_sha256": sha,
                    "byte_size": len(content),
                    "storage_key": f"{tenant}/{sha[:2]}/{sha}.pdf",
                    "corpus_id": CORPUS,
                    "release_id": "00000000-0000-4000-8000-000000000001",
                }
            ).execute()
        with pytest.raises(APIError):
            db.table("pdf_source_objects").update({"corpus_id": "tampered"}).eq(
                "tenant_id", tenant
            ).execute()
        with pytest.raises(APIError):
            db.table("pdf_source_objects").delete().eq("tenant_id", tenant).execute()

        # SECURITY DEFINER RPCs still operate cleanly as service_role.
        lease = _rpc(db, "begin_pdf_upload", p_tenant_id=tenant, p_source_sha256=sha)
        assert isinstance(lease, int) and lease > 0
        release = _register(db, root, tenant, content)
        assert _count(db, "pdf_source_objects", tenant_id=tenant, source_sha256=sha) == 1
        assert _register(db, root, tenant, content) == release


@pytest.mark.skipif(
    os.getenv("PDF_PAGE_LOCATOR_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence PostgreSQL project",
)
def test_late_writer_paused_beyond_24h_across_delete_release_and_reupload_cycles():
    content = _synthetic_pdf("Cycle one paused writer")
    tenant = "tenant-cycles"
    with (
        SyncPostgrestClient(
            os.getenv("PDF_SOURCE_REST_URL", "http://editorial-integration-rest:3000")
        ) as db,
        tempfile.TemporaryDirectory() as root,
    ):
        sha, path = _publish_aged_pdf(root, tenant, content)
        key = {"p_tenant_id": tenant, "p_source_sha256": sha}
        lease_1 = _rpc(db, "begin_pdf_upload", **key)

        # Cycle 1: aged orphan deleted; writer paused >24h with lease_1 is rejected.
        out = pdf_reconciliation.collect_orphans(
            db, root, tenant, apply=True, deletion_enabled=True
        )
        assert [(r.source_sha256, r.outcome) for r in out] == [(sha, "deleted")]
        assert not path.exists()
        for stale in (None, lease_1):
            with pytest.raises(APIError, match="fenced by orphan reclamation"):
                db.rpc("register_pdf_source", _reg_params(tenant, content, lease=stale)).execute()

        # Cycle 2: fresh lease taken, bytes re-published, claim + release -> both old leases rejected.
        lease_2 = _rpc(db, "begin_pdf_upload", **key)
        _publish_aged_pdf(root, tenant, content)
        assert _rpc(db, "claim_pdf_orphan_deletion", **key) == "claimed:2"
        assert _rpc(db, "release_pdf_orphan_claim", **key, p_generation=2) is True
        for stale in (lease_1, lease_2):
            with pytest.raises(APIError, match="fenced by orphan reclamation"):
                db.rpc("register_pdf_source", _reg_params(tenant, content, lease=stale)).execute()

        # Cycle 3: aged orphan deleted again -> fresh upload registers and stays idempotent.
        out2 = pdf_reconciliation.collect_orphans(
            db, root, tenant, apply=True, deletion_enabled=True
        )
        assert [(r.source_sha256, r.outcome) for r in out2] == [(sha, "deleted")]
        assert not path.exists()
        with pytest.raises(APIError, match="fenced by orphan reclamation"):
            db.rpc("register_pdf_source", _reg_params(tenant, content, lease=lease_2)).execute()

        release = _register(db, root, tenant, content)
        assert path.read_bytes() == content
        assert _count(db, "pdf_source_objects", tenant_id=tenant, source_sha256=sha) == 1
        assert _register(db, root, tenant, content) == release
        [watermark] = (
            db.table("pdf_orphan_deletions")
            .select("*")
            .eq("tenant_id", tenant)
            .eq("source_sha256", sha)
            .execute()
            .data
        )
        assert watermark["state"] == "available" and watermark["deleted_seq"] > lease_2


@pytest.mark.skipif(
    os.getenv("PDF_PAGE_LOCATOR_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence PostgreSQL project",
)
def test_interrupted_unlink_missing_file_db_error_and_safe_recovery(monkeypatch):
    pdf_a = _synthetic_pdf("Crash before unlink")
    pdf_b = _synthetic_pdf("Crash after unlink")
    pdf_c = _synthetic_pdf("DB fail after unlink")
    pdf_d = _synthetic_pdf("Swapped during claim")
    tenant = "tenant-crash"
    with (
        SyncPostgrestClient(
            os.getenv("PDF_SOURCE_REST_URL", "http://editorial-integration-rest:3000")
        ) as db,
        tempfile.TemporaryDirectory() as root,
    ):
        sha_a, path_a = _publish_aged_pdf(root, tenant, pdf_a)
        lease_a = _rpc(db, "begin_pdf_upload", p_tenant_id=tenant, p_source_sha256=sha_a)

        # 1) BaseException BEFORE os.unlink -> claim is NOT released, old writer stays fenced.
        def crash_before_unlink(*_args):
            raise KeyboardInterrupt("simulated SIGINT before unlink")

        with monkeypatch.context() as mp:
            mp.setattr(pdf_reconciliation, "_verify_and_unlink", crash_before_unlink)
            with pytest.raises(KeyboardInterrupt):
                pdf_reconciliation.collect_orphans(
                    db, root, tenant, apply=True, deletion_enabled=True
                )
        assert path_a.exists()
        [row_a] = (
            db.table("pdf_orphan_deletions")
            .select("*")
            .eq("tenant_id", tenant)
            .eq("source_sha256", sha_a)
            .execute()
            .data
        )
        assert row_a["state"] == "claimed"
        with pytest.raises(APIError, match="fenced by orphan reclamation"):
            db.rpc("register_pdf_source", _reg_params(tenant, pdf_a, lease=lease_a)).execute()

        # Young claim is left alone by recovery before MIN_CLAIM_AGE_S elapses.
        young_out = pdf_reconciliation.recover_stale_claims(
            db, root, tenant, apply=True, recovery_enabled=True
        )
        assert [(r.source_sha256, r.outcome) for r in young_out] == [
            (sha_a, "left_claimed:young_claim")
        ]

        # Once claim age passes, recovery sees intact aged unregistered file and releases safely.
        monkeypatch.setattr(pdf_reconciliation, "MIN_CLAIM_AGE_S", 0)
        rec_a = pdf_reconciliation.recover_stale_claims(
            db, root, tenant, apply=True, recovery_enabled=True
        )
        assert [(r.source_sha256, r.outcome) for r in rec_a] == [(sha_a, "release")]
        assert path_a.exists()
        with pytest.raises(APIError, match="fenced by orphan reclamation"):
            db.rpc("register_pdf_source", _reg_params(tenant, pdf_a, lease=lease_a)).execute()
        _register(db, root, tenant, pdf_a)  # fresh lease succeeds

        # 2) BaseException AFTER os.unlink -> file is gone, claim stays, recovery finalises deleted.
        sha_b, path_b = _publish_aged_pdf(root, tenant, pdf_b)
        lease_b = _rpc(db, "begin_pdf_upload", p_tenant_id=tenant, p_source_sha256=sha_b)
        orig_verify_and_unlink = pdf_reconciliation._verify_and_unlink

        def crash_after_unlink(storage_dir, t_id, sha, identity):
            orig_verify_and_unlink(storage_dir, t_id, sha, identity)
            raise KeyboardInterrupt("simulated SIGINT after unlink")

        with monkeypatch.context() as mp:
            mp.setattr(pdf_reconciliation, "_verify_and_unlink", crash_after_unlink)
            with pytest.raises(KeyboardInterrupt):
                pdf_reconciliation.collect_orphans(
                    db, root, tenant, apply=True, deletion_enabled=True
                )
        assert not path_b.exists()
        with pytest.raises(APIError, match="fenced by orphan reclamation"):
            db.rpc("register_pdf_source", _reg_params(tenant, pdf_b, lease=lease_b)).execute()

        # 3) DB error on mark_pdf_orphan_deleted after unlink -> claim stays, recovery finalises.
        sha_c, path_c = _publish_aged_pdf(root, tenant, pdf_c)
        lease_c = _rpc(db, "begin_pdf_upload", p_tenant_id=tenant, p_source_sha256=sha_c)

        def db_error(*_args):
            raise RuntimeError("simulated DB outage on mark_deleted")

        with monkeypatch.context() as mp:
            mp.setattr(pdf_reconciliation, "_mark_deleted", db_error)
            with pytest.raises(RuntimeError, match="DB outage"):
                pdf_reconciliation.collect_orphans(
                    db, root, tenant, apply=True, deletion_enabled=True
                )
        assert not path_c.exists()
        with pytest.raises(APIError, match="fenced by orphan reclamation"):
            db.rpc("register_pdf_source", _reg_params(tenant, pdf_c, lease=lease_c)).execute()

        rec_bc = {
            r.source_sha256: r.outcome
            for r in pdf_reconciliation.recover_stale_claims(
                db, root, tenant, apply=True, recovery_enabled=True
            )
        }
        assert rec_bc == {sha_b: "finalise_deleted", sha_c: "finalise_deleted"}
        for _sha, lease, content in ((sha_b, lease_b, pdf_b), (sha_c, lease_c, pdf_c)):
            with pytest.raises(APIError, match="fenced by orphan reclamation"):
                db.rpc("register_pdf_source", _reg_params(tenant, content, lease=lease)).execute()

        # Recovery retry is idempotent: no claimed rows remain.
        assert (
            pdf_reconciliation.recover_stale_claims(
                db, root, tenant, apply=True, recovery_enabled=True
            )
            == []
        )

        # 4) Missing/changed file during _verify_and_unlink -> leaves claimed (never releases).
        sha_d, path_d = _publish_aged_pdf(root, tenant, pdf_d)
        with monkeypatch.context() as mp:
            mp.setattr(pdf_reconciliation, "_verify_and_unlink", lambda *_a: None)
            out_d = {
                r.source_sha256: r.outcome
                for r in pdf_reconciliation.collect_orphans(
                    db, root, tenant, apply=True, deletion_enabled=True
                )
            }
        assert out_d[sha_a] == "skipped:registered"
        assert out_d[sha_d] == "left_claimed:changed_or_missing"
        [row_d] = (
            db.table("pdf_orphan_deletions")
            .select("*")
            .eq("tenant_id", tenant)
            .eq("source_sha256", sha_d)
            .execute()
            .data
        )
        assert row_d["state"] == "claimed" and path_d.exists()


@pytest.mark.skipif(
    os.getenv("PDF_PAGE_LOCATOR_DISPOSABLE") != "1",
    reason="Requires the private disposable evidence PostgreSQL project",
)
def test_concurrent_collector_and_registrations_never_commit_missing_bytes():
    url = os.getenv("PDF_SOURCE_REST_URL", "http://editorial-integration-rest:3000")
    tenant = "tenant-race"
    count = 12
    items: list[tuple[bytes, str, Path, int]] = []
    with SyncPostgrestClient(url) as db, tempfile.TemporaryDirectory() as root:
        for idx in range(count):
            content = _synthetic_pdf(f"Concurrent race document {idx}")
            sha, path = _publish_aged_pdf(root, tenant, content)
            lease = _rpc(db, "begin_pdf_upload", p_tenant_id=tenant, p_source_sha256=sha)
            items.append((content, sha, path, lease))

        def run_collector():
            with SyncPostgrestClient(url) as c_db:
                return pdf_reconciliation.collect_orphans(
                    c_db,
                    root,
                    tenant,
                    apply=True,
                    deletion_enabled=True,
                    batch_size=count,
                    max_scan=count,
                )

        def run_register(content: bytes, lease: int) -> str:
            with SyncPostgrestClient(url) as r_db:
                try:
                    return str(
                        r_db.rpc("register_pdf_source", _reg_params(tenant, content, lease=lease))
                        .execute()
                        .data
                    )
                except APIError as exc:
                    if "fenced by orphan reclamation" in str(exc):
                        return "fenced"
                    raise

        with ThreadPoolExecutor(max_workers=8) as pool:
            collector_fut = pool.submit(run_collector)
            reg_futs = [pool.submit(run_register, content, lease) for content, _, _, lease in items]
            collector_results = collector_fut.result()
            reg_results = [f.result() for f in reg_futs]

        assert len(reg_results) == count and len(collector_results) == count
        for content, sha, path, _ in items:
            reg_rows = (
                db.table("pdf_source_objects")
                .select("*")
                .eq("tenant_id", tenant)
                .eq("source_sha256", sha)
                .execute()
                .data
            )
            if reg_rows:
                # Never committed a registration whose bytes were deleted.
                assert path.exists() and path.read_bytes() == content
            else:
                # Never left an unregistered deletion without a deleted tombstone.
                assert not path.exists()
                [fence_row] = (
                    db.table("pdf_orphan_deletions")
                    .select("state")
                    .eq("tenant_id", tenant)
                    .eq("source_sha256", sha)
                    .execute()
                    .data
                )
                assert fence_row["state"] == "deleted"

        # Retry idempotency: a second collector pass never deletes any committed registration.
        second_pass = pdf_reconciliation.collect_orphans(
            db, root, tenant, apply=True, deletion_enabled=True, batch_size=count, max_scan=count
        )
        assert all(r.outcome == "skipped:registered" for r in second_pass)
        for content, sha, path, _ in items:
            if _count(db, "pdf_source_objects", tenant_id=tenant, source_sha256=sha):
                assert path.read_bytes() == content

        # Barrier-synchronized advisory-lock contention per key: claim vs register on 8 fresh keys.
        for idx in range(8):
            content = _synthetic_pdf(f"Barrier lock contention {idx}")
            sha, path = _publish_aged_pdf(root, tenant, content)
            lease = _rpc(db, "begin_pdf_upload", p_tenant_id=tenant, p_source_sha256=sha)
            barrier = threading.Barrier(2)

            def do_claim(s=sha, b=barrier):
                with SyncPostgrestClient(url) as c_db:
                    b.wait(timeout=10)
                    res = (
                        c_db.rpc(
                            "claim_pdf_orphan_deletion",
                            {"p_tenant_id": tenant, "p_source_sha256": s},
                        )
                        .execute()
                        .data
                    )
                    if isinstance(res, str) and res.startswith("claimed:"):
                        gen = int(res.split(":", 1)[1])
                        size = pdf_reconciliation._verify_and_unlink(
                            root,
                            tenant,
                            s,
                            pdf_reconciliation.inspect_pdf_object(
                                c_db, root, tenant, s, min_age_s=1
                            ).identity,
                        )
                        if size is not None:
                            pdf_reconciliation._mark_deleted(
                                c_db, tenant, s, gen, size, "barrier-race"
                            )
                    return res

            def do_reg(c=content, reg_lease=lease, b=barrier):
                with SyncPostgrestClient(url) as r_db:
                    b.wait(timeout=10)
                    try:
                        return (
                            r_db.rpc("register_pdf_source", _reg_params(tenant, c, lease=reg_lease))
                            .execute()
                            .data
                        )
                    except APIError as exc:
                        if "fenced by orphan reclamation" in str(exc):
                            return "fenced"
                        raise

            with ThreadPoolExecutor(max_workers=2) as pair:
                c_fut = pair.submit(do_claim)
                r_fut = pair.submit(do_reg)
                c_res, r_res = c_fut.result(), r_fut.result()

            reg_count = _count(db, "pdf_source_objects", tenant_id=tenant, source_sha256=sha)
            if reg_count == 1:
                assert c_res == "registered" and r_res != "fenced" and path.read_bytes() == content
            else:
                assert reg_count == 0 and r_res == "fenced" and not path.exists()

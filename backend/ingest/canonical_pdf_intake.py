"""Extract a reviewable PDF manifest and register it as pending, unlicensed evidence.

``extract_pdf_manifest`` is pure. ``register_pdf_upload`` is the governed caller: it stores the
bytes content-addressed under a tenant directory, parses them in a resource-limited child
process, then registers source + page locators in one SQL transaction. It never licenses
anything: rights stay pending/unverified until a human decides.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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


# ---------------------------------------------------------------------------------------------
# Governed registration (production caller)
# ---------------------------------------------------------------------------------------------
# Must match the SQL CHECK on pdf_source_objects.tenant_id: the tenant is embedded in the
# canonical URI and the storage path, so it may not carry separators or traversal.
_TENANT_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_PARSE_MEMORY_BYTES = 1 << 30
# Boundary: parse_pdf_isolated is a resource-limited child process, NOT a sandbox (no netns/fs
# jail). When a PdfSandboxClient is passed to register_pdf_upload the parse instead runs in the
# network-less, read-only pdf-sandbox container (infrastructure/pdf-sandbox), with no fallback.


def _check_tenant(tenant_id: str) -> str:
    if (
        not isinstance(tenant_id, str)
        or not _TENANT_RE.fullmatch(tenant_id)
        or tenant_id in {".", ".."}
    ):
        raise PDFIntakeError("A valid tenant identity is required")
    return tenant_id


def source_uri(tenant_id: str, source_sha256: str) -> str:
    """Canonical URI the SQL RPC derives for the release; spans must carry exactly this."""
    return f"pdf-source://{tenant_id}/{source_sha256}"


def storage_key(tenant_id: str, source_sha256: str) -> str:
    """Tenant-scoped content-addressed key; the SQL CHECK recomputes this same string."""
    return f"{tenant_id}/{source_sha256[:2]}/{source_sha256}.pdf"


async def receive_pdf(
    read: Callable[[int], Awaitable[bytes]], storage_dir: str, tenant_id: str
) -> tuple[Path, str, int]:
    """Stream an upload to a tenant-scoped temp file with a hard size cap.

    Returns (tmp_path, sha256, size). Raises PDFIntakeError (and removes the temp file) on an
    empty/oversized/non-PDF stream so unparsed bytes never become addressable.
    """
    if not storage_dir:
        raise RuntimeError("CANONICAL_PDF_STORAGE_DIR is not configured")
    # Containment check on top of _check_tenant (CodeQL py/path-injection): the incoming
    # directory must resolve inside the configured storage root.
    root = os.path.realpath(storage_dir)
    incoming_path = os.path.realpath(os.path.join(root, _check_tenant(tenant_id), ".incoming"))
    if not incoming_path.startswith(root + os.sep):
        raise PDFIntakeError("A valid tenant identity is required")
    incoming = Path(incoming_path)
    incoming.mkdir(parents=True, exist_ok=True)
    tmp = incoming / f"{uuid.uuid4().hex}.part"
    digest, size, head = hashlib.sha256(), 0, b""
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            while chunk := await read(1 << 20):
                size += len(chunk)
                if size > MAX_PDF_BYTES:
                    raise PDFIntakeError("PDF input is empty, oversized, or invalid")
                if len(head) < 5:
                    head = (head + chunk)[:5]
                digest.update(chunk)
                fh.write(chunk)
        if size == 0 or not head.startswith(b"%PDF-"):
            raise PDFIntakeError("PDF input is empty, oversized, or invalid")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp, digest.hexdigest(), size


def _worker_main() -> None:  # runs inside the child process only
    try:
        manifest = extract_pdf_manifest(sys.stdin.buffer.read())
        out: dict[str, Any] = {
            "extractor": manifest.extractor,
            "extractor_version": manifest.extractor_version,
            "pages": [p.text for p in manifest.pages],
        }
        code = 0
    except PDFIntakeError as exc:
        out, code = {"error": str(exc)}, 3
    sys.stdout.write(json.dumps(out))
    sys.exit(code)


def _limit_child(timeout_s: int) -> None:  # preexec_fn: POSIX only
    import resource

    cpu_limit = max(1, int(timeout_s) + 5)
    for which, value in (
        (resource.RLIMIT_AS, _PARSE_MEMORY_BYTES),
        (resource.RLIMIT_CPU, cpu_limit),
    ):
        try:
            resource.setrlimit(which, (value, value))
        except (ValueError, OSError):
            pass  # e.g. macOS refuses RLIMIT_AS; the wall-clock timeout still applies


def parse_pdf_isolated(content: bytes, timeout_s: int) -> PDFExtractionManifest:
    """Run extraction in a child with wall-clock, CPU and address-space limits.

    The parent recomputes every hash from the returned text, so the child is trusted only to
    parse, not to attest identity.
    """
    if type(content) is not bytes:
        raise PDFIntakeError("PDF input must be immutable bytes")
    if not content or len(content) > MAX_PDF_BYTES or not content.startswith(b"%PDF-"):
        raise PDFIntakeError("PDF input is empty, oversized, or invalid")
    backend_dir = str(Path(__file__).resolve().parents[1])
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from ingest.canonical_pdf_intake import _worker_main; _worker_main()"
    )
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell, bytes via stdin
            [sys.executable, "-I", "-c", code, backend_dir],
            input=content,
            capture_output=True,
            timeout=timeout_s,
            preexec_fn=lambda: _limit_child(timeout_s),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise PDFIntakeError("PDF parsing timed out") from exc
    try:
        payload = json.loads(proc.stdout.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        # Killed by a resource limit or crashed: treat as an unparseable PDF.
        raise PDFIntakeError("PDF parsing failed under resource limits") from exc
    if proc.returncode != 0 or "pages" not in payload:
        raise PDFIntakeError(str(payload.get("error", "PDF parsing failed")))
    return manifest_from_payload(content, payload)


def manifest_from_payload(content: bytes, payload: dict[str, Any]) -> PDFExtractionManifest:
    """Build the manifest from a child/sandbox payload, recomputing every hash in the parent."""
    if not isinstance(payload, dict):
        raise PDFIntakeError("PDF sandbox returned an invalid result")
    texts = payload.get("pages")
    extractor, version = payload.get("extractor"), payload.get("extractor_version")
    if (
        not isinstance(texts, list)
        or not 0 < len(texts) <= MAX_PAGES
        or any(not isinstance(text, str) or "\x00" in text for text in texts)
        or sum(len(text) for text in texts) > MAX_EXTRACTED_CHARS
        or not any(text.strip() for text in texts)
        or not isinstance(extractor, str)
        or not 0 < len(extractor) <= 100
        or not isinstance(version, str)
        or not 0 < len(version) <= 100
    ):
        raise PDFIntakeError("PDF sandbox returned an invalid result")
    pages = tuple(
        PDFPage(n, text, hashlib.sha256(text.encode("utf-8")).hexdigest())
        for n, text in enumerate(texts, start=1)
    )
    return PDFExtractionManifest(
        source_sha256=hashlib.sha256(content).hexdigest(),
        extractor=str(payload["extractor"]),
        extractor_version=str(payload["extractor_version"]),
        pages=pages,
    )


def record_rejection(client: Any, tenant_id: str, source_sha256: str | None, reason: str) -> None:
    """Persist a typed quality-rejection row (never bytes or parser stderr)."""
    uri = (
        source_uri(tenant_id, source_sha256)
        if source_sha256
        else f"pdf-source://{tenant_id}/unhashed"
    )
    trimmed = reason[:200]
    client.table("corpus_gate_rejections").insert(
        {
            "source_url": uri,
            "gate_layer": "pdf_intake",
            "gate_verdict": "rejected",
            "reason": trimmed,
            "gate_reason": trimmed,
        }
    ).execute()


def _page_records(manifest: PDFExtractionManifest, tenant_id: str, title: str) -> list[Any]:
    from domain.evidence_contract import (
        CanonicalEvidenceRecord,
        PDFPageLocator,
        SourceType,
        make_evidence_id,
        make_source_id,
    )

    uri = source_uri(tenant_id, manifest.source_sha256)
    source_id = make_source_id(uri)
    records = []
    for page in manifest.pages:
        if not page.text.strip():
            continue  # blank pages carry no evidence; page numbers stay the PDF's own indexes
        records.append(
            CanonicalEvidenceRecord(
                evidence_id=make_evidence_id(
                    source_id=source_id,
                    source_version="1",  # a new sha is a new source identity, so always release 1
                    segment_version="1",
                    locator=f"p:{page.page_number}",
                    text_hash=page.text_sha256,
                ),
                source_id=source_id,
                source_type=SourceType.DOCUMENT,
                source_title=title,
                canonical_uri=uri,
                original_text=page.text,
                page_number=page.page_number,
                content_hash=page.text_sha256,
                chunker_version="boundary_v1:pdf_page",
                pdf_page_locator=PDFPageLocator(
                    page_number=page.page_number,
                    text_sha256=page.text_sha256,
                    extraction={
                        "extractor": manifest.extractor,
                        "extractor_version": manifest.extractor_version,
                        "source_sha256": manifest.source_sha256,
                    },
                ),
            )
        )
    return records


def register_pdf_upload(
    client: Any,
    *,
    tenant_id: str,
    corpus_id: str,
    tmp_path: Path,
    source_sha256: str,
    size: int,
    storage_dir: str,
    title: str,
    timeout_s: int,
    sandbox: Any = None,
    store: Any = None,
) -> str:
    """Store the validated bytes before atomically registering the source and its evidence.

    On any PDFIntakeError a rejection row is written, the temp file is removed and the error is
    re-raised. A failed or ambiguous database call may leave an unregistered content-addressed
    object: deleting it is unsafe because the transaction might have committed or a concurrent
    retry might be using it. A retry reuses the same object. The temp file is always removed.
    """
    from services.evidence_governance import EvidenceGovernanceStore

    try:
        _check_tenant(tenant_id)
        if not storage_dir:
            raise RuntimeError("CANONICAL_PDF_STORAGE_DIR is not configured")
        try:
            if tmp_path.stat().st_size > MAX_PDF_BYTES:
                raise PDFIntakeError("PDF input is empty, oversized, or invalid")
            data = tmp_path.read_bytes()
            # why: a configured sandbox is the ONLY parser; a failure raises, never falls back.
            manifest = (
                manifest_from_payload(data, sandbox.parse(data, timeout_s))
                if sandbox is not None
                else parse_pdf_isolated(data, timeout_s)
            )
            if manifest.source_sha256 != source_sha256 or len(data) != size:
                raise PDFIntakeError("PDF bytes changed during intake")
        except PDFIntakeError as exc:
            record_rejection(client, tenant_id, source_sha256, str(exc))
            raise
        key = storage_key(tenant_id, source_sha256)
        # why: take a monotonic upload lease BEFORE the object is published. The orphan collector
        # may have claimed or deleted this key; register_pdf_source accepts a tombstoned key only
        # with a lease newer than the deletion, so a fresh re-upload works while a late
        # registration of bytes that were published before the claim is refused. Any failure here
        # raises: no lease, no publish (fail closed).
        lease = (
            client.rpc(
                "begin_pdf_upload", {"p_tenant_id": tenant_id, "p_source_sha256": source_sha256}
            )
            .execute()
            .data
        )
        if isinstance(lease, bool) or not isinstance(lease, int):
            raise RuntimeError("PDF upload lease returned an invalid response")
        # Publish through the object-store port: put-if-absent, fsynced, never overwritten. A
        # mismatch at an existing key is a rejection row, as before; a store failure
        # (ObjectStoreError) propagates so the caller refuses the upload (fail closed).
        from services.object_store import LocalObjectStore, ObjectMismatchError

        try:
            (store or LocalObjectStore(storage_dir)).put_if_absent(key, data)
        except ObjectMismatchError as exc:
            reason = "Existing PDF object does not match its content address"
            record_rejection(client, tenant_id, source_sha256, reason)
            raise PDFIntakeError(reason) from exc
        release_id = EvidenceGovernanceStore(client).register_source(
            corpus_id=corpus_id,
            source_identity=f"pdf:{tenant_id}:{source_sha256}",
            tenant_id=tenant_id,
            source_checksum=source_sha256,
            spans=_page_records(manifest, tenant_id, title),
            pdf_source={"byte_size": size, "storage_key": key, "upload_lease": lease},
        )
        return release_id
    finally:
        tmp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    pdf = b"%PDF-1.4\n"
    try:
        extract_pdf_manifest(pdf)
    except PDFIntakeError:
        print("self-check ok: truncated PDF rejected")

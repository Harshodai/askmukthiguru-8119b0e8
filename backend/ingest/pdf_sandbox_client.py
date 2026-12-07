"""Client for the network-less PDF parser sandbox (design 2026-12-05 section 5).

Submits the PDF through a shared inbox volume and waits for result.json in the outbox. There is
deliberately NO fallback to the in-process child parse: when the sandbox is configured but down,
slow or refusing, the caller gets a PDFIntakeError, because falling back would re-open the hole.
The caller (canonical_pdf_intake) recomputes every hash from the returned text, so the sandbox is
trusted to parse only, never to attest identity.
"""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from ingest.canonical_pdf_intake import MAX_PDF_BYTES, PDFIntakeError

HEARTBEAT_MAX_AGE_S = 30.0
POLL_S = 0.1
MAX_RESULT_BYTES = 64 * 1024 * 1024  # a hostile sandbox cannot make the parent read unbounded


class PdfSandboxClient:
    def __init__(self, inbox: Path, outbox: Path) -> None:
        self.inbox, self.outbox = Path(inbox), Path(outbox)

    def _check_alive(self) -> None:
        try:
            ts = float(json.loads((self.outbox / "heartbeat.json").read_text())["ts"])
        except (OSError, ValueError, KeyError) as exc:
            raise PDFIntakeError("PDF sandbox unavailable: no heartbeat") from exc
        if time.time() - ts > HEARTBEAT_MAX_AGE_S:
            raise PDFIntakeError("PDF sandbox unavailable: stale heartbeat")

    def parse(self, content: bytes, timeout_s: int) -> dict[str, Any]:
        """Return the sandbox's parse payload ({extractor, extractor_version, pages})."""
        if (
            type(content) is not bytes
            or not content.startswith(b"%PDF-")
            or len(content) > MAX_PDF_BYTES
        ):
            raise PDFIntakeError("PDF input is empty, oversized, or invalid")
        self._check_alive()
        job_id = uuid.uuid4().hex  # the supervisor accepts exactly this shape
        job_dir = self.inbox / job_id
        job_dir.mkdir()
        try:
            (job_dir / "input.bin").write_bytes(content)
            tmp = self.inbox / f"{job_id}.job.tmp"
            tmp.write_text("{}")
            os.replace(tmp, self.inbox / f"{job_id}.job.json")  # atomic: never half-written
            result = self.outbox / job_id / "result.json"
            end = time.monotonic() + timeout_s
            while not result.exists():
                if time.monotonic() > end:
                    raise PDFIntakeError("PDF parsing timed out")
                time.sleep(POLL_S)
            if result.stat().st_size > MAX_RESULT_BYTES:
                raise PDFIntakeError("PDF sandbox result exceeds the limit")
            try:
                payload = json.loads(result.read_text())
            except ValueError as exc:
                raise PDFIntakeError("PDF sandbox returned an invalid result") from exc
            if not isinstance(payload, dict):
                raise PDFIntakeError("PDF sandbox returned an invalid result")
            if payload.get("ok") is not True or "pages" not in payload:
                raise PDFIntakeError(str(payload.get("error", "PDF parsing failed"))[:200])
            return payload
        finally:  # best-effort reaping; the sandbox side reaps if the outbox is read-only here
            (self.inbox / f"{job_id}.job.json").unlink(missing_ok=True)
            shutil.rmtree(job_dir, ignore_errors=True)
            shutil.rmtree(self.outbox / job_id, ignore_errors=True)
            (self.outbox / f"{job_id}.claimed").unlink(missing_ok=True)


if __name__ == "__main__":  # self-check against a fake sandbox directory
    import tempfile
    import threading

    with tempfile.TemporaryDirectory() as d:
        inbox, outbox = Path(d, "in"), Path(d, "out")
        inbox.mkdir()
        outbox.mkdir()
        client = PdfSandboxClient(inbox, outbox)
        try:
            client.parse(b"%PDF-1.4", 1)
            raise AssertionError("must refuse without a heartbeat")
        except PDFIntakeError:
            pass
        (outbox / "heartbeat.json").write_text(json.dumps({"ts": time.time()}))

        def fake(ok: bool) -> None:
            while not list(inbox.glob("*.job.json")):
                time.sleep(0.02)
            jid = next(inbox.glob("*.job.json")).name[:-9]
            (outbox / jid).mkdir()
            body = {"ok": True, "pages": ["x"]} if ok else {"ok": False, "error": "bad"}
            (outbox / jid / "result.json").write_text(json.dumps(body))

        threading.Thread(target=fake, args=(True,), daemon=True).start()
        assert client.parse(b"%PDF-1.4", 5)["pages"] == ["x"]
        threading.Thread(target=fake, args=(False,), daemon=True).start()
        try:
            client.parse(b"%PDF-1.4", 5)
            raise AssertionError("sandbox refusal must raise")
        except PDFIntakeError as exc:
            assert "bad" in str(exc)
        assert not list(inbox.iterdir())
    print("pdf_sandbox_client self-check ok")

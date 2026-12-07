"""PdfSandboxClient + register_pdf_upload wiring with a fake sandbox directory (no container).

The real container is exercised by tests/integration/test_pdf_sandbox_disposable.py; here we pin the
client's contract: no heartbeat or stale heartbeat refuses, a refusal payload is typed, a timeout
raises, the exchange dir is reaped, and a configured sandbox is never bypassed by the in-process parse.
"""

import importlib.util
import json
import os
import threading
import time
from pathlib import Path

import pytest

from ingest import canonical_pdf_intake as intake
from ingest.pdf_sandbox_client import PdfSandboxClient

PDF = b"%PDF-1.4 fake"


@pytest.fixture
def dirs(tmp_path):
    inbox, outbox = tmp_path / "in", tmp_path / "out"
    inbox.mkdir()
    outbox.mkdir()
    return inbox, outbox


def _beat(outbox, age=0.0):
    (outbox / "heartbeat.json").write_text(json.dumps({"ts": time.time() - age}))


def _answer(inbox, outbox, body):
    def run():
        while not list(inbox.glob("*.job.json")):
            time.sleep(0.01)
        jid = next(inbox.glob("*.job.json")).name[: -len(".job.json")]
        (outbox / jid).mkdir()
        (outbox / jid / "result.json").write_text(json.dumps(body))

    threading.Thread(target=run, daemon=True).start()


def test_no_heartbeat_and_stale_heartbeat_refuse(dirs):
    inbox, outbox = dirs
    client = PdfSandboxClient(inbox, outbox)
    with pytest.raises(intake.PDFIntakeError, match="no heartbeat"):
        client.parse(PDF, 1)
    _beat(outbox, age=120)
    with pytest.raises(intake.PDFIntakeError, match="stale heartbeat"):
        client.parse(PDF, 1)


def test_success_refusal_timeout_and_reaping(dirs):
    inbox, outbox = dirs
    client = PdfSandboxClient(inbox, outbox)
    _beat(outbox)
    _answer(inbox, outbox, {"ok": True, "pages": ["a"]})
    assert client.parse(PDF, 5)["pages"] == ["a"]
    _answer(inbox, outbox, {"ok": False, "error": "encrypted"})
    with pytest.raises(intake.PDFIntakeError, match="encrypted"):
        client.parse(PDF, 5)
    with pytest.raises(intake.PDFIntakeError, match="timed out"):
        client.parse(PDF, 0)  # nobody answers
    assert list(inbox.iterdir()) == []  # every job dir and job file reaped, even on failure


@pytest.mark.parametrize("bad", [b"", "text", b"not a pdf", b"x" * (intake.MAX_PDF_BYTES + 1)])
def test_invalid_input_is_refused_before_any_job_is_written(dirs, bad):
    inbox, outbox = dirs
    _beat(outbox)
    with pytest.raises(intake.PDFIntakeError):
        PdfSandboxClient(inbox, outbox).parse(bad, 1)
    assert list(inbox.iterdir()) == []


def test_configured_sandbox_failure_never_falls_back_to_in_process_parse(dirs, monkeypatch):
    inbox, outbox = dirs  # no heartbeat: sandbox "down"

    def boom(*_a, **_k):
        raise AssertionError("in-process parse must not run when a sandbox is configured")

    monkeypatch.setattr(intake, "parse_pdf_isolated", boom)
    with pytest.raises(intake.PDFIntakeError):
        PdfSandboxClient(inbox, outbox).parse(PDF, 1)


@pytest.mark.parametrize("pages", [[], [None], ["\x00"], ["  "], ["x"] * 501])
def test_parent_rejects_invalid_sandbox_pages(pages):
    with pytest.raises(intake.PDFIntakeError, match="invalid result"):
        intake.manifest_from_payload(
            PDF, {"pages": pages, "extractor": "pypdf", "extractor_version": "1"}
        )


def test_supervisor_reaps_only_abandoned_old_jobs(dirs, monkeypatch):
    inbox, outbox = dirs
    path = Path(__file__).resolve().parents[2] / "infrastructure/pdf-sandbox/supervisor.py"
    spec = importlib.util.spec_from_file_location("pdf_sandbox_supervisor_test", path)
    supervisor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(supervisor)
    monkeypatch.setattr(supervisor, "INBOX", inbox)
    monkeypatch.setattr(supervisor, "OUTBOX", outbox)
    old_id, live_id, recent_id = "a" * 32, "b" * 32, "c" * 32
    for job_id in (old_id, live_id, recent_id):
        (outbox / job_id).mkdir()
        (outbox / f"{job_id}.claimed").touch()
    for job_id in (old_id, live_id):
        os.utime(outbox / job_id, (1, 1))
        os.utime(outbox / f"{job_id}.claimed", (1, 1))
    (inbox / f"{live_id}.job.json").touch()
    supervisor.reap_abandoned()
    assert not (outbox / old_id).exists() and not (outbox / f"{old_id}.claimed").exists()
    assert (outbox / live_id).exists() and (outbox / recent_id).exists()

"""Hardening tests for media-sandbox supervisor and client job_id/path validation."""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from services.media_sandbox_client import MediaSandboxClient, validate_job_id

ROOT = Path(__file__).resolve().parents[2]


def _load_supervisor(monkeypatch, tmp_path: Path):
    spec = importlib.util.spec_from_file_location(
        "media_sandbox_supervisor_test", ROOT / "infrastructure" / "media-sandbox" / "supervisor.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    inbox = tmp_path / "inbox"
    outbox = tmp_path / "outbox"
    work = tmp_path / "work"
    inbox.mkdir()
    outbox.mkdir()
    work.mkdir()
    monkeypatch.setattr(mod, "INBOX", inbox)
    monkeypatch.setattr(mod, "OUTBOX", outbox)
    monkeypatch.setattr(mod, "WORK", work)
    mod._SEEN_INVALID_JOB_FILES.clear()
    return mod, inbox, outbox, work


@pytest.mark.parametrize(
    "bad_filename",
    [
        ".job.json",
        "..job.json",
        "...job.json",
        ".hidden.job.json",
        "-leading-dash.job.json",
        "_leading_underscore.job.json",
        ("a" * 65) + ".job.json",
        "bad name.job.json",
        "bad$id.job.json",
    ],
)
def test_supervisor_rejects_malformed_job_filenames_without_touching_outbox(
    monkeypatch, tmp_path, bad_filename
):
    sup, inbox, outbox, _work = _load_supervisor(monkeypatch, tmp_path)
    sentinel_dir = outbox / "existing_job"
    sentinel_dir.mkdir()
    sentinel_file = sentinel_dir / "out.wav"
    sentinel_file.write_bytes(b"keep-me")
    heartbeat = outbox / "heartbeat.json"
    heartbeat.write_text(json.dumps({"ts": 1234.0}))

    rmtree_spy = Mock(wraps=sup.shutil.rmtree)
    monkeypatch.setattr(sup.shutil, "rmtree", rmtree_spy)

    bad_job_file = inbox / bad_filename
    bad_job_file.write_text("{}")

    sup.handle(bad_job_file)

    assert sentinel_file.read_bytes() == b"keep-me"
    assert heartbeat.exists()
    assert not bad_job_file.exists()  # unlinked so it cannot loop
    rmtree_spy.assert_not_called()


def test_supervisor_logs_once_when_invalid_job_file_is_read_only(monkeypatch, tmp_path, caplog):
    sup, inbox, outbox, _work = _load_supervisor(monkeypatch, tmp_path)
    sentinel = outbox / "heartbeat.json"
    sentinel.write_text("{}")

    bad_job_file = inbox / ".job.json"
    bad_job_file.write_text("{}")

    def readonly_unlink(self, missing_ok=False):
        raise PermissionError("read-only inbox")

    monkeypatch.setattr(Path, "unlink", readonly_unlink)

    with caplog.at_level(logging.WARNING):
        sup.handle(bad_job_file)
        sup.handle(bad_job_file)
        sup.handle(bad_job_file)

    assert sentinel.exists()
    warnings = [r for r in caplog.records if "invalid" in r.message.lower()]
    assert len(warnings) == 1


def test_supervisor_rejects_traversal_and_resolve_outside_base(monkeypatch, tmp_path):
    sup, inbox, outbox, _work = _load_supervisor(monkeypatch, tmp_path)
    sentinel = outbox / "keep.txt"
    sentinel.write_text("safe")

    # Even if a crafted Path has '..' in name or escapes via symlink, handle() refuses before rmtree.
    link = inbox / "valid123.job.json"
    target = tmp_path / "outside.json"
    target.write_text("{}")
    link.symlink_to(target)

    sup.handle(link)
    assert sentinel.read_text() == "safe"
    assert not link.exists()

    with pytest.raises(sup.JobError, match="bad_job"):
        sup._resolve_inside(outbox, "..")
    with pytest.raises(sup.JobError, match="bad_job"):
        sup._resolve_inside(outbox, "")
    with pytest.raises(sup.JobError, match="bad_job"):
        sup._resolve_inside(outbox, "../escape")


@pytest.mark.parametrize("bad_id", ["", ".", "..", "../x", "a/b", ".hidden", "-x", "a" * 65])
def test_client_rejects_invalid_job_ids(tmp_path, bad_id):
    client = MediaSandboxClient(tmp_path / "in", tmp_path / "out")
    with pytest.raises(ValueError, match="job_id"):
        validate_job_id(bad_id)
    with pytest.raises(ValueError, match="job_id"):
        client._wait(bad_id)
    with pytest.raises(ValueError, match="job_id"):
        client._cleanup(bad_id)


def test_supervisor_valid_job_id_pattern(monkeypatch, tmp_path):
    sup, _inbox, outbox, _work = _load_supervisor(monkeypatch, tmp_path)
    sup.validate_job_id("Abc123_def-456")
    resolved = sup._resolve_inside(outbox, "Abc123_def-456")
    assert resolved.parent == outbox.resolve()

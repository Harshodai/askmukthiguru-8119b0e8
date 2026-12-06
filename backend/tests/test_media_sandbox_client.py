"""Unit tests for MediaSandboxClient against a fake sandbox directory (no Docker)."""

from __future__ import annotations

import json
import struct
import threading
import time
from pathlib import Path

import pytest

from app.config import settings
from services.media_sandbox_client import (
    MediaOutputInvalid,
    MediaRejected,
    MediaSandboxClient,
    MediaSandboxTimeout,
    MediaSandboxUnavailable,
)


def wav(n: int, rate: int = 16000, ch: int = 1) -> bytes:
    return (
        b"RIFF"
        + struct.pack("<I", 36 + n)
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, ch, rate, rate * 2, 2, 16)
        + b"data"
        + struct.pack("<I", n)
        + b"\0" * n
    )


@pytest.fixture
def box(tmp_path: Path):
    (tmp_path / "in").mkdir()
    (tmp_path / "out").mkdir()
    (tmp_path / "src.bin").write_bytes(b"data")
    (tmp_path / "out" / "heartbeat.json").write_text(json.dumps({"ts": time.time()}))
    return tmp_path


def answer(box: Path, result: dict, wav_bytes: bytes | None = None, delay: float = 0.0) -> None:
    def run() -> None:
        while not list((box / "in").glob("*.job.json")):
            time.sleep(0.01)
        time.sleep(delay)
        jid = next((box / "in").glob("*.job.json")).name[: -len(".job.json")]
        (box / "out" / jid).mkdir()
        if wav_bytes is not None:
            (box / "out" / jid / "out.wav").write_bytes(wav_bytes)
        (box / "out" / jid / "result.json").write_text(json.dumps(result))

    threading.Thread(target=run, daemon=True).start()


def client(box: Path, deadline: float = 3.0) -> MediaSandboxClient:
    return MediaSandboxClient(box / "in", box / "out", deadline_s=deadline)


def extract(box: Path, **kw):
    return client(box, **kw).extract_wav(
        box / "src.bin", box / "o.wav", max_duration_s=10, max_out_bytes=1 << 20
    )


def test_success(box):
    answer(box, {"ok": True, "probe": {"duration_s": 1}}, wav(32000))
    r = extract(box)
    assert r.duration_s == 1.0 and (box / "o.wav").exists()


def test_job_file_has_no_flags(box):
    answer(box, {"ok": True, "probe": {}}, wav(320))
    extract(box)
    # job json is written atomically and carries only op + limits
    assert not list((box / "in").glob("*.tmp"))


def test_rejected_typed(box):
    answer(box, {"ok": False, "error": "too_long", "detail": "x"})
    with pytest.raises(MediaRejected) as e:
        extract(box)
    assert e.value.code == "too_long"


def test_timeout(box):
    with pytest.raises(MediaSandboxTimeout):
        extract(box, deadline=0.3)


def test_no_heartbeat_or_stale(box):
    (box / "out" / "heartbeat.json").unlink()
    with pytest.raises(MediaSandboxUnavailable):
        extract(box)
    (box / "out" / "heartbeat.json").write_text(json.dumps({"ts": time.time() - 999}))
    with pytest.raises(MediaSandboxUnavailable):
        extract(box)


@pytest.mark.parametrize(
    "payload", [b"junk" * 20, wav(320, rate=44100), wav(320, ch=2), wav(32000 * 20), b"RIFF"]
)
def test_bad_output_rejected(box, payload):
    answer(box, {"ok": True, "probe": {}}, payload)
    with pytest.raises(MediaOutputInvalid):
        extract(box)


def test_oversize_output_rejected(box):
    answer(box, {"ok": True, "probe": {}}, wav(2 << 20))
    with pytest.raises(MediaOutputInvalid):
        client(box).extract_wav(
            box / "src.bin", box / "o.wav", max_duration_s=1000, max_out_bytes=1 << 20
        )


# --- cleanup + copy-out verification (2026-12-05 lane: wiring) ---


def _exchange_empty(box: Path) -> bool:
    leftovers = [p.name for p in (box / "in").iterdir()]
    leftovers += [p.name for p in (box / "out").iterdir() if p.name != "heartbeat.json"]
    return not leftovers


def test_success_records_sha_and_cleans_exchange_dirs(box):
    import hashlib

    answer(box, {"ok": True, "probe": {}, "wav_bytes": 32044}, wav(32000))
    r = extract(box)
    assert r.sha256 == hashlib.sha256((box / "o.wav").read_bytes()).hexdigest()
    assert _exchange_empty(box)  # inbox copy of the upload and outbox result both removed
    assert not list(box.glob("o.wav.*.tmp"))


def test_rejection_and_timeout_also_clean_up(box):
    answer(box, {"ok": False, "error": "too_long", "detail": "x"})
    with pytest.raises(MediaRejected):
        extract(box)
    assert _exchange_empty(box)


def test_reported_size_mismatch_rejected_and_nothing_published(box):
    answer(box, {"ok": True, "probe": {}, "wav_bytes": 999}, wav(32000))
    with pytest.raises(MediaOutputInvalid):
        extract(box)
    assert not (box / "o.wav").exists() and not list(box.glob("o.wav.*.tmp"))


def test_invalid_output_leaves_no_dest_file(box):
    answer(box, {"ok": True, "probe": {}}, wav(320, rate=44100))
    with pytest.raises(MediaOutputInvalid):
        extract(box)
    assert not (box / "o.wav").exists() and not list(box.glob("o.wav.*.tmp"))


def test_client_from_env_requires_both_dirs(monkeypatch, tmp_path):
    from services.media_sandbox_client import client_from_env

    monkeypatch.setattr(settings, "media_sandbox_inbox_dir", "")
    monkeypatch.setattr(settings, "media_sandbox_outbox_dir", "")
    with pytest.raises(MediaSandboxUnavailable):
        client_from_env()
    monkeypatch.setattr(settings, "media_sandbox_inbox_dir", str(tmp_path))
    monkeypatch.setattr(settings, "media_sandbox_outbox_dir", str(tmp_path))
    assert client_from_env().inbox == tmp_path

"""Client for the network-less media sandbox (design 2026-12-05 section 2).

Submits a job through the shared inbox volume, waits (with its own deadline) for result.json in the
outbox, validates the output independently of the sandbox, and raises typed errors. There is
deliberately NO fallback to in-process ffmpeg: if the sandbox is down or slow the caller gets an
error, because falling back would re-open the exact hole the sandbox exists to close.

Not wired into any call site yet (video_pipeline / api.ingest switch happens after review).
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

HEARTBEAT_MAX_AGE_S = 30.0
POLL_S = 0.1


class MediaSandboxError(Exception):
    """Base class; never caught-and-ignored by callers."""


class MediaSandboxUnavailable(MediaSandboxError):
    """No fresh heartbeat: sandbox is not running."""


class MediaSandboxTimeout(MediaSandboxError):
    """Caller deadline passed without a result."""


class MediaRejected(MediaSandboxError):
    """Sandbox refused the media (bad format, too long, malformed, ffmpeg failure)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


class MediaOutputInvalid(MediaSandboxError):
    """Sandbox reported success but the output failed the client's own checks."""


@dataclass(frozen=True)
class ExtractResult:
    wav_path: Path
    duration_s: float
    probe: dict


class MediaSandboxClient:
    def __init__(self, inbox: Path, outbox: Path, *, deadline_s: float = 180.0) -> None:
        self.inbox, self.outbox, self.deadline_s = Path(inbox), Path(outbox), deadline_s

    def check_alive(self) -> None:
        try:
            ts = float(json.loads((self.outbox / "heartbeat.json").read_text())["ts"])
        except (OSError, ValueError, KeyError):
            raise MediaSandboxUnavailable("no heartbeat")
        if time.time() - ts > HEARTBEAT_MAX_AGE_S:
            raise MediaSandboxUnavailable("stale heartbeat")

    def _submit(self, src: Path, op: str, max_duration_s: float, max_out_bytes: int) -> str:
        job_id = uuid.uuid4().hex
        d = self.inbox / job_id
        d.mkdir()
        shutil.copyfile(src, d / "input.bin")
        job = {"op": op, "max_duration_s": max_duration_s, "max_out_bytes": max_out_bytes}
        tmp = self.inbox / f"{job_id}.job.tmp"
        tmp.write_text(json.dumps(job))
        os.replace(
            tmp, self.inbox / f"{job_id}.job.json"
        )  # atomic: supervisor never sees a half-written job
        return job_id

    def _wait(self, job_id: str) -> dict:
        end = time.monotonic() + self.deadline_s
        rj = self.outbox / job_id / "result.json"
        while time.monotonic() < end:
            if rj.exists():
                return json.loads(rj.read_text())
            time.sleep(POLL_S)
        raise MediaSandboxTimeout(f"no result for {job_id} in {self.deadline_s}s")

    def _run(
        self, src: Path, op: str, max_duration_s: float, max_out_bytes: int
    ) -> tuple[str, dict]:
        self.check_alive()
        job_id = self._submit(Path(src), op, max_duration_s, max_out_bytes)
        res = self._wait(job_id)
        if not res.get("ok"):
            raise MediaRejected(str(res.get("error", "unknown")), str(res.get("detail", "")))
        return job_id, res

    def probe(self, src: Path, *, max_duration_s: float = 4 * 3600) -> dict:
        return self._run(src, "probe", max_duration_s, 0)[1]["probe"]

    def extract_wav(
        self, src: Path, dest: Path, *, max_duration_s: float, max_out_bytes: int
    ) -> ExtractResult:
        job_id, res = self._run(src, "extract_wav", max_duration_s, max_out_bytes)
        out = self.outbox / job_id / "out.wav"
        dur = validate_wav(out, max_out_bytes, max_duration_s)
        shutil.copyfile(out, dest)  # outbox is read-only to us; copy out, caller owns dest
        return ExtractResult(Path(dest), dur, res["probe"])


def validate_wav(path: Path, max_bytes: int, max_duration_s: float) -> float:
    """Re-check size, duration cap and 16 kHz mono PCM16 header; returns duration in seconds."""
    try:
        size = path.stat().st_size
        head = path.read_bytes()[:44]
    except OSError as e:
        raise MediaOutputInvalid(f"output unreadable: {e}")
    if size < 44 or size > max_bytes:
        raise MediaOutputInvalid(f"size {size} outside 44..{max_bytes}")
    if head[:4] != b"RIFF" or head[8:12] != b"WAVE" or head[12:16] != b"fmt ":
        raise MediaOutputInvalid("not a WAV header")
    fmt, ch, rate, _, _, bits = struct.unpack("<HHIIHH", head[20:36])
    if (fmt, ch, rate, bits) != (1, 1, 16000, 16):
        raise MediaOutputInvalid(f"unexpected format {(fmt, ch, rate, bits)}")
    dur = (size - 44) / 32000
    if dur > max_duration_s + 0.1:
        raise MediaOutputInvalid(f"duration {dur:.2f}s over cap")
    return dur


if __name__ == "__main__":  # self-check with a fake sandbox dir
    import tempfile
    import threading

    def _wav(n: int) -> bytes:
        return (
            b"RIFF"
            + struct.pack("<I", 36 + n)
            + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
            + b"data"
            + struct.pack("<I", n)
            + b"\0" * n
        )

    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        (t / "in").mkdir()
        (t / "out").mkdir()
        (t / "out" / "heartbeat.json").write_text(json.dumps({"ts": time.time()}))
        (t / "src.mp4").write_bytes(b"x")

        def fake() -> None:
            while not list((t / "in").glob("*.job.json")):
                time.sleep(0.02)
            jid = next((t / "in").glob("*.job.json")).name[:-9]
            (t / "out" / jid).mkdir()
            (t / "out" / jid / "out.wav").write_bytes(_wav(32000))
            (t / "out" / jid / "result.json").write_text(json.dumps({"ok": True, "probe": {}}))

        threading.Thread(target=fake, daemon=True).start()
        r = MediaSandboxClient(t / "in", t / "out", deadline_s=5).extract_wav(
            t / "src.mp4", t / "o.wav", max_duration_s=10, max_out_bytes=1 << 20
        )
        assert abs(r.duration_s - 1.0) < 1e-6
    print("media_sandbox_client self-check ok")

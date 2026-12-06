"""Client for the network-less media sandbox (design 2026-12-05 section 2).

Submits a job through the shared inbox volume, waits (with its own deadline) for result.json in the
outbox, validates the output independently of the sandbox, and raises typed errors. There is
deliberately NO fallback to in-process ffmpeg: if the sandbox is down or slow the caller gets an
error, because falling back would re-open the exact hole the sandbox exists to close.

Call sites (behind MEDIA_SANDBOX_ENABLED): ingest.video_pipeline.run_in_sandbox and the upload route.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

HEARTBEAT_MAX_AGE_S = 30.0
POLL_S = 0.1
# Exactly uuid4().hex (what _submit emits); the supervisor uses the identical pattern.
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")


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


def validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
        raise ValueError(f"invalid media sandbox job_id: {job_id!r}")
    return job_id


def _resolve_inside(base: Path, *parts: str) -> Path:
    base_resolved = base.resolve()
    candidate = base_resolved.joinpath(*parts).resolve()
    if candidate == base_resolved or not candidate.is_relative_to(base_resolved):
        raise ValueError(f"media sandbox path escapes base directory: {parts!r}")
    return candidate


@dataclass(frozen=True)
class ExtractResult:
    wav_path: Path
    duration_s: float
    probe: dict
    sha256: str = ""  # of the bytes actually kept at wav_path


def client_from_env() -> MediaSandboxClient:
    """Build the client from MEDIA_SANDBOX_{INBOX,OUTBOX}_DIR; unset means the sandbox is not deployed."""
    from app.config import settings

    inbox, outbox = settings.media_sandbox_inbox_dir, settings.media_sandbox_outbox_dir
    if not inbox or not outbox:
        raise MediaSandboxUnavailable("MEDIA_SANDBOX_INBOX_DIR/OUTBOX_DIR not configured")
    return MediaSandboxClient(Path(inbox), Path(outbox))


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
        job_id = validate_job_id(uuid.uuid4().hex)
        d = _resolve_inside(self.inbox, job_id)
        d.mkdir()
        shutil.copyfile(src, _resolve_inside(d, "input.bin"))
        job = {"op": op, "max_duration_s": max_duration_s, "max_out_bytes": max_out_bytes}
        tmp = _resolve_inside(self.inbox, f"{job_id}.job.tmp")
        final_job = _resolve_inside(self.inbox, f"{job_id}.job.json")
        tmp.write_text(json.dumps(job))
        os.replace(tmp, final_job)  # atomic: supervisor never sees a half-written job
        return job_id

    def _wait(self, job_id: str) -> dict:
        validate_job_id(job_id)
        end = time.monotonic() + self.deadline_s
        rj = _resolve_inside(self.outbox, job_id, "result.json")
        while time.monotonic() < end:
            if rj.exists():
                return json.loads(rj.read_text())
            time.sleep(POLL_S)
        raise MediaSandboxTimeout(f"no result for {job_id} in {self.deadline_s}s")

    def _cleanup(self, job_id: str) -> None:
        """Best-effort removal of this job's exchange files, so 500 MB uploads do not pile up.

        Inbox first (we own it; removing job.json also stops an unclaimed job being picked up),
        then the outbox dir and the claim marker. The outbox may be mounted read-only for the
        backend in some topologies; then the sandbox side must reap it and these are no-ops.
        """
        validate_job_id(job_id)
        _resolve_inside(self.inbox, f"{job_id}.job.json").unlink(missing_ok=True)
        shutil.rmtree(_resolve_inside(self.inbox, job_id), ignore_errors=True)
        shutil.rmtree(_resolve_inside(self.outbox, job_id), ignore_errors=True)
        _resolve_inside(self.outbox, f"{job_id}.claimed").unlink(missing_ok=True)

    def _run(self, src: Path, op: str, max_duration_s: float, max_out_bytes: int, consume=None):
        """Submit, wait, and (always) clean up. ``consume(job_id, result)`` runs BEFORE cleanup."""
        self.check_alive()
        job_id = self._submit(Path(src), op, max_duration_s, max_out_bytes)
        try:
            res = self._wait(job_id)
            if not res.get("ok"):
                raise MediaRejected(str(res.get("error", "unknown")), str(res.get("detail", "")))
            return consume(job_id, res) if consume else res
        finally:
            self._cleanup(job_id)

    def probe(self, src: Path, *, max_duration_s: float = 4 * 3600) -> dict:
        return self._run(src, "probe", max_duration_s, 0)["probe"]

    def extract_wav(
        self, src: Path, dest: Path, *, max_duration_s: float, max_out_bytes: int
    ) -> ExtractResult:
        def consume(job_id: str, res: dict) -> ExtractResult:
            return self._copy_out(
                _resolve_inside(self.outbox, job_id, "out.wav"),
                Path(dest),
                res,
                max_duration_s,
                max_out_bytes,
            )

        return self._run(src, "extract_wav", max_duration_s, max_out_bytes, consume)

    @staticmethod
    def _copy_out(
        out: Path, dest: Path, res: dict, max_duration_s: float, max_out_bytes: int
    ) -> ExtractResult:
        """Copy the sandbox output to ``dest`` and validate the COPY, not the shared file.

        The outbox is writable by the sandbox, so validating it and then copying would leave a
        window where the bytes change in between. We hash while copying (reads capped at
        max_out_bytes+1 so a hostile file cannot make us read unbounded), re-hash what landed on
        disk, validate that, and only then publish it atomically at ``dest``.
        """
        tmp = dest.with_name(dest.name + f".{uuid.uuid4().hex}.tmp")
        h = hashlib.sha256()
        try:
            try:
                with open(out, "rb") as fi, open(tmp, "wb") as fo:
                    left = max_out_bytes + 1
                    while left > 0 and (buf := fi.read(min(1 << 20, left))):
                        h.update(buf)
                        fo.write(buf)
                        left -= len(buf)
            except OSError as e:
                raise MediaOutputInvalid(f"output unreadable: {e}")
            kept = hashlib.sha256()
            with open(tmp, "rb") as f:
                while buf := f.read(1 << 20):
                    kept.update(buf)
            if kept.hexdigest() != h.hexdigest():
                raise MediaOutputInvalid("sha256 mismatch between read and written bytes")
            reported = res.get("wav_bytes")
            if reported is not None and int(reported) != tmp.stat().st_size:
                raise MediaOutputInvalid(f"size {tmp.stat().st_size} != reported {reported}")
            dur = validate_wav(tmp, max_out_bytes, max_duration_s)
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(
                missing_ok=True
            )  # never leave a rejected/partial WAV where a caller might use it
            raise
        return ExtractResult(dest, dur, res["probe"], h.hexdigest())


def validate_wav(path: Path, max_bytes: int, max_duration_s: float) -> float:
    """Re-check size, duration cap and 16 kHz mono PCM16 header; returns duration in seconds."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            head = f.read(44)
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

    with tempfile.TemporaryDirectory() as tmpdir:
        t = Path(tmpdir)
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

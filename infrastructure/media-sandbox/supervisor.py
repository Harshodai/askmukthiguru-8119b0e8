"""Media sandbox supervisor: polls the read-only inbox, runs bounded ffprobe/ffmpeg, writes the outbox.

Why this shape: the container has no network, so jobs travel through two volumes. The inbox is
mounted read-only, therefore claiming a job cannot rename inside it; claims are marker files in the
(writable) outbox instead. The caller supplies NO flags: only op and numeric limits, which are
clamped to the hard ceilings below. The demuxer is chosen here from magic bytes and forced with -f,
and only the `file` protocol is whitelisted, so concat/hls/dash/subfile/data inputs cannot be
reached even if the file body asks for them.

Layout (OUTBOX is writable, INBOX read-only):
  INBOX/<id>/input.bin, INBOX/<id>.job.json       (caller writes job.json last, atomically)
  OUTBOX/<id>.claimed                             (supervisor)
  OUTBOX/<id>/out.wav, OUTBOX/<id>/result.json    (result.json written last, atomically)
  OUTBOX/heartbeat.json                           (attestation that the sandbox is alive)
"""

from __future__ import annotations

import json
import logging
import os
import re
import resource
import shutil
import signal
import struct
import subprocess
import time
from pathlib import Path

logger = logging.getLogger("media_sandbox.supervisor")

INBOX = Path(os.environ.get("MEDIA_INBOX", "/inbox"))
OUTBOX = Path(os.environ.get("MEDIA_OUTBOX", "/outbox"))
WORK = Path(os.environ.get("MEDIA_WORK", "/work"))
POLL_S = float(os.environ.get("MEDIA_POLL_S", "0.25"))

# Must equal media_sandbox_client's JOB_ID_RE: the only producer emits uuid4().hex, so anything
# else in the inbox is not ours and is refused rather than interpreted as a path component.
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_MAX_SEEN_INVALID = 4096
_SEEN_INVALID_JOB_FILES: set[str] = set()

# Hard ceilings: a job may ask for less, never more.
MAX_DURATION_S = 4 * 3600
MAX_OUT_BYTES = 512 * 1024 * 1024
WALL_TIMEOUT_S = int(os.environ.get("MEDIA_WALL_TIMEOUT_S", "120"))
CPU_S = 90
AS_BYTES = 900 * 1024 * 1024

# Demuxer names are exactly as `ffmpeg -demuxers` prints them; the proof run confirms -f accepts them joined.
DEMUXERS = {"mp4": "mov,mp4,m4a,3gp,3g2,mj2", "mkv": "matroska,webm", "wav": "wav"}
PROTO = ["-protocol_whitelist", "file"]


class JobError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
        raise JobError("bad_job", f"invalid job_id {job_id!r}")
    return job_id


def _resolve_inside(base: Path, *parts: str) -> Path:
    base_resolved = base.resolve()
    candidate = base_resolved.joinpath(*parts).resolve()
    if candidate == base_resolved or not candidate.is_relative_to(base_resolved):
        raise JobError("bad_job", f"path escapes base directory: {parts!r}")
    return candidate


def _quarantine_or_ignore_invalid_job_file(job_file: Path, reason: str) -> None:
    key = job_file.name
    already_seen = key in _SEEN_INVALID_JOB_FILES
    try:
        job_file.unlink(missing_ok=True)
        if not already_seen:
            logger.warning("Removed invalid job file %r (%s)", key, reason)
        return
    except OSError:
        pass
    if not already_seen:
        if len(_SEEN_INVALID_JOB_FILES) >= _MAX_SEEN_INVALID:
            _SEEN_INVALID_JOB_FILES.clear()
        _SEEN_INVALID_JOB_FILES.add(key)
        logger.warning("Ignoring invalid read-only job file %r (%s)", key, reason)


def sniff(path: Path) -> str:
    with open(path, "rb") as f:
        head = f.read(12)
    if head[4:8] == b"ftyp":
        return "mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "mkv"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    raise JobError("unsupported_format", "magic bytes not in allowlist")


_MIN_WAV_INPUT_BYTES = 128


def _check_wav_input_not_stub(path: Path) -> None:
    """Reject 86-byte / header-only / truncated WAV stubs before probing or decoding."""
    size = path.stat().st_size
    if size <= _MIN_WAV_INPUT_BYTES:
        raise JobError("audio_stub", f"WAV file is a stub ({size} <= {_MIN_WAV_INPUT_BYTES} bytes)")
    with open(path, "rb") as fh:
        header = fh.read(12)
        if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
            raise JobError("audio_stub", "invalid RIFF/WAVE header")
        data_bytes: int | None = None
        data_offset: int | None = None
        offset = 12
        while offset < size:
            fh.seek(offset)
            chunk_header = fh.read(8)
            if len(chunk_header) < 8:
                break
            chunk_id = chunk_header[:4]
            chunk_size = int.from_bytes(chunk_header[4:8], "little")
            body_offset = offset + 8
            if chunk_id == b"data":
                data_bytes = chunk_size
                data_offset = body_offset
                break
            offset = body_offset + chunk_size + (chunk_size % 2)
    if data_bytes is None or data_offset is None or data_bytes <= 0:
        raise JobError("audio_stub", "WAV has no PCM data chunk")
    actual_pcm = max(0, size - data_offset)
    if actual_pcm == 0 or actual_pcm < data_bytes:
        raise JobError(
            "audio_stub",
            f"WAV declared {data_bytes} PCM bytes but only {actual_pcm} exist on disk",
        )


def run(cmd: list[str], fsize: int) -> subprocess.CompletedProcess:
    def pre() -> None:  # runs in the child between fork and exec
        os.setsid()
        resource.setrlimit(resource.RLIMIT_CPU, (CPU_S, CPU_S))
        resource.setrlimit(resource.RLIMIT_AS, (AS_BYTES, AS_BYTES))
        resource.setrlimit(resource.RLIMIT_NPROC, (32, 32))
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))

    p = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        preexec_fn=pre,
    )
    try:
        out, err = p.communicate(timeout=WALL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)  # whole group: ffmpeg may spawn helpers
        p.communicate()
        raise JobError("timeout", f"exceeded {WALL_TIMEOUT_S}s wall clock")
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def probe(inp: Path, demux: str) -> dict:
    # ffprobe 7.1 has no -nostdin (verified: "Option not found"); stdin is DEVNULL in run().
    cmd = [
        "ffprobe",
        "-v",
        "error",
        *PROTO,
        "-f",
        demux,
        "-show_entries",
        "format=duration,format_name:stream=codec_type,codec_name",
        "-of",
        "json",
        str(inp),
    ]
    r = run(cmd, 1 << 20)
    if r.returncode != 0:
        raise JobError("probe_failed", r.stderr.decode(errors="replace")[-300:])
    data = json.loads(r.stdout or b"{}")
    try:
        dur = float(data["format"]["duration"])
    except (KeyError, ValueError, TypeError):
        raise JobError("probe_failed", "no duration")
    return {
        "duration_s": dur,
        "format_name": data["format"].get("format_name"),
        "streams": data.get("streams", []),
    }


def check_wav(path: Path, max_bytes: int) -> float:
    """Validate header and return duration; independent of ffmpeg's own opinion."""
    size = path.stat().st_size
    if size < 44 or size > max_bytes:
        raise JobError("bad_output", f"size {size}")
    with path.open("rb") as wav:
        h = wav.read(44)
    if h[:4] != b"RIFF" or h[8:12] != b"WAVE" or h[12:16] != b"fmt ":
        raise JobError("bad_output", "not a WAV header")
    fmt, ch, rate, _, _, bits = struct.unpack("<HHIIHH", h[20:36])
    if (fmt, ch, rate, bits) != (1, 1, 16000, 16):
        raise JobError("bad_output", f"unexpected format {(fmt, ch, rate, bits)}")
    return (size - 44) / (16000 * 2)


def process(job_id: str, job: dict) -> dict:
    validate_job_id(job_id)
    op = job.get("op")
    if op not in ("probe", "extract_wav"):
        raise JobError("bad_job", f"op {op!r}")
    max_dur = min(float(job.get("max_duration_s", MAX_DURATION_S)), MAX_DURATION_S)
    max_out = min(int(job.get("max_out_bytes", MAX_OUT_BYTES)), MAX_OUT_BYTES)
    # Symlink checks must run on the UNRESOLVED paths: resolve() follows links, so testing
    # is_symlink() on its result is always False. Check the job dir and the file first.
    raw_dir = INBOX / job_id
    raw_inp = raw_dir / "input.bin"
    if raw_dir.is_symlink() or raw_inp.is_symlink():
        raise JobError("bad_job", "job dir or input.bin is a symlink")
    inp = _resolve_inside(INBOX, job_id, "input.bin")
    if not inp.is_file():
        raise JobError("bad_job", "input.bin missing")
    fmt_kind = sniff(inp)
    if fmt_kind == "wav":
        _check_wav_input_not_stub(inp)
    demux = DEMUXERS[fmt_kind]
    info = probe(inp, demux)
    if info["duration_s"] > max_dur:
        raise JobError("too_long", f"{info['duration_s']:.1f}s > {max_dur:.1f}s")
    if op == "probe":
        return {"ok": True, "probe": info}
    if not any(s.get("codec_type") == "audio" for s in info["streams"]):
        raise JobError("no_audio", "")
    # -fs would silently truncate; refuse up front when the decoded size cannot fit.
    est = int(info["duration_s"] * 32000) + 44
    if est > max_out:
        raise JobError("too_large", f"estimated {est} > {max_out} bytes")
    wd = _resolve_inside(WORK, job_id)
    wd.mkdir(parents=True)
    out = _resolve_inside(wd, "out.wav")
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        *PROTO,
        "-f",
        demux,
        "-i",
        str(inp),
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-t",
        f"{max_dur:.3f}",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        "-fs",
        str(max_out),
        "-threads",
        "1",
        "-f",
        "wav",
        str(out),
    ]
    r = run(cmd, max_out + (1 << 20))
    if r.returncode != 0 or not out.is_file():
        raise JobError("ffmpeg_failed", r.stderr.decode(errors="replace")[-300:])
    dur = check_wav(out, max_out)
    if dur > max_dur + 0.1:
        raise JobError("bad_output", "duration over cap")
    dest = _resolve_inside(OUTBOX, job_id)
    dest.mkdir(parents=True, exist_ok=True)
    tmp_wav = _resolve_inside(dest, "out.wav.tmp")
    final_wav = _resolve_inside(dest, "out.wav")
    shutil.copyfile(out, tmp_wav)
    os.replace(tmp_wav, final_wav)
    return {"ok": True, "probe": info, "wav_duration_s": dur, "wav_bytes": out.stat().st_size}


def write_result(job_id: str, result: dict) -> None:
    validate_job_id(job_id)
    dest = _resolve_inside(OUTBOX, job_id)
    dest.mkdir(parents=True, exist_ok=True)
    tmp = _resolve_inside(dest, "result.json.tmp")
    final = _resolve_inside(dest, "result.json")
    tmp.write_text(json.dumps(result))
    os.replace(tmp, final)  # last, so its presence means the job is complete


def handle(job_file: Path) -> None:
    name = job_file.name
    if not name.endswith(".job.json"):
        _quarantine_or_ignore_invalid_job_file(job_file, "missing .job.json suffix")
        return
    job_id = name[: -len(".job.json")]
    try:
        validate_job_id(job_id)
    except JobError as exc:
        _quarantine_or_ignore_invalid_job_file(job_file, exc.detail)
        return
    if job_file.is_symlink():
        _quarantine_or_ignore_invalid_job_file(job_file, "symlink job file")
        return
    outbox_job_dir = _resolve_inside(OUTBOX, job_id)
    work_job_dir = _resolve_inside(WORK, job_id)
    claim = _resolve_inside(OUTBOX, f"{job_id}.claimed")
    try:
        fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return
    os.close(fd)
    try:
        result = process(job_id, json.loads(job_file.read_text()))
    except JobError as e:
        shutil.rmtree(outbox_job_dir, ignore_errors=True)  # a rejected job leaves no output file
        result = {"ok": False, "error": e.code, "detail": e.detail}
    except Exception as e:  # never die on one bad job; report it typed as internal
        shutil.rmtree(outbox_job_dir, ignore_errors=True)
        result = {"ok": False, "error": "internal", "detail": repr(e)[:300]}
    finally:
        shutil.rmtree(work_job_dir, ignore_errors=True)
    # Why guarded: an OSError/JobError here (full or read-only outbox, bad path) must not
    # kill the supervisor loop. The .claimed marker stays, so the job is not re-run; the
    # caller times out instead of getting a result.
    try:
        write_result(job_id, result)
    except (OSError, JobError) as exc:
        logger.error("could not write result for %s: %r", job_id, exc)


def heartbeat() -> None:
    tmp = OUTBOX / "heartbeat.json.tmp"
    tmp.write_text(json.dumps({"ts": time.time()}))
    os.replace(tmp, OUTBOX / "heartbeat.json")


def main() -> None:
    OUTBOX.mkdir(parents=True, exist_ok=True)
    while True:
        heartbeat()
        for jf in sorted(INBOX.glob("*.job.json")):
            handle(jf)
        time.sleep(POLL_S)


if __name__ == "__main__":
    main()

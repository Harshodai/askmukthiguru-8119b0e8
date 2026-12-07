"""PDF sandbox supervisor: polls a read-only inbox, parses each PDF in a limited child, writes the outbox.

Why this shape (same as the media sandbox): the container has no network, so jobs travel through two
volumes. The inbox is read-only here, so a claim is a marker file in the writable outbox. The job
carries no flags at all; limits are the constants below. The child is the backend's own
``_worker_main`` (stdin bytes -> JSON), so the parse result is byte-identical to the in-process path.

Layout: INBOX/<id>/input.bin + INBOX/<id>.job.json (written last) -> OUTBOX/<id>.claimed,
OUTBOX/<id>/result.json (written last), OUTBOX/heartbeat.json.
"""

from __future__ import annotations

import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

INBOX = Path(os.environ.get("PDF_INBOX", "/inbox"))
OUTBOX = Path(os.environ.get("PDF_OUTBOX", "/outbox"))
POLL_S = float(os.environ.get("PDF_POLL_S", "0.25"))
WALL_TIMEOUT_S = int(os.environ.get("PDF_WALL_TIMEOUT_S", "60"))
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")  # exactly uuid4().hex, as the client emits
MAX_INPUT_BYTES = 25 * 1024 * 1024  # mirrors canonical_pdf_intake.MAX_PDF_BYTES
MAX_RESULT_BYTES = 64 * 1024 * 1024
AS_BYTES, CPU_S = 1 << 30, WALL_TIMEOUT_S + 5

_CHILD = (
    "import sys; sys.path.insert(0, '/opt'); "
    "from canonical_pdf_intake import _worker_main; _worker_main()"
)


def _limits() -> None:  # runs in the child between fork and exec
    os.setsid()
    for which, value in (
        (resource.RLIMIT_CPU, CPU_S),
        (resource.RLIMIT_AS, AS_BYTES),
        (resource.RLIMIT_NPROC, 32),
        (resource.RLIMIT_FSIZE, 0),  # the parser never needs to write a file
    ):
        resource.setrlimit(which, (value, value))


def parse(data: bytes) -> dict:
    p = subprocess.Popen(
        [sys.executable, "-I", "-c", _CHILD],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        preexec_fn=_limits,
    )
    try:
        out, _ = p.communicate(data, timeout=WALL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        return {"ok": False, "error": "PDF parsing timed out"}
    try:
        payload = json.loads(out.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {"ok": False, "error": "PDF parsing failed under resource limits"}
    if p.returncode != 0 or "pages" not in payload:
        return {"ok": False, "error": str(payload.get("error", "PDF parsing failed"))}
    return {"ok": True, **payload}


def handle(job_file: Path) -> None:
    job_id = job_file.name[: -len(".job.json")]
    if not JOB_ID_RE.fullmatch(job_id) or job_file.is_symlink():
        job_file.unlink(missing_ok=True)  # not ours: refuse, never interpret as a path
        return
    try:
        fd = os.open(OUTBOX / f"{job_id}.claimed", os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return
    os.close(fd)
    src = INBOX / job_id / "input.bin"
    if (INBOX / job_id).is_symlink() or src.is_symlink() or not src.is_file():
        result = {"ok": False, "error": "input.bin missing or a symlink"}
    elif src.stat().st_size > MAX_INPUT_BYTES:
        result = {"ok": False, "error": "PDF input is empty, oversized, or invalid"}
    else:
        result = parse(src.read_bytes())
    # The caller may have timed out and removed the job while the child was running.
    if not job_file.exists():
        (OUTBOX / f"{job_id}.claimed").unlink(missing_ok=True)
        return
    body = json.dumps(result)
    if len(body) > MAX_RESULT_BYTES:
        body = json.dumps({"ok": False, "error": "PDF extracted text exceeds the limit"})
    dest = OUTBOX / job_id
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "result.json.tmp").write_text(body)
    os.replace(dest / "result.json.tmp", dest / "result.json")  # last: presence means done


def reap_abandoned() -> None:
    """Reap completed or interrupted jobs after their caller has disappeared."""
    cutoff = time.time() - max(120, WALL_TIMEOUT_S * 2)
    for item in OUTBOX.iterdir():
        name = item.name.removesuffix(".claimed")
        if not JOB_ID_RE.fullmatch(name) or (INBOX / f"{name}.job.json").exists():
            continue
        try:
            if item.stat().st_mtime < cutoff:
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item)
                else:
                    item.unlink(missing_ok=True)
        except FileNotFoundError:
            pass  # the client can clean up concurrently


def main() -> None:
    OUTBOX.mkdir(parents=True, exist_ok=True)
    while True:
        tmp = OUTBOX / "heartbeat.json.tmp"
        tmp.write_text(json.dumps({"ts": time.time()}))
        os.replace(tmp, OUTBOX / "heartbeat.json")
        for jf in sorted(INBOX.glob("*.job.json")):
            try:
                handle(jf)
            except OSError:  # a full/read-only outbox must not kill the loop; caller times out
                shutil.rmtree(OUTBOX / jf.name[: -len(".job.json")], ignore_errors=True)
        reap_abandoned()
        time.sleep(POLL_S)


if __name__ == "__main__":
    main()

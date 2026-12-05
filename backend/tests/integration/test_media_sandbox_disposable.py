"""Integration proof for the media sandbox. Run via run_media_sandbox_disposable.sh (needs Docker).

Compatibility reference = plain `ffmpeg -ar 16000 -ac 1` (the in-process command shape) run in the SAME
image base as the backend (same digest), so any PCM difference is caused by the sandbox flags alone.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import uuid
from pathlib import Path

import pytest

from services.media_sandbox_client import MediaRejected, MediaSandboxClient

try:
    IMAGE = os.environ["MEDIA_SANDBOX_IMAGE"]
    CONTAINER = os.environ["MEDIA_SANDBOX_CONTAINER"]
    INBOX = Path(os.environ["MEDIA_INBOX_DIR"])
    OUTBOX = Path(os.environ["MEDIA_OUTBOX_DIR"])
    SCRATCH = Path(os.environ["MEDIA_SANDBOX_SCRATCH"])
except KeyError:  # pragma: no cover
    pytest.skip("run via run_media_sandbox_disposable.sh", allow_module_level=True)

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "media_sandbox"
VALID = [
    "tone_h264_aac.mp4",
    "tone_vp8_opus.webm",
    "tone_h264_opus.mkv",
    "tone_16k_mono.wav",
    "tone_44k_stereo.wav",
]
BIG = 1 << 26


def client() -> MediaSandboxClient:
    return MediaSandboxClient(INBOX, OUTBOX, deadline_s=60)


def pcm(path: Path) -> bytes:
    b = path.read_bytes()
    i = b.index(b"data")
    n = struct.unpack("<I", b[i + 4 : i + 8])[0]
    return b[i + 8 : i + 8 + n] if n != 0xFFFFFFFF else b[i + 8 :]


def sh(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=120)


def reference_pcm(name: str) -> bytes:
    out = f"ref_{uuid.uuid4().hex}.wav"
    r = sh(
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "-v",
        f"{FIX}:/f:ro",
        "-v",
        f"{SCRATCH}:/o",
        "--entrypoint",
        "ffmpeg",
        IMAGE,
        "-nostdin",
        "-v",
        "error",
        "-i",
        f"/f/{name}",
        "-map",
        "0:a:0",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        f"/o/{out}",
    )
    assert r.returncode == 0, r.stderr
    return pcm(SCRATCH / out)


@pytest.mark.parametrize("name", VALID)
def test_valid_media_pcm_identical_to_plain_ffmpeg(name, tmp_path):
    res = client().extract_wav(FIX / name, tmp_path / "o.wav", max_duration_s=60, max_out_bytes=BIG)
    got, ref = pcm(res.wav_path), reference_pcm(name)
    assert hashlib.sha256(got).hexdigest() == hashlib.sha256(ref).hexdigest()
    assert abs(res.duration_s - 3.0) < 0.1


def test_probe_reports_duration():
    info = client().probe(FIX / "tone_h264_aac.mp4")
    assert abs(info["duration_s"] - 3.0) < 0.2


@pytest.mark.parametrize("name", ["hostile_hls_http.m3u8", "hostile_concat.txt"])
def test_hostile_playlists_rejected_and_leak_nothing(name, tmp_path):
    with pytest.raises(MediaRejected) as e:
        client().extract_wav(FIX / name, tmp_path / "o.wav", max_duration_s=60, max_out_bytes=BIG)
    assert e.value.code == "unsupported_format"
    assert "root:" not in e.value.detail and not (tmp_path / "o.wav").exists()
    # rejected job must leave no output file in the outbox
    assert not list(OUTBOX.glob("*/out.wav")) or all(
        p.parent.name != e.value.args[0] for p in OUTBOX.glob("*/out.wav")
    )


@pytest.mark.parametrize("name", ["malformed_truncated.mp4", "malformed_garbage.mp4"])
def test_malformed_rejected(name, tmp_path):
    with pytest.raises(MediaRejected):
        client().extract_wav(FIX / name, tmp_path / "o.wav", max_duration_s=60, max_out_bytes=BIG)
    assert not (tmp_path / "o.wav").exists()


def test_over_duration_rejected(tmp_path):
    with pytest.raises(MediaRejected) as e:
        client().extract_wav(
            FIX / "tone_h264_aac.mp4", tmp_path / "o.wav", max_duration_s=1, max_out_bytes=BIG
        )
    assert e.value.code == "too_long"


def test_oversize_output_rejected(tmp_path):
    with pytest.raises(MediaRejected) as e:
        client().extract_wav(
            FIX / "tone_h264_aac.mp4", tmp_path / "o.wav", max_duration_s=60, max_out_bytes=10_000
        )
    assert e.value.code == "too_large"


def test_container_hardening():
    insp = json.loads(sh("docker", "inspect", CONTAINER).stdout)[0]
    hc = insp["HostConfig"]
    assert hc["NetworkMode"] == "none" and hc["ReadonlyRootfs"] is True
    assert hc["CapDrop"] == ["ALL"] and "no-new-privileges:true" in hc["SecurityOpt"]
    assert hc["PidsLimit"] == 64 and insp["Config"]["User"] == "10001:10001"
    assert hc["Memory"] == 1 << 30
    assert list(insp["NetworkSettings"]["Networks"]) == ["none"]


def test_no_network_inside_sandbox():
    code = "import socket;s=socket.socket();s.settimeout(3);s.connect(('1.1.1.1',53))"
    r = sh("docker", "exec", CONTAINER, "python3", "-c", code)
    assert r.returncode != 0 and ("unreachable" in r.stderr or "Errno" in r.stderr)


def test_rootfs_and_inbox_read_only():
    assert sh("docker", "exec", CONTAINER, "sh", "-c", "touch /x").returncode != 0
    assert sh("docker", "exec", CONTAINER, "sh", "-c", "touch /inbox/x").returncode != 0
    assert (
        sh("docker", "exec", CONTAINER, "sh", "-c", "touch /outbox/.w && rm /outbox/.w").returncode
        == 0
    )


def test_protocol_whitelist_blocks_network_protocols_independently():
    """Defence in depth: even if a playlist reached ffprobe, `-protocol_whitelist file` refuses http."""
    r = sh(
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "-v",
        f"{FIX}:/f:ro",
        "--entrypoint",
        "ffprobe",
        IMAGE,
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-f",
        "concat",
        "-safe",
        "0",
        "/f/hostile_concat.txt",
    )
    assert r.returncode != 0
    # whitelist flag is live: an http URL is refused by name, not by missing network
    r2 = sh(
        "docker",
        "run",
        "--rm",
        "--entrypoint",
        "ffprobe",
        IMAGE,
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "http://example.invalid/x.mp4",
    )
    assert "not on whitelist" in r2.stderr.lower()


def test_demuxer_list_accepted_by_dash_f():
    for d in ("mov,mp4,m4a,3gp,3g2,mj2", "matroska,webm"):
        r = sh(
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "ffmpeg",
            IMAGE,
            "-hide_banner",
            "-h",
            f"demuxer={d}",
        )
        assert f"Demuxer {d}" in r.stdout

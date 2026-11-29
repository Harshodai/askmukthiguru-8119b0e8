"""Unit tests for multi-clip editorial media rendering, range validation, and traceability."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from array import array
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from postgrest.exceptions import APIError

from app.api.editorial import EditorialRenderRequest
from services.editorial.media_render import (
    EditorialMediaStore,
    MediaRenderDenied,
    _render_sequence,
    _with_output_offsets,
    run_one_render,
)


class _StubRequest:
    def __init__(self, data=None, error: Exception | None = None) -> None:
        self._data = data
        self._error = error

    def execute(self):
        if self._error is not None:
            raise self._error
        return SimpleNamespace(data=self._data)


class _StubClient:
    def __init__(self) -> None:
        self.rpc_calls: list[tuple[str, dict]] = []
        self.rpc_responses: dict[str, object] = {}
        self.tables: dict[str, list[dict]] = {}

    def rpc(self, name: str, args: dict):
        self.rpc_calls.append((name, args))
        resp = self.rpc_responses.get(name)
        if isinstance(resp, Exception):
            return _StubRequest(error=resp)
        return _StubRequest(data=resp)

    def table(self, name: str):
        self._table = name
        self._filters: dict[str, object] = {}
        return self

    def select(self, _cols: str):
        return self

    def eq(self, col: str, val: object):
        self._filters[col] = val
        return self

    def order(self, _col: str, desc: bool = False):  # noqa: ARG002
        return self

    def limit(self, _n: int):
        return self

    def execute(self):
        rows = [
            r
            for r in self.tables.get(self._table, [])
            if all(r.get(k) == v for k, v in self._filters.items())
        ]
        return SimpleNamespace(data=rows)


def test_editorial_render_request_accepts_single_or_sequence_only() -> None:
    single = EditorialRenderRequest(script_id="s1", evidence_id="ev-1")
    assert single.evidence_id == "ev-1" and single.segments is None

    seq = EditorialRenderRequest(
        script_id="s1",
        segments=[
            {"evidence_id": "ev-1", "start_time_ms": 250, "end_time_ms": 1250},
            {"evidence_id": "ev-2"},
        ],
    )
    assert len(seq.segments or []) == 2

    with pytest.raises(ValueError, match="either evidence_id or segments"):
        EditorialRenderRequest(script_id="s1")

    with pytest.raises(ValueError, match="either evidence_id or segments"):
        EditorialRenderRequest(
            script_id="s1",
            evidence_id="ev-1",
            segments=[{"evidence_id": "ev-1"}, {"evidence_id": "ev-2"}],
        )

    with pytest.raises(ValueError, match="both start_time_ms and end_time_ms"):
        EditorialRenderRequest(
            script_id="s1",
            segments=[
                {"evidence_id": "ev-1", "start_time_ms": 100},
                {"evidence_id": "ev-2"},
            ],
        )

    with pytest.raises(ValueError, match="end_time_ms must exceed"):
        EditorialRenderRequest(
            script_id="s1",
            segments=[
                {"evidence_id": "ev-1", "start_time_ms": 1000, "end_time_ms": 1000},
                {"evidence_id": "ev-2"},
            ],
        )


def test_store_enqueue_sequence_maps_22023_to_denied_and_computes_offsets() -> None:
    client = _StubClient()
    job_id = str(uuid4())
    client.rpc_responses["enqueue_editorial_render_sequence"] = {
        "id": job_id,
        "script_id": "scr-1",
        "evidence_id": None,
        "job_kind": "sequence",
        "sequence_digest": "a" * 64,
        "segment_count": 2,
        "state": "queued",
        "attempts": 0,
        "failure_code": None,
        "segments": [
            {"position": 0, "evidence_id": "ev-1", "start_time_ms": 250, "end_time_ms": 1250},
            {"position": 1, "evidence_id": "ev-2", "start_time_ms": 500, "end_time_ms": 2000},
        ],
    }
    store = EditorialMediaStore(client)
    job = store.enqueue_sequence(
        project=str(uuid4()),
        tenant="oneness",
        corpus="default",
        script="scr-1",
        segments=[
            {"evidence_id": "ev-1", "start_time_ms": 250, "end_time_ms": 1250},
            {"evidence_id": "ev-2", "start_time_ms": 500, "end_time_ms": 2000},
        ],
        actor=str(uuid4()),
    )
    assert job["job_kind"] == "sequence"
    assert [(s["output_start_ms"], s["output_end_ms"]) for s in job["segments"]] == [
        (0, 1000),
        (1000, 2500),
    ]

    client.rpc_responses["enqueue_editorial_render_sequence"] = APIError(
        {"code": "22023", "message": "range denied"}
    )
    with pytest.raises(MediaRenderDenied):
        store.enqueue_sequence(
            project=str(uuid4()),
            tenant="oneness",
            corpus="default",
            script="scr-1",
            segments=[{"evidence_id": "ev-1"}, {"evidence_id": "ev-2"}],
            actor=str(uuid4()),
        )


def test_run_one_render_invalidates_sequence_on_digest_mismatch(tmp_path: Path) -> None:
    client = _StubClient()
    job_id = str(uuid4())
    token = str(uuid4())
    client.rpc_responses["claim_editorial_render"] = [
        {
            "id": job_id,
            "project_id": str(uuid4()),
            "tenant_id": "oneness",
            "corpus_id": "default",
            "script_id": "scr-1",
            "evidence_id": None,
            "job_kind": "sequence",
            "sequence_digest": "a" * 64,
            "segment_count": 2,
            "delivery_token": token,
            "asset_sha256": "a" * 64,
        }
    ]
    client.tables["editorial_media_job_segments"] = [
        {
            "job_id": job_id,
            "position": 0,
            "evidence_id": "ev-1",
            "start_time_ms": 0,
            "end_time_ms": 1000,
        },
        {
            "job_id": job_id,
            "position": 1,
            "evidence_id": "ev-2",
            "start_time_ms": 0,
            "end_time_ms": 1000,
        },
    ]
    client.rpc_responses["resolve_editorial_render_sequence"] = None
    client.rpc_responses["finish_editorial_render"] = False

    status = run_one_render(EditorialMediaStore(client), tmp_path)
    assert status == "invalidated"
    finish_call = [call for call in client.rpc_calls if call[0] == "finish_editorial_render"][0]
    assert finish_call[1]["p_failure"] == "source_changed"


def test_authorized_artifact_denies_withdrawn_sequence(tmp_path: Path) -> None:
    client = _StubClient()
    job_id = str(uuid4())
    client.tables["editorial_media_job_segments"] = [
        {
            "job_id": job_id,
            "position": 0,
            "evidence_id": "ev-1",
            "start_time_ms": 0,
            "end_time_ms": 1000,
        },
        {
            "job_id": job_id,
            "position": 1,
            "evidence_id": "ev-2",
            "start_time_ms": 0,
            "end_time_ms": 1000,
        },
    ]
    client.rpc_responses["resolve_editorial_render_sequence"] = None

    with pytest.raises(MediaRenderDenied):
        EditorialMediaStore(client).authorized_artifact(
            {
                "id": job_id,
                "project_id": str(uuid4()),
                "tenant_id": "oneness",
                "corpus_id": "default",
                "script_id": "scr-1",
                "job_kind": "sequence",
                "sequence_digest": "b" * 64,
                "state": "completed",
                "artifact_token": str(uuid4()),
                "artifact_sha256": "c" * 64,
            },
            tmp_path,
        )


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required"
)
@pytest.mark.parametrize(
    "clip_duration_ms",
    [503, pytest.param(37076, marks=pytest.mark.slow, id="near-duration-limit")],
)
def test_render_sequence_preserves_exact_clip_order_with_real_ffmpeg(
    tmp_path: Path, clip_duration_ms: int
) -> None:
    sources = tmp_path / "sources"
    sources.mkdir()

    def _make(name: str, color: str, freq: int) -> tuple[str, int]:
        p = sources / name
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color={color}:s=160x90:r=30",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq}:sample_rate=48000",
                "-t",
                str((clip_duration_ms + 1000) / 1000),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                str(p),
            ],
            check=True,
        )
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        final_p = p.replace(sources / f"{digest}.mp4")
        return digest, final_p.stat().st_size

    sha_blue, size_blue = _make("blue.mp4", "blue", 440)
    sha_red, size_red = _make("red.mp4", "red", 880)

    artifact = tmp_path / "artifacts" / str(uuid4()) / f"{uuid4()}.mp4"
    sequence = [
        {
            "position": idx,
            "evidence_id": f"ev-{idx}",
            "source_id": f"src-{idx % 2}",
            "teacher_id": "krishnaji" if idx % 2 else "preethaji",
            "text": "Synthetic segment.",
            "start_time_ms": 137 + idx,
            "end_time_ms": 137 + clip_duration_ms + 2 * idx,
            "asset_sha256": sha_red if idx % 2 else sha_blue,
            "byte_size": size_red if idx % 2 else size_blue,
        }
        for idx in range(16)
    ]
    offsets = _with_output_offsets(sequence)
    digest = _render_sequence({"segments": sequence}, tmp_path, artifact, str(uuid4()))
    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == digest
    probe = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-of", "json", "-show_streams", str(artifact)]
        )
    )
    expected_seconds = offsets[-1]["output_end_ms"] / 1000
    lengths = {stream["codec_type"]: float(stream["duration"]) for stream in probe["streams"]}
    assert abs(lengths["audio"] - expected_seconds) < 0.023
    assert abs(lengths["video"] - expected_seconds) <= 1 / 30 + 0.004

    def decode(*options: str) -> bytes:
        return subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", str(artifact), *options, "pipe:1"]
        )

    raw = decode(
        "-an", "-vf", "scale=1:1", "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24"
    )
    colors = [raw[i] > raw[i + 2] for i in range(0, len(raw), 3)]
    frame_times = json.loads(
        subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v",
                "-show_frames",
                "-show_entries",
                "frame=best_effort_timestamp_time",
                "-of",
                "json",
                str(artifact),
            ]
        )
    )["frames"]
    assert len(frame_times) == len(colors)
    cuts = [
        float(frame_times[index]["best_effort_timestamp_time"])
        for index, (prev, current) in enumerate(zip(colors, colors[1:]), start=1)
        if prev != current
    ]
    assert colors[0] is False and len(cuts) == 15

    pcm = array("h")
    pcm.frombytes(decode("-vn", "-ac", "1", "-ar", "48000", "-f", "s16le"))

    def measured_frequency(position: float) -> float:
        window = pcm[round((position - 0.01) * 48000) : round((position + 0.01) * 48000)]
        return sum(a < 0 <= b for a, b in zip(window, window[1:])) / 0.02

    for index, cut in enumerate(cuts, start=1):
        expected = offsets[index]["output_start_ms"] / 1000
        assert abs(cut - expected) <= 1 / 30 + 0.001, (index, cut, expected)
        before, after = (440, 880) if index % 2 else (880, 440)
        assert abs(measured_frequency(expected - 0.028) - before) <= 75, index
        assert abs(measured_frequency(expected + 0.028) - after) <= 75, index


def test_multi_clip_migration_revokes_public_roles() -> None:
    import re

    sql = (
        Path(__file__).resolve().parents[2]
        / "supabase"
        / "migrations"
        / "20261127030000_editorial_multi_clip_media.sql"
    ).read_text(encoding="utf-8")
    flat = re.sub(r"\s+", " ", sql)
    assert (
        "REVOKE ALL ON public.editorial_media_job_segments FROM PUBLIC, anon, authenticated" in flat
    )
    assert "REVOKE ALL ON FUNCTION public.resolve_editorial_render_sequence" in flat
    assert (
        "public.enqueue_editorial_render_sequence(uuid,text,text,text,jsonb,uuid) FROM PUBLIC, anon, authenticated"
        in flat
    )
    assert "GRANT EXECUTE ON FUNCTION public.resolve_editorial_render_sequence" in flat
    assert (
        "public.enqueue_editorial_render_sequence(uuid,text,text,text,jsonb,uuid) TO service_role"
        in flat
    )

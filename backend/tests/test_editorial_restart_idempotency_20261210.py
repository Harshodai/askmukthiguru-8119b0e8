"""Spec 26 cross-system gap: a crash/restart must not duplicate editorial render work.

Real: run_one_render control flow, LocalArtifactStore publish/discard, real files under tmp_path.
Fixture-backed: _FakeJobs mirrors the SQL contract in 20261127020000_editorial_media.sql
(claim = new delivery_token + lease for queued OR lease-expired jobs with attempts<3;
set_stage/finish succeed only for the current token while the lease is live). ffmpeg is stubbed.
The SQL itself is not executed here (no migration/DB touched).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from services.editorial import media_render


class _FakeJobs:
    def __init__(self) -> None:
        self.now = 0
        self.row: dict[str, Any] = {
            "id": str(uuid4()),
            "job_kind": "clip",
            "asset_sha256": "x",
            "state": "queued",
            "attempts": 0,
            "lease_until": 0,
            "delivery_token": None,
        }
        self.completed: list[str] = []  # tokens of successful finish() calls

    def claim(self) -> dict[str, Any] | None:
        r = self.row
        if r["state"] == "queued" or (
            r["state"] == "rendering" and r["lease_until"] <= self.now and r["attempts"] < 3
        ):
            r.update(
                state="rendering",
                delivery_token=str(uuid4()),
                lease_until=self.now + 300,
                attempts=r["attempts"] + 1,
            )
            return dict(r)
        return None

    def _live(self, job: dict[str, Any]) -> bool:
        r = self.row
        return (
            r["state"] == "rendering"
            and r["delivery_token"] == job["delivery_token"]
            and r["lease_until"] > self.now
        )

    def resolve(self, job: dict[str, Any], use: str) -> dict[str, Any]:
        return {"asset_sha256": "x"}

    def set_stage(self, job: dict[str, Any], stage: str) -> bool:
        return self._live(job)

    def finish(self, job: dict[str, Any], **kw: Any) -> bool:
        if not self._live(job):
            return False
        self.row.update(state="completed", delivery_token=None)
        self.completed.append(job["delivery_token"])
        return True


class _Crash(BaseException):
    """Process death: not caught by run_one_render's `except (OSError, ...)` cleanup."""


@pytest.fixture
def world(monkeypatch, tmp_path: Path):
    jobs = _FakeJobs()
    hooks: dict[str, Any] = {"mid_render": None}

    def fake_render(source, root, artifact, job_id, checkpoint):
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(b"mp4")
        checkpoint("rendering")
        if hooks["mid_render"]:
            hooks["mid_render"]()
        checkpoint("quality_check")
        return "digest"

    def fake_captions(bundle, vtt, manifest):
        vtt.write_text("WEBVTT")
        manifest.write_text("{}")
        return "capdigest"

    monkeypatch.setattr(media_render, "_render_clip", fake_render)
    monkeypatch.setattr(
        media_render, "build_caption_bundle", lambda j, s: {"caption_status": "ok", "cue_count": 1}
    )
    monkeypatch.setattr(media_render, "write_caption_artifacts", fake_captions)
    monkeypatch.setattr("app.config.settings.editorial_artifact_store", "local", raising=False)
    return jobs, hooks, tmp_path


def _files(root: Path) -> list[Path]:
    return sorted(p for p in (root / "artifacts").rglob("*") if p.is_file())


def test_crashed_worker_job_is_reclaimed_once_and_completes_once(world):
    jobs, hooks, root = world

    def die():
        raise _Crash

    hooks["mid_render"] = die
    with pytest.raises(_Crash):
        media_render.run_one_render(jobs, root)
    assert jobs.row["state"] == "rendering" and jobs.row["attempts"] == 1
    # Lease still live: a second worker must not steal a running job.
    assert media_render.run_one_render(jobs, root) == "idle"

    jobs.now += 301  # lease expires after the crash
    hooks["mid_render"] = None
    assert media_render.run_one_render(jobs, root) == "completed"
    assert media_render.run_one_render(jobs, root) == "idle"  # nothing left to re-claim
    assert jobs.row["attempts"] == 2
    assert len(jobs.completed) == 1
    # Exactly one completed artifact set (mp4+vtt+captions json) is addressable by the new token.
    # The crashed attempt's partial mp4 is a token-named orphan, never the served file.
    finished = [p for p in _files(root) if p.stem.split(".")[0] == jobs.completed[0]]
    assert sorted(p.suffix for p in finished) == [".json", ".mp4", ".vtt"]


def test_zombie_worker_finishing_after_reclaim_cannot_double_complete(world):
    jobs, hooks, root = world
    inner: dict[str, str] = {}

    def reclaimed_by_other_worker():
        # Worker A stalls (not dead); lease lapses; worker B re-claims and finishes first.
        hooks["mid_render"] = None
        jobs.now += 301
        inner["result"] = media_render.run_one_render(jobs, root)

    hooks["mid_render"] = reclaimed_by_other_worker
    result_a = media_render.run_one_render(jobs, root)

    assert inner["result"] == "completed"
    assert result_a == "invalidated"  # A's set_stage/finish fail closed on the stale token
    assert len(jobs.completed) == 1
    survivors = {p.stem.split(".")[0] for p in _files(root)}
    assert survivors == {jobs.completed[0]}  # A discarded its own files, B's remain

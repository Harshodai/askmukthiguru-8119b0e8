"""Unit tests for source-backed editorial captions and safe artifact retention."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.config import settings
from services.editorial.media_captions import (
    build_caption_bundle,
    render_srt,
    render_webvtt,
    write_caption_artifacts,
)
from services.editorial.media_render import (
    EditorialMediaStore,
    MediaRenderDenied,
    MediaRenderUnavailable,
    _caption_manifest_path,
    _caption_vtt_path,
)
from services.editorial.media_retention import (
    EditorialMediaRetentionPolicy,
    run_editorial_media_retention,
)
from tasks.editorial_media_tasks import cleanup_editorial_media_artifacts


class _StubRequest:
    def __init__(self, data=None) -> None:
        self._data = data

    def execute(self):
        return SimpleNamespace(data=self._data)


class _StubClient:
    def __init__(self) -> None:
        self.rpc_responses: dict[str, object] = {}
        self.tables: dict[str, list[dict]] = {}

    def rpc(self, name: str, args: dict):
        resp = self.rpc_responses.get(name)
        if callable(resp):
            return _StubRequest(resp(args))
        return _StubRequest(resp)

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

    def execute(self):
        rows = [
            r
            for r in self.tables.get(self._table, [])
            if all(r.get(k) == v for k, v in self._filters.items())
        ]
        return SimpleNamespace(data=rows)


def test_build_caption_bundle_single_clip_passage_level() -> None:
    job = {"id": str(uuid4()), "script_id": "scr-1", "job_kind": "single"}
    resolved = {
        "evidence_id": "ev-1",
        "source_id": "src-1",
        "teacher_id": "preethaji",
        "language": "en",
        "text": "Be still and know.",
        "start_time": 1.25,
        "end_time": 4.25,
        "source_start_time_ms": 1250,
        "source_end_time_ms": 4250,
        "caption_cues": [],
    }
    bundle = build_caption_bundle(job, resolved)
    assert bundle["caption_status"] == "complete"
    assert bundle["cue_count"] == 1
    assert bundle["segments"][0]["caption_coverage"] == "passage"
    assert bundle["cues"][0]["output_start_ms"] == 0
    assert bundle["cues"][0]["output_end_ms"] == 3000
    assert bundle["cues"][0]["text"] == "Be still and know."
    vtt = render_webvtt(bundle)
    assert vtt.startswith(
        "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\n<v preethaji>Be still and know.</v>"
    )
    assert "00:00:00,000 --> 00:00:03,000" in render_srt(bundle)


def test_build_caption_bundle_clipped_range_requires_grounded_cues_and_surfaces_gaps() -> None:
    job = {
        "id": str(uuid4()),
        "script_id": "scr-2",
        "job_kind": "sequence",
        "sequence_digest": "d" * 64,
    }
    resolved = {
        "sequence_digest": "d" * 64,
        "segments": [
            {
                "position": 0,
                "evidence_id": "ev-a",
                "source_id": "src-a",
                "teacher_id": "preethaji",
                "language": "en",
                "text": "Observe without division and inner noise settles.",
                "start_time_ms": 250,
                "end_time_ms": 1250,
                "source_start_time_ms": 200,
                "source_end_time_ms": 2200,
                "output_start_ms": 0,
                "output_end_ms": 1000,
                "caption_cues": [
                    {"start_time_ms": 250, "end_time_ms": 750, "text": "Observe without division"},
                    # Out-of-bounds cue and invented text must be rejected.
                    {"start_time_ms": 750, "end_time_ms": 1350, "text": "and inner noise settles."},
                    {"start_time_ms": 750, "end_time_ms": 1200, "text": "Invented paraphrase text"},
                ],
            },
            {
                "position": 1,
                "evidence_id": "ev-b",
                "source_id": "src-b",
                "teacher_id": "krishnaji",
                "language": "en",
                "text": "Rest as the witness and stillness deepens.",
                "start_time_ms": 500,
                "end_time_ms": 2000,
                "source_start_time_ms": 300,
                "source_end_time_ms": 2500,
                "output_start_ms": 1000,
                "output_end_ms": 2500,
                "caption_cues": [],
            },
        ],
    }
    bundle = build_caption_bundle(job, resolved)
    assert bundle["caption_status"] == "partial"
    assert bundle["cue_count"] == 1
    assert bundle["cues"][0]["output_start_ms"] == 0
    assert bundle["cues"][0]["output_end_ms"] == 500
    assert bundle["cues"][0]["text"] == "Observe without division"
    assert bundle["segments"][0]["caption_coverage"] == "partial"
    assert bundle["segments"][0]["missing_ranges"] == [
        {
            "source_start_time_ms": 750,
            "source_end_time_ms": 1250,
            "output_start_ms": 500,
            "output_end_ms": 1000,
        }
    ]
    assert bundle["segments"][1]["caption_coverage"] == "missing"
    assert bundle["segments"][1]["missing_reason"] == "clipped_range_requires_cue_timestamps"
    assert bundle["segments"][1]["missing_ranges"] == [
        {
            "source_start_time_ms": 500,
            "source_end_time_ms": 2000,
            "output_start_ms": 1000,
            "output_end_ms": 2500,
        }
    ]


def test_authorized_captions_enforces_preview_grant_and_tamper_checks(tmp_path: Path) -> None:
    job_id = str(uuid4())
    token = str(uuid4())
    mp4_path = tmp_path / "artifacts" / job_id / f"{token}.mp4"
    mp4_path.parent.mkdir(parents=True)
    mp4_bytes = b"synthetic-mp4"
    mp4_path.write_bytes(mp4_bytes)
    mp4_sha = hashlib.sha256(mp4_bytes).hexdigest()

    job = {
        "id": job_id,
        "project_id": str(uuid4()),
        "tenant_id": "oneness",
        "corpus_id": "default",
        "script_id": "scr-1",
        "evidence_id": "ev-1",
        "job_kind": "single",
        "asset_sha256": "a" * 64,
        "state": "completed",
        "artifact_token": token,
        "artifact_sha256": mp4_sha,
    }
    resolved = {
        "evidence_id": "ev-1",
        "source_id": "src-1",
        "teacher_id": "preethaji",
        "language": "en",
        "text": "Be still.",
        "start_time": 0.0,
        "end_time": 2.0,
        "asset_sha256": "a" * 64,
        "caption_cues": [],
    }
    bundle = build_caption_bundle(job, resolved)
    vtt_path = _caption_vtt_path(tmp_path, job, token)
    manifest_path = _caption_manifest_path(tmp_path, job, token)
    vtt_sha = write_caption_artifacts(bundle, vtt_path, manifest_path)
    job["caption_sha256"] = vtt_sha

    client = _StubClient()
    client.rpc_responses["resolve_editorial_render_input"] = resolved
    store = EditorialMediaStore(client)
    got_vtt, got_manifest = store.authorized_captions(job, tmp_path)
    assert got_vtt == vtt_path
    assert got_manifest["cues"][0]["text"] == "Be still."

    changed_manifest = {**got_manifest, "missing_segments": [{"text": "Unapproved text"}]}
    manifest_path.write_text(json.dumps(changed_manifest), encoding="utf-8")
    with pytest.raises(MediaRenderUnavailable):
        store.authorized_captions(job, tmp_path)
    write_caption_artifacts(bundle, vtt_path, manifest_path)

    # Tampering VTT fails verification.
    vtt_path.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nTampered\n", encoding="utf-8")
    with pytest.raises(MediaRenderUnavailable):
        store.authorized_captions(job, tmp_path)

    # Withdrawal / missing preview grant denies with MediaRenderDenied.
    client.rpc_responses["resolve_editorial_render_input"] = None
    with pytest.raises(MediaRenderDenied):
        store.authorized_captions(job, tmp_path)


def test_retention_policy_defaults_stay_disabled_and_unsigned() -> None:
    assert settings.editorial_media_retention_enabled is False
    assert settings.editorial_media_completed_ttl_hours is None
    assert settings.editorial_media_superseded_ttl_hours is None
    policy = EditorialMediaRetentionPolicy.from_settings()
    assert policy.enabled is False
    assert policy.completed_ttl_seconds is None
    assert policy.superseded_ttl_seconds is None


def test_retention_dry_run_and_apply_preserve_leases_authorized_unrelated_and_outside_root(
    tmp_path: Path,
) -> None:
    root = tmp_path / "media_root"
    outside = tmp_path / "outside_root"
    outside.mkdir(parents=True)
    outside_target = outside / "do-not-delete.mp4"
    outside_target.write_bytes(b"outside-keep")

    sources_dir = root / "sources"
    sources_dir.mkdir(parents=True)
    source_file = sources_dir / ("f" * 64 + ".mp4")
    source_file.write_bytes(b"source-keep")

    artifacts = root / "artifacts"
    artifacts.mkdir(parents=True)
    unrelated_root_file = artifacts / "unrelated.txt"
    unrelated_root_file.write_text("keep me", encoding="utf-8")

    # Job IDs
    j_active = str(uuid4())
    j_playable = str(uuid4())
    j_failed = str(uuid4())
    j_withdrawn = str(uuid4())
    j_crashed = str(uuid4())
    j_unmanaged = str(uuid4())

    t_active, t_playable, t_old_retry, t_failed, t_withdrawn = (
        str(uuid4()),
        str(uuid4()),
        str(uuid4()),
        str(uuid4()),
        str(uuid4()),
    )

    def _mk_files(jid: str, tok: str) -> list[Path]:
        jdir = artifacts / jid
        jdir.mkdir(parents=True, exist_ok=True)
        out = [
            jdir / f"{tok}.mp4",
            jdir / f"{tok}.vtt",
            jdir / f"{tok}.captions.json",
        ]
        for p in out:
            p.write_bytes(b"data")
        return out

    active_files = _mk_files(j_active, t_active)
    active_staging = artifacts / j_active / "render-active"
    active_staging.mkdir()
    (active_staging / "clip.mp4").write_bytes(b"partial")

    playable_files = _mk_files(j_playable, t_playable)
    old_retry_files = _mk_files(j_playable, t_old_retry)
    # Age the orphan retry file past staging grace.
    old_mtime = (datetime.now(UTC) - timedelta(hours=2)).timestamp()
    for p in old_retry_files:
        os.utime(p, (old_mtime, old_mtime))

    failed_files = _mk_files(j_failed, t_failed)
    failed_staging = artifacts / j_failed / "render-hasended"
    failed_staging.mkdir()
    (failed_staging / "clip.mp4").write_bytes(b"stale")
    os.utime(failed_staging, (old_mtime, old_mtime))
    unrelated_staging = artifacts / j_failed / "render-owner-notes"
    unrelated_staging.mkdir()
    (unrelated_staging / "notes.txt").write_text("keep", encoding="utf-8")

    withdrawn_files = _mk_files(j_withdrawn, t_withdrawn)

    crashed_dir = artifacts / j_crashed
    crashed_dir.mkdir()
    crashed_token = str(uuid4())
    crashed_staging = crashed_dir / f"render-{crashed_token}-crashed"
    crashed_staging.mkdir()
    (crashed_staging / "source.mp4").write_bytes(b"staged")
    os.utime(crashed_staging, (old_mtime, old_mtime))

    # Symlink inside artifacts pointing outside root must never be followed/removed.
    symlink_path = artifacts / f"{j_failed}" / "escape-link"
    symlink_path.symlink_to(outside_target)

    unmanaged_file = artifacts / j_unmanaged / f"{uuid4()}.mp4"
    unmanaged_file.parent.mkdir()
    unmanaged_file.write_bytes(b"unmanaged")

    states = {
        j_active: {
            "id": j_active,
            "state": "rendering",
            "lease_active": True,
            "delivery_token": t_active,
            "artifact_token": None,
            "withdrawn": False,
            "superseded": False,
            "preview_authorized": False,
        },
        j_playable: {
            "id": j_playable,
            "state": "completed",
            "lease_active": False,
            "delivery_token": None,
            "artifact_token": t_playable,
            "withdrawn": False,
            "superseded": False,
            "preview_authorized": True,
        },
        j_failed: {
            "id": j_failed,
            "state": "failed",
            "lease_active": False,
            "delivery_token": None,
            "artifact_token": None,
            "withdrawn": False,
            "superseded": False,
            "preview_authorized": False,
        },
        j_withdrawn: {
            "id": j_withdrawn,
            "state": "completed",
            "lease_active": False,
            "delivery_token": None,
            "artifact_token": t_withdrawn,
            "withdrawn": True,
            "superseded": False,
            "preview_authorized": False,
        },
        j_crashed: {
            "id": j_crashed,
            "state": "queued",
            "lease_active": False,
            "delivery_token": None,
            "artifact_token": None,
            "withdrawn": False,
            "superseded": False,
            "preview_authorized": False,
        },
    }

    client = _StubClient()
    client.rpc_responses["editorial_media_job_retention_state"] = lambda args: [
        states[jid] for jid in args["p_job_ids"] if jid in states
    ]
    store = EditorialMediaStore(client)

    # 1. Dry run leaves all files on disk while reporting exact decisions.
    dry_report = run_editorial_media_retention(
        store,
        root,
        policy=EditorialMediaRetentionPolicy(enabled=True, staging_orphan_grace_seconds=60),
        dry_run=True,
    )
    assert dry_report["counts"]["deleted"] == 0
    assert (
        dry_report["counts"]["eligible"] == 11
    )  # 3 old_retry + 3 failed + 1 failed_staging + 3 withdrawn + 1 crashed_staging
    assert all(p.exists() for p in [*failed_files, *withdrawn_files, *old_retry_files])
    assert crashed_staging.exists()

    # 2. Live apply with disabled policy refuses deletion.
    disabled_report = run_editorial_media_retention(
        store,
        root,
        policy=EditorialMediaRetentionPolicy(enabled=False, staging_orphan_grace_seconds=60),
        dry_run=False,
    )
    assert disabled_report["status"] == "disabled"
    assert disabled_report["counts"]["deleted"] == 0
    assert all(p.exists() for p in failed_files)

    # The recheck must protect the current token even without a live lease.
    call_count = {"n": 0}

    def _racy_states(args: dict) -> list[dict]:
        call_count["n"] += 1
        out = []
        for jid in args["p_job_ids"]:
            if jid not in states:
                continue
            row = dict(states[jid])
            if call_count["n"] >= 2 and jid == j_crashed:
                row.update(state="rendering", delivery_token=crashed_token)
            out.append(row)
        return out

    client.rpc_responses["editorial_media_job_retention_state"] = _racy_states
    race_report = run_editorial_media_retention(
        store,
        root,
        policy=EditorialMediaRetentionPolicy(enabled=True, staging_orphan_grace_seconds=60),
        dry_run=False,
    )
    assert crashed_staging.exists()
    assert any(
        d["job_id"] == j_crashed and d["reason"] == "active_delivery_token_on_recheck"
        for d in race_report["decisions"]
    )

    # Restore static state and run live cleanup.
    client.rpc_responses["editorial_media_job_retention_state"] = lambda args: [
        states[jid] for jid in args["p_job_ids"] if jid in states
    ]
    live_report = run_editorial_media_retention(
        store,
        root,
        policy=EditorialMediaRetentionPolicy(enabled=True, staging_orphan_grace_seconds=60),
        dry_run=False,
    )
    assert live_report["status"] == "ok"
    assert live_report["counts"]["deleted"] == 1
    assert not crashed_staging.exists()
    assert not any(p.exists() for p in [*failed_files, *withdrawn_files, *old_retry_files])
    assert not failed_staging.exists()
    assert unrelated_staging.is_dir()

    # Protected items remain completely intact.
    assert all(p.exists() for p in [*active_files, *playable_files])
    assert active_staging.exists()
    assert source_file.exists()
    assert unrelated_root_file.exists()
    assert unmanaged_file.exists()
    assert outside_target.exists()
    assert symlink_path.is_symlink()

    # Repeat execution is safe and deletes nothing more.
    repeat_report = run_editorial_media_retention(
        store,
        root,
        policy=EditorialMediaRetentionPolicy(enabled=True, staging_orphan_grace_seconds=60),
        dry_run=False,
    )
    assert repeat_report["counts"]["deleted"] == 0


def test_cleanup_editorial_media_task_disabled_without_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "editorial_media_root", "")
    res = cleanup_editorial_media_artifacts(dry_run=True)
    assert res["status"] == "disabled"


def test_captions_retention_migration_revokes_public_roles() -> None:
    import re

    sql = (
        Path(__file__).resolve().parents[2]
        / "supabase"
        / "migrations"
        / "20261127040000_editorial_media_captions_retention.sql"
    ).read_text(encoding="utf-8")
    flat = re.sub(r"\s+", " ", sql)
    assert "REVOKE ALL ON FUNCTION public.resolve_editorial_caption_cues" in flat
    assert (
        "public.editorial_media_job_retention_state(uuid[]) FROM PUBLIC, anon, authenticated"
        in flat
    )
    assert "public.editorial_media_job_retention_state(uuid[]) TO service_role" in flat

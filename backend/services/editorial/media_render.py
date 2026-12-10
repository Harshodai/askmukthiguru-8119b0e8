"""Durable editorial rendering from canonical, locally licensed media assets."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Any
from uuid import UUID

from postgrest.exceptions import APIError

from app.workflow_telemetry import record_event, workflow_span
from services.editorial.artifact_store import (
    ArtifactStoreError,
    LocalArtifactStore,
    artifact_store_problem,
    get_artifact_store,
    release_fetched,
)
from services.editorial.media_captions import (
    build_caption_bundle,
    verify_caption_manifest,
    write_caption_artifacts,
)
from services.video_composition import (
    CompositionManifest,
    MediaSegment,
    build_ffmpeg_concat_args,
    effective_overlap_ms,
    expected_output_ms,
    output_starts_ms,
)

logger = logging.getLogger(__name__)
_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_PUBLIC_JOB_FIELDS = (
    "id",
    "script_id",
    "evidence_id",
    "job_kind",
    "sequence_digest",
    "segment_count",
    "state",
    "attempts",
    "failure_code",
    "caption_status",
    "caption_cue_count",
    "stage",
)


class MediaRenderUnavailable(RuntimeError):
    """The render store or configured local storage is unavailable."""


class MediaRenderDenied(ValueError):
    """The project, evidence or use grant does not authorize this operation."""


def editorial_media_root() -> Path:
    from app.config import settings

    configured = (settings.editorial_media_root or "").strip()
    root = Path(configured)
    if not configured or not root.is_absolute() or not root.is_dir():
        raise MediaRenderUnavailable("Editorial media storage is unavailable.")
    return root


def editorial_serving_root() -> Path:
    """Root the API passes to the store. Local needs the real media dir; with the s3 store the
    API holds no media (artifacts are fetched by key), so only the bucket must be configured."""
    from app.config import settings

    if settings.editorial_artifact_store == "s3":
        if artifact_store_problem(settings):
            raise MediaRenderUnavailable("Editorial media storage is unavailable.")
        return Path(tempfile.gettempdir())  # never read: S3 fetch ignores root
    return editorial_media_root()


def _fetch(root: Path, path: Path) -> Path:
    """Local: the path itself. S3: a verified-by-caller temp download of the same relative key."""
    try:
        return get_artifact_store().fetch(root, path.relative_to(root).as_posix())
    except ArtifactStoreError as exc:
        raise MediaRenderUnavailable("The stored video could not be verified.") from exc


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _artifact_path(root: Path, job: dict[str, Any], token: str) -> Path:
    return root / "artifacts" / str(UUID(job["id"])) / f"{UUID(token)}.mp4"


def _caption_vtt_path(root: Path, job: dict[str, Any], token: str) -> Path:
    return root / "artifacts" / str(UUID(job["id"])) / f"{UUID(token)}.vtt"


def _caption_manifest_path(root: Path, job: dict[str, Any], token: str) -> Path:
    return root / "artifacts" / str(UUID(job["id"])) / f"{UUID(token)}.captions.json"


def _with_output_offsets(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cursor = 0
    enriched: list[dict[str, Any]] = []
    for seg in segments:
        start_ms = int(seg["start_time_ms"])
        end_ms = int(seg["end_time_ms"])
        dur_ms = end_ms - start_ms
        enriched.append(
            {
                "position": seg["position"],
                "evidence_id": seg["evidence_id"],
                "start_time_ms": start_ms,
                "end_time_ms": end_ms,
                "duration_ms": dur_ms,
                "output_start_ms": cursor,
                "output_end_ms": cursor + dur_ms,
            }
        )
        cursor += dur_ms
    return enriched


def _transition_arg() -> dict[str, str]:
    from app.config import settings

    return {"p_transition": "xfade"} if settings.editorial_media_crossfade_enabled else {}


def _crossfade_preview(segs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    from app.config import settings

    durs = [s["duration_ms"] for s in segs]
    ov = effective_overlap_ms(durs, settings.editorial_media_crossfade_ms)
    starts = output_starts_ms(durs, ov)
    shifted = [
        {**s, "output_start_ms": o, "output_end_ms": o + d} for s, o, d in zip(segs, starts, durs)
    ]
    return shifted, expected_output_ms(durs, ov)


def _public_job(
    job: dict[str, Any], segments: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    out = {field: job.get(field) for field in _PUBLIC_JOB_FIELDS}
    if segments is not None:
        out["segments"] = _with_output_offsets(segments)
    elif job.get("segments") is not None:
        out["segments"] = _with_output_offsets(list(job["segments"]))
    else:
        out["segments"] = []
    # Only a job that carries transition == "xfade" (set by the new enqueue RPC) is shifted;
    # plain `.get` so rows from a DB without the column behave exactly as before.
    if job.get("transition") == "xfade" and out["segments"]:
        out["segments"], out["total_duration_ms"] = _crossfade_preview(out["segments"])
    return out


class EditorialMediaStore:
    def __init__(self, client: Any) -> None:
        if client is None:
            raise MediaRenderUnavailable("Editorial media database is unavailable.")
        self._client = client

    @staticmethod
    def _execute(request: Any) -> Any:
        try:
            return request.execute().data
        except APIError as exc:
            if exc.code == "22023":
                raise MediaRenderDenied(
                    "Current script, exact quote, or media grant unavailable."
                ) from exc
            raise MediaRenderUnavailable("Editorial media database request failed.") from exc
        except Exception as exc:
            raise MediaRenderUnavailable("Editorial media database is unavailable.") from exc

    def enqueue(
        self, *, project: str, tenant: str, corpus: str, evidence: str, script: str, actor: str
    ) -> dict[str, Any]:
        result = self._execute(
            self._client.rpc(
                "enqueue_editorial_render",
                {
                    "p_project": project,
                    "p_tenant": tenant,
                    "p_corpus": corpus,
                    "p_script": script,
                    "p_evidence": evidence,
                    "p_actor": actor,
                },
            )
        )
        if isinstance(result, list) and len(result) == 1:
            result = result[0]
        return _public_job(result)

    def enqueue_sequence(
        self,
        *,
        project: str,
        tenant: str,
        corpus: str,
        script: str,
        segments: list[dict[str, Any]],
        actor: str,
    ) -> dict[str, Any]:
        result = self._execute(
            self._client.rpc(
                "enqueue_editorial_render_sequence",
                {
                    "p_project": project,
                    "p_tenant": tenant,
                    "p_corpus": corpus,
                    "p_script": script,
                    "p_segments": segments,
                    "p_actor": actor,
                    # Only sent when crossfade is on, so the flag-off payload is unchanged.
                    **_transition_arg(),
                },
            )
        )
        if isinstance(result, list) and len(result) == 1:
            result = result[0]
        return _public_job(result)

    def _job_segments(self, job_id: str) -> list[dict[str, Any]]:
        rows = self._execute(
            self._client.table("editorial_media_job_segments")
            .select("position,evidence_id,start_time_ms,end_time_ms")
            .eq("job_id", job_id)
            .order("position")
        )
        return list(rows or [])

    def list_jobs(self, project: str, tenant: str) -> list[dict[str, Any]]:
        rows = self._execute(
            self._client.table("editorial_media_jobs")
            .select(",".join(_PUBLIC_JOB_FIELDS))
            .eq("project_id", project)
            .eq("tenant_id", tenant)
            .order("created_at", desc=True)
            .limit(50)
        )
        jobs: list[dict[str, Any]] = []
        for row in rows:
            segs = self._job_segments(row["id"]) if row.get("job_kind") == "sequence" else []
            jobs.append(_public_job(row, segs))
        return jobs

    def get_job(self, project: str, tenant: str, job_id: str) -> dict[str, Any] | None:
        rows = self._execute(
            self._client.table("editorial_media_jobs")
            .select("*")
            .eq("project_id", project)
            .eq("tenant_id", tenant)
            .eq("id", job_id)
            .limit(1)
        )
        if not rows:
            return None
        job = rows[0]
        if job.get("job_kind") == "sequence":
            job = {**job, "segments": self._job_segments(job["id"])}
        return job

    def resolve(self, job: dict[str, Any], use: str) -> dict[str, Any] | None:
        if job.get("job_kind") == "sequence":
            segs = self._job_segments(job["id"])
            if len(segs) < 2:
                return None
            payload = [
                {
                    "evidence_id": seg["evidence_id"],
                    "start_time_ms": seg["start_time_ms"],
                    "end_time_ms": seg["end_time_ms"],
                }
                for seg in segs
            ]
            return self._execute(
                self._client.rpc(
                    "resolve_editorial_render_sequence",
                    {
                        "p_project": job["project_id"],
                        "p_tenant": job["tenant_id"],
                        "p_corpus": job["corpus_id"],
                        "p_script": job["script_id"],
                        "p_segments": payload,
                        "p_use": use,
                    },
                )
            )
        return self._execute(
            self._client.rpc(
                "resolve_editorial_render_input",
                {
                    "p_project": job["project_id"],
                    "p_tenant": job["tenant_id"],
                    "p_corpus": job["corpus_id"],
                    "p_script": job["script_id"],
                    "p_evidence": job["evidence_id"],
                    "p_use": use,
                },
            )
        )

    def cancel(self, *, project: str, tenant: str, job: str, actor: str) -> bool:
        """Cancel a queued/rendering job (spec 12.3). The SQL clears the lease so a running
        worker's next stage probe and its finish() both fail closed."""
        return (
            self._execute(
                self._client.rpc(
                    "cancel_editorial_render",
                    {"p_project": project, "p_tenant": tenant, "p_job": job, "p_actor": actor},
                )
            )
            is True
        )

    def set_stage(self, job: dict[str, Any], stage: str) -> bool:
        """Record the lifecycle stage; False means the lease is gone (cancelled/reclaimed)."""
        return (
            self._execute(
                self._client.rpc(
                    "set_editorial_render_stage",
                    {"p_job": job["id"], "p_token": job["delivery_token"], "p_stage": stage},
                )
            )
            is True
        )

    def claim(self) -> dict[str, Any] | None:
        rows = self._execute(self._client.rpc("claim_editorial_render", {}))
        return rows[0] if rows else None

    def finish(
        self,
        job: dict[str, Any],
        *,
        digest: str | None = None,
        failure: str | None = None,
        caption_digest: str | None = None,
        caption_status: str | None = None,
        caption_cue_count: int | None = None,
    ) -> bool:
        params: dict[str, Any] = {
            "p_job": job["id"],
            "p_token": job["delivery_token"],
            "p_artifact_sha": digest,
            "p_failure": failure,
        }
        if caption_digest is not None:
            params["p_caption_sha"] = caption_digest
        if caption_status is not None:
            params["p_caption_status"] = caption_status
        if caption_cue_count is not None:
            params["p_caption_cue_count"] = caption_cue_count
        return self._execute(self._client.rpc("finish_editorial_render", params)) is True

    def _authorize_preview(
        self, job: dict[str, Any], root: Path, *, verify_video: bool = True
    ) -> tuple[dict[str, Any], Path | None]:
        # Span + counter at the single authorization choke point so every download path
        # (video and captions) is traced. Only a policy denial is counted "denied"; a store or
        # integrity failure (MediaRenderUnavailable) stays an error on the span, so denial
        # rates are not inflated by outages. Job/user ids are deliberately not span attributes.
        with workflow_span("editorial_render.authorize_preview"):
            try:
                return self._authorize_preview_checked(job, root, verify_video)
            except MediaRenderDenied:
                record_event("editorial_render", "denied")
                raise

    def _authorize_preview_checked(
        self, job: dict[str, Any], root: Path, verify_video: bool = True
    ) -> tuple[dict[str, Any], Path | None]:
        source = self.authorize_preview_policy(job)
        if not verify_video:
            return source, None
        path = _fetch(root, _artifact_path(root, job, job["artifact_token"]))
        try:
            available = _sha256(path) == job["artifact_sha256"]
        except OSError:
            available = False
        if not available:
            release_fetched(path)
            raise MediaRenderUnavailable("The stored video could not be verified.")
        return source, path

    def authorize_preview_policy(self, job: dict[str, Any]) -> dict[str, Any]:
        """Recheck the current grant and revision without reading media bytes."""
        if job["state"] != "completed":
            raise MediaRenderDenied("The render is not complete.")
        source = self.resolve(job, "preview")
        if job.get("job_kind") == "sequence":
            digest = job.get("sequence_digest")
            valid = bool(digest and source and source.get("sequence_digest") == digest)
        else:
            digest = job.get("asset_sha256")
            valid = bool(digest and source and source.get("asset_sha256") == digest)
        if not valid or source is None:
            raise MediaRenderDenied(
                "The current project revision or media preview grant is unavailable."
            )
        return source

    def authorized_artifact(self, job: dict[str, Any], root: Path) -> Path:
        # Own span so artifact delivery is distinguishable from caption delivery in traces.
        with workflow_span("editorial_render.authorized_artifact"):
            _, path = self._authorize_preview(job, root)
        assert path is not None  # verify_video defaults to True
        return path

    def authorized_captions(self, job: dict[str, Any], root: Path) -> tuple[Path, dict[str, Any]]:
        # Captions are verified on their own sha below; the video is not needed. Under s3 skip
        # its download entirely (a multi-MB fetch per caption request); local keeps the
        # existing on-disk video check unchanged.
        source, video = self._authorize_preview(
            job, root, verify_video=isinstance(get_artifact_store(), LocalArtifactStore)
        )
        if video is not None:
            release_fetched(video)
        token = job["artifact_token"]
        vtt_path = _fetch(root, _caption_vtt_path(root, job, token))
        manifest_path: Path | None = None
        try:
            manifest_path = _fetch(root, _caption_manifest_path(root, job, token))
            vtt_sha = _sha256(vtt_path)
            if job.get("caption_sha256") and vtt_sha != job["caption_sha256"]:
                raise MediaRenderUnavailable("The stored captions could not be verified.")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or not verify_caption_manifest(manifest, job, source):
                raise MediaRenderUnavailable("The stored captions could not be verified.")
            if manifest.get("vtt_sha256") != vtt_sha:
                raise MediaRenderUnavailable("The stored captions could not be verified.")
        except (OSError, ValueError, MediaRenderUnavailable) as exc:
            release_fetched(vtt_path)
            if isinstance(exc, MediaRenderUnavailable):
                raise
            raise MediaRenderUnavailable("The stored captions could not be verified.") from exc
        finally:
            if manifest_path is not None:
                release_fetched(manifest_path)
        return vtt_path, manifest

    def retention_states(self, job_ids: list[str]) -> dict[str, dict[str, Any]]:
        results: dict[str, dict[str, Any]] = {}
        for offset in range(0, len(job_ids), 500):
            batch = job_ids[offset : offset + 500]
            rows = self._execute(
                self._client.rpc("editorial_media_job_retention_state", {"p_job_ids": batch})
            )
            for row in rows or []:
                if isinstance(row, dict) and row.get("id"):
                    results[str(row["id"])] = row
        return results


def _validate_render(path: Path, seconds: float, *, sequence: bool) -> None:
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-of",
            "json",
            "-show_streams",
            "-show_format",
            str(path),
        ],
        capture_output=True,
        check=True,
        timeout=10,
    )
    metadata = json.loads(probe.stdout)
    streams = {stream["codec_type"]: stream for stream in metadata["streams"]}
    if (
        streams.get("video", {}).get("codec_name") != "h264"
        or streams.get("audio", {}).get("codec_name") != "aac"
    ):
        raise ValueError("Rendered audio and video streams were not verified")
    for stream_type in ("video", "audio"):
        stream_dur = float(streams[stream_type]["duration"])
        if not math.isfinite(stream_dur) or stream_dur <= 0:
            raise ValueError(f"Rendered {stream_type} stream has invalid duration")
        # A fractional video frame and AAC packet can straddle the last edit.
        if sequence and abs(stream_dur - seconds) > 0.065:
            raise ValueError(f"Rendered {stream_type} stream does not match the edit timeline")
    actual = float(metadata["format"]["duration"])
    if not math.isfinite(actual) or abs(actual - seconds) > 0.15:
        raise ValueError("Rendered duration was not verified")


def _snapshot_verified_source(
    sha: str,
    byte_size: int,
    media_root: Path,
    build: Path,
    cache: dict[str, Path],
    *,
    deadline: float,
) -> Path:
    if sha in cache:
        if cache[sha].stat().st_size != byte_size:
            raise ValueError("Registered source size changed")
        return cache[sha]
    if not _SHA256.fullmatch(sha):
        raise ValueError("Invalid registered source digest")
    # local: the path under media_root/sources, in place. s3: a temp download of the same key
    # (an ArtifactStoreError is an OSError, so run_one_render fails the job, not the worker).
    source_path = get_artifact_store().fetch(media_root, f"sources/{sha}.mp4")
    snapshot = build / f"source-{sha}.mp4"
    digest = hashlib.sha256()
    copied = 0
    try:
        if source_path.is_symlink() or source_path.stat().st_size != byte_size:
            raise ValueError("Registered source size changed")
        # FFmpeg reads a private verified copy, even if a source is replaced during the render.
        with source_path.open("rb") as source, snapshot.open("xb") as target:
            while chunk := source.read(1024 * 1024):
                copied += len(chunk)
                if copied > byte_size or monotonic() >= deadline:
                    raise ValueError("Registered source exceeded the staging budget")
                target.write(chunk)
                digest.update(chunk)
    finally:
        release_fetched(source_path)  # s3 temp download only; never touches a local source
    if copied != byte_size or digest.hexdigest() != sha:
        raise ValueError("Registered source checksum changed")
    cache[sha] = snapshot
    return snapshot


class RenderCancelled(RuntimeError):
    """The job lease vanished (cancelled or re-claimed) mid-render."""


def _no_checkpoint(_stage: str) -> None:
    return None


def _render_segments(
    segments: list[MediaSegment],
    build: Path,
    artifact: Path,
    job_id: str,
    title: str,
    checkpoint: Callable[[str], None] = _no_checkpoint,
) -> str:
    from app.config import settings

    overlap_ms = effective_overlap_ms(
        [seg.duration_ms for seg in segments],
        settings.editorial_media_crossfade_ms if settings.editorial_media_crossfade_enabled else 0,
    )
    manifest = CompositionManifest(
        composition_id=job_id,
        query="",
        title=title,
        segments=segments,
        modality="stitched_mp4",
        video_resolution=(1280, 720),
        transition_overlap_ms=overlap_ms,
    )
    output = build / "clip.mp4"
    cmd = build_ffmpeg_concat_args(manifest, str(output))
    cmd[1:1] = [
        "-nostdin",
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-filter_complex_threads",
        "1",
    ]
    cmd[-1:-1] = ["-threads", "2", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    checkpoint("rendering")
    subprocess.run(cmd, check=True, capture_output=True, timeout=175)
    checkpoint("quality_check")
    expected_seconds = (
        expected_output_ms([seg.duration_ms for seg in segments], overlap_ms) / 1000.0
    )
    _validate_render(output, expected_seconds, sequence=len(segments) > 1)
    with output.open("rb") as handle:
        os.fsync(handle.fileno())
    digest = _sha256(output)
    output.replace(artifact)
    dir_fd = os.open(artifact.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return digest


def _render_clip(
    source: dict[str, Any],
    media_root: Path,
    artifact: Path,
    job_id: str,
    checkpoint: Callable[[str], None] = _no_checkpoint,
) -> str:
    artifact.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f"render-{artifact.stem}-", dir=artifact.parent) as build_dir:
        build = Path(build_dir)
        checkpoint("materializing")
        snapshot = _snapshot_verified_source(
            source["asset_sha256"],
            int(source["byte_size"]),
            media_root,
            build,
            {},
            deadline=monotonic() + 35,
        )
        start_ms = round(float(source["start_time"]) * 1000)
        end_ms = round(float(source["end_time"]) * 1000)
        segment = MediaSegment(
            clip_id=source["evidence_id"],
            video_id=source["source_id"],
            source_url=str(snapshot),
            start_ms=start_ms,
            end_ms=end_ms,
            speaker=source["teacher_id"],
            verbatim_text=source["text"],
            speaker_verified=True,
            rights_cleared=True,
            guru_id=source["teacher_id"],
        )
        return _render_segments([segment], build, artifact, job_id, "Editorial clip", checkpoint)


def _render_sequence(
    sequence: dict[str, Any],
    media_root: Path,
    artifact: Path,
    job_id: str,
    checkpoint: Callable[[str], None] = _no_checkpoint,
) -> str:
    raw_segments = sequence.get("segments") or []
    if not 2 <= len(raw_segments) <= 16:
        raise ValueError("Multi-clip sequence requires two to sixteen segments")
    asset_sizes = {item["asset_sha256"]: int(item["byte_size"]) for item in raw_segments}
    if sum(asset_sizes.values()) > 1024**3:
        raise ValueError("Sequence assets exceeded the staging byte limit")
    deadline = monotonic() + 35
    artifact.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=f"render-{artifact.stem}-", dir=artifact.parent) as build_dir:
        build = Path(build_dir)
        cache: dict[str, Path] = {}
        segments: list[MediaSegment] = []
        for idx, item in enumerate(raw_segments):
            checkpoint("materializing")  # cancel is honoured between segment stagings
            snapshot = _snapshot_verified_source(
                item["asset_sha256"],
                int(item["byte_size"]),
                media_root,
                build,
                cache,
                deadline=deadline,
            )
            segments.append(
                MediaSegment(
                    clip_id=f"{item['evidence_id']}#{idx}",
                    video_id=item["source_id"],
                    source_url=str(snapshot),
                    start_ms=int(item["start_time_ms"]),
                    end_ms=int(item["end_time_ms"]),
                    speaker=item["teacher_id"],
                    verbatim_text=item["text"],
                    speaker_verified=True,
                    rights_cleared=True,
                    guru_id=item["teacher_id"],
                )
            )
        return _render_segments(segments, build, artifact, job_id, "Editorial sequence", checkpoint)


def run_one_render(store: EditorialMediaStore, root: Path) -> str:
    # Each step gets its own span so a slow or stuck render shows which step it was in.
    with workflow_span("editorial_render.claim"):
        job = store.claim()
    if job is None:
        return "idle"
    source = store.resolve(job, "render")
    is_sequence = job.get("job_kind") == "sequence"
    if is_sequence:
        valid = bool(source and source.get("sequence_digest") == job.get("sequence_digest"))
    else:
        valid = bool(source and source.get("asset_sha256") == job.get("asset_sha256"))
    if not valid:
        store.finish(job, failure="source_changed")
        return "invalidated"
    # The delivery token names the staging files; the token itself is never a span attribute.
    with workflow_span("editorial_render.delivery_token"):
        artifact = _artifact_path(root, job, job["delivery_token"])
        vtt_path = _caption_vtt_path(root, job, job["delivery_token"])
        manifest_path = _caption_manifest_path(root, job, job["delivery_token"])

    keys = [p.relative_to(root).as_posix() for p in (artifact, vtt_path, manifest_path)]
    artifacts = get_artifact_store()

    def checkpoint(stage: str) -> None:
        # False = lease cleared by cancel (or re-claimed): stop before spending more work.
        if not store.set_stage(job, stage):
            raise RenderCancelled(stage)

    try:
        with workflow_span("editorial_render.render", kind="sequence" if is_sequence else "clip"):
            digest = (
                _render_sequence(source, root, artifact, job["id"], checkpoint)
                if is_sequence
                else _render_clip(source, root, artifact, job["id"], checkpoint)
            )
        with workflow_span("editorial_render.caption"):
            caption_bundle = build_caption_bundle(job, source)
            caption_digest = write_caption_artifacts(caption_bundle, vtt_path, manifest_path)
        # local: no-op. s3: upload all three files, then drop the staging copies; an upload
        # failure is an ArtifactStoreError (OSError) so the branch below fails the job.
        # (No own span: the published span list is pinned by test_editorial_render_observability.)
        artifacts.publish(root, keys)
    except RenderCancelled:
        # Reported as "invalidated" (the existing bounded telemetry outcome); the SQL state
        # is 'cancelled' and the history table records the real transition.
        artifacts.discard(root, keys)
        return "invalidated"
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        logger.warning("Editorial render %s failed: %s", job["id"], type(exc).__name__)
        artifacts.discard(root, keys)
        store.finish(job, failure="artifact_validation_failed")
        return "retry_or_failed"

    # A timeout from PostgREST may occur after the database committed. Keep the
    # file on unknown results so a successfully committed job remains readable.
    with workflow_span("editorial_render.finish"):
        finished = store.finish(
            job,
            digest=digest,
            caption_digest=caption_digest,
            caption_status=caption_bundle["caption_status"],
            caption_cue_count=caption_bundle["cue_count"],
        )
    if finished:
        return "completed"
    artifacts.discard(root, keys)
    return "invalidated"

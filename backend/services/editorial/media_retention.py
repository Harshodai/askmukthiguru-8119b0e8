"""Policy-driven retention inspection and cleanup for disposable editorial media artifacts."""

from __future__ import annotations

import logging
import os
import re
import shutil
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

logger = logging.getLogger(__name__)

_TOKEN_PATTERN = r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
_ARTIFACT_FILE_RE = re.compile(rf"^{_TOKEN_PATTERN}\.(mp4|vtt|captions\.json)$", re.IGNORECASE)
_STAGING_DIR_RE = re.compile(rf"^render-{_TOKEN_PATTERN}-.+$", re.IGNORECASE)
_LEGACY_STAGING_DIR_RE = re.compile(r"^render-[a-z0-9_]{8}$")


@dataclass(frozen=True)
class EditorialMediaRetentionPolicy:
    """Retention rules for disposable rendered files under EDITORIAL_MEDIA_ROOT/artifacts.

    Retention defaults to disabled (`enabled=False`) and completed/superseded TTLs remain
    unsigned (`None`) until explicitly approved by the owner.
    """

    enabled: bool = False
    completed_ttl_seconds: int | None = None
    superseded_ttl_seconds: int | None = None
    failed_grace_seconds: int = 0
    invalidated_grace_seconds: int = 0
    withdrawn_grace_seconds: int = 0
    staging_orphan_grace_seconds: int = 900

    @classmethod
    def from_settings(cls) -> EditorialMediaRetentionPolicy:
        from app.config import settings

        completed_hours = getattr(settings, "editorial_media_completed_ttl_hours", None)
        superseded_hours = getattr(settings, "editorial_media_superseded_ttl_hours", None)
        return cls(
            enabled=bool(getattr(settings, "editorial_media_retention_enabled", False)),
            completed_ttl_seconds=(
                int(completed_hours) * 3600 if completed_hours is not None else None
            ),
            superseded_ttl_seconds=(
                int(superseded_hours) * 3600 if superseded_hours is not None else None
            ),
            failed_grace_seconds=int(getattr(settings, "editorial_media_failed_grace_seconds", 0)),
            invalidated_grace_seconds=int(
                getattr(settings, "editorial_media_invalidated_grace_seconds", 0)
            ),
            withdrawn_grace_seconds=int(
                getattr(settings, "editorial_media_withdrawn_grace_seconds", 0)
            ),
            staging_orphan_grace_seconds=int(
                getattr(settings, "editorial_media_staging_orphan_grace_seconds", 900)
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _canonical_uuid(name: str) -> str | None:
    try:
        parsed = UUID(name)
    except ValueError:
        return None
    return str(parsed) if str(parsed) == name.lower() else None


def _entry_size(path: Path) -> int:
    if path.is_symlink():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except FileNotFoundError:
            return 0
    if path.is_dir():
        total = 0
        for root, _, files in os.walk(path, followlinks=False):
            for fname in files:
                fpath = Path(root) / fname
                if not fpath.is_symlink():
                    try:
                        total += fpath.stat().st_size
                    except OSError:
                        pass
        return total
    return 0


def _entry_age_seconds(path: Path, now_ts: float) -> float:
    st = path.lstat()
    return max(0.0, now_ts - st.st_mtime)


def _classify_artifact_file(
    *,
    token: str,
    age_s: float,
    job_state: dict[str, Any],
    policy: EditorialMediaRetentionPolicy,
) -> tuple[bool, str]:
    state = str(job_state.get("state") or "")
    if job_state.get("lease_active"):
        return False, "active_lease"

    if state in ("queued", "rendering"):
        delivery_token = str(job_state.get("delivery_token") or "").lower()
        if delivery_token and token == delivery_token:
            return False, "active_delivery_token"
        if age_s >= policy.staging_orphan_grace_seconds:
            return True, "orphan_retry_artifact"
        return False, "retry_artifact_within_grace"

    if state in ("failed", "cancelled"):  # cancelled staging files age out like failed ones
        if age_s >= policy.failed_grace_seconds:
            return True, "job_failed"
        return False, "failed_within_grace"

    if state == "invalidated":
        if age_s >= policy.invalidated_grace_seconds:
            return True, "job_invalidated"
        return False, "invalidated_within_grace"

    if state == "completed":
        artifact_token = str(job_state.get("artifact_token") or "").lower()
        if token != artifact_token:
            if age_s >= policy.staging_orphan_grace_seconds:
                return True, "orphan_retry_artifact"
            return False, "retry_artifact_within_grace"

        if job_state.get("withdrawn"):
            if age_s >= policy.withdrawn_grace_seconds:
                return True, "source_withdrawn"
            return False, "withdrawn_within_grace"

        if job_state.get("preview_authorized"):
            return False, "authorized_playable"

        if job_state.get("superseded") and policy.superseded_ttl_seconds is not None:
            if age_s >= policy.superseded_ttl_seconds:
                return True, "script_superseded_ttl"
            return False, "superseded_within_ttl"

        if policy.completed_ttl_seconds is not None:
            if age_s >= policy.completed_ttl_seconds:
                return True, "completed_ttl_expired"
            return False, "authorized_playable"

        return False, "completed_ttl_unsigned"

    return False, "unknown_job_state"


def _classify_target(
    path: Path, job_state: dict[str, Any], policy: EditorialMediaRetentionPolicy, now_ts: float
) -> tuple[bool, str]:
    if path.is_symlink():
        return False, "symlink_skipped"
    age_s = _entry_age_seconds(path, now_ts)
    staging = _STAGING_DIR_RE.fullmatch(path.name)
    if (staging or _LEGACY_STAGING_DIR_RE.fullmatch(path.name)) and path.is_dir():
        if job_state.get("lease_active"):
            return False, "active_lease"
        state = job_state.get("state")
        if state in {"queued", "rendering"}:
            if staging is None:
                return False, "staging_delivery_unknown"
            if staging.group(1).lower() == str(job_state.get("delivery_token") or "").lower():
                return False, "active_delivery_token"
        elif state not in {"completed", "failed", "invalidated"}:
            return False, "unknown_job_state"
        if age_s >= policy.staging_orphan_grace_seconds:
            return True, "orphan_staging_dir"
        return False, "staging_within_grace"
    match = _ARTIFACT_FILE_RE.fullmatch(path.name)
    if match and path.is_file():
        return _classify_artifact_file(
            token=match.group(1).lower(), age_s=age_s, job_state=job_state, policy=policy
        )
    return False, "unrelated_entry"


def _is_within_artifacts_root(path: Path, artifacts_root: Path) -> bool:
    if path.is_symlink():
        return False
    try:
        resolved = path.resolve(strict=False)
        root_resolved = artifacts_root.resolve(strict=True)
    except OSError:
        return False
    return resolved != root_resolved and resolved.is_relative_to(root_resolved)


def run_editorial_media_retention(
    store: Any,
    media_root: Path,
    *,
    policy: EditorialMediaRetentionPolicy | None = None,
    dry_run: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Inspect and optionally remove eligible files inside `media_root/artifacts`.

    Never mutates `media_root/sources`, unrelated files, symlinks, active leases,
    playable authorized artifacts, or any
    database audit/lineage rows.
    """
    active_policy = policy or EditorialMediaRetentionPolicy.from_settings()
    current_time = now or datetime.now(UTC)
    now_ts = current_time.timestamp()

    if not media_root.is_absolute() or media_root.is_symlink() or not media_root.is_dir():
        raise ValueError("Editorial media root must be an existing absolute non-symlink directory.")

    artifacts_root = media_root / "artifacts"
    if not artifacts_root.exists():
        return {
            "status": "disabled" if not dry_run and not active_policy.enabled else "ok",
            "dry_run": dry_run,
            "executed_at": current_time.isoformat(),
            "policy": active_policy.to_dict(),
            "counts": {"scanned": 0, "eligible": 0, "deleted": 0, "kept": 0},
            "bytes_reclaimed": 0,
            "decisions": [],
        }
    if artifacts_root.is_symlink() or not artifacts_root.is_dir():
        raise ValueError("Editorial artifacts directory must be a non-symlink directory.")

    raw_entries = sorted(artifacts_root.iterdir(), key=lambda p: p.name)
    job_dirs: list[tuple[str, Path]] = []
    decisions: list[dict[str, Any]] = []

    for entry in raw_entries:
        rel = entry.relative_to(artifacts_root).as_posix()
        if entry.is_symlink():
            decisions.append(
                {
                    "path": rel,
                    "job_id": None,
                    "job_state": None,
                    "action": "keep",
                    "reason": "symlink_skipped",
                    "size_bytes": 0,
                }
            )
            continue
        job_id = _canonical_uuid(entry.name)
        if not job_id or not entry.is_dir():
            decisions.append(
                {
                    "path": rel,
                    "job_id": None,
                    "job_state": None,
                    "action": "keep",
                    "reason": "unrelated_entry",
                    "size_bytes": _entry_size(entry),
                }
            )
            continue
        job_dirs.append((job_id, entry))

    states = store.retention_states([job_id for job_id, _ in job_dirs]) if job_dirs else {}

    eligible_targets: list[tuple[str, Path, dict[str, Any]]] = []

    for job_id, job_dir in job_dirs:
        job_state = states.get(job_id)
        for child in sorted(job_dir.iterdir(), key=lambda p: p.name):
            rel = child.relative_to(artifacts_root).as_posix()
            if child.is_symlink():
                decisions.append(
                    {
                        "path": rel,
                        "job_id": job_id,
                        "job_state": job_state.get("state") if job_state else None,
                        "action": "keep",
                        "reason": "symlink_skipped",
                        "size_bytes": 0,
                    }
                )
                continue

            size_bytes = _entry_size(child)
            if job_state is None:
                decisions.append(
                    {
                        "path": rel,
                        "job_id": job_id,
                        "job_state": None,
                        "action": "keep",
                        "reason": "unmanaged_no_job_record",
                        "size_bytes": size_bytes,
                    }
                )
                continue

            state_name = str(job_state.get("state") or "")
            try:
                eligible, reason = _classify_target(child, job_state, active_policy, now_ts)
            except FileNotFoundError:
                continue

            decision = {
                "path": rel,
                "job_id": job_id,
                "job_state": state_name,
                "action": "would_delete" if eligible else "keep",
                "reason": reason,
                "size_bytes": size_bytes,
            }
            decisions.append(decision)
            if eligible:
                eligible_targets.append((job_id, child, decision))

    if not dry_run and not active_policy.enabled:
        for _, _, decision in eligible_targets:
            decision["action"] = "keep"
            decision["reason"] = f"policy_disabled:{decision['reason']}"
        return {
            "status": "disabled",
            "dry_run": False,
            "executed_at": current_time.isoformat(),
            "policy": active_policy.to_dict(),
            "counts": {
                "scanned": len(decisions),
                "eligible": len(eligible_targets),
                "deleted": 0,
                "kept": len(decisions),
            },
            "bytes_reclaimed": 0,
            "decisions": decisions,
        }

    deleted_count = 0
    bytes_reclaimed = 0

    if not dry_run and eligible_targets:
        # Re-verify job states immediately before deletion to guard against concurrent claims.
        rechecked_states = store.retention_states(
            sorted({job_id for job_id, _, _ in eligible_targets})
        )
        for job_id, target_path, decision in eligible_targets:
            fresh_state = rechecked_states.get(job_id)
            if fresh_state is None:
                decision["action"] = "keep"
                decision["reason"] = "missing_job_on_recheck"
                continue
            if not _is_within_artifacts_root(target_path, artifacts_root):
                decision["action"] = "keep"
                decision["reason"] = "outside_artifacts_root"
                continue
            try:
                eligible, reason = _classify_target(target_path, fresh_state, active_policy, now_ts)
                if not eligible:
                    decision["action"] = "keep"
                    decision["reason"] = f"{reason}_on_recheck"
                    continue
                if target_path.is_dir():
                    shutil.rmtree(target_path)
                else:
                    target_path.unlink()
                decision["action"] = "deleted"
                deleted_count += 1
                bytes_reclaimed += int(decision["size_bytes"])
            except FileNotFoundError:
                decision["action"] = "already_removed"
            except OSError as exc:
                logger.warning("Failed to remove %s: %s", decision["path"], type(exc).__name__)
                decision["action"] = "error"
                decision["reason"] = f"unlink_failed:{type(exc).__name__}"

    eligible_count = len(eligible_targets)
    kept_count = sum(1 for d in decisions if d["action"] == "keep")
    return {
        "status": "ok",
        "dry_run": dry_run,
        "executed_at": current_time.isoformat(),
        "policy": active_policy.to_dict(),
        "counts": {
            "scanned": len(decisions),
            "eligible": eligible_count,
            "deleted": deleted_count,
            "kept": kept_count,
        },
        "bytes_reclaimed": bytes_reclaimed,
        "decisions": decisions,
    }


def run_editorial_media_retention_s3(
    store: Any,
    artifacts: Any,
    *,
    policy: EditorialMediaRetentionPolicy | None = None,
    dry_run: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Same decisions as the local pass, applied to bucket objects under `artifacts/`.

    Why a separate pass: with the s3 store the worker drops its local copy after upload, so the
    disk scan above sees nothing. Classification reuses `_classify_artifact_file` (age comes from
    the object's LastModified), the same disabled-by-default policy gate and the same
    re-check-before-delete. Only `artifacts/<job-uuid>/<token>.(mp4|vtt|captions.json)` keys are
    ever eligible: `sources/` and anything unrecognised is kept, as is any job with no DB record.
    """
    active = policy or EditorialMediaRetentionPolicy.from_settings()
    current = now or datetime.now(UTC)
    objects = artifacts.list_objects("artifacts/")
    decisions: list[dict[str, Any]] = []
    candidates: list[tuple[str, str, str, float, dict[str, Any]]] = []
    parsed: list[tuple[str, str, str, int, float]] = []
    for key, size, modified in objects:
        parts = key.split("/")
        match = _ARTIFACT_FILE_RE.fullmatch(parts[-1]) if len(parts) == 3 else None
        job_id = _canonical_uuid(parts[1]) if len(parts) == 3 else None
        if not match or not job_id:
            decisions.append(
                {"path": key, "job_id": None, "job_state": None, "action": "keep",
                 "reason": "unrelated_entry", "size_bytes": size}
            )  # fmt: skip
            continue
        parsed.append((job_id, key, match.group(1).lower(), size, modified.timestamp()))
    states = store.retention_states(sorted({p[0] for p in parsed})) if parsed else {}
    now_ts = current.timestamp()
    for job_id, key, token, size, mtime in parsed:
        state = states.get(job_id)
        decision = {
            "path": key,
            "job_id": job_id,
            "job_state": state.get("state") if state else None,
            "action": "keep",
            "reason": "unmanaged_no_job_record",
            "size_bytes": size,
        }
        decisions.append(decision)
        if state is None:
            continue
        eligible, reason = _classify_artifact_file(
            token=token, age_s=max(0.0, now_ts - mtime), job_state=state, policy=active
        )
        decision["reason"] = reason
        if eligible:
            decision["action"] = "would_delete"
            candidates.append((job_id, key, token, max(0.0, now_ts - mtime), decision))

    def result(status: str, deleted: int, reclaimed: int) -> dict[str, Any]:
        return {
            "status": status,
            "dry_run": dry_run,
            "executed_at": current.isoformat(),
            "policy": active.to_dict(),
            "counts": {
                "scanned": len(decisions),
                "eligible": len(candidates),
                "deleted": deleted,
                "kept": sum(1 for d in decisions if d["action"] == "keep"),
            },
            "bytes_reclaimed": reclaimed,
            "decisions": decisions,
        }

    if dry_run:
        return result("ok", 0, 0)
    if not active.enabled:
        for *_, decision in candidates:
            decision["action"] = "keep"
            decision["reason"] = f"policy_disabled:{decision['reason']}"
        return result("disabled", 0, 0)
    deleted = reclaimed = 0
    fresh = store.retention_states(sorted({c[0] for c in candidates})) if candidates else {}
    for job_id, key, token, age, decision in candidates:
        state = fresh.get(job_id)
        if state is None:
            decision["action"], decision["reason"] = "keep", "missing_job_on_recheck"
            continue
        # Age is unchanged since the scan; only the DB state can have moved.
        eligible, reason = _classify_artifact_file(
            token=token, age_s=age, job_state=state, policy=active
        )
        if not eligible:
            decision["action"], decision["reason"] = "keep", f"{reason}_on_recheck"
            continue
        try:
            artifacts.remove(key)
        except OSError as exc:
            logger.warning("Failed to remove one bucket object: %s", type(exc).__name__)
            decision["action"], decision["reason"] = "error", f"delete_failed:{type(exc).__name__}"
            continue
        decision["action"] = "deleted"
        deleted += 1
        reclaimed += int(decision["size_bytes"])
    return result("ok", deleted, reclaimed)

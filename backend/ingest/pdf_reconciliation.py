"""Orphan inventory plus a fenced, opt-in collector for tenant PDF objects.

An absent registry row is not a deletion verdict: an earlier registration RPC can still commit
after its caller times out, and a retry of the same bytes reuses an old object. Deletion needs
(a) no registration row, (b) age beyond a grace period (>= 24 h) and (c) a durable DB claim
(`claim_pdf_orphan_deletion`) taken under the same advisory lock as `register_pdf_source`. The
claim does NOT expire: while it exists registration of that key is refused, so neither an uploader
that published bytes before the claim nor a collector paused for hours can race it. After the
claim the object is re-opened and its identity re-verified before the unlink. Default is dry-run,
and `apply` additionally needs `deletion_enabled=True` plus the fence migration (fail closed).
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import logging
import math
import os
import re
import stat
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ingest.canonical_pdf_intake import MAX_PDF_BYTES, _check_tenant

_SHA = re.compile(r"[0-9a-f]{64}\Z")
_OBJECT_NAME = re.compile(r"([0-9a-f]{64})\.pdf\Z")
logger = logging.getLogger(__name__)

# why: an upload writes the object, then validates and registers; 24 h is far beyond any intake
# timeout, so in-flight uploads are never candidates. Not lowerable by callers.
MIN_GRACE_S = 24 * 3600
# why: recovery must not release a claim a live collector took moments ago; claims younger than
# this are left alone even if the collector lock is somehow free.
MIN_CLAIM_AGE_S = 3600
FENCE_VERSION = 4  # pdf_orphan_fence_version() of the durable generation-watermark migration


@dataclass(frozen=True)
class PDFObjectObservation:
    source_sha256: str
    status: str
    # (st_dev, st_ino, st_size, st_mtime_ns) of the hashed object; the collector re-checks it
    # after the claim so a swapped-in file is never unlinked.
    identity: tuple[int, int, int, int] | None = None


def inspect_pdf_object(
    client: Any, storage_dir: str, tenant_id: str, source_sha256: str, *, min_age_s: float
) -> PDFObjectObservation:
    """Inspect one explicit tenant/key without parsing untrusted PDF content or deleting it."""
    _check_tenant(tenant_id)
    if not isinstance(source_sha256, str) or not _SHA.fullmatch(source_sha256):
        raise ValueError("A lowercase SHA-256 is required")
    if not storage_dir or not math.isfinite(min_age_s) or min_age_s <= 0:
        raise ValueError("Storage and a positive minimum age are required")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    dir_flags = flags | os.O_DIRECTORY
    descriptors = []
    try:
        root = os.open(storage_dir, dir_flags)
        descriptors.append(root)
        tenant = os.open(tenant_id, dir_flags, dir_fd=root)
        descriptors.append(tenant)
        shard = os.open(source_sha256[:2], dir_flags, dir_fd=tenant)
        descriptors.append(shard)
        fd = os.open(f"{source_sha256}.pdf", flags, dir_fd=shard)
        descriptors.append(fd)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_PDF_BYTES:
            return PDFObjectObservation(source_sha256, "invalid_object")
        if time.time() - before.st_mtime < min_age_s:
            return PDFObjectObservation(source_sha256, "too_recent")
        digest = hashlib.sha256()
        remaining = MAX_PDF_BYTES + 1
        while remaining and (block := os.read(fd, min(1024 * 1024, remaining))):
            digest.update(block)
            remaining -= len(block)
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ) or digest.hexdigest() != source_sha256:
            return PDFObjectObservation(source_sha256, "invalid_object")
        status = "registered" if _is_registered(client, tenant_id, source_sha256) else "unconfirmed"
        identity = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        return PDFObjectObservation(source_sha256, status, identity)
    except FileNotFoundError:
        return PDFObjectObservation(source_sha256, "missing")
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


@dataclass(frozen=True)
class CollectionResult:
    source_sha256: str
    outcome: str  # skipped:<status> | would_delete | deleted | raced_registered


def _list_candidates(storage_dir: str, tenant_id: str, limit: int) -> list[str]:
    """Names are only hints: every one is re-validated by inspect_pdf_object before use."""
    found: list[str] = []
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    try:
        root = os.open(storage_dir, flags)
    except FileNotFoundError:
        return found
    try:
        tenant = os.open(tenant_id, flags, dir_fd=root)
    except FileNotFoundError:
        os.close(root)
        return found
    try:
        for shard_name in sorted(os.listdir(tenant)):
            if not re.fullmatch(r"[0-9a-f]{2}", shard_name):
                continue  # skips .incoming and anything foreign
            shard = os.open(shard_name, flags, dir_fd=tenant)
            try:
                for name in sorted(os.listdir(shard)):
                    if (m := _OBJECT_NAME.fullmatch(name)) and m.group(1)[:2] == shard_name:
                        found.append(m.group(1))
                        if len(found) >= limit:
                            return found
            finally:
                os.close(shard)
    finally:
        os.close(tenant)
        os.close(root)
    return found


def _is_registered(client: Any, tenant_id: str, source_sha256: str) -> bool:
    response = (
        client.table("pdf_source_objects")
        .select("source_sha256")
        .eq("tenant_id", tenant_id)
        .eq("source_sha256", source_sha256)
        .execute()
    )
    if not isinstance(response.data, list):
        raise RuntimeError("PDF registry returned an invalid response")
    return bool(response.data)


def _rpc(client: Any, name: str, params: dict[str, Any]) -> Any:
    return client.rpc(name, params).execute().data


def _require_fence(client: Any) -> None:
    """Fail closed unless the durable-claim v4+ migration is installed (absent/older = raises)."""
    if client is None:
        raise RuntimeError("PDF orphan fence migration is not installed; deletion refused")
    version = _rpc(client, "pdf_orphan_fence_version", {})
    if isinstance(version, bool) or not isinstance(version, int) or version < FENCE_VERSION:
        raise RuntimeError("PDF orphan fence migration is not installed; deletion refused")


def _claim(client: Any, tenant_id: str, sha: str) -> tuple[str, int | None]:
    data = _rpc(
        client, "claim_pdf_orphan_deletion", {"p_tenant_id": tenant_id, "p_source_sha256": sha}
    )
    if data in ("registered", "deleted"):
        return data, None
    if isinstance(data, str) and (m := re.fullmatch(r"claimed:(\d+)", data)):
        return "claimed", int(m.group(1))
    raise RuntimeError("PDF orphan claim returned an invalid response")


def _release(client: Any, tenant_id: str, sha: str, generation: int) -> None:
    ok = _rpc(
        client,
        "release_pdf_orphan_claim",
        {"p_tenant_id": tenant_id, "p_source_sha256": sha, "p_generation": generation},
    )
    if ok is not True:
        raise RuntimeError("PDF orphan claim release failed or generation changed")


def _mark_deleted(
    client: Any, tenant_id: str, sha: str, generation: int, size: int | None, actor: str
) -> None:
    ok = _rpc(
        client,
        "mark_pdf_orphan_deleted",
        {
            "p_tenant_id": tenant_id,
            "p_source_sha256": sha,
            "p_generation": generation,
            "p_byte_size": size,
            "p_actor": actor,
        },
    )
    if ok is not True:
        raise RuntimeError("PDF orphan deletion audit was not recorded")
    logger.warning("deleted orphan PDF tenant=%s sha256=%s actor=%s", tenant_id, sha, actor)


def _verify_and_unlink(
    storage_dir: str, tenant_id: str, sha: str, identity: tuple[int, int, int, int] | None
) -> int | None:
    """Re-open by directory fd (no symlinks), re-verify identity and bytes, then unlink.

    Returns the byte size, or None when the object no longer matches what was scanned (nothing is
    unlinked). Runs only AFTER the claim, so no registration can commit against these bytes.
    """
    if identity is None:
        return None
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    dir_flags = flags | os.O_DIRECTORY
    fds: list[int] = []
    try:
        root = os.open(storage_dir, dir_flags)
        fds.append(root)
        tenant = os.open(tenant_id, dir_flags, dir_fd=root)
        fds.append(tenant)
        shard = os.open(sha[:2], dir_flags, dir_fd=tenant)
        fds.append(shard)
        name = f"{sha}.pdf"
        fd = os.open(name, flags, dir_fd=shard)
        fds.append(fd)
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != identity
            or not 0 < info.st_size <= MAX_PDF_BYTES
        ):
            return None
        digest = hashlib.sha256()
        remaining = MAX_PDF_BYTES + 1
        while remaining and (block := os.read(fd, min(1024 * 1024, remaining))):
            digest.update(block)
            remaining -= len(block)
        if digest.hexdigest() != sha:
            return None
        # The name must still point at the inode we just verified (not a swapped-in file).
        named = os.stat(name, dir_fd=shard, follow_symlinks=False)
        if (named.st_dev, named.st_ino) != (info.st_dev, info.st_ino):
            return None
        os.unlink(name, dir_fd=shard)
        return info.st_size
    except FileNotFoundError:
        return None
    finally:
        for descriptor in reversed(fds):
            os.close(descriptor)


@contextlib.contextmanager
def _collector_lock(storage_dir: str, tenant_id: str):
    """Exclusive per-tenant, non-blocking lock shared by the collector and claim recovery.

    why: between `_claim` and the unlink a live collector holds a `claimed` row for an object that
    still exists; recovery would read that as a crash leftover and release the claim, reopening the
    registration race the claim exists to close. One lock makes the two mutually exclusive.
    """
    _check_tenant(tenant_id)
    fd = os.open(
        os.path.join(storage_dir, f".collector.{tenant_id}.lock"),
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
    )
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(
                f"PDF collector/recovery already running for tenant {tenant_id!r}; refusing"
            ) from None
        yield
    finally:
        os.close(fd)  # closing the descriptor drops the flock


def collect_orphans(
    client: Any,
    storage_dir: str,
    tenant_id: str,
    *,
    apply: bool = False,
    deletion_enabled: bool = False,
    grace_s: float = MIN_GRACE_S,
    batch_size: int = 100,
    max_scan: int = 1000,
    actor: str = "pdf_reconciliation",
) -> list[CollectionResult]:
    """Delete at most `batch_size` unregistered, aged objects; dry-run unless `apply`."""
    if apply and not deletion_enabled:
        # Checked before the lock so a held safety hold touches no DB or filesystem state.
        raise RuntimeError(
            "PDF deletion disabled: pass deletion_enabled=True after the durable v4 fence "
            "migration is applied"
        )
    if apply and client is None:
        raise RuntimeError("PDF orphan fence migration is not installed; deletion refused")
    with _collector_lock(storage_dir, tenant_id) if apply else contextlib.nullcontext():
        return _collect_orphans(
            client,
            storage_dir,
            tenant_id,
            apply,
            deletion_enabled,
            grace_s,
            batch_size,
            max_scan,
            actor,
        )


def _collect_orphans(
    client, storage_dir, tenant_id, apply, deletion_enabled, grace_s, batch_size, max_scan, actor
) -> list[CollectionResult]:
    if apply:
        if not deletion_enabled:
            raise RuntimeError(
                "PDF deletion disabled: pass deletion_enabled=True after the durable v4 fence "
                "migration is applied"
            )
        _require_fence(client)
    _check_tenant(tenant_id)
    if not math.isfinite(grace_s) or grace_s < MIN_GRACE_S:
        raise ValueError("grace_s must be finite and at least 24 hours")
    if batch_size < 1 or max_scan < 1:
        raise ValueError("batch_size and max_scan must be positive")
    results: list[CollectionResult] = []
    eligible = 0
    for sha in _list_candidates(storage_dir, tenant_id, max_scan):
        if eligible >= batch_size:
            break
        # Fresh inspection per object: checks age, hash and the registry row at this moment.
        seen = inspect_pdf_object(client, storage_dir, tenant_id, sha, min_age_s=grace_s)
        if seen.status != "unconfirmed":
            results.append(CollectionResult(sha, f"skipped:{seen.status}"))
            continue
        eligible += 1
        if not apply:
            results.append(CollectionResult(sha, "would_delete"))
            continue
        # The scan above is only advisory; the claim is the authoritative registration check and
        # it persists, so nothing can register these bytes between here and the unlink.
        outcome, generation = _claim(client, tenant_id, sha)
        if generation is None:
            results.append(CollectionResult(sha, f"skipped:{outcome}"))
            continue
        try:
            size = _verify_and_unlink(storage_dir, tenant_id, sha, seen.identity)
        except BaseException:
            # The unlink may have happened before an error or interruption surfaced.
            # Preserve the claim for explicit, crash-safe recovery.
            raise
        if size is None:
            # Missing or changed cannot prove whether an unlink occurred.
            results.append(CollectionResult(sha, "left_claimed:changed_or_missing"))
            continue
        # A failure here raises: the claim stays (object is gone) and recovery finishes the audit.
        _mark_deleted(client, tenant_id, sha, generation, size, actor)
        results.append(CollectionResult(sha, "deleted"))
    return results


def _claim_is_old_enough(claimed_at: Any) -> bool:
    """False for a young, missing or unparseable claim time (fail closed)."""
    try:
        when = datetime.fromisoformat(str(claimed_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return (datetime.now(UTC) - when).total_seconds() >= MIN_CLAIM_AGE_S


def recover_stale_claims(
    client: Any,
    storage_dir: str,
    tenant_id: str,
    *,
    apply: bool = False,
    recovery_enabled: bool = False,
    grace_s: float = MIN_GRACE_S,
    limit: int = 100,
    actor: str = "pdf_reconciliation:recovery",
) -> list[CollectionResult]:
    """Resolve claims left by a crashed collector.

    A claim without a deletion is safe (registration stays refused). It is released (preserving
    the monotonic generation watermark) only after re-verifying the object is present, intact,
    aged and still unregistered; an unregistered object that is gone means the crash happened
    after the unlink, so the tombstone is finalised instead. Anything else (young, corrupt,
    registered) is left claimed: fail closed.
    """
    if apply and not recovery_enabled:
        raise RuntimeError(
            "PDF claim recovery disabled: pass recovery_enabled=True after the durable v4 fence "
            "migration is applied"
        )
    if apply and client is None:
        raise RuntimeError("PDF orphan fence migration is not installed; deletion refused")
    with _collector_lock(storage_dir, tenant_id) if apply else contextlib.nullcontext():
        return _recover_stale_claims(
            client, storage_dir, tenant_id, apply, recovery_enabled, grace_s, limit, actor
        )


def _recover_stale_claims(
    client, storage_dir, tenant_id, apply, recovery_enabled, grace_s, limit, actor
) -> list[CollectionResult]:
    _check_tenant(tenant_id)
    if not math.isfinite(grace_s) or grace_s < MIN_GRACE_S:
        raise ValueError("grace_s must be finite and at least 24 hours")
    if limit < 1:
        raise ValueError("limit must be positive")
    if apply:
        if not recovery_enabled:
            raise RuntimeError(
                "PDF claim recovery disabled: pass recovery_enabled=True after the durable v4 "
                "fence migration is applied"
            )
        _require_fence(client)
    rows = (
        client.table("pdf_orphan_deletions")
        .select("source_sha256,generation,claimed_at")
        .eq("tenant_id", tenant_id)
        .eq("state", "claimed")
        .limit(limit)
        .execute()
        .data
    )
    if not isinstance(rows, list):
        raise RuntimeError("PDF orphan claim listing returned an invalid response")
    results: list[CollectionResult] = []
    for row in rows:
        sha, generation = row["source_sha256"], int(row["generation"])
        if not _claim_is_old_enough(row.get("claimed_at")):
            results.append(CollectionResult(sha, "left_claimed:young_claim"))
            continue
        if _is_registered(client, tenant_id, sha):
            results.append(CollectionResult(sha, "left_claimed:registered"))
            continue
        status = inspect_pdf_object(client, storage_dir, tenant_id, sha, min_age_s=grace_s).status
        if status == "missing":
            action = "finalise_deleted"
        elif status == "unconfirmed":
            action = "release"
        else:
            results.append(CollectionResult(sha, f"left_claimed:{status}"))
            continue
        if apply:
            if action == "release":
                _release(client, tenant_id, sha, generation)
            else:
                _mark_deleted(client, tenant_id, sha, generation, None, actor)
        results.append(CollectionResult(sha, action if apply else f"would_{action}"))
    return results

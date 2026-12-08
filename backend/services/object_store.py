"""Object-store port for content-addressed PDF source bytes (OPEN-ENG-15).

Why a port: a Railway volume attaches to one service, so the app and a worker cannot share a
directory. Both adapters keep the same contract the local code already enforced:
put-if-absent (never overwrite), verify sha256 on every read (no fallback copy), tenant is the
first key segment, and a store failure raises (callers refuse the upload; no silent local
fallback). Design: docs/architecture/shared-object-storage-design-2026-12-07.md.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Any, Protocol

# Same alphabet as the tenant CHECK in the SQL schema / canonical_pdf_intake._TENANT_RE, applied to
# every segment so no key can carry separators, traversal or a leading-dot hidden path.
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}$")
_MAX_OBJECT_BYTES = 64 * 1024 * 1024  # defence in depth; PDF intake caps at 25 MiB earlier


class ObjectStoreError(RuntimeError):
    """Store unreachable, misconfigured, or an object failed verification (fail closed)."""


class ObjectMismatchError(ObjectStoreError):
    """An object exists at the key but its bytes differ from the content address."""


def validate_key(key: str) -> str:
    """Return the key if it is `<tenant>/<segment>/...`; raise ObjectStoreError otherwise."""
    if not isinstance(key, str) or not key or len(key) > 512:
        raise ObjectStoreError("Invalid object key")
    parts = key.split("/")
    if len(parts) < 2 or any(not _SEGMENT_RE.fullmatch(p) or p in {".", ".."} for p in parts):
        raise ObjectStoreError("Invalid object key")
    return key


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ObjectStore(Protocol):
    def put_if_absent(self, key: str, data: bytes) -> str:
        """Store bytes unless the key exists; an existing object must match. Returns sha256."""

    def get(self, key: str, expected_sha256: str) -> bytes:
        """Return bytes after recomputing sha256 and comparing; mismatch raises."""

    def exists(self, key: str) -> bool: ...

    def delete(self, key: str) -> None: ...


class LocalObjectStore:
    """Today's behaviour: fsynced, hard-link-published immutable files under a root dir."""

    def __init__(self, root: str | Path) -> None:
        if not root:
            raise ObjectStoreError("Local object store root is not configured")
        self._root = Path(root)

    def _path(self, key: str) -> Path:
        return self._root / validate_key(key)

    def put_if_absent(self, key: str, data: bytes) -> str:
        final = self._path(key)
        digest = _sha(data)
        final.parent.mkdir(parents=True, exist_ok=True)
        # Stage under the tenant's .incoming dir (same filesystem, so link() works), fsync the
        # bytes, then os.link: exclusive and atomic, so concurrent retries cannot replace each other.
        incoming = self._root / key.split("/", 1)[0] / ".incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        tmp = incoming / f"{uuid.uuid4().hex}.obj"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.link(tmp, final, follow_symlinks=False)
            except FileExistsError:
                if not self._existing_matches(final, data):
                    raise ObjectMismatchError(
                        "Existing PDF object does not match its content address"
                    ) from None
        finally:
            tmp.unlink(missing_ok=True)
        # Flush the new entry plus any newly created tenant/shard directories.
        for directory in (final.parent, final.parent.parent, self._root):
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        return digest

    @staticmethod
    def _existing_matches(final: Path, data: bytes) -> bool:
        try:
            # O_NOFOLLOW/O_NONBLOCK: a symlink or FIFO planted at the key must not be followed/hang.
            fd = os.open(final, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as existing:
                info = os.fstat(existing.fileno())
                return (
                    stat.S_ISREG(info.st_mode)
                    and info.st_size == len(data)
                    and existing.read(len(data) + 1) == data
                )
        except OSError:
            return False

    def get(self, key: str, expected_sha256: str) -> bytes:
        try:
            data = self._path(key).read_bytes()
        except OSError as exc:
            raise ObjectStoreError("Object could not be read") from exc
        if _sha(data) != expected_sha256:
            raise ObjectMismatchError("Object bytes do not match the expected sha256")
        return data

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


class S3ObjectStore:
    """S3-compatible adapter (Railway Bucket / MinIO). boto3 is imported lazily on purpose."""

    def __init__(self, *, bucket: str, client: Any = None, **client_kwargs: Any) -> None:
        if not bucket:
            raise ObjectStoreError("S3 bucket is not configured")
        if client is None:
            try:
                import boto3  # not in requirements.txt: adding it needs owner approval
            except ImportError as exc:
                raise ObjectStoreError(
                    "S3 object store needs boto3, which is not installed in this environment"
                ) from exc
            client = boto3.client("s3", **client_kwargs)
        self._bucket, self._s3 = bucket, client

    @staticmethod
    def _code(exc: Exception) -> str:
        return str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))

    def _read(self, key: str) -> bytes:
        body = self._s3.get_object(Bucket=self._bucket, Key=key)["Body"]
        data = body.read(_MAX_OBJECT_BYTES + 1)
        if len(data) > _MAX_OBJECT_BYTES:
            raise ObjectStoreError("Object exceeds the size limit")
        return data

    def put_if_absent(self, key: str, data: bytes) -> str:
        validate_key(key)
        digest = _sha(data)
        try:
            # If-None-Match: * makes S3 refuse the write when the key exists (no overwrite).
            self._s3.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=data,
                IfNoneMatch="*",
                ChecksumSHA256=_b64(digest),
            )
        except Exception as exc:
            if self._code(exc) not in {"PreconditionFailed", "ConditionalRequestConflict"}:
                raise ObjectStoreError("Object store write failed") from exc
            try:
                existing = self._read(key)
            except Exception as read_exc:
                raise ObjectStoreError("Object store read failed") from read_exc
            if existing != data:
                raise ObjectMismatchError(
                    "Existing PDF object does not match its content address"
                ) from None
        return digest

    def get(self, key: str, expected_sha256: str) -> bytes:
        validate_key(key)
        try:
            data = self._read(key)
        except ObjectStoreError:
            raise
        except Exception as exc:
            raise ObjectStoreError("Object could not be read") from exc
        if _sha(data) != expected_sha256:
            raise ObjectMismatchError("Object bytes do not match the expected sha256")
        return data

    def exists(self, key: str) -> bool:
        validate_key(key)
        try:
            self._s3.head_object(Bucket=self._bucket, Key=key)
            return True
        except Exception as exc:
            if self._code(exc) in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise ObjectStoreError("Object store lookup failed") from exc

    def delete(self, key: str) -> None:
        validate_key(key)
        try:
            self._s3.delete_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            raise ObjectStoreError("Object store delete failed") from exc


def _b64(hex_digest: str) -> str:
    import base64

    return base64.b64encode(bytes.fromhex(hex_digest)).decode()


def get_object_store(settings: Any) -> ObjectStore:
    """Select the backend from settings at construction; `local` is the default.

    The parameter is named ``settings`` and fields are read as direct attributes so
    the wiring-invariants dead-settings scan (greps ``settings.<field>``) sees them.
    """
    backend = settings.canonical_object_store_backend
    if backend == "local":
        return LocalObjectStore(settings.canonical_pdf_storage_dir)
    if backend == "s3":
        candidates = {
            "endpoint_url": settings.canonical_object_store_endpoint_url,
            "region_name": settings.canonical_object_store_region,
            "aws_access_key_id": settings.canonical_object_store_access_key_id,
            "aws_secret_access_key": settings.canonical_object_store_secret_access_key,
        }
        kwargs: dict[str, Any] = {k: v for k, v in candidates.items() if v}
        return S3ObjectStore(bucket=settings.canonical_object_store_bucket, **kwargs)
    raise ObjectStoreError(f"Unknown object store backend: {backend!r}")

"""Where rendered editorial artifacts live: the worker's disk (default) or an S3 bucket.

Why a seam: on Railway the API and the Celery worker are separate services and a volume attaches
to one service only, so a file the worker renders is invisible to the API that must serve it.
Owner decision 2026-12-10: a Railway bucket (S3-compatible). `local` keeps today's behaviour
byte for byte (files stay under EDITORIAL_MEDIA_ROOT/artifacts, nothing is copied); `s3` makes
the worker upload after rendering and the API download + sha256-verify before serving, so the
existing integrity and tenant/grant checks in EditorialMediaStore stay the only gate.
Source media (`sources/<sha>.mp4`) is read through the same seam: local opens it in place under
EDITORIAL_MEDIA_ROOT, s3 downloads that key (the render still sha-verifies it). Uploading sources
to the bucket is an owner/ops step; nothing here writes `sources/`. Credentials come from the standard AWS_* env vars via boto3,
never from settings. Misconfiguration fails closed and loud (`artifact_store_problem`).
"""

from __future__ import annotations

import logging
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

_TMP_PREFIX = "editorial-artifact-"
_CHUNK = 1024 * 1024
_CONTENT_TYPES = {".mp4": "video/mp4", ".vtt": "text/vtt", ".json": "application/json"}


class ArtifactStoreError(OSError):
    """Bucket unreachable or object missing. Subclasses OSError so the render path's existing
    `except OSError` cleanup/fail branch handles an upload failure like a disk failure."""


def artifact_store_problem(settings: Any) -> str | None:
    """Return a machine-readable reason when the configured store cannot work, else None."""
    if (
        settings.editorial_artifact_store == "s3"
        and not (settings.editorial_s3_bucket or "").strip()
    ):
        return "editorial_s3_bucket_unset"
    return None


def _client(settings: Any) -> Any:
    import boto3

    kwargs = {
        "endpoint_url": settings.editorial_s3_endpoint_url,
        "region_name": settings.editorial_s3_region,
    }
    return boto3.client("s3", **{k: v for k, v in kwargs.items() if v})


class S3ArtifactStore:
    def __init__(self, bucket: str, client: Any) -> None:
        self._bucket, self._s3 = bucket, client

    def publish(self, root: Path, keys: list[str]) -> None:
        """Upload root/<key> for each key, then drop the local staging copy."""
        for key in keys:
            path = root / key
            try:
                with path.open("rb") as handle:
                    self._s3.put_object(
                        Bucket=self._bucket,
                        Key=key,
                        Body=handle,
                        ContentType=_CONTENT_TYPES.get(path.suffix, "application/octet-stream"),
                    )
            except Exception as exc:
                raise ArtifactStoreError("Artifact upload failed") from exc
        for key in keys:
            (root / key).unlink(missing_ok=True)

    def fetch(self, root: Path, key: str) -> Path:
        """Download to a private temp file (caller releases it via release_fetched)."""
        fd, name = tempfile.mkstemp(prefix=_TMP_PREFIX, suffix=Path(key).suffix)
        try:
            body = self._s3.get_object(Bucket=self._bucket, Key=key)["Body"]
            with open(fd, "wb") as out:
                while chunk := body.read(_CHUNK):
                    out.write(chunk)
        except Exception as exc:
            Path(name).unlink(missing_ok=True)
            raise ArtifactStoreError("Artifact download failed") from exc
        return Path(name)

    def list_objects(self, prefix: str) -> list[tuple[str, int, datetime]]:
        """(key, size, last_modified) for every object under prefix; raises on any failure."""
        found: list[tuple[str, int, datetime]] = []
        token: str | None = None
        try:
            while True:
                kwargs: dict[str, Any] = {"Bucket": self._bucket, "Prefix": prefix}
                if token:
                    kwargs["ContinuationToken"] = token
                page = self._s3.list_objects_v2(**kwargs)
                found += [
                    (o["Key"], int(o["Size"]), o["LastModified"]) for o in page.get("Contents", [])
                ]
                if not page.get("IsTruncated"):
                    return found
                token = page["NextContinuationToken"]
        except Exception as exc:
            raise ArtifactStoreError("Artifact listing failed") from exc

    def remove(self, key: str) -> None:
        """Delete one bucket object, raising (unlike discard) so retention can report failure."""
        try:
            self._s3.delete_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            raise ArtifactStoreError("Artifact delete failed") from exc

    def discard(self, root: Path, keys: list[str]) -> None:
        for key in keys:
            (root / key).unlink(missing_ok=True)
            try:
                self._s3.delete_object(Bucket=self._bucket, Key=key)
            except Exception as exc:  # leave the orphan for the bucket lifecycle rule
                logging.getLogger(__name__).warning(
                    "Artifact discard failed for one object: %s", type(exc).__name__
                )


class LocalArtifactStore:
    """Unchanged behaviour: the render already wrote under root, readers open it in place."""

    def publish(self, root: Path, keys: list[str]) -> None:
        return None

    def fetch(self, root: Path, key: str) -> Path:
        return root / key

    def discard(self, root: Path, keys: list[str]) -> None:
        for key in keys:
            (root / key).unlink(missing_ok=True)


def get_artifact_store(settings: Any | None = None) -> LocalArtifactStore | S3ArtifactStore:
    if settings is None:
        from app.config import settings as live_settings

        settings = live_settings
    problem = artifact_store_problem(settings)
    if problem:
        raise ArtifactStoreError(f"Editorial artifact store is unavailable: {problem}")
    if settings.editorial_artifact_store == "s3":
        return S3ArtifactStore(settings.editorial_s3_bucket.strip(), _client(settings))
    return LocalArtifactStore()


def release_fetched(path: Path) -> None:
    """Delete a temp file made by S3ArtifactStore.fetch; never touches anything else."""
    if path.name.startswith(_TMP_PREFIX) and path.parent == Path(tempfile.gettempdir()):
        path.unlink(missing_ok=True)


def log_status(logger: logging.Logger, settings: Any) -> None:
    """Boot posture line (X41): say which store is armed, in its own units."""
    problem = artifact_store_problem(settings)
    if problem:
        logger.warning(
            "Editorial artifact store: s3 selected but %s; editorial renders are DISABLED "
            "until the owner provisions the bucket and sets it",
            problem,
        )
    else:
        logger.info(
            "Editorial artifact store: %s%s",
            settings.editorial_artifact_store,
            f" (bucket set, region={settings.editorial_s3_region or 'default'})"
            if settings.editorial_artifact_store == "s3"
            else "",
        )

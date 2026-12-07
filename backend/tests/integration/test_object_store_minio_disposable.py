"""Disposable real-MinIO proof for S3ObjectStore (OPEN-ENG-15).

Server: the genuine MinIO server from the official Chainguard registry image
`cgr.dev/chainguard/minio` (Docker Hub `minio/minio` and quay.io are refused on this host).
This is real MinIO over real HTTP, not an emulator, so If-None-Match / checksum behaviour is the
server's own. Two separate S3ObjectStore instances share nothing but the endpoint, which models
the app (writer) and the worker (reader) having no common filesystem.

Skipped only when Docker, boto3 or the image truly cannot start. Never touches hosted resources.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import time
import urllib.request
import uuid

import pytest

pytest.importorskip("boto3")
if shutil.which("docker") is None:
    pytest.skip("docker not available", allow_module_level=True)

from botocore.config import Config  # noqa: E402

from services.object_store import (  # noqa: E402
    ObjectMismatchError,
    ObjectStoreError,
    S3ObjectStore,
)

_IMAGE = "cgr.dev/chainguard/minio"
_BUCKET = "objstore-test"  # real MinIO enforces S3 bucket-name rules (>=3 chars)


@pytest.fixture(scope="module")
def minio():
    name = f"minio-test-{uuid.uuid4().hex[:8]}"
    run = subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "-p", "127.0.0.1::9000",
         "-e", "MINIO_ROOT_USER=testuser", "-e", "MINIO_ROOT_PASSWORD=testpassword",
         _IMAGE, "server", "/data"],
        capture_output=True, text=True,
    )  # fmt: skip
    if run.returncode != 0:
        pytest.skip(f"cannot start minio: {run.stderr[:120]}")
    try:
        port = subprocess.check_output(["docker", "port", name, "9000/tcp"], text=True)
        endpoint = "http://127.0.0.1:" + port.strip().splitlines()[0].rsplit(":", 1)[1]
        # Poll MinIO's own liveness probe rather than sleeping a guessed time.
        for _ in range(60):
            try:
                urllib.request.urlopen(endpoint + "/minio/health/live", timeout=1)  # noqa: S310
                break
            except OSError:
                time.sleep(0.5)
        else:
            pytest.skip("minio did not become healthy")
        _store(endpoint)._s3.create_bucket(Bucket=_BUCKET)
        yield endpoint
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def _store(endpoint: str) -> S3ObjectStore:
    # max_attempts=1 + short timeouts so the store-down case fails fast instead of retrying.
    return S3ObjectStore(
        bucket=_BUCKET, endpoint_url=endpoint, region_name="us-east-1",
        aws_access_key_id="testuser", aws_secret_access_key="testpassword",
        config=Config(retries={"max_attempts": 1}, connect_timeout=2, read_timeout=5),
    )  # fmt: skip


def _obj(payload: bytes) -> tuple[str, str]:
    sha = hashlib.sha256(payload).hexdigest()
    return f"t1/{sha[:2]}/{sha}.pdf", sha


def test_app_writes_worker_reads_with_sha_verification(minio):
    app, worker = _store(minio), _store(minio)
    data = b"%PDF-1.4 minio " + uuid.uuid4().bytes
    key, sha = _obj(data)
    assert app.put_if_absent(key, data) == sha
    assert worker.exists(key)
    assert worker.get(key, sha) == data
    # Wrong expected digest must refuse, not return bytes.
    with pytest.raises(ObjectMismatchError):
        worker.get(key, "0" * 64)


def test_put_if_absent_never_overwrites(minio):
    app = _store(minio)
    data = b"%PDF-1.4 conflict " + uuid.uuid4().bytes
    key, _ = _obj(data)
    app.put_if_absent(key, data)
    app.put_if_absent(key, data)  # identical retry is idempotent
    with pytest.raises(ObjectMismatchError):
        app.put_if_absent(key, b"%PDF-other")
    # The server itself (not just our adapter) refuses the raw conditional write.
    with pytest.raises(Exception) as raised:  # botocore ClientError
        app._s3.put_object(Bucket=_BUCKET, Key=key, Body=b"x", IfNoneMatch="*")
    assert S3ObjectStore._code(raised.value) in {"PreconditionFailed", "ConditionalRequestConflict"}


def test_tampered_object_is_detected(minio):
    app, worker = _store(minio), _store(minio)
    data = b"%PDF-1.4 genuine " + uuid.uuid4().bytes
    key, sha = _obj(data)
    app.put_if_absent(key, data)
    # Out-of-band tamper (raw client, bypassing the adapter's no-overwrite rule).
    app._s3.put_object(Bucket=_BUCKET, Key=key, Body=b"%PDF-1.4 tampered")
    with pytest.raises(ObjectMismatchError):
        worker.get(key, sha)


def test_store_down_fails_closed():
    dead = _store("http://127.0.0.1:1")  # nothing listens on port 1
    key, sha = _obj(b"%PDF-1.4 down")
    with pytest.raises(ObjectStoreError):
        dead.put_if_absent(key, b"%PDF-1.4 down")
    with pytest.raises(ObjectStoreError):
        dead.get(key, sha)
    with pytest.raises(ObjectStoreError):
        dead.exists(key)

"""Disposable MinIO proof: app writes, a store with no shared filesystem reads back by key.

Skipped unless Docker, boto3 and the minio image are usable. Never touches hosted resources.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import time
import uuid

import pytest

pytest.importorskip("boto3")
if shutil.which("docker") is None:
    pytest.skip("docker not available", allow_module_level=True)

from services.object_store import ObjectMismatchError, S3ObjectStore  # noqa: E402


@pytest.fixture()
def minio():
    name = f"minio-test-{uuid.uuid4().hex[:8]}"
    run = subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "-p", "127.0.0.1::9000",
         "-e", "MINIO_ROOT_USER=testuser", "-e", "MINIO_ROOT_PASSWORD=testpassword",
         "minio/minio", "server", "/data"],
        capture_output=True, text=True,
    )  # fmt: skip
    if run.returncode != 0:
        pytest.skip(f"cannot start minio: {run.stderr[:100]}")
    try:
        port = subprocess.check_output(["docker", "port", name, "9000/tcp"], text=True)
        endpoint = "http://127.0.0.1:" + port.strip().splitlines()[0].rsplit(":", 1)[1]
        time.sleep(3)
        yield endpoint
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def _store(endpoint):
    return S3ObjectStore(
        bucket="t", endpoint_url=endpoint, region_name="us-east-1",
        aws_access_key_id="testuser", aws_secret_access_key="testpassword",
    )  # fmt: skip


def test_app_writes_worker_reads(minio):
    app, worker = _store(minio), _store(minio)
    app._s3.create_bucket(Bucket="t")
    data = b"%PDF-1.4 minio"
    sha = hashlib.sha256(data).hexdigest()
    key = f"t1/{sha[:2]}/{sha}.pdf"
    app.put_if_absent(key, data)
    app.put_if_absent(key, data)
    assert worker.get(key, sha) == data
    with pytest.raises(ObjectMismatchError):
        app.put_if_absent(key, b"%PDF-other")

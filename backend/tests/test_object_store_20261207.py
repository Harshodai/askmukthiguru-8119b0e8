"""Object-store port: local round-trip, verify-on-read, key safety, tenant isolation, S3 fake."""

from __future__ import annotations

import hashlib

import pytest

from services.object_store import (
    LocalObjectStore,
    ObjectMismatchError,
    ObjectStoreError,
    S3ObjectStore,
    get_object_store,
    validate_key,
)

DATA = b"%PDF-1.4 hello"
SHA = hashlib.sha256(DATA).hexdigest()
KEY = f"t1/{SHA[:2]}/{SHA}.pdf"


def test_local_roundtrip_and_idempotent_put(tmp_path):
    s = LocalObjectStore(tmp_path)
    assert s.put_if_absent(KEY, DATA) == SHA
    assert s.put_if_absent(KEY, DATA) == SHA  # same bytes again: no error
    assert s.exists(KEY) and s.get(KEY, SHA) == DATA
    assert list((tmp_path / "t1" / ".incoming").iterdir()) == []  # staging cleaned
    s.delete(KEY)
    assert not s.exists(KEY)


def test_local_existing_different_bytes_refused_and_not_overwritten(tmp_path):
    s = LocalObjectStore(tmp_path)
    s.put_if_absent(KEY, DATA)
    with pytest.raises(ObjectMismatchError):
        s.put_if_absent(KEY, b"%PDF-other")
    assert (tmp_path / KEY).read_bytes() == DATA


def test_get_verifies_sha_on_read(tmp_path):
    s = LocalObjectStore(tmp_path)
    s.put_if_absent(KEY, DATA)
    (tmp_path / KEY).write_bytes(b"tampered")
    with pytest.raises(ObjectMismatchError):
        s.get(KEY, SHA)


@pytest.mark.parametrize(
    "bad",
    ["", "../x/y", "t/../../etc", "/abs/k", "t//k", "t/.hidden", "onlyone", "t/a\\b", "t/a\x00"],
)
def test_traversal_and_malformed_keys_refused(tmp_path, bad):
    with pytest.raises(ObjectStoreError):
        validate_key(bad)
    with pytest.raises(ObjectStoreError):
        LocalObjectStore(tmp_path).put_if_absent(bad, DATA)


def test_tenant_isolation_of_keys(tmp_path):
    s = LocalObjectStore(tmp_path)
    other = KEY.replace("t1/", "t2/", 1)
    s.put_if_absent(KEY, DATA)
    assert not s.exists(other)
    assert (tmp_path / "t1").is_dir() and not (tmp_path / "t2").exists()


class _Err(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class FakeS3:
    def __init__(self):
        self.objs: dict[str, bytes] = {}
        self.fail = False

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch, ChecksumSHA256):
        assert IfNoneMatch == "*"
        if self.fail:
            raise _Err("InternalError")
        if Key in self.objs:
            raise _Err("PreconditionFailed")
        self.objs[Key] = Body

    def get_object(self, *, Bucket, Key):
        import io

        if Key not in self.objs:
            raise _Err("NoSuchKey")
        return {"Body": io.BytesIO(self.objs[Key])}

    def head_object(self, *, Bucket, Key):
        if Key not in self.objs:
            raise _Err("404")

    def delete_object(self, *, Bucket, Key):
        self.objs.pop(Key, None)


def test_s3_backend_with_fake_client():
    fake = FakeS3()
    s = S3ObjectStore(bucket="b", client=fake)
    assert s.put_if_absent(KEY, DATA) == SHA
    assert s.put_if_absent(KEY, DATA) == SHA  # idempotent via PreconditionFailed + compare
    with pytest.raises(ObjectMismatchError):
        s.put_if_absent(KEY, b"%PDF-other")
    assert s.exists(KEY) and s.get(KEY, SHA) == DATA
    fake.objs[KEY] = b"tampered"
    with pytest.raises(ObjectMismatchError):
        s.get(KEY, SHA)
    s.delete(KEY)
    assert not s.exists(KEY)
    with pytest.raises(ObjectStoreError):
        s.put_if_absent("../x/y", DATA)


def test_s3_store_down_fails_closed():
    fake = FakeS3()
    fake.fail = True
    with pytest.raises(ObjectStoreError):
        S3ObjectStore(bucket="b", client=fake).put_if_absent(KEY, DATA)


def test_selection_and_missing_boto3(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace as NS

    cfg = NS(
        canonical_object_store_backend="local",
        canonical_pdf_storage_dir=str(tmp_path),
        canonical_object_store_bucket="b",
        canonical_object_store_endpoint_url="",
        canonical_object_store_region="",
        canonical_object_store_access_key_id="",
        canonical_object_store_secret_access_key="",
    )
    assert isinstance(get_object_store(cfg), LocalObjectStore)
    cfg.canonical_object_store_backend = "s3"
    monkeypatch.setitem(sys.modules, "boto3", None)  # simulate not installed
    with pytest.raises(ObjectStoreError, match="boto3"):
        get_object_store(cfg)
    cfg.canonical_object_store_backend = "bogus"
    with pytest.raises(ObjectStoreError):
        get_object_store(cfg)

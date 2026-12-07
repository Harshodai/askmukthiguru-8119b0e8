"""The PDF inventory is scoped, read-only, and never treats absence as deletion authority."""

import hashlib
import os
from types import SimpleNamespace

import pytest

from ingest.pdf_reconciliation import inspect_pdf_object


class Registry:
    def __init__(self, rows):
        self.rows = rows
        self.filters = []

    def table(self, name):
        assert name == "pdf_source_objects"
        return self

    def select(self, fields):
        return self

    def eq(self, name, value):
        self.filters.append((name, value))
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


def test_unregistered_object_is_only_an_observation_and_repeatable(tmp_path):
    data = b"%PDF-1.4 test bytes"
    sha = hashlib.sha256(data).hexdigest()
    path = tmp_path / "tenant-a" / sha[:2] / f"{sha}.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    os.utime(path, (1, 1))
    registry = Registry([])
    for _ in range(2):
        assert (
            inspect_pdf_object(registry, str(tmp_path), "tenant-a", sha, min_age_s=60).status
            == "unconfirmed"
        )
        assert path.read_bytes() == data
    assert registry.filters[:2] == [("tenant_id", "tenant-a"), ("source_sha256", sha)]
    assert (
        inspect_pdf_object(Registry([{}]), str(tmp_path), "tenant-a", sha, min_age_s=60).status
        == "registered"
    )


def test_recent_and_malformed_objects_are_not_candidates(tmp_path):
    sha = hashlib.sha256(b"correct").hexdigest()
    path = tmp_path / "tenant-a" / sha[:2] / f"{sha}.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"wrong")
    assert (
        inspect_pdf_object(Registry([]), str(tmp_path), "tenant-a", sha, min_age_s=60).status
        == "too_recent"
    )
    os.utime(path, (1, 1))
    assert (
        inspect_pdf_object(Registry([]), str(tmp_path), "tenant-a", sha, min_age_s=60).status
        == "invalid_object"
    )
    assert path.read_bytes() == b"wrong"


def test_registration_after_lookup_cannot_delete_object(tmp_path):
    data = b"%PDF-1.4 concurrent registration"
    sha = hashlib.sha256(data).hexdigest()
    path = tmp_path / "tenant-a" / sha[:2] / f"{sha}.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    os.utime(path, (1, 1))
    registry = Registry([])
    assert (
        inspect_pdf_object(registry, str(tmp_path), "tenant-a", sha, min_age_s=60).status
        == "unconfirmed"
    )
    registry.rows = [{}]  # the earlier RPC can commit after the absent-row observation
    assert (
        inspect_pdf_object(registry, str(tmp_path), "tenant-a", sha, min_age_s=60).status
        == "registered"
    )
    assert path.read_bytes() == data


def test_symlinked_tenant_directory_is_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "tenant-a").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        inspect_pdf_object(Registry([]), str(tmp_path), "tenant-a", "a" * 64, min_age_s=60)


@pytest.mark.parametrize("age", [0, -1, float("nan"), float("inf")])
def test_age_must_be_finite_and_positive(tmp_path, age):
    with pytest.raises(ValueError):
        inspect_pdf_object(Registry([]), str(tmp_path), "tenant-a", "a" * 64, min_age_s=age)


def test_registry_failure_is_not_reported_as_unconfirmed(tmp_path):
    data = b"%PDF-1.4 registry failure"
    sha = hashlib.sha256(data).hexdigest()
    path = tmp_path / "tenant-a" / sha[:2] / f"{sha}.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    os.utime(path, (1, 1))

    class FailedRegistry(Registry):
        def execute(self):
            raise RuntimeError("registry unavailable")

    with pytest.raises(RuntimeError, match="registry unavailable"):
        inspect_pdf_object(FailedRegistry([]), str(tmp_path), "tenant-a", sha, min_age_s=60)
    assert path.read_bytes() == data


@pytest.mark.parametrize("tenant,sha", [("../outside", "a" * 64), ("a", "../bad")])
def test_invalid_scope_rejected(tmp_path, tenant, sha):
    with pytest.raises(ValueError):
        inspect_pdf_object(Registry([]), str(tmp_path), tenant, sha, min_age_s=1)

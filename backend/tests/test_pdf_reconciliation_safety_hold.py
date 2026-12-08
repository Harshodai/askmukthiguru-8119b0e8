"""Destructive collection stays opt-in and fails closed without the v4 fence."""

from types import SimpleNamespace

import pytest

from ingest.pdf_reconciliation import collect_orphans, recover_stale_claims


def test_apply_fails_closed_before_database_or_filesystem_access(tmp_path):
    with pytest.raises(RuntimeError, match="deletion disabled"):
        collect_orphans(None, str(tmp_path), "tenant-a", apply=True)
    assert list(tmp_path.iterdir()) == []


def test_explicit_enable_without_v4_fence_fails_closed(tmp_path):
    with pytest.raises(RuntimeError, match="fence migration"):
        collect_orphans(None, str(tmp_path), "tenant-a", apply=True, deletion_enabled=True)
    assert list(tmp_path.iterdir()) == []

    class V3Client:
        def rpc(self, name, _params):
            assert name == "pdf_orphan_fence_version"
            return SimpleNamespace(execute=lambda: SimpleNamespace(data=3))

    with pytest.raises(RuntimeError, match="fence migration"):
        collect_orphans(V3Client(), str(tmp_path), "tenant-a", apply=True, deletion_enabled=True)
    with pytest.raises(RuntimeError, match="fence migration"):
        recover_stale_claims(
            V3Client(), str(tmp_path), "tenant-a", apply=True, recovery_enabled=True
        )


def test_recovery_apply_does_not_release_ambiguous_claim(tmp_path):
    with pytest.raises(RuntimeError, match="recovery disabled"):
        recover_stale_claims(None, str(tmp_path), "tenant-a", apply=True)
    assert list(tmp_path.iterdir()) == []

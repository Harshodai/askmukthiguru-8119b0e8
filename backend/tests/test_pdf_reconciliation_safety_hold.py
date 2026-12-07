"""Destructive collection stays unavailable until upload generations are fenced."""

import pytest

from ingest.pdf_reconciliation import collect_orphans


def test_apply_fails_closed_before_database_or_filesystem_access(tmp_path):
    with pytest.raises(RuntimeError, match="deletion disabled"):
        collect_orphans(None, str(tmp_path), "tenant-a", apply=True)
    assert list(tmp_path.iterdir()) == []

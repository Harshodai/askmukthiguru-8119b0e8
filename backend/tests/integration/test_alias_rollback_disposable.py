"""Alias rollback against a real Qdrant (set QDRANT_ALIAS_TEST_URL; skipped otherwise)."""

from __future__ import annotations

import os

import pytest
from qdrant_client import QdrantClient
from qdrant_client.http import models

from services.first_person_release import FirstPersonReleaseError
from services.qdrant_aliases import QdrantAliasError, QdrantAliasManager

URL = os.environ.get("QDRANT_ALIAS_TEST_URL")
pytestmark = pytest.mark.skipif(not URL, reason="QDRANT_ALIAS_TEST_URL not set")


def _col(c: QdrantClient, name: str, vec: float) -> None:
    c.recreate_collection(name, vectors_config=models.VectorParams(size=2, distance="Cosine"))
    c.upsert(name, [models.PointStruct(id=1, vector=[vec, 1.0], payload={"n": name})])


def test_rollback_cas_and_arbitrary_target_on_real_qdrant(tmp_path, monkeypatch):
    c = QdrantClient(url=URL)
    for n, v in (("rb_v1", 0.1), ("rb_v2", 0.2), ("rb_v3", 0.3)):
        _col(c, n, v)
    mgr = QdrantAliasManager(client=c, ledger_path=str(tmp_path / "l.json"))
    # Seed the serving history v1 -> v2 through the unchecked primitive (packets are
    # covered in test_promotion_packet_gate; this test is about alias/ledger behavior).
    mgr._swap_alias_unchecked("rb_alias", "rb_v1")
    mgr._swap_alias_unchecked("rb_alias", "rb_v2")
    mgr._swap_alias_unchecked("rb_alias", "rb_v3")

    # Arbitrary / non-immediate target without packet: refused, alias unchanged.
    with pytest.raises(FirstPersonReleaseError):
        mgr.rollback_alias("rb_alias", "rb_v1")
    assert mgr.get_alias_target("rb_alias") == "rb_v3"

    # CAS: alias moved since the caller looked -> refused.
    with pytest.raises(QdrantAliasError, match="moved"):
        mgr._swap_alias_unchecked(
            "rb_alias", "rb_v2", expected_current="rb_v1", check_expected_current=True
        )
    assert mgr.get_alias_target("rb_alias") == "rb_v3"

    # Immediate predecessor with matching fingerprint: allowed.
    assert mgr.rollback_alias("rb_alias", "rb_v2")["status"] == "success"
    assert mgr.get_alias_target("rb_alias") == "rb_v2"

    # Content drift of the predecessor after it was recorded -> packet required again.
    c.upsert("rb_v1", [models.PointStruct(id=2, vector=[0.9, 0.1], payload={})])
    with pytest.raises(FirstPersonReleaseError):
        mgr.rollback_alias("rb_alias", "rb_v1")

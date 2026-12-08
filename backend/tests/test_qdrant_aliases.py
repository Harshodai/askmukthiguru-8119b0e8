"""
Unit tests for QdrantAliasManager.
"""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from qdrant_client.http import models

import services.qdrant_aliases as _qdrant_aliases_mod
from services.first_person_release import FirstPersonReleaseError
from services.qdrant_aliases import QdrantAliasError, QdrantAliasManager


def _fake_fp(name: str) -> dict:
    return {
        "collection": name,
        "points": 3,
        "ids_sha256": hashlib.sha256(f"ids:{name}".encode()).hexdigest(),
        "points_sha256": hashlib.sha256(f"pts:{name}".encode()).hexdigest(),
    }


class _FakeLedgerTable:
    """In-memory stand-in for the PostgREST chain on public.governance_audit_ledger."""

    def __init__(self, store, op=None, row=None):
        self.store, self.op, self.row, self.filters, self.rng = store, op, row, [], None

    def insert(self, row):
        return _FakeLedgerTable(self.store, "insert", row)

    def select(self, _cols):
        return _FakeLedgerTable(self.store, "select")

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def order(self, _key):
        return self

    def range(self, start, end):
        self.rng = (start, end)
        return self

    def execute(self):
        if self.op == "insert":
            row = {"id": len(self.store) + 1, **json.loads(json.dumps(self.row))}
            self.store.append(row)
            return SimpleNamespace(data=[row])
        rows = [r for r in self.store if all(r.get(k) == v for k, v in self.filters)]
        if self.rng:
            rows = rows[self.rng[0] : self.rng[1] + 1]
        return SimpleNamespace(data=rows)


class _FakeLedgerClient:
    def __init__(self):
        self.store: list[dict] = []

    def table(self, name):
        assert name == "governance_audit_ledger"
        return _FakeLedgerTable(self.store)


@pytest.fixture(autouse=True)
def ledger_db(monkeypatch):
    """Default ledger is the durable Supabase table (decision 2026-12-08); tests use a fake."""
    fake = _FakeLedgerClient()
    monkeypatch.setattr(_qdrant_aliases_mod.governance_ledger, "default_client", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def _stub_packet_gate(monkeypatch):
    """Swap mechanics are tested here; the packet gate itself is in test_promotion_packet_gate.py."""
    import services.first_person_release as release

    monkeypatch.setattr(release, "verify_promotion_packet", lambda *_a, **_k: None)
    monkeypatch.setattr(
        QdrantAliasManager, "_target_fingerprint", lambda self, name: _fake_fp(name)
    )


@pytest.fixture
def mock_qdrant_client():
    client = MagicMock()
    # Mock get_aliases()
    alias1 = models.AliasDescription(
        alias_name="spiritual_wisdom", collection_name="spiritual_wisdom_v1"
    )
    alias2 = models.AliasDescription(alias_name="first_person", collection_name="first_person_v1")
    client.get_aliases.return_value = models.CollectionsAliasesResponse(aliases=[alias1, alias2])

    # Mock get_collection_aliases()
    client.get_collection_aliases.return_value = models.CollectionsAliasesResponse(aliases=[alias1])

    # Mock get_collections()
    col1 = MagicMock(name="spiritual_wisdom_v1")
    col1.name = "spiritual_wisdom_v1"
    col2 = MagicMock(name="first_person_v1")
    col2.name = "first_person_v1"
    client.get_collections.return_value = MagicMock(collections=[col1, col2])

    # Mock update_collection_aliases()
    client.update_collection_aliases.return_value = True

    return client


def test_list_and_get_alias_target(mock_qdrant_client):
    manager = QdrantAliasManager(client=mock_qdrant_client)
    aliases = manager.list_aliases()
    assert aliases == {
        "spiritual_wisdom": "spiritual_wisdom_v1",
        "first_person": "first_person_v1",
    }
    assert manager.get_alias_target("spiritual_wisdom") == "spiritual_wisdom_v1"
    assert manager.get_alias_target("nonexistent") is None


def test_get_aliases_for_collection(mock_qdrant_client):
    manager = QdrantAliasManager(client=mock_qdrant_client)
    res = manager.get_aliases_for_collection("spiritual_wisdom_v1")
    assert res == ["spiritual_wisdom"]
    mock_qdrant_client.get_collection_aliases.assert_called_once_with("spiritual_wisdom_v1")


def test_atomic_alias_swap_existing_alias(mock_qdrant_client):
    manager = QdrantAliasManager(client=mock_qdrant_client)

    # After swap, manager.get_alias_target will be called to verify
    # So we simulate get_aliases returning the updated alias
    def side_effect_get_aliases():
        return models.CollectionsAliasesResponse(
            aliases=[
                models.AliasDescription(
                    alias_name="spiritual_wisdom",
                    collection_name="spiritual_wisdom_v2",
                )
            ]
        )

    # First call returns v1, second call (verification) returns v2
    mock_qdrant_client.get_aliases.side_effect = [
        models.CollectionsAliasesResponse(
            aliases=[
                models.AliasDescription(
                    alias_name="spiritual_wisdom",
                    collection_name="spiritual_wisdom_v1",
                )
            ]
        ),
        side_effect_get_aliases(),
    ]

    res = manager.atomic_alias_swap(
        "spiritual_wisdom", "spiritual_wisdom_v2", promotion_packet="packet"
    )
    assert res["status"] == "success"
    assert res["previous_collection"] == "spiritual_wisdom_v1"
    assert res["collection_name"] == "spiritual_wisdom_v2"

    # Verify atomic delete + create operations were passed
    mock_qdrant_client.update_collection_aliases.assert_called_once()
    ops = mock_qdrant_client.update_collection_aliases.call_args[1]["change_aliases_operations"]
    assert len(ops) == 2
    assert isinstance(ops[0], models.DeleteAliasOperation)
    assert ops[0].delete_alias.alias_name == "spiritual_wisdom"
    assert isinstance(ops[1], models.CreateAliasOperation)
    assert ops[1].create_alias.alias_name == "spiritual_wisdom"
    assert ops[1].create_alias.collection_name == "spiritual_wisdom_v2"


def test_atomic_alias_swap_new_alias(mock_qdrant_client):
    manager = QdrantAliasManager(client=mock_qdrant_client)

    mock_qdrant_client.get_aliases.side_effect = [
        models.CollectionsAliasesResponse(aliases=[]),
        models.CollectionsAliasesResponse(
            aliases=[
                models.AliasDescription(
                    alias_name="brand_new_alias",
                    collection_name="col_new",
                )
            ]
        ),
    ]

    res = manager.atomic_alias_swap("brand_new_alias", "col_new", promotion_packet="packet")
    assert res["status"] == "success"
    assert res["previous_collection"] is None
    assert res["collection_name"] == "col_new"

    ops = mock_qdrant_client.update_collection_aliases.call_args[1]["change_aliases_operations"]
    assert len(ops) == 1
    assert isinstance(ops[0], models.CreateAliasOperation)
    assert ops[0].create_alias.collection_name == "col_new"


def test_atomic_alias_swap_nonexistent_target_raises(mock_qdrant_client):
    manager = QdrantAliasManager(client=mock_qdrant_client)
    mock_qdrant_client.get_collection.side_effect = Exception("Collection not found")

    with pytest.raises(ValueError, match="does not exist"):
        manager.atomic_alias_swap("some_alias", "ghost_col", promotion_packet="packet")


def test_atomic_alias_swap_no_op_when_already_pointing(mock_qdrant_client):
    manager = QdrantAliasManager(client=mock_qdrant_client)
    # Target is already spiritual_wisdom_v1
    res = manager.atomic_alias_swap(
        "spiritual_wisdom", "spiritual_wisdom_v1", promotion_packet="packet"
    )
    assert res["status"] == "unchanged"
    mock_qdrant_client.update_collection_aliases.assert_not_called()


def test_rollback_alias(mock_qdrant_client, tmp_path):
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(
        json.dumps(
            [
                {
                    "alias": "spiritual_wisdom",
                    "from": "spiritual_wisdom_v0",
                    "to": "spiritual_wisdom_v1",
                    "at": "t1",
                    "from_fingerprint": _fake_fp("spiritual_wisdom_v0"),
                    "to_fingerprint": _fake_fp("spiritual_wisdom_v1"),
                }
            ]
        )
    )
    manager = QdrantAliasManager(client=mock_qdrant_client, ledger_path=str(ledger_path))
    manager._swap_alias_unchecked = MagicMock(
        return_value={"status": "success", "rolled_back": True}
    )

    res = manager.rollback_alias("spiritual_wisdom", "spiritual_wisdom_v0")
    assert res["status"] == "success"
    manager._swap_alias_unchecked.assert_called_once_with(
        alias_name="spiritual_wisdom",
        new_target_collection="spiritual_wisdom_v0",
        to_fingerprint=_fake_fp("spiritual_wisdom_v0"),
        expected_current="spiritual_wisdom_v1",
        check_expected_current=True,
    )


def test_create_shadow_collection(mock_qdrant_client):
    manager = QdrantAliasManager(client=mock_qdrant_client)

    # Mock get_collection params
    col_info = MagicMock()
    col_info.config.params.vectors = {"dense": MagicMock()}
    col_info.config.params.sparse_vectors = None
    col_info.config.quantization_config = None
    col_info.config.hnsw_config = None
    col_info.config.optimizer_config = None
    col_info.config.wal_config = None
    mock_qdrant_client.get_collection.return_value = col_info

    shadow_name = manager.create_shadow_collection("spiritual_wisdom", suffix="test_shadow")
    assert shadow_name == "spiritual_wisdom_test_shadow"

    mock_qdrant_client.create_collection.assert_called_once()
    assert mock_qdrant_client.create_payload_index.call_count >= 10


def test_atomic_alias_swap_appends_ledger_entry(mock_qdrant_client, tmp_path):
    ledger_path = tmp_path / "ledger.json"
    manager = QdrantAliasManager(client=mock_qdrant_client, ledger_path=str(ledger_path))

    mock_qdrant_client.get_aliases.side_effect = [
        models.CollectionsAliasesResponse(
            aliases=[
                models.AliasDescription(
                    alias_name="spiritual_wisdom",
                    collection_name="spiritual_wisdom_v1",
                )
            ]
        ),
        models.CollectionsAliasesResponse(
            aliases=[
                models.AliasDescription(
                    alias_name="spiritual_wisdom",
                    collection_name="spiritual_wisdom_v2",
                )
            ]
        ),
    ]

    manager.atomic_alias_swap("spiritual_wisdom", "spiritual_wisdom_v2", promotion_packet="packet")

    assert ledger_path.exists()
    entries = json.loads(ledger_path.read_text())
    assert len(entries) == 1
    assert entries[0]["alias"] == "spiritual_wisdom"
    assert entries[0]["from"] == "spiritual_wisdom_v1"
    assert entries[0]["to"] == "spiritual_wisdom_v2"
    assert entries[0]["from_fingerprint"] == _fake_fp("spiritual_wisdom_v1")
    assert entries[0]["to_fingerprint"] == _fake_fp("spiritual_wisdom_v2")
    assert "at" in entries[0]


def test_atomic_alias_swap_no_op_does_not_append_ledger(mock_qdrant_client, tmp_path):
    ledger_path = tmp_path / "ledger.json"
    manager = QdrantAliasManager(client=mock_qdrant_client, ledger_path=str(ledger_path))

    manager.atomic_alias_swap("spiritual_wisdom", "spiritual_wisdom_v1", promotion_packet="packet")

    assert not ledger_path.exists()


def test_rollback_alias_reads_previous_collection_from_ledger(mock_qdrant_client, tmp_path):
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(
        json.dumps(
            [
                {
                    "alias": "spiritual_wisdom",
                    "from": "spiritual_wisdom_v0",
                    "to": "spiritual_wisdom_v1",
                    "at": "t1",
                    "from_fingerprint": _fake_fp("spiritual_wisdom_v0"),
                    "to_fingerprint": _fake_fp("spiritual_wisdom_v1"),
                },
                {
                    "alias": "spiritual_wisdom",
                    "from": "spiritual_wisdom_v1",
                    "to": "spiritual_wisdom_v2",
                    "at": "t2",
                    "from_fingerprint": _fake_fp("spiritual_wisdom_v1"),
                    "to_fingerprint": _fake_fp("spiritual_wisdom_v2"),
                },
            ]
        )
    )
    mock_qdrant_client.get_aliases.return_value = models.CollectionsAliasesResponse(
        aliases=[
            models.AliasDescription(
                alias_name="spiritual_wisdom", collection_name="spiritual_wisdom_v2"
            )
        ]
    )
    manager = QdrantAliasManager(client=mock_qdrant_client, ledger_path=str(ledger_path))
    manager._swap_alias_unchecked = MagicMock(return_value={"status": "success"})

    manager.rollback_alias("spiritual_wisdom")

    manager._swap_alias_unchecked.assert_called_once_with(
        alias_name="spiritual_wisdom",
        new_target_collection="spiritual_wisdom_v1",
        to_fingerprint=_fake_fp("spiritual_wisdom_v1"),
        expected_current="spiritual_wisdom_v2",
        check_expected_current=True,
    )


def test_rollback_alias_refuses_arbitrary_target_without_packet(mock_qdrant_client, tmp_path):
    ledger_path = tmp_path / "ledger.json"
    ledger_path.write_text(
        json.dumps(
            [
                {
                    "alias": "spiritual_wisdom",
                    "from": "spiritual_wisdom_v0",
                    "to": "spiritual_wisdom_v1",
                    "at": "t1",
                    "from_fingerprint": _fake_fp("spiritual_wisdom_v0"),
                    "to_fingerprint": _fake_fp("spiritual_wisdom_v1"),
                }
            ]
        )
    )
    manager = QdrantAliasManager(client=mock_qdrant_client, ledger_path=str(ledger_path))

    with pytest.raises(FirstPersonReleaseError, match="promotion_packet"):
        manager.rollback_alias("spiritual_wisdom", "unverified_collection")
    mock_qdrant_client.update_collection_aliases.assert_not_called()


def test_rollback_alias_raises_when_no_ledger_entry_and_no_explicit_target(
    mock_qdrant_client, tmp_path
):
    ledger_path = tmp_path / "ledger.json"
    manager = QdrantAliasManager(client=mock_qdrant_client, ledger_path=str(ledger_path))

    with pytest.raises(QdrantAliasError):
        manager.rollback_alias("spiritual_wisdom")


def test_cleanup_old_collections_protects_all_alias_targets(mock_qdrant_client):
    manager = QdrantAliasManager(client=mock_qdrant_client)

    cols = []
    for suffix in ["v20260901", "v20260902", "v20260903", "v20260904", "v20260905"]:
        c = MagicMock(name=f"spiritual_wisdom_{suffix}")
        c.name = f"spiritual_wisdom_{suffix}"
        cols.append(c)
    mock_qdrant_client.get_collections.return_value = MagicMock(collections=cols)

    # spiritual_wisdom alias points to v905 (the newest), but a SECOND alias
    # (e.g. a pinned "stable" pointer) still targets the old v903 -- which
    # keep_last_n=2 would otherwise mark as a deletion candidate.
    mock_qdrant_client.get_aliases.return_value = models.CollectionsAliasesResponse(
        aliases=[
            models.AliasDescription(
                alias_name="spiritual_wisdom", collection_name="spiritual_wisdom_v20260905"
            ),
            models.AliasDescription(
                alias_name="spiritual_wisdom_stable", collection_name="spiritual_wisdom_v20260903"
            ),
        ]
    )

    deleted = manager.cleanup_old_collections(
        alias_name="spiritual_wisdom", keep_last_n=2, dry_run=True
    )

    # v903 must be protected because another alias still points to it, even
    # though it is outside the keep_last_n=2 window for "spiritual_wisdom".
    assert "spiritual_wisdom_v20260903" not in deleted
    assert deleted == ["spiritual_wisdom_v20260901", "spiritual_wisdom_v20260902"]


def test_cleanup_old_collections_protects_active_target(mock_qdrant_client):
    manager = QdrantAliasManager(client=mock_qdrant_client)

    # Setup 5 versions, where v5 is active alias target
    c1 = MagicMock(name="spiritual_wisdom_v20260901")
    c1.name = "spiritual_wisdom_v20260901"
    c2 = MagicMock(name="spiritual_wisdom_v20260902")
    c2.name = "spiritual_wisdom_v20260902"
    c3 = MagicMock(name="spiritual_wisdom_v20260903")
    c3.name = "spiritual_wisdom_v20260903"
    c4 = MagicMock(name="spiritual_wisdom_v20260904")
    c4.name = "spiritual_wisdom_v20260904"
    c5 = MagicMock(name="spiritual_wisdom_v20260905")
    c5.name = "spiritual_wisdom_v20260905"

    mock_qdrant_client.get_collections.return_value = MagicMock(collections=[c1, c2, c3, c4, c5])
    # spiritual_wisdom alias points to c5
    mock_qdrant_client.get_aliases.return_value = models.CollectionsAliasesResponse(
        aliases=[
            models.AliasDescription(
                alias_name="spiritual_wisdom",
                collection_name="spiritual_wisdom_v20260905",
            )
        ]
    )

    # Dry run keeping last 2
    deleted = manager.cleanup_old_collections(
        alias_name="spiritual_wisdom",
        keep_last_n=2,
        dry_run=True,
    )
    # Out of 5, keep last 2 (c4, c5). Candidates to delete are c1, c2, c3.
    assert deleted == [
        "spiritual_wisdom_v20260901",
        "spiritual_wisdom_v20260902",
        "spiritual_wisdom_v20260903",
    ]
    mock_qdrant_client.delete_collection.assert_not_called()

    # Now live run
    deleted_live = manager.cleanup_old_collections(
        alias_name="spiritual_wisdom",
        keep_last_n=2,
        dry_run=False,
    )
    assert deleted_live == deleted
    assert mock_qdrant_client.delete_collection.call_count == 3


def test_swap_and_rollback_survive_in_durable_ledger(mock_qdrant_client, ledger_db):
    """A fresh manager (as after a Railway redeploy wipes disk) still sees the bound predecessor."""
    mock_qdrant_client.get_aliases.return_value = models.CollectionsAliasesResponse(
        aliases=[models.AliasDescription(alias_name="fp", collection_name="fp_v1")]
    )

    def moved(**_kw):
        mock_qdrant_client.get_aliases.return_value = models.CollectionsAliasesResponse(
            aliases=[models.AliasDescription(alias_name="fp", collection_name="fp_v2")]
        )
        return True

    mock_qdrant_client.update_collection_aliases.side_effect = moved
    mgr = QdrantAliasManager(client=mock_qdrant_client)
    mgr._swap_alias_unchecked("fp", "fp_v2")
    assert [r["subject"] for r in ledger_db.store] == ["fp"]
    assert ledger_db.store[0]["payload"]["from"] == "fp_v1"
    assert ledger_db.store[0]["payload"]["to"] == "fp_v2"
    fresh = QdrantAliasManager(client=mock_qdrant_client)
    assert fresh._last_ledger_entry("fp")["from"] == "fp_v1"


def test_swap_refused_before_alias_moves_when_ledger_unreachable(mock_qdrant_client, monkeypatch):
    def unavailable():
        raise _qdrant_aliases_mod.governance_ledger.GovernanceLedgerUnavailable("down")

    monkeypatch.setattr(_qdrant_aliases_mod.governance_ledger, "default_client", unavailable)
    mgr = QdrantAliasManager(client=mock_qdrant_client)
    with pytest.raises(_qdrant_aliases_mod.governance_ledger.GovernanceLedgerUnavailable):
        mgr._swap_alias_unchecked("fp", "fp_v2")
    mock_qdrant_client.update_collection_aliases.assert_not_called()


def test_rollback_refused_when_ledger_unreachable(mock_qdrant_client, monkeypatch):
    def unavailable():
        raise _qdrant_aliases_mod.governance_ledger.GovernanceLedgerUnavailable("down")

    monkeypatch.setattr(_qdrant_aliases_mod.governance_ledger, "default_client", unavailable)
    mgr = QdrantAliasManager(client=mock_qdrant_client)
    with pytest.raises(_qdrant_aliases_mod.governance_ledger.GovernanceLedgerUnavailable):
        mgr.rollback_alias("fp")
    mock_qdrant_client.update_collection_aliases.assert_not_called()


def test_legacy_ledger_file_import_is_idempotent(mock_qdrant_client, ledger_db, tmp_path):
    legacy = tmp_path / "old.json"
    legacy.write_text(
        json.dumps([{"alias": "fp", "from": "fp_v0", "to": "fp_v1", "at": "2026-11-01T00:00:00"}])
    )
    mgr = QdrantAliasManager(client=mock_qdrant_client)
    assert mgr.import_legacy_ledger_file(str(legacy)) == 1
    assert mgr.import_legacy_ledger_file(str(legacy)) == 0
    assert mgr._last_ledger_entry("fp")["from"] == "fp_v0"

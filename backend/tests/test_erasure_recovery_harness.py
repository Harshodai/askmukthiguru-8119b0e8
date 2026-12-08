"""Fail-closed checks for receipt-backed disposable erasure recovery."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.integration.erasure_recovery_harness import read_completed_receipt

RECEIPT_ID = "81818181-0000-4000-8000-000000000099"
USER_ID = "81818181-3333-4333-8333-333333333333"


class _ReceiptQuery:
    def __init__(self, row):
        self.row = row

    def select(self, _columns):
        return self

    def eq(self, _column, _value):
        return self

    def limit(self, _limit):
        return self

    def execute(self):
        return SimpleNamespace(data=[] if self.row is None else [self.row])


class _Database:
    def __init__(self, row):
        self.row = row

    def table(self, _name):
        return _ReceiptQuery(self.row)


def _receipt(**overrides):
    row = {
        "id": RECEIPT_ID,
        "user_id": USER_ID,
        "tenant_id": "*",
        "status": "completed",
        "store_counts": {"qdrant_global_memory": 0, "neo4j_global_memory": 1},
    }
    row.update(overrides)
    return row


def test_reads_only_a_well_scoped_completed_receipt_with_store_evidence():
    receipt = _receipt()

    assert read_completed_receipt(_Database(receipt), RECEIPT_ID, USER_ID) == receipt


@pytest.mark.parametrize(
    "receipt",
    [
        None,
        _receipt(status="partial_failure"),
        _receipt(user_id="81818181-4444-4444-8444-444444444444"),
        _receipt(tenant_id="tenant-a"),
        _receipt(store_counts={}),
        _receipt(store_counts={"qdrant_global_memory": -1}),
        _receipt(store_counts={"qdrant_global_memory": True}),
        _receipt(store_counts={"": 1}),
    ],
)
def test_rejects_incomplete_or_mis_scoped_receipt(receipt):
    with pytest.raises(RuntimeError):
        read_completed_receipt(_Database(receipt), RECEIPT_ID, USER_ID)


@pytest.mark.parametrize("identifier", ["not-a-uuid", "", None])
def test_rejects_non_uuid_receipt_or_subject(identifier):
    with pytest.raises(RuntimeError, match="must be UUIDs"):
        read_completed_receipt(_Database(_receipt()), identifier, USER_ID)

    with pytest.raises(RuntimeError, match="must be UUIDs"):
        read_completed_receipt(_Database(_receipt()), RECEIPT_ID, identifier)

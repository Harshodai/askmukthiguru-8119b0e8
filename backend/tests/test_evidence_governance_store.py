import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.evidence_governance import EvidenceGovernanceStore, EvidenceGovernanceUnavailable


def _row():
    return {
        "evidence_id": "v1",
        "source_id": "source",
        "text": "A  teaching",
        "speaker_verified": False,
        "rights_status": "licensed",
        "retrieval_source": "canonical",
        "content_hash": hashlib.sha256(b"A  teaching").hexdigest(),
        "provenance": {"tenant_id": "tenant", "corpus_id": "corpus"},
    }


@pytest.mark.parametrize(
    "change",
    [
        {"speaker_verified": "true"},
        {"text": "A teaching"},
        {"rights_status": "unverified"},
        {"provenance": {"tenant_id": "other", "corpus_id": "corpus"}},
        {"evidence_id": "another"},
    ],
)
def test_resolver_rejects_invalid_server_row(change):
    client = Mock()
    client.rpc.return_value.execute.return_value.data = [{**_row(), **change}]
    with pytest.raises(EvidenceGovernanceUnavailable):
        EvidenceGovernanceStore(client).resolve(["v1"], tenant_id="tenant", corpus_id="corpus")


def test_resolver_uses_only_current_canonical_data():
    client = Mock()
    client.rpc.return_value.execute.return_value.data = [_row()]
    candidates = EvidenceGovernanceStore(client).resolve(
        ["v1", "withdrawn"], tenant_id="tenant", corpus_id="corpus"
    )
    assert list(candidates) == ["v1"]
    assert candidates["v1"].text == "A  teaching"
    assert candidates["v1"].speaker_verified is False
    client.rpc.assert_called_once_with(
        "resolve_active_evidence",
        {
            "p_ids": ["v1", "withdrawn"],
            "p_corpus_id": "corpus",
            "p_tenant_id": "tenant",
        },
    )


def test_worker_records_failure_without_acknowledging():
    receipt = {"id": 17, "delivery_token": "lease"}
    client = Mock()
    client.rpc.return_value.execute.side_effect = [
        SimpleNamespace(data=[receipt]),
        SimpleNamespace(data=True),
    ]
    handler = Mock(side_effect=RuntimeError("projection failed"))
    with pytest.raises(RuntimeError, match="projection failed"):
        EvidenceGovernanceStore(client).dispatch_one("memgraph", handler)
    handler.assert_called_once_with(receipt)
    assert [c.args[0] for c in client.rpc.call_args_list] == [
        "claim_evidence_delivery",
        "fail_evidence_delivery",
    ]

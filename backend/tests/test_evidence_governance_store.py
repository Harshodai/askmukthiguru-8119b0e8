import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from domain.evidence_contract import CanonicalEvidenceRecord, SourceType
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


def _span(*, evidence_id: str, source_type: SourceType, text: str, **fields):
    return CanonicalEvidenceRecord(
        evidence_id=evidence_id,
        source_id="fixture-source",
        source_type=source_type,
        source_title="Synthetic locator contract",
        canonical_uri="https://example.invalid/locator",
        original_text=text,
        content_hash=hashlib.sha256(text.encode()).hexdigest(),
        **fields,
    )


def test_register_source_preserves_supported_canonical_locators():
    client = Mock()
    char_span = _span(
        evidence_id="char-span",
        source_type=SourceType.DOCUMENT,
        text="hello",
        provenance={"start_char": 5, "end_char": 10, "tags": ["fixture"]},
    )
    timed_span = _span(
        evidence_id="timed-span",
        source_type=SourceType.VIDEO,
        text="timed words",
        start_time_ms=1250,
        end_time_ms=2200,
    )
    page_span = _span(
        evidence_id="page-span",
        source_type=SourceType.BOOK,
        text="page words",
        page_number=7,
    )

    EvidenceGovernanceStore(client).register_source(
        corpus_id="fixture-corpus",
        source_identity="fixture-source",
        tenant_id="fixture-tenant",
        source_checksum=hashlib.sha256(b"whole source").hexdigest(),
        spans=[char_span, timed_span, page_span],
    )

    spans = client.rpc.call_args.args[1]["p_spans"]
    assert spans[0]["start_char"] == 5
    assert spans[0]["end_char"] == 10
    assert spans[0]["locator"] == "chars:5-10"
    assert spans[0]["tags"] == ["fixture"]
    assert spans[1]["start_time_ms"] == 1250
    assert spans[1]["end_time_ms"] == 2200
    assert spans[1]["locator"] == "t:1250-2200"
    assert spans[2]["page_number"] == 7
    assert spans[2]["locator"] == "p:7"


@pytest.mark.parametrize(
    "provenance",
    [
        {"start_char": 0},
        {"start_char": True, "end_char": 5},
        {"start_char": -1, "end_char": 4},
        {"start_char": 5, "end_char": 4},
        {"start_char": 0, "end_char": 4},
        {"start_char": 0, "end_char": 2_000_001},
    ],
)
def test_register_source_rejects_invalid_character_source_coordinates(provenance):
    client = Mock()
    span = _span(
        evidence_id="bad-char-span",
        source_type=SourceType.DOCUMENT,
        text="hello",
        provenance=provenance,
    )

    with pytest.raises(ValueError, match="Character source coordinates"):
        EvidenceGovernanceStore(client).register_source(
            corpus_id="fixture-corpus",
            source_identity="fixture-source",
            tenant_id="fixture-tenant",
            source_checksum=hashlib.sha256(b"whole source").hexdigest(),
            spans=[span],
        )
    client.rpc.assert_not_called()

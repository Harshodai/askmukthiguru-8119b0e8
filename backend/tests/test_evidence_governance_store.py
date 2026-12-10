import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from domain.evidence_contract import (
    CanonicalEvidenceRecord,
    PDFPageLocator,
    SourceType,
)
from domain.first_person_context import (
    BoundaryStatus,
    CompletenessStatus,
    SourceSpan,
    SpeakerRole,
    clip_text_hash,
    make_source_span_id,
)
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


def test_register_source_binds_pdf_page_locator_to_registered_source_and_exact_text():
    client = Mock()
    text = "Exact extracted page text.\n"
    source_checksum = hashlib.sha256(b"synthetic pdf bytes").hexdigest()
    record = _span(
        evidence_id="pdf-page-v1",
        source_type=SourceType.DOCUMENT,
        text=text,
        page_number=3,
        pdf_page_locator=PDFPageLocator(
            page_number=3,
            text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            extraction={
                "extractor": "pypdf",
                "extractor_version": "6.4.1",
                "source_sha256": source_checksum,
            },
        ),
    )

    EvidenceGovernanceStore(client).register_source(
        corpus_id="fixture-corpus",
        source_identity="fixture-source",
        tenant_id="fixture-tenant",
        source_checksum=source_checksum,
        spans=[record],
    )

    [registered] = client.rpc.call_args.args[1]["p_spans"]
    assert registered["page_number"] == 3
    assert registered["locator"] == "p:3"
    assert (
        registered["pdf_page_locator"]["text_sha256"]
        == hashlib.sha256(text.encode("utf-8")).hexdigest()
    )
    assert registered["pdf_page_locator"]["extraction"]["source_sha256"] == source_checksum


@pytest.mark.parametrize("change", ["text", "source_checksum", "page_number"])
def test_register_source_rejects_mismatched_pdf_page_locator(change):
    client = Mock()
    text = "Exact extracted page text."
    source_checksum = hashlib.sha256(b"synthetic pdf bytes").hexdigest()
    values = {
        "evidence_id": "pdf-page-v1",
        "source_type": SourceType.DOCUMENT,
        "text": text,
        "page_number": 3,
        "pdf_page_locator": PDFPageLocator(
            page_number=3,
            text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            extraction={
                "extractor": "pypdf",
                "extractor_version": "6.4.1",
                "source_sha256": source_checksum,
            },
        ),
    }
    if change == "text":
        values["text"] = "Altered extracted page text."
    elif change == "page_number":
        values["page_number"] = 4
    record = _span(**values)

    with pytest.raises(ValueError, match="PDF page locator"):
        EvidenceGovernanceStore(client).register_source(
            corpus_id="fixture-corpus",
            source_identity="fixture-source",
            tenant_id="fixture-tenant",
            source_checksum=("0" * 64 if change == "source_checksum" else source_checksum),
            spans=[record],
        )
    client.rpc.assert_not_called()


def _registered_fp_span(**overrides):
    text = "A source-backed teacher passage."
    transcript_hash = hashlib.sha256(b"full synthetic transcript").hexdigest()
    video_id = "abcde123456"
    values = {
        "corpus_version": "fp-context-shadow-v1",
        "guru_id": "preethaji",
        "video_id": video_id,
        "source_asset_id": "synthetic-audio-asset",
        "evidence_id": "fp-evidence-1",
        "source_version": "1",
        "source_span_id": make_source_span_id(
            guru_id="preethaji",
            video_id=video_id,
            corpus_version="fp-context-shadow-v1",
            word_start=3,
            word_end=8,
            transcript_hash=transcript_hash,
        ),
        "parent_unit_id": "synthetic-parent",
        "turn_id": "synthetic-turn-3",
        "turn_index": 3,
        "source_span_index": 0,
        "start_ms": 1_000,
        "end_ms": 4_000,
        "word_start": 3,
        "word_end": 8,
        "speaker_id": "preethaji",
        "speaker_role": SpeakerRole.GURU,
        "speaker_verified": False,
        "source_transcript_text": text,
        "verbatim_text": text,
        "transcript_hash": transcript_hash,
        "source_text_hash": clip_text_hash(text),
        "boundary_status": BoundaryStatus.VERIFIED,
        "completeness_status": CompletenessStatus.COMPLETE,
        "rights_cleared": False,
        "domain_rights_status": "unverified",
        "caption_status": "auto_asr",
        "source_url": f"https://www.youtube.com/watch?v={video_id}",
        "source_artifact_sha256": hashlib.sha256(b"synthetic media").hexdigest(),
        "chunker_version": "boundary_v1:source_caption_cues",
        "language": "en",
        "speaker_verification_status": "pending_voice_check",
    }
    values.update(overrides)
    return SourceSpan(**values)


def _canonical_fp_record(**overrides):
    text = "A source-backed teacher passage."
    fp_span = _registered_fp_span()
    provenance = {
        "first_person_span": fp_span.model_dump(mode="json"),
        "source_artifact_sha256": fp_span.source_artifact_sha256,
    }
    values = {
        "evidence_id": "fp-evidence-1",
        "source_id": "fixture-source",
        "teacher_id": "preethaji",
        "source_type": SourceType.VIDEO,
        "source_title": "Synthetic video",
        "canonical_uri": "https://www.youtube.com/watch?v=abcde123456",
        "original_text": text,
        "start_time_ms": 1_000,
        "end_time_ms": 4_000,
        "language": "en",
        "source_version": "1",
        "chunker_version": "boundary_v1:source_caption_cues",
        "content_hash": hashlib.sha256(text.encode()).hexdigest(),
        "provenance": provenance,
    }
    values.update(overrides)
    return CanonicalEvidenceRecord(**values)


def test_register_source_round_trips_valid_first_person_provenance():
    client = Mock()
    record = _canonical_fp_record()

    EvidenceGovernanceStore(client).register_source(
        corpus_id="fixture-corpus",
        source_identity="fixture-source",
        tenant_id="fixture-tenant",
        source_checksum=hashlib.sha256(b"whole source").hexdigest(),
        spans=[record],
    )

    persisted = client.rpc.call_args.args[1]["p_spans"][0]
    assert persisted["first_person_span"] == record.provenance["first_person_span"]
    assert persisted["source_artifact_sha256"] == record.provenance["source_artifact_sha256"]
    # Persistence preserves pending rights/speaker state without converting it
    # into an approval; active resolution is the separate serving gate.
    assert persisted["first_person_span"]["speaker_verified"] is False
    assert persisted["first_person_span"]["rights_cleared"] is False


def test_register_source_accepts_complete_ecapa_provenance_without_human_choice():
    client = Mock()
    span = _registered_fp_span(
        speaker_verified=True,
        voice_verification_method="ecapa_voxceleb_span_slice_v2",
        speaker_verification_status="verified",
        voice_model_revision="pinned-model-revision",
        voice_calibration_id="fixture-calibration",
        voice_score=0.91,
        voice_margin=0.12,
        voice_threshold_applied={"cosine_floor": 0.75, "margin_threshold": 0.08},
    )
    record = _canonical_fp_record(
        provenance={
            "first_person_span": span.model_dump(mode="json"),
            "source_artifact_sha256": span.source_artifact_sha256,
        }
    )

    EvidenceGovernanceStore(client).register_source(
        corpus_id="fixture-corpus",
        source_identity="fixture-source",
        tenant_id="fixture-tenant",
        source_checksum=hashlib.sha256(b"whole source").hexdigest(),
        spans=[record],
    )

    client.rpc.assert_called_once()
    persisted = client.rpc.call_args.args[1]["p_spans"][0]
    assert persisted["first_person_span"]["speaker_verified"] is True
    assert (
        persisted["first_person_span"]["voice_verification_method"]
        == "ecapa_voxceleb_span_slice_v2"
    )
    assert persisted["first_person_span"]["review_choice"] is None


def test_register_source_refuses_nested_speaker_matching_other_teacher_choice():
    client = Mock()
    span = _registered_fp_span(
        speaker_id="krishnaji",
        speaker_verified=True,
        voice_verification_method="human_listen_v1",
        speaker_verification_status="verified",
        reviewer_id="reviewer-fixture",
        reviewed_at="2026-12-05T00:00:00Z",
        review_guidelines_version="fixture-v1",
        reviewed_audio_sha256=hashlib.sha256(b"reviewed audio").hexdigest(),
        review_choice="sri_krishnaji",
    )
    record = _canonical_fp_record(
        provenance={
            "first_person_span": span.model_dump(mode="json"),
            "source_artifact_sha256": span.source_artifact_sha256,
        }
    )

    with pytest.raises(ValueError, match="speaker contradicts canonical teacher"):
        EvidenceGovernanceStore(client).register_source(
            corpus_id="fixture-corpus",
            source_identity="fixture-source",
            tenant_id="fixture-tenant",
            source_checksum=hashlib.sha256(b"whole source").hexdigest(),
            spans=[record],
        )
    client.rpc.assert_not_called()


def test_register_source_refuses_generic_verified_speaker_without_confirming_review():
    client = Mock()
    span = _registered_fp_span(
        speaker_id="speaker_17",
        speaker_verified=True,
        voice_verification_method="human_listen_v1",
        speaker_verification_status="verified",
        reviewer_id="reviewer-fixture",
        reviewed_at="2026-12-05T00:00:00Z",
        review_guidelines_version="fixture-v1",
        reviewed_audio_sha256=hashlib.sha256(b"reviewed audio").hexdigest(),
        review_choice="sri_krishnaji",
    )
    record = _canonical_fp_record(
        provenance={
            "first_person_span": span.model_dump(mode="json"),
            "source_artifact_sha256": span.source_artifact_sha256,
        }
    )

    with pytest.raises(ValueError, match="speaker verification provenance"):
        EvidenceGovernanceStore(client).register_source(
            corpus_id="fixture-corpus",
            source_identity="fixture-source",
            tenant_id="fixture-tenant",
            source_checksum=hashlib.sha256(b"whole source").hexdigest(),
            spans=[record],
        )
    client.rpc.assert_not_called()


@pytest.mark.parametrize(
    "record_change,span_change",
    [
        ({"evidence_id": "different"}, {}),
        ({"source_version": "2"}, {}),
        ({"original_text": "Different original passage."}, {}),
        ({"content_hash": "0" * 64}, {}),
        ({"canonical_uri": "https://www.youtube.com/watch?v=zzzzz123456"}, {}),
        ({"start_time_ms": 1_001}, {}),
        ({"end_time_ms": 4_001}, {}),
        ({"teacher_id": "krishnaji"}, {}),
        ({"language": "hi"}, {}),
        ({"chunker_version": "recursive_v1:fixture"}, {}),
        ({}, {"evidence_id": "different"}),
        ({}, {"source_version": "2"}),
        ({}, {"verbatim_text": "Different source passage."}),
        ({}, {"source_text_hash": "0" * 64}),
        ({}, {"source_artifact_sha256": "0" * 64}),
        ({}, {"start_ms": 1_001}),
        ({}, {"guru_id": "krishnaji"}),
        ({}, {"language": "hi"}),
        ({}, {"chunker_version": "recursive_v1:fixture"}),
    ],
)
def test_register_source_rejects_mismatched_first_person_provenance(record_change, span_change):
    client = Mock()
    record = _canonical_fp_record()
    span_payload = dict(record.provenance["first_person_span"])
    span_payload.update(span_change)
    provenance = {**record.provenance, "first_person_span": span_payload}
    record = record.model_copy(update={**record_change, "provenance": provenance})

    with pytest.raises(ValueError, match="first_person_span provenance"):
        EvidenceGovernanceStore(client).register_source(
            corpus_id="fixture-corpus",
            source_identity="fixture-source",
            tenant_id="fixture-tenant",
            source_checksum=hashlib.sha256(b"whole source").hexdigest(),
            spans=[record],
        )
    client.rpc.assert_not_called()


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


def test_supersede_calls_the_audited_database_function_and_propagates_refusal():
    # Why: the equal/lower-ID fence lives in SQL (proved in the disposable replay test); this
    # pins the store contract: exact RPC arguments, True only on a True result, and database
    # refusals are raised, never turned into a False the operator might misread as success.
    client = Mock()
    client.rpc.return_value.execute.return_value.data = True
    store = EvidenceGovernanceStore(client)
    assert store.supersede(5, 9, actor="ops@example.test", reason="corrected snapshot") is True
    client.rpc.assert_called_once_with(
        "supersede_evidence_delivery",
        {
            "p_dead_id": 5,
            "p_successor_id": 9,
            "p_actor": "ops@example.test",
            "p_reason": "corrected snapshot",
        },
    )
    client.rpc.return_value.execute.return_value.data = None
    assert store.supersede(5, 9, actor="a", reason="r") is False
    client.rpc.return_value.execute.side_effect = RuntimeError("strictly higher")
    with pytest.raises(RuntimeError, match="strictly higher"):
        store.supersede(5, 5, actor="a", reason="r")


def test_enqueue_successor_is_one_atomic_rpc_returning_only_inserted_rows():
    # Why: the race-safe locking lives in SQL; Python must make exactly one RPC call and no
    # separate read, so it cannot hand back rows another call inserted.
    client = Mock()
    client.rpc.return_value.execute.return_value.data = [
        {"id": 9, "target_store": "memgraph", "status": "pending", "payload": {"x": 1}}
    ]
    store = EvidenceGovernanceStore(client)
    rows = store.enqueue_successor(5, actor="ops@example.test")
    assert rows == [{"id": 9, "target_store": "memgraph", "status": "pending"}]
    client.rpc.assert_called_once_with(
        "enqueue_evidence_delivery_successor", {"p_dead_id": 5, "p_actor": "ops@example.test"}
    )
    client.table.assert_not_called()

    client.rpc.return_value.execute.return_value.data = []
    assert store.enqueue_successor(5) == []
    client.rpc.return_value.execute.return_value.data = None
    with pytest.raises(EvidenceGovernanceUnavailable):
        store.enqueue_successor(5)


def test_user_scope_helpers_honor_runtime_default_corpus_and_tenant(monkeypatch):
    from app.config import settings
    from services.tenant_context import (
        TenantContext,
        get_corpus_id_from_user,
        get_tenant_id_from_user,
        resolve_corpus_scope,
    )

    monkeypatch.setattr(settings, "default_tenant_id", "runtime-tenant")
    monkeypatch.setattr(settings, "default_corpus_id", "runtime-corpus")

    assert get_tenant_id_from_user({}) == "runtime-tenant"
    assert get_corpus_id_from_user({}) == "runtime-corpus"
    with TenantContext.scope("runtime-tenant"):
        assert TenantContext.get_corpus() == "runtime-corpus"
        assert resolve_corpus_scope() == ("runtime-tenant", "runtime-corpus")

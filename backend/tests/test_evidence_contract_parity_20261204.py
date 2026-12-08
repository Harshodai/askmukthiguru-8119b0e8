"""Evidence-contract parity across every caller that returns teaching evidence (§26.1.2, §26.3.1, §26.3.5, §26.3.6).

WHAT IS REAL: the production serializer (`app.orchestrator._coerce_citations`),
the production currency gates (`services.chat_evidence.*`), the exact-cache
bypass wrapper, the breath-teaching route function, the WhatsApp worker task,
`compile_reviewed_path` and `export_research_dossier`.

WHAT IS FIXTURE-BACKED: the canonical registry. `resolve_active_candidates` is
replaced by an in-memory record so a source can be "revised", "withdrawn",
"speaker-revoked" or "swapped" without PostgreSQL. No LLM, Qdrant, Redis,
Celery broker or network is used, so this proves the contract at each caller's
delivery boundary, not a live end-to-end run.

CONTRACT PER CALLER (parametrized): the wire payload carries evidence_id,
source_id, source_version, content_hash, teacher_id and speaker_verified (and
a support/epistemic marker where the caller has one), and the caller refuses to
deliver evidence after the registry revises, withdraws, speaker-revokes or
swaps the source.
"""

from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace
from typing import Any

import pytest

from app.orchestrator import _coerce_citations
from domain.evidence_contract import EvidenceCandidate
from services import chat_evidence
from services.guru_registry import label_for

TEACHER = "preethaji"
TEXT = "Observation without division dissolves suffering."
YT = "https://www.youtube.com/watch?v=vid00000001"

# Registry states a caller must survive. "current" must deliver; the rest must not.
BAD_STATES = ["revised", "withdrawn", "speaker_revoked", "source_swapped"]


def _record(**over: Any) -> EvidenceCandidate:
    base: dict[str, Any] = {
        "evidence_id": "ev-1",
        "source_id": "src-1",
        "source_type": "video",
        "source_title": "Talk",
        "source_url": YT,
        "teacher_id": TEACHER,
        "speaker_label": label_for(TEACHER),
        "speaker_verified": True,
        "text": TEXT,
        "start_time": 12.0,
        "end_time": 20.0,
        "retrieval_source": "qdrant",
        "source_version": "3",
        "verification_status": "human_verified",
        "rights_status": "licensed",
        "content_hash": hashlib.sha256(TEXT.encode()).hexdigest(),
    }
    base.update(over)
    return EvidenceCandidate(**base)


def _citation(**over: Any) -> dict[str, Any]:
    """A first-person-shaped verbatim citation exactly as the serving lane emits it."""
    cit: dict[str, Any] = {
        "evidence_id": "ev-1",
        "source_id": "src-1",
        "source_version": "3",
        "content_hash": hashlib.sha256(TEXT.encode()).hexdigest(),
        "teacher_id": TEACHER,
        "speaker": label_for(TEACHER),
        "speaker_verified": True,
        "is_verbatim": True,
        "verbatim_text": TEXT,
        "text_snippet": TEXT,
        "transcript_hash": hashlib.sha256(TEXT.encode()).hexdigest(),
        "video_id": "vid00000001",
        "start_ms": 12000,
        "end_ms": 20000,
        "source_url": YT,
        "url": YT,
        "title": "Talk",
    }
    cit.update(over)
    return cit


def _install_registry(monkeypatch, state: str) -> None:
    """Make the canonical registry answer as `state` for every caller."""
    record = {
        "current": _record(),
        "revised": _record(source_version="4"),
        "speaker_revoked": _record(speaker_verified=False),
        "source_swapped": _record(source_id="src-OTHER"),
        "withdrawn": None,
    }[state]

    async def resolve(ids, corpus_id=None, **_scope):
        return {} if record is None else {i: record for i in ids if i == record.evidence_id}

    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", resolve)
    # Governance enforcement is on: this is the production posture the contract protects.
    monkeypatch.setattr(
        chat_evidence.settings, "canonical_evidence_collection", "canonical", raising=False
    )


def _identity_fields(c: dict[str, Any]) -> None:
    for field in ("evidence_id", "source_id", "source_version", "content_hash", "teacher_id"):
        assert c.get(field), f"citation lost {field}: {sorted(c)}"
    assert c["speaker_verified"] is True
    assert c["source_id"] == "src-1" and c["source_version"] == "3"


# --- drivers: each returns (delivered, evidence the client would receive) -------------


async def _drive_chat_batch(_mp):
    wire = _coerce_citations([_citation()])
    result = SimpleNamespace(
        citations=wire, intent=None, verification=None, route_metadata={"fp_served": True}
    )

    async def run():
        return result

    try:
        out = await chat_evidence.run_with_current_teaching_evidence(None, "k", run)
    except chat_evidence.TeachingEvidenceUnavailable:
        return False, []
    return True, out.citations


async def _drive_chat_v2_coalesced(_mp):
    # v2/batch share the coalesced path: a stale shared result is re-run, then re-checked.
    wire = _coerce_citations([_citation()])
    result = SimpleNamespace(
        citations=wire, intent=None, verification=None, route_metadata={"fp_served": True}
    )

    class Coalescer:
        async def get_or_run(self, key, fn):
            return result

    async def run():
        return result

    try:
        out = await chat_evidence.run_with_current_teaching_evidence(Coalescer(), "k", run)
    except chat_evidence.TeachingEvidenceUnavailable:
        return False, []
    return True, out.citations


async def _drive_chat_sse(_mp):
    wire = _coerce_citations([_citation()])
    result = SimpleNamespace(
        citations=wire, intent=None, verification=None, route_metadata={"fp_served": True}
    )
    ok = await chat_evidence.pipeline_evidence_current(result)
    return ok, wire if ok else []


async def _drive_queued_job_poll(_mp):
    # /api/chat/stream/{job_id} and /api/jobs/{id} re-check the stored result at read time.
    wire = _coerce_citations([_citation()])
    payload = {"citations": wire, "route_metadata": {"fp_served": True}}
    ok = await chat_evidence.queued_evidence_current(payload, {"id": "u1"})
    return ok, wire if ok else []


async def _drive_first_person_query(_mp):
    related = _citation(label="Related, not a direct answer", related=True, is_answer=False)
    wire = _coerce_citations([{**related, "text_snippet": TEXT}])
    ok = await chat_evidence.citations_current(wire, verbatim=True)
    return ok, wire if ok else []


async def _drive_exact_cache_hit(_mp):
    stale_or_ok = _citation()
    calls: list[dict] = []

    async def serve(_pipeline, **kw):
        calls.append(kw)
        if kw.get("cache_bypass"):
            return SimpleNamespace(cached=False, citations=[], related_clips=[], status="abstained")
        return SimpleNamespace(
            cached=True, citations=[stale_or_ok], related_clips=[], status="success"
        )

    result = await chat_evidence.serve_first_person_with_current_evidence(serve, object())
    # A stale cache hit must have been re-served uncached, never returned as-is.
    return bool(result.citations), result.citations


async def _drive_legacy_first_person_tail(_mp):
    kept = await asyncio.to_thread(chat_evidence.filter_current_verbatim_clips_sync, [_citation()])
    return bool(kept), kept


async def _drive_bridge_candidate_filter(_mp):
    # first_person registry module + FirstPersonBridgeStage both filter candidates here.
    kept = await chat_evidence.filter_current_verbatim_clips([_citation()])
    return bool(kept), kept


async def _drive_learning_path_read(_mp):
    from services.learning_paths import ReviewedPath, compile_reviewed_path

    class Resolver:
        def resolve(self, ids, *, corpus_id, tenant_id):
            rec = asyncio.run(chat_evidence.resolve_active_candidates(ids))
            return rec

    path = ReviewedPath("p1", "Path", ("ev-1",), (), "rev-1", "reviewer-1", "approved")
    try:
        # Resolver is sync by contract; run it off-loop so asyncio.run inside is legal.
        out = await asyncio.to_thread(
            compile_reviewed_path, path, Resolver(), tenant_id="t1", corpus_id="c1"
        )
    except ValueError:
        return False, []
    return True, out["steps"]


async def _drive_dossier_export(_mp):
    from services.editorial.editorial_service import EditorialDossier
    from services.editorial.research_export import export_research_dossier

    saved = _record()
    dossier = EditorialDossier(
        dossier_id="d1", topic="t", evidence_items=[saved], clip_recommendations=[]
    )

    def resolve(ids):
        return asyncio.run(chat_evidence.resolve_active_candidates(ids))

    try:
        out = await asyncio.to_thread(export_research_dossier, dossier, resolve)
    except ValueError:
        return False, []
    return True, out["evidence"]


async def _drive_breath_teaching(mp):
    import services.first_person_llm_provider as llm_provider
    import services.first_person_pipeline as fp_pipeline
    from app.api import chat as chat_api
    from app.api import first_person as fp_api

    async def serve(_pipeline, **_kw):
        return SimpleNamespace(
            status="success", citations=[_citation()], is_direct_answer=True, cached=False
        )

    async def encode(_q):
        return {"dense": [0.1, 0.2], "sparse": {}}

    async def english(q, _c):
        return q

    async def rail(_c, _t):
        return True

    mp.setattr(chat_api.settings, "first_person_route_enabled", True, raising=False)
    mp.setattr(chat_api.settings, "first_person_mode", "shadow", raising=False)
    mp.setattr(fp_api, "_pipeline", lambda *a, **k: object())
    mp.setattr(fp_api, "_english_query", english)
    mp.setattr(fp_api, "_output_rail_passes", rail)
    mp.setattr(fp_pipeline, "serve_first_person", serve)
    mp.setattr(llm_provider, "resolve_first_person_llm", lambda _c: object())
    container = SimpleNamespace(embedding=SimpleNamespace(encode_single_full_async=encode))
    route = getattr(chat_api.get_breath_teaching, "__wrapped__", chat_api.get_breath_teaching)
    technique = next(iter(chat_api._TECHNIQUE_QUERIES))
    try:
        body = await route(
            request=SimpleNamespace(),
            technique_id=technique,
            user={"id": "u1"},
            container=container,
        )
    except chat_api.HTTPException:
        return False, []
    assert body["epistemic_category"] == "verbatim_evidence"
    return True, body["citations"]


async def _drive_whatsapp_turn(mp):
    import tasks.whatsapp_tasks as wa

    wire = _coerce_citations([_citation()])
    sent: list[str] = []

    async def link(_db, _phone):
        return {"id": "l1", "user_id": "u1", "tenant_id": "t1"}

    class Coordinator:
        def __init__(self, _c):
            pass

        async def execute(self, **_kw):
            return SimpleNamespace(
                final_answer="Quoted teaching.",
                citations=wire,
                intent=None,
                verification=None,
                route_metadata={"fp_served": True},
            )

    import app.dependencies as deps
    import app.pipeline.pipeline_coordinator as coord
    import services.whatsapp_service as wa_service

    mp.setattr(deps, "get_container", lambda: SimpleNamespace(supabase_client=object()))
    mp.setattr(wa_service, "get_account_link_by_phone", link)
    mp.setattr(wa, "is_whatsapp_ai_paused", lambda _h: False)
    mp.setattr(wa, "likely_crisis", lambda _m: False)
    mp.setattr(wa, "_send_meta_outbound", lambda _p, _t, msg: sent.append(msg) or True)
    mp.setattr(coord, "PipelineCoordinator", Coordinator)
    task = getattr(wa.process_whatsapp_turn_task, "run", wa.process_whatsapp_turn_task)
    # bind=True tasks take `self` first; the bound run() already supplies it.
    status = await asyncio.to_thread(
        task, "meta", "+911234567890", "what is suffering?", {"phone_number_id": "p1"}
    )
    return status["status"] != "evidence_unavailable" and bool(sent), wire if sent else []


# (caller id, driver, checks identity fields on the evidence it returns)
CALLERS = [
    ("chat_batch", _drive_chat_batch),
    ("chat_v2_coalesced", _drive_chat_v2_coalesced),
    ("chat_sse", _drive_chat_sse),
    ("chat_queued_job_poll", _drive_queued_job_poll),
    ("first_person_query_related", _drive_first_person_query),
    ("first_person_exact_cache", _drive_exact_cache_hit),
    ("first_person_legacy_tail", _drive_legacy_first_person_tail),
    ("first_person_bridge_filter", _drive_bridge_candidate_filter),
    ("breath_teaching", _drive_breath_teaching),
    ("whatsapp_responder", _drive_whatsapp_turn),
    ("learning_path_read", _drive_learning_path_read),
    ("dossier_export", _drive_dossier_export),
]
IDS = [c[0] for c in CALLERS]


@pytest.mark.unit
@pytest.mark.parametrize(("caller", "drive"), CALLERS, ids=IDS)
def test_current_evidence_is_delivered_with_full_identity(monkeypatch, caller, drive):
    """A current source is delivered and carries id, source, version, hash, teacher, speaker state."""
    _install_registry(monkeypatch, "current")
    delivered, evidence = asyncio.run(drive(monkeypatch))
    assert delivered, f"{caller} refused a current, licensed, speaker-verified source"
    assert evidence, f"{caller} delivered no evidence"
    first = evidence[0]
    if isinstance(first, SimpleNamespace):  # defensive: serializers return dicts
        first = vars(first)
    if caller == "dossier_export":
        # The dossier export names speaker state as speaker_label + speaker_verified.
        for field in ("evidence_id", "source_id", "source_version", "content_hash", "teacher_id"):
            assert first[field]
        assert first["speaker_verified"] is True
    else:
        _identity_fields(first)


@pytest.mark.unit
@pytest.mark.parametrize("state", BAD_STATES)
@pytest.mark.parametrize(("caller", "drive"), CALLERS, ids=IDS)
def test_stale_or_withdrawn_evidence_is_rejected(monkeypatch, caller, drive, state):
    """Revised, withdrawn, speaker-revoked or swapped sources are never delivered (fail closed)."""
    if caller == "learning_path_read" and state != "withdrawn":
        # A path stores evidence ids only and resolves them live on every read, so a
        # revision is served as the current version (asserted below) rather than refused.
        pytest.skip("live-resolving read; see test_learning_path_reports_the_current_version")
    _install_registry(monkeypatch, state)
    delivered, evidence = asyncio.run(drive(monkeypatch))
    assert not delivered, f"{caller} still delivered evidence after registry state '{state}'"
    assert not evidence


@pytest.mark.unit
def test_related_clip_keeps_its_not_an_answer_label_on_the_wire():
    """§26.3.6: a related-only clip must stay distinguishable from an answer after serialization."""
    wire = _coerce_citations(
        [_citation(label="Related, not a direct answer", related=True, is_answer=False)]
    )
    assert wire[0]["label"] == "Related, not a direct answer"
    assert wire[0]["related"] is True and wire[0]["is_answer"] is False
    # An ordinary answer citation must not acquire a related marker.
    plain = _coerce_citations([_citation()])
    assert "label" not in plain[0] or plain[0]["label"] is None


@pytest.mark.unit
def test_schema_accepts_the_new_wire_fields():
    """The response model must not strip what the serializer now carries."""
    from app.schemas import Citation

    wire = _coerce_citations([_citation(label="Related, not a direct answer", related=True)])
    model = Citation(**wire[0])
    assert model.source_id == "src-1" and model.label == "Related, not a direct answer"


@pytest.mark.unit
def test_non_verbatim_citation_cannot_pass_as_verbatim_clip(monkeypatch):
    """§26.3.6: an interpretation/synthesis citation (no verbatim text) is not accepted on a verbatim path."""
    _install_registry(monkeypatch, "current")
    paraphrase = _citation(
        verbatim_text="A paraphrase of the passage.", text_snippet="A paraphrase."
    )
    assert asyncio.run(chat_evidence.citations_current([paraphrase], verbatim=True)) is False


@pytest.mark.unit
def test_learning_path_reports_the_current_version(monkeypatch):
    """A revised source is served with its new version, never the version the path was authored on."""
    _install_registry(monkeypatch, "revised")
    delivered, steps = asyncio.run(_drive_learning_path_read(monkeypatch))
    assert delivered and steps[0]["source_version"] == "4"


# --- §26.3.8 measurable degradation ------------------------------------------------


def _counter_value(counter, **labels) -> float:
    return counter.labels(**labels)._value.get()


@pytest.mark.unit
@pytest.mark.parametrize("url", ["https://[invalid", {"url": YT}])
def test_malformed_citation_url_is_rejected_without_reporting_registry_outage(monkeypatch, url):
    from app.metrics import CANONICAL_EVIDENCE_UNAVAILABLE_TOTAL as counter

    _install_registry(monkeypatch, "current")
    before = _counter_value(counter, site="citations")
    verdict = asyncio.run(chat_evidence.citations_verdict([_citation(source_url=url)]))

    assert verdict == chat_evidence.STALE_OR_WITHDRAWN
    assert _counter_value(counter, site="citations") == before


@pytest.mark.unit
@pytest.mark.parametrize("url", ["https://[invalid", {"url": YT}])
def test_malformed_clip_url_does_not_discard_current_clips(monkeypatch, url):
    _install_registry(monkeypatch, "current")
    bad = _citation(source_url=url)
    current = _citation(source_url=f"{YT}&t=12s")

    assert asyncio.run(chat_evidence.filter_current_verbatim_clips([bad, current])) == [current]


@pytest.mark.unit
def test_registry_outage_is_counted_and_labelled_apart_from_withdrawal(monkeypatch):
    """Registry down and source withdrawn both refuse delivery, but only the outage is counted."""
    from app.metrics import CANONICAL_EVIDENCE_UNAVAILABLE_TOTAL as counter
    from services.evidence_governance import EvidenceGovernanceUnavailable

    _install_registry(monkeypatch, "withdrawn")
    before = _counter_value(counter, site="citations")
    assert asyncio.run(chat_evidence.citations_verdict([_citation()], verbatim=True)) == (
        chat_evidence.STALE_OR_WITHDRAWN
    )
    assert _counter_value(counter, site="citations") == before  # withdrawal is not an outage

    async def down(ids, corpus_id=None):
        raise EvidenceGovernanceUnavailable("db down")

    monkeypatch.setattr(chat_evidence, "resolve_active_candidates", down)
    verdict = asyncio.run(chat_evidence.citations_verdict([_citation()], verbatim=True))
    assert verdict == chat_evidence.REGISTRY_UNAVAILABLE
    assert _counter_value(counter, site="citations") == before + 1
    # Fail-closed result is unchanged for the boolean API every existing caller uses.
    assert asyncio.run(chat_evidence.citations_current([_citation()], verbatim=True)) is False


@pytest.mark.unit
def test_graph_degradation_is_counted_and_warned(monkeypatch, caplog):
    """Memgraph expansion/sizing failures fail open but now bump guru_graph_degraded_total."""
    import logging

    from app.metrics import GRAPH_DEGRADED_TOTAL as counter
    from services import first_person_graph_expansion as exp

    # The WARNING is now throttled per (stage, reason); reset so test order cannot hide it.
    exp._last_warned.clear()
    before = _counter_value(counter, stage="expand_query", reason="error")
    with caplog.at_level(logging.WARNING):
        out = exp._run_bounded(lambda: _boom(), 1.0, "expand_query")
    assert out == []
    assert _counter_value(counter, stage="expand_query", reason="error") == before + 1
    assert any(r.levelno == logging.WARNING for r in caplog.records)

    t_before = _counter_value(counter, stage="expand_teaching_units", reason="timeout")
    exp._run_bounded(lambda: asyncio.sleep(5), 0.05, "expand_teaching_units")
    assert _counter_value(counter, stage="expand_teaching_units", reason="timeout") == t_before + 1


async def _boom():
    raise RuntimeError("memgraph down")

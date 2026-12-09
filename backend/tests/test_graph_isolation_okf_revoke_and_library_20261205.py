"""Regression tests for Slice 3: Graph Isolation, OKF Lifecycle/Revoke, Registry Trust, and Teaching Library."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies import get_container_async
from app.main import app, get_current_user_from_supabase
from domain.evidence_contract import (
    EvidenceCandidate,
    SourceType,
    content_sha256,
    make_evidence_id,
    make_source_id,
)
from services.canonical_evidence_registry import (
    CanonicalEligibilityError,
    CanonicalEvidenceRegistry,
)

client = TestClient(app)


@pytest.fixture(autouse=True)
def _cleanup_overrides():
    yield
    app.dependency_overrides.clear()
    from app.main import _ADMIN_RATE_LIMITER

    for lim in (_ADMIN_RATE_LIMITER, getattr(_ADMIN_RATE_LIMITER, "_fallback", None)):
        if lim is None:
            continue
        for attr in ("_store", "_attempts", "_requests", "_buckets", "_fallback_requests"):
            store = getattr(lim, attr, None)
            if isinstance(store, dict):
                store.clear()


def _set_user(user: dict | None) -> None:
    if user is None:
        app.dependency_overrides.pop(get_current_user_from_supabase, None)
        return
    app.dependency_overrides[get_current_user_from_supabase] = lambda: user


# ---------------------------------------------------------------------------
# 1. Graph Isolation & Admin AAL2 on /api/admin/concept-graph
# ---------------------------------------------------------------------------


def test_concept_graph_requires_aal2_and_blocks_cross_tenant(monkeypatch):
    monkeypatch.setattr(settings, "neo4j_uri", "bolt://memgraph.local:7687")
    monkeypatch.setattr(settings, "admin_user_ids", "")

    # Unauthenticated -> 401
    resp_unauth = client.get("/api/admin/concept-graph")
    assert resp_unauth.status_code == 401

    # Ordinary user -> 403
    _set_user({"id": "user-1", "is_superuser": False, "aal": "aal2", "tenant_id": "tenant-a"})
    resp_non_admin = client.get("/api/admin/concept-graph")
    assert resp_non_admin.status_code == 403

    # AAL1 superuser -> 403 (require_aal2 enforces step-up MFA)
    _set_user({"id": "admin-1", "is_superuser": True, "aal": "aal1", "tenant_id": "tenant-a"})
    resp_aal1 = client.get("/api/admin/concept-graph")
    assert resp_aal1.status_code == 403
    assert "AAL2" in resp_aal1.json()["detail"]

    # AAL2 superuser requesting a different tenant -> 403
    _set_user({"id": "admin-1", "is_superuser": True, "aal": "aal2", "tenant_id": "tenant-a"})
    resp_cross = client.get("/api/admin/concept-graph?tenant_id=tenant-b")
    assert resp_cross.status_code == 403

    # Invalid tenant_id -> 400
    resp_bad = client.get("/api/admin/concept-graph?tenant_id=tenant$bad")
    assert resp_bad.status_code == 400


def test_concept_graph_missing_aal_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, "neo4j_uri", "bolt://memgraph.local:7687")
    monkeypatch.setattr(settings, "admin_user_ids", "")
    _set_user({"id": "admin-1", "is_superuser": True, "tenant_id": "tenant-a"})
    resp_missing_aal = client.get("/api/admin/concept-graph")
    assert resp_missing_aal.status_code == 403


def test_concept_graph_cypher_excludes_personal_nodes_and_scopes_tenant(monkeypatch):
    monkeypatch.setattr(settings, "neo4j_uri", "bolt://memgraph.local:7687")
    monkeypatch.setattr(settings, "admin_user_ids", "")

    captured_queries: list[tuple[str, dict]] = []

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def run(self, cypher, **params):
            captured_queries.append((cypher, params))
            return [
                {
                    "source_name": "Beautiful State",
                    "source_label": "Concept",
                    "rel_type": "TU_HAS_CONCEPT",
                    "target_name": "span-1",
                    "target_label": "TUTeachingUnit",
                }
            ]

    fake_container = SimpleNamespace(neo4j_driver=SimpleNamespace(session=lambda: _FakeSession()))
    app.dependency_overrides[get_container_async] = lambda: fake_container
    _set_user({"id": "admin-1", "is_superuser": True, "aal": "aal2", "tenant_id": "oneness"})

    resp = client.get("/api/admin/concept-graph")
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True
    assert body["tenant_id"] == "oneness"
    assert len(body["nodes"]) == 2
    assert body["links"] == [
        {"source": "Beautiful State", "target": "span-1", "type": "TU_HAS_CONCEPT"}
    ]

    assert len(captured_queries) == 1
    cypher, params = captured_queries[0]
    assert params["tenant_id"] == "oneness"
    assert "NOT n:User" in cypher
    assert "NOT n:GlobalMemory" in cypher
    assert "NOT m:User" in cypher
    assert "NOT m:GlobalMemory" in cypher
    assert "n.tenant_id = $tenant_id" in cypher
    assert "m.tenant_id = $tenant_id" in cypher
    assert "r.tenant_id = $tenant_id" in cypher
    assert "TUTeachingUnit" in cypher
    assert params.get("allow_legacy_null") is False
    assert "($allow_legacy_null AND n.rights_status IS NULL)" in cypher
    assert "($allow_legacy_null AND r.review_status IS NULL)" in cypher
    assert "($allow_legacy_null AND r.release_status IS NULL)" in cypher
    assert "source_id" in cypher
    assert "source_version" in cypher
    assert "source_hash" in cypher


# ---------------------------------------------------------------------------
# 2. OKF Curation Lifecycle & Revocation
# ---------------------------------------------------------------------------


def test_okf_revoke_requires_aal2_and_validates_id(tmp_path, monkeypatch):
    import services.memory.okf_store as okf_store

    okf_dir = tmp_path / "okf"
    staging_dir = okf_dir / "staging"
    staging_dir.mkdir(parents=True)
    monkeypatch.setattr(okf_store, "OKF_DIR", okf_dir)
    monkeypatch.setattr(okf_store, "STAGING_DIR", staging_dir)
    monkeypatch.setattr(settings, "admin_user_ids", "")

    # AAL1 superuser cannot revoke
    _set_user({"id": "admin-1", "is_superuser": True, "aal": "aal1"})
    resp_aal1 = client.post("/api/admin/okf/review/live_teaching.md/revoke")
    assert resp_aal1.status_code == 403

    _set_user({"id": "admin-1", "is_superuser": True, "aal": "aal2"})
    bad_revoke = client.post("/api/admin/okf/review/bad.txt/revoke")
    assert bad_revoke.status_code == 400

    missing_revoke = client.post("/api/admin/okf/review/missing.md/revoke")
    assert missing_revoke.status_code == 404


def test_okf_lifecycle_states_and_revoke_quarantines_and_recompiles(tmp_path, monkeypatch):
    import services.memory.compiler as compiler
    import services.memory.okf_store as okf_store

    okf_dir = tmp_path / "okf"
    staging_dir = okf_dir / "staging"
    shared_dir = okf_dir / "shared"
    staging_dir.mkdir(parents=True)
    shared_dir.mkdir(parents=True)

    (staging_dir / "staged_extracted.md").write_text(
        "---\n"
        "type: teaching\n"
        "title: Extracted Insight\n"
        "source: https://www.youtube.com/watch?v=abc123def45\n"
        "generated:\n"
        "  model: qwen\n"
        "---\n\n"
        "Extracted body text with enough content for validation.\n",
        encoding="utf-8",
    )
    live_entry = shared_dir / "live_teaching.md"
    live_entry.write_text(
        "---\n"
        "type: teaching\n"
        "title: Live Teaching\n"
        "source: https://www.youtube.com/watch?v=abc123def45\n"
        "teacher: Sri Preethaji\n"
        "---\n\n"
        "Peace arises when division inside consciousness ends completely, and awareness "
        "rests naturally in quiet clarity without resistance or obsessive self-concern.\n",
        encoding="utf-8",
    )
    compiled_path = okf_dir / "compiled.json"
    compiled_path.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [{"title": "Live Teaching", "body": "Peace arises."}],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(okf_store, "OKF_DIR", okf_dir)
    monkeypatch.setattr(okf_store, "STAGING_DIR", staging_dir)
    monkeypatch.setattr(okf_store, "_OKF_DIR", okf_dir)
    monkeypatch.setattr(compiler, "_OKF_DIR", okf_dir)
    monkeypatch.setattr(compiler, "_COMPILED_PATH", compiled_path)
    monkeypatch.setattr(settings, "admin_user_ids", "")
    monkeypatch.setattr(settings, "okf_verbatim_quote_gate", False)

    # Mock OKFStore default directory to tmp_path/okf
    orig_init = okf_store.OKFStore.__init__

    def _patched_init(self, directory=None, *args, **kwargs):
        orig_init(self, directory or okf_dir, *args, **kwargs)

    monkeypatch.setattr(okf_store.OKFStore, "__init__", _patched_init)

    audit_table = MagicMock()
    for m in ("select", "eq", "limit", "insert", "update"):
        getattr(audit_table, m).return_value = audit_table
    audit_table.execute.return_value = SimpleNamespace(data=[])
    mock_db = MagicMock()
    mock_db.table.return_value = audit_table

    # AAL2 admin checks lifecycle_state on /api/admin/okf and /api/admin/okf/review
    _set_user({"id": "admin-1", "is_superuser": True, "aal": "aal2"})
    with patch("app.telemetry_db._get_client", return_value=mock_db):
        list_resp = client.get("/api/admin/okf")
        assert list_resp.status_code == 200
        entry = list_resp.json()["entries"][0]
        assert entry["lifecycle_state"] == "compiled"
        assert entry["review_id"] == "live_teaching.md"

        # Publish requires compiled + approved/verified, otherwise 409
        unapproved_pub = client.post("/api/admin/okf/review/live_teaching.md/publish")
        assert unapproved_pub.status_code == 409

        review_pending = client.get("/api/admin/okf/review?status=pending")
        assert review_pending.status_code == 200
        assert review_pending.json()[0]["lifecycle_state"] == "extracted"

        # Revoke live entry -> quarantined to staging/_revoked, removed from OKF_DIR, compiled.json purged
        with patch("services.memory.compiler._embed_texts", return_value=[]):
            revoke_resp = client.post(
                "/api/admin/okf/review/live_teaching.md/revoke",
                json={"reviewer_notes": "Withdrawn pending source verification"},
            )

    assert revoke_resp.status_code == 200
    revoked_body = revoke_resp.json()
    assert revoked_body["status"] == "revoked"
    assert revoked_body["lifecycle_state"] == "revoked"
    assert not live_entry.exists()
    quarantined = staging_dir / "_revoked" / "live_teaching.md"
    assert quarantined.exists()
    assert "Withdrawn pending source verification" in quarantined.read_text(encoding="utf-8")

    # OKFStore.list_entries() must never return the revoked entry
    assert okf_store.OKFStore(directory=okf_dir).list_entries() == []
    # compiled.json was rebuilt and no longer contains the revoked entry
    assert json.loads(compiled_path.read_text(encoding="utf-8")) == {}

    # Audit queue received status="revoked" and reviewer_notes
    insert_payload = audit_table.insert.call_args.args[0]
    assert insert_payload["status"] == "revoked"
    assert insert_payload["reviewer_notes"] == "Withdrawn pending source verification"

    # /api/admin/okf/review?status=revoked surfaces the revoked item with lifecycle_state="revoked"
    revoked_queue = client.get("/api/admin/okf/review?status=revoked")
    assert revoked_queue.status_code == 200
    assert len(revoked_queue.json()) == 1
    assert revoked_queue.json()[0]["id"] == "live_teaching.md"
    assert revoked_queue.json()[0]["lifecycle_state"] == "revoked"


def test_okf_revoke_compile_failure_cannot_leave_stale_compiled_entry(tmp_path, monkeypatch):
    import services.memory.compiler as compiler
    import services.memory.okf_store as okf_store

    okf_dir = tmp_path / "okf"
    staging_dir = okf_dir / "staging"
    live_dir = okf_dir / "shared"
    staging_dir.mkdir(parents=True)
    live_dir.mkdir(parents=True)
    live_entry = live_dir / "live_teaching.md"
    live_entry.write_text(
        "---\ntype: teaching\ntitle: Live Teaching\nsource: https://example.org/talk\n---\n\n"
        "A teaching that must not survive revocation in the compiled index.\n",
        encoding="utf-8",
    )
    compiled_path = okf_dir / "compiled.json"
    compiled_path.write_text(
        json.dumps({"version": 1, "entries": [{"title": "Live Teaching"}]}),
        encoding="utf-8",
    )

    monkeypatch.setattr(okf_store, "OKF_DIR", okf_dir)
    monkeypatch.setattr(okf_store, "STAGING_DIR", staging_dir)
    monkeypatch.setattr(compiler, "_OKF_DIR", okf_dir)
    monkeypatch.setattr(compiler, "_COMPILED_PATH", compiled_path)

    def _fail_compile():
        raise RuntimeError("compile failed")

    monkeypatch.setattr(compiler, "compile_okf", _fail_compile)
    monkeypatch.setattr(settings, "admin_user_ids", "")
    _set_user({"id": "admin-1", "is_superuser": True, "aal": "aal2"})

    resp = client.post("/api/admin/okf/review/live_teaching.md/revoke")

    assert resp.status_code == 500
    assert not live_entry.exists()
    assert (staging_dir / "_revoked" / "live_teaching.md").is_file()
    assert not compiled_path.exists()
    assert okf_store._load_compiled_matrix(compiled_path) == ([], None)


# ---------------------------------------------------------------------------
# 3. Canonical Evidence Registry Trust Enforcement
# ---------------------------------------------------------------------------


def _verified_segment_payload(source_url: str, text: str, teacher_id: str = "preethaji") -> dict:
    locator = "t:1000-5000"
    sid = make_source_id(source_url)
    thash = content_sha256(text)
    eid = make_evidence_id(
        source_id=sid,
        source_version="1",
        segment_version="1",
        locator=locator,
        text_hash=thash,
    )
    return {
        "original_text": text,
        "start_time_ms": 1000,
        "end_time_ms": 5000,
        "speaker_verified": True,
        "speaker_verification": {
            "evidence_id": eid,
            "source_id": sid,
            "source_version": "1",
            "content_hash": thash,
            "locator": locator,
            "speaker_id": teacher_id,
            "artifact": {
                "speaker_id": teacher_id,
                "speaker_verified": True,
                "speaker_verification_status": "verified",
                "voice_verification_method": "ecapa_voxceleb_windowed_v1",
                "voice_model_revision": "fixture-sha",
                "voice_score": 0.91,
                "voice_margin": 0.22,
                "voice_threshold_applied": {"cosine_floor": 0.75, "margin_threshold": 0.15},
                "voice_calibration_id": "fixture-cal-v1",
                "voice_window_check": "pass",
            },
        },
    }


def test_canonical_registry_verify_and_assert_authoritative_eligibility():
    reg = CanonicalEvidenceRegistry(allow_in_memory=True)
    uri = "https://www.youtube.com/watch?v=trust123456"
    text = "Awareness dissolves inner conflict when observed without division."
    seg = _verified_segment_payload(uri, text)
    src, report = reg.register_and_ingest(
        canonical_uri=uri,
        source_type=SourceType.VIDEO,
        title="Trust Fixture",
        teacher_id="preethaji",
        rights_status="licensed",
        rights_basis_ref="docs/rights/CONTENT-RIGHTS.md#trust123456",
        segments=[seg],
    )
    assert len(report.accepted_records) == 1
    rec = report.accepted_records[0]

    good_cand = EvidenceCandidate(
        evidence_id=rec.evidence_id,
        source_id=src.source_id,
        source_type="video",
        teacher_id="preethaji",
        speaker_verified=True,
        text=text,
        retrieval_source="qdrant",
        source_version="1",
        rights_status="licensed",
        content_hash=rec.content_hash,
    )

    assert reg.verify_authoritative_eligibility(good_cand) == (True, "ok")
    assert reg.verify_authoritative_eligibility(
        good_cand, expected_source_hash=rec.content_hash
    ) == (True, "ok")
    assert reg.assert_authoritative_eligibility(good_cand).evidence_id == rec.evidence_id

    # Unregistered payload-only licensed claim refused
    unreg = good_cand.model_copy(update={"evidence_id": "unregistered-payload-only"})
    assert reg.verify_authoritative_eligibility(unreg) == (False, "unregistered_evidence")
    with pytest.raises(CanonicalEligibilityError, match="unregistered_evidence"):
        reg.assert_authoritative_eligibility(unreg)

    # Hash mismatch refused
    assert reg.verify_authoritative_eligibility(good_cand, expected_source_hash="0" * 64) == (
        False,
        "source_hash_mismatch",
    )
    bad_hash_cand = good_cand.model_copy(update={"content_hash": "f" * 64})
    assert reg.verify_authoritative_eligibility(bad_hash_cand) == (False, "content_hash_mismatch")

    # Speaker verified claim against unverified canonical record refused
    unverified_uri = "https://www.youtube.com/watch?v=unverif1234"
    src_u, rep_u = reg.register_and_ingest(
        canonical_uri=unverified_uri,
        source_type=SourceType.VIDEO,
        title="Unverified Speaker",
        teacher_id="krishnaji",
        rights_status="licensed",
        rights_basis_ref="docs/rights/CONTENT-RIGHTS.md#unverif1234",
        segments=[
            {"original_text": "Observation is effortless clarity.", "speaker_verified": False}
        ],
    )
    rec_u = rep_u.accepted_records[0]
    spoof_speaker = EvidenceCandidate(
        evidence_id=rec_u.evidence_id,
        source_id=src_u.source_id,
        source_type="video",
        teacher_id="krishnaji",
        speaker_verified=True,
        text=rec_u.original_text,
        retrieval_source="qdrant",
        source_version="1",
        rights_status="licensed",
    )
    assert reg.verify_authoritative_eligibility(spoof_speaker) == (
        False,
        "speaker_verification_mismatch",
    )

    # Empty rights_basis_ref on source record refused even if record claims licensed
    reg._sources[src.source_id] = src.model_copy(update={"rights_basis_ref": ""})
    assert reg.verify_authoritative_eligibility(good_cand) == (False, "missing_rights_basis_ref")


# ---------------------------------------------------------------------------
# 4. Expansion H — GET /api/teachings/library
# ---------------------------------------------------------------------------


def test_teachings_library_degrades_honestly_when_store_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "first_person_collection", "first_person_v10")
    monkeypatch.setattr(settings, "canonical_evidence_collection", "")
    monkeypatch.setattr(settings, "first_person_context_harness_enabled", False)

    fake_container = SimpleNamespace(qdrant_client=None, qdrant=None)
    app.dependency_overrides[get_container_async] = lambda: fake_container

    resp = client.get("/api/teachings/library")
    assert resp.status_code == 200
    body = resp.json()
    assert body["items"] == []
    assert body["total"] == 0
    assert body["available"] is False
    assert body["degraded_reason"] == "vector_store_unavailable"
    assert isinstance(body["available_teachers"], list)
    assert len(body["available_teachers"]) >= 1


def test_teachings_library_filters_unverified_unlicensed_withdrawn_and_returns_valid(monkeypatch):
    monkeypatch.setattr(settings, "first_person_collection", "first_person_v10")
    monkeypatch.setattr(settings, "canonical_evidence_collection", "")
    monkeypatch.setattr(settings, "first_person_context_harness_enabled", False)

    fake_points = [
        # 1. Valid licensed, speaker-verified, current clip
        SimpleNamespace(
            id="pt-valid-1",
            payload={
                "evidence_id": "ev-valid-1",
                "source_id": "src-valid-1",
                "source_url": "https://www.youtube.com/watch?v=valid123456",
                "video_id": "valid123456",
                "source_title": "Living in the Beautiful State",
                "guru_id": "preethaji",
                "speaker_verified": True,
                "domain_rights_status": "licensed",
                "rights_cleared": True,
                "is_verbatim": True,
                "start_ms": 15000,
                "end_ms": 42000,
                "verbatim_text": "When you live in a beautiful state, intelligence flows effortlessly.",
                "answer_role": "direct",
                "topic_ids": ["beautiful state", "consciousness"],
            },
        ),
        # 2. Unverified speaker -> must be dropped
        SimpleNamespace(
            id="pt-unverified",
            payload={
                "evidence_id": "ev-unverified",
                "source_id": "src-valid-1",
                "source_url": "https://www.youtube.com/watch?v=valid123456",
                "video_id": "valid123456",
                "source_title": "Unverified Clip",
                "guru_id": "preethaji",
                "speaker_verified": False,
                "domain_rights_status": "licensed",
                "start_ms": 5000,
                "end_ms": 10000,
                "verbatim_text": "This speaker is not verified.",
            },
        ),
        # 3. Payload-only licensed (not authoritatively licensed) -> must be dropped
        SimpleNamespace(
            id="pt-unlicensed",
            payload={
                "evidence_id": "ev-unlicensed",
                "source_id": "src-unlicensed",
                "source_url": "https://www.youtube.com/watch?v=unlic123456",
                "video_id": "unlic123456",
                "source_title": "Unlicensed Clip",
                "guru_id": "krishnaji",
                "speaker_verified": True,
                "domain_rights_status": "licensed",
                "start_ms": 1000,
                "end_ms": 9000,
                "verbatim_text": "This source is not in the rights register.",
            },
        ),
        # 4. Withdrawn in canonical registry -> dropped by citations_current
        SimpleNamespace(
            id="pt-withdrawn",
            payload={
                "evidence_id": "ev-withdrawn",
                "source_id": "src-valid-1",
                "source_url": "https://www.youtube.com/watch?v=valid123456",
                "video_id": "valid123456",
                "source_title": "Withdrawn Clip",
                "guru_id": "preethaji",
                "speaker_verified": True,
                "domain_rights_status": "licensed",
                "start_ms": 50000,
                "end_ms": 60000,
                "verbatim_text": "This clip was withdrawn in the canonical ledger.",
            },
        ),
        # 5. Quarantined clip -> must be dropped
        SimpleNamespace(
            id="pt-quarantined",
            payload={
                "evidence_id": "ev-quarantined",
                "source_id": "src-valid-1",
                "source_url": "https://www.youtube.com/watch?v=valid123456",
                "video_id": "valid123456",
                "source_title": "Quarantined Clip",
                "guru_id": "preethaji",
                "speaker_verified": True,
                "domain_rights_status": "licensed",
                "quality_status": "quarantined",
                "start_ms": 65000,
                "end_ms": 75000,
                "verbatim_text": "Quarantined clip should never appear.",
            },
        ),
        # 6. Missing rights_cleared -> must fail closed
        SimpleNamespace(
            id="pt-missing-rights-cleared",
            payload={
                "evidence_id": "ev-no-rights-cleared",
                "source_id": "src-valid-1",
                "source_url": "https://www.youtube.com/watch?v=valid123456",
                "video_id": "valid123456",
                "source_title": "Missing rights_cleared",
                "guru_id": "preethaji",
                "speaker_verified": True,
                "domain_rights_status": "licensed",
                "is_verbatim": True,
                "start_ms": 80000,
                "end_ms": 90000,
                "verbatim_text": "Should be dropped because rights_cleared is absent.",
            },
        ),
        # 7. Missing is_verbatim -> must fail closed
        SimpleNamespace(
            id="pt-missing-is-verbatim",
            payload={
                "evidence_id": "ev-no-verbatim-flag",
                "source_id": "src-valid-1",
                "source_url": "https://www.youtube.com/watch?v=valid123456",
                "video_id": "valid123456",
                "source_title": "Missing is_verbatim",
                "guru_id": "preethaji",
                "speaker_verified": True,
                "domain_rights_status": "licensed",
                "rights_cleared": True,
                "start_ms": 95000,
                "end_ms": 105000,
                "verbatim_text": "Should be dropped because is_verbatim is absent.",
            },
        ),
    ]

    scroll_filters: list[object] = []

    class _FakeQdrant:
        def scroll(self, **kwargs):
            scroll_filters.append(kwargs.get("scroll_filter"))
            return fake_points, None

    fake_container = SimpleNamespace(qdrant_client=_FakeQdrant(), qdrant=None, embedding=None)
    app.dependency_overrides[get_container_async] = lambda: fake_container

    async def _fake_citations_current(citations, *, verbatim=False):
        return citations[0].get("evidence_id") == "ev-valid-1"

    with (
        patch(
            "app.api.teachings.source_is_authoritatively_licensed",
            side_effect=lambda **kw: kw.get("video_id") == "valid123456",
        ),
        patch("app.api.teachings.video_is_blocked", return_value=False),
        patch("app.api.teachings.citations_current", side_effect=_fake_citations_current),
    ):
        resp = client.get(
            "/api/teachings/library",
            params={
                "q": "beautiful state",
                "topic": "consciousness",
                "teacher": "Sri Preethaji",
                "pedagogical_role": "direct",
                "limit": 10,
            },
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True
    assert body["total"] == 1
    item = body["items"][0]
    assert item == {
        "evidence_id": "ev-valid-1",
        "source_id": "src-valid-1",
        "source_url": "https://www.youtube.com/watch?v=valid123456",
        "title": "Living in the Beautiful State",
        "teacher": "Sri Preethaji",
        "speaker_verified": True,
        "start_ms": 15000,
        "end_ms": 42000,
        "duration_ms": 27000,
        "excerpt": "When you live in a beautiful state, intelligence flows effortlessly.",
        "pedagogical_role": "direct",
        "concepts": ["beautiful state", "consciousness"],
        "rights_status": "licensed",
        # Row 26.3.6: no calibration profile, so every item is labelled related-not-direct.
        "epistemic_category": "verbatim_evidence",
        "directness": "related_not_direct",
        "is_direct_answer": False,
    }

    # Qdrant scroll filter must push down domain_rights_status, speaker_verified, and teacher filter
    assert len(scroll_filters) == 1
    filter_repr = repr(scroll_filters[0])
    assert "domain_rights_status" in filter_repr
    assert "speaker_verified" in filter_repr
    assert "preethaji" in filter_repr

    # teacher=all must NOT inject bogus MatchAny(any=['all', ...]) into scroll_filter
    scroll_filters.clear()
    with (
        patch(
            "app.api.teachings.source_is_authoritatively_licensed",
            side_effect=lambda **kw: kw.get("video_id") == "valid123456",
        ),
        patch("app.api.teachings.video_is_blocked", return_value=False),
        patch("app.api.teachings.citations_current", side_effect=_fake_citations_current),
    ):
        resp_all = client.get("/api/teachings/library", params={"teacher": "all"})
    assert resp_all.status_code == 200
    assert len(scroll_filters) == 1
    assert "Sri All" not in repr(scroll_filters[0])

    # Limit bounds validated
    assert client.get("/api/teachings/library?limit=26").status_code == 422
    assert client.get("/api/teachings/library?limit=0").status_code == 422


def test_teachings_library_serves_governed_projection_payload_under_canonical_collection(
    monkeypatch,
):
    monkeypatch.setattr(settings, "first_person_collection", "first_person_v10")
    monkeypatch.setattr(settings, "canonical_evidence_collection", "governed_evidence_v1")
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    monkeypatch.setattr(settings, "first_person_context_harness_enabled", False)

    seen_collections: list[str] = []
    gov_point = SimpleNamespace(
        id="gov-pt-1",
        payload={
            "evidence_id": "gov-ev-1",
            "source_id": "gov-src-1",
            "source_type": "video",
            "source_url": "https://www.youtube.com/watch?v=govVid12345",
            "source_title": "Governed Awakening Talk",
            "source_release_version": "1",
            "domain_rights_status": "licensed",
            "speaker_verified": True,
            "guru_id": "preethaji",
            "verbatim_text": "Awareness frees attention from old conditioning.",
            "start_ms": 5000,
            "end_ms": 18000,
        },
    )

    class _FakeQdrant:
        def scroll(
            self, collection_name, scroll_filter=None, limit=25, with_payload=True, **kwargs
        ):
            seen_collections.append(collection_name)
            return [gov_point], None

    fake_fp_ctx = SimpleNamespace(_collection="stale_context_col", _client=_FakeQdrant())
    fake_container = SimpleNamespace(
        qdrant_client=_FakeQdrant(),
        qdrant=None,
        first_person_context_store=fake_fp_ctx,
        embedding=None,
    )
    app.dependency_overrides[get_container_async] = lambda: fake_container

    async def _current(_cits, *, verbatim=False):
        return True

    with (
        patch(
            "app.api.teachings.source_is_authoritatively_licensed",
            side_effect=lambda **kw: kw.get("video_id") == "govVid12345",
        ),
        patch("app.api.teachings.video_is_blocked", return_value=False),
        patch("app.api.teachings.citations_current", side_effect=_current),
    ):
        resp = client.get("/api/teachings/library")

    assert resp.status_code == 200
    assert seen_collections == ["governed_evidence_v1"]
    body = resp.json()
    assert body["available"] is True
    assert body["total"] == 1
    assert body["items"][0]["evidence_id"] == "gov-ev-1"
    assert body["items"][0]["teacher"] == "Sri Preethaji"

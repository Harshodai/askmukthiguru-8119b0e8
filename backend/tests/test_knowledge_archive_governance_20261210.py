"""Section 13.3 Knowledge Archive and Rights Governance workspace tests (2026-12-10)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from services.auth_service import get_current_user_from_supabase
from services.knowledge_archive_governance import (
    KnowledgeArchiveGovernanceService,
    derive_allowed_uses,
)


class _FakeQuery:
    def __init__(self, tables: dict[str, list[dict[str, Any]]], name: str) -> None:
        self._tables = tables
        self._name = name
        self._op = "select"
        self._payload: Any = None
        self._filters: list[tuple[str, Any]] = []
        self._in_filters: list[tuple[str, set[Any]]] = []
        self._order_col: str | None = None
        self._order_desc = False
        self._limit: int | None = None

    def select(self, *_a: Any, **_kw: Any) -> _FakeQuery:
        self._op = "select"
        return self

    def insert(self, payload: dict[str, Any]) -> _FakeQuery:
        self._op = "insert"
        self._payload = payload
        return self

    def update(self, payload: dict[str, Any]) -> _FakeQuery:
        self._op = "update"
        self._payload = payload
        return self

    def upsert(self, payload: dict[str, Any], **_kw: Any) -> _FakeQuery:
        self._op = "upsert"
        self._payload = payload
        return self

    def eq(self, col: str, val: Any) -> _FakeQuery:
        self._filters.append((col, val))
        return self

    def in_(self, col: str, vals: list[Any]) -> _FakeQuery:
        self._in_filters.append((col, set(vals)))
        return self

    def order(self, col: str, *, desc: bool = False) -> _FakeQuery:
        self._order_col = col
        self._order_desc = desc
        return self

    def limit(self, n: int) -> _FakeQuery:
        self._limit = n
        return self

    def _matches(self, row: dict[str, Any]) -> bool:
        for col, val in self._filters:
            if row.get(col) != val:
                return False
        for col, vals in self._in_filters:
            if row.get(col) not in vals:
                return False
        return True

    def execute(self) -> SimpleNamespace:
        rows = self._tables.setdefault(self._name, [])
        if self._op == "insert":
            rec = {"id": str(uuid4()), **self._payload}
            rows.append(rec)
            return SimpleNamespace(data=[dict(rec)])
        if self._op == "upsert":
            eid = self._payload.get("evidence_id")
            rows[:] = [r for r in rows if r.get("evidence_id") != eid]
            rec = dict(self._payload)
            rows.append(rec)
            return SimpleNamespace(data=[dict(rec)])
        if self._op == "update":
            updated = []
            for r in rows:
                if self._matches(r):
                    r.update(self._payload)
                    updated.append(dict(r))
            return SimpleNamespace(data=updated)

        matched = [dict(r) for r in rows if self._matches(r)]
        if self._order_col:
            matched.sort(key=lambda r: str(r.get(self._order_col) or ""), reverse=self._order_desc)
        if self._limit is not None:
            matched = matched[: self._limit]
        return SimpleNamespace(data=matched)


class _FakeSupabase:
    def __init__(self, tables: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.tables = tables or {}
        self.rpc_calls: list[tuple[str, dict[str, Any]]] = []

    def table(self, name: str) -> _FakeQuery:
        return _FakeQuery(self.tables, name)

    def rpc(self, name: str, args: dict[str, Any]) -> SimpleNamespace:
        self.rpc_calls.append((name, args))
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=True))


def _seed_tables() -> tuple[str, str, dict[str, list[dict[str, Any]]]]:
    rel_active = str(uuid4())
    rel_unverified = str(uuid4())
    future = (datetime.now(UTC) + timedelta(days=90)).isoformat()
    tables: dict[str, list[dict[str, Any]]] = {
        "source_releases": [
            {
                "id": rel_active,
                "corpus_id": "default",
                "source_identity": "yt:talk-1",
                "source_url": "https://www.youtube.com/watch?v=talk1234567",
                "release_version": 2,
                "content_checksum": "a" * 64,
                "status": "active",
                "rights_status": "licensed",
                "rights_basis_ref": "CONTENT-RIGHTS#row-12",
                "withdrawn_at": None,
                "withdrawal_reason": None,
                "allowed_uses": {
                    "serve": True,
                    "quote": True,
                    "render": True,
                    "export": True,
                    "publish": True,
                },
                "expires_at": future,
                "review_due_at": future,
                "created_at": "2026-12-01T00:00:00Z",
            },
            {
                "id": str(uuid4()),
                "corpus_id": "default",
                "source_identity": "yt:talk-1",
                "source_url": "https://www.youtube.com/watch?v=talk1234567",
                "release_version": 1,
                "content_checksum": "b" * 64,
                "status": "superseded",
                "rights_status": "licensed",
                "rights_basis_ref": "CONTENT-RIGHTS#row-12",
                "withdrawn_at": None,
                "created_at": "2026-11-01T00:00:00Z",
            },
            {
                "id": rel_unverified,
                "corpus_id": "default",
                "source_identity": "yt:talk-2",
                "source_url": "https://www.youtube.com/watch?v=talk7654321",
                "release_version": 1,
                "content_checksum": "c" * 64,
                "status": "pending",
                "rights_status": "unverified",
                "rights_basis_ref": None,
                "withdrawn_at": None,
                "created_at": "2026-12-02T00:00:00Z",
            },
        ],
        "canonical_evidence": [
            {
                "evidence_id": "ev-1",
                "release_id": rel_active,
                "source_id": "src-1",
                "source_type": "video",
                "source_title": "Being and Doing",
                "teacher_id": "krishnaji",
                "speaker_verified": True,
                "verification_status": "human_verified",
                "rights_status": "licensed",
                "transcription_confidence": 0.94,
                "chunker_version": "boundary_v1:sentence_closing_12-40s",
                "content_hash": "d" * 64,
                "original_text": "Awareness is the inner state.",
            },
            {
                "evidence_id": "ev-2",
                "release_id": rel_unverified,
                "source_id": "src-2",
                "source_type": "video",
                "source_title": "Pending Talk",
                "teacher_id": None,
                "speaker_verified": False,
                "verification_status": "unverified",
                "rights_status": "unverified",
                "transcription_confidence": 0.72,
                "chunker_version": "unknown_legacy",
                "content_hash": "e" * 64,
                "original_text": "Pending passage.",
            },
        ],
        "evidence_speaker_reviews": [
            {
                "evidence_id": "ev-1",
                "teacher_id": "krishnaji",
                "reviewer_id": str(uuid4()),
                "evidence_ref": "ecapa-anchor-1",
                "reviewed_at": "2026-12-01T00:00:00Z",
            }
        ],
        "evidence_corrections": [],
        "corpus_sync_outbox": [
            {"id": 1, "release_id": rel_active, "target_store": "qdrant", "status": "completed"},
            {
                "id": 2,
                "release_id": rel_unverified,
                "target_store": "qdrant",
                "status": "dead_letter",
            },
        ],
        "corpus_gate_rejections": [
            {
                "id": 1,
                "source_identity": "yt:bad",
                "reason": "no_speech_detected:0.01",
                "tier": "pre_asr",
            }
        ],
    }
    return rel_active, rel_unverified, tables


def test_derive_allowed_uses_fails_closed_for_unverified_withdrawn_or_expired() -> None:
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    future = (datetime.now(UTC) + timedelta(days=30)).isoformat()

    assert derive_allowed_uses(
        rights_status="unverified",
        withdrawn_at=None,
        expires_at=future,
        verified_speaker_count=1,
        total_evidence_count=1,
        explicit_allowed_uses={
            "serve": True,
            "quote": True,
            "render": True,
            "export": True,
            "publish": True,
        },
    ) == {"serve": False, "quote": False, "render": False, "export": False, "publish": False}

    assert derive_allowed_uses(
        rights_status="licensed",
        withdrawn_at="2026-12-05T00:00:00Z",
        expires_at=future,
        verified_speaker_count=1,
        total_evidence_count=1,
    ) == {"serve": False, "quote": False, "render": False, "export": False, "publish": False}

    assert derive_allowed_uses(
        rights_status="licensed",
        withdrawn_at=None,
        expires_at=past,
        verified_speaker_count=1,
        total_evidence_count=1,
    ) == {"serve": False, "quote": False, "render": False, "export": False, "publish": False}

    # Licensed without verified speakers cannot render or publish.
    assert derive_allowed_uses(
        rights_status="licensed",
        withdrawn_at=None,
        expires_at=future,
        verified_speaker_count=0,
        total_evidence_count=1,
    ) == {"serve": True, "quote": True, "render": False, "export": True, "publish": False}


def test_inventory_history_rights_correction_and_speaker_review() -> None:
    rel_active, rel_unverified, tables = _seed_tables()
    db = _FakeSupabase(tables)
    svc = KnowledgeArchiveGovernanceService(db)

    inv = svc.list_inventory()
    assert inv["summary"]["total_sources"] == 2
    assert inv["summary"]["safe_to_serve"] == 1
    assert inv["summary"]["safe_to_publish"] == 1
    active_item = next(i for i in inv["items"] if i["source_identity"] == "yt:talk-1")
    assert active_item["version_count"] == 2
    assert active_item["allowed_uses"]["publish"] is True

    hist = svc.get_source_history("yt:talk-1")
    assert [v["release_version"] for v in hist["versions"]] == [2, 1]
    assert len(hist["evidence"]) == 1
    assert hist["evidence"][0]["content_hash"] == "d" * 64

    # Licensing without a basis ref must fail closed.
    with pytest.raises(ValueError, match="rights_basis_ref"):
        svc.update_release_rights(
            rel_unverified,
            rights_status="licensed",
            rights_basis_ref="",
            allowed_uses=None,
            expires_at=None,
            review_due_at=None,
        )

    updated = svc.update_release_rights(
        rel_unverified,
        rights_status="licensed",
        rights_basis_ref="CONTENT-RIGHTS#row-99",
        allowed_uses={
            "serve": True,
            "quote": True,
            "render": False,
            "export": True,
            "publish": False,
        },
        expires_at="2027-12-31T00:00:00Z",
        review_due_at="2027-06-01T00:00:00Z",
    )
    assert updated["rights_status"] == "licensed"
    assert updated["rights_basis_ref"] == "CONTENT-RIGHTS#row-99"

    corr = svc.record_correction(
        "ev-1",
        corrected_text="Awareness is the inner state of being.",
        reason="Fixed trailing clause",
        actor_id=str(uuid4()),
        approved=True,
    )
    assert corr["correction_version"] == 1
    # Original immutable text untouched.
    assert tables["canonical_evidence"][0]["original_text"] == "Awareness is the inner state."

    rev = svc.record_speaker_review(
        "ev-2",
        teacher_id="preethaji",
        evidence_ref="ecapa-manual-2",
        reviewer_id=str(uuid4()),
    )
    assert rev["teacher_id"] == "preethaji"

    cons = svc.get_consistency_and_releases()
    assert cons["outbox_by_store"]["qdrant"]["completed"] == 1
    assert cons["outbox_by_store"]["qdrant"]["dead_letter"] == 1
    assert cons["releases_by_status"]["active"] == 1
    assert len(cons["recent_rejections"]) == 1


def test_governance_routes_require_aal2_admin_and_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    rel_active, _, tables = _seed_tables()
    db = _FakeSupabase(tables)
    admin_id = "00000000-0000-0000-0000-0000000000aa"
    monkeypatch.setattr(settings, "admin_user_ids", admin_id)
    monkeypatch.setattr("app.api.governance_archive.telemetry_db._get_client", lambda: db)

    client = TestClient(app)

    async def _aal1():
        return {"id": admin_id, "is_superuser": True, "aal": "aal1"}

    app.dependency_overrides[get_current_user_from_supabase] = _aal1
    try:
        assert client.get("/api/admin/governance/inventory").status_code == 403
    finally:
        app.dependency_overrides.pop(get_current_user_from_supabase, None)

    async def _aal2():
        return {"id": admin_id, "is_superuser": True, "aal": "aal2"}

    app.dependency_overrides[get_current_user_from_supabase] = _aal2
    try:
        r = client.get("/api/admin/governance/inventory")
        assert r.status_code == 200
        assert r.json()["summary"]["total_sources"] == 2

        h = client.get("/api/admin/governance/sources/yt:talk-1/history")
        assert h.status_code == 200
        assert len(h.json()["versions"]) == 2

        w = client.post(
            f"/api/admin/governance/releases/{rel_active}/withdraw",
            json={"reason": "Owner requested removal"},
        )
        assert w.status_code == 200
        assert db.rpc_calls[0][0] == "withdraw_evidence_release"
    finally:
        app.dependency_overrides.pop(get_current_user_from_supabase, None)

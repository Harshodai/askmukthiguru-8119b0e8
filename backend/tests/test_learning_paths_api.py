import asyncio
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException, Response
from fastapi.testclient import TestClient

from app.api import learning_paths as api
from domain.evidence_contract import EvidenceCandidate

PACING = {"objectives": ["Notice a thought"], "session_minutes": 20, "sessions_per_week": 3}


class Store:
    revisions = {}
    reviews = {}

    def __init__(self, client):
        pass

    def create(self, row):
        self.revisions[(row["tenant_id"], row["revision_id"])] = row
        return row

    def revision(self, tenant, revision_id):
        return self.revisions.get((tenant, revision_id))

    def decision(self, tenant, revision_id):
        return self.reviews.get((tenant, revision_id))

    def review(self, row):
        self.reviews[(row["tenant_id"], row["revision_id"])] = row

    def approved(self, tenant, offset, limit):
        return [
            (self.revisions[key], row)
            for key, row in self.reviews.items()
            if key[0] == tenant and row["decision"] == "approved"
        ][offset : offset + limit]


def test_review_is_separate_tenant_scoped_and_withdrawal_refuses(monkeypatch):
    Store.revisions, Store.reviews = {}, {}
    monkeypatch.setattr(api, "LearningPathStore", Store)
    monkeypatch.setattr(api, "_client", lambda: object())
    available = {
        "a": EvidenceCandidate(
            evidence_id="a",
            source_id="s",
            source_title="Source",
            source_url="https://example.com",
            text="text",
            retrieval_source="test",
        )
    }

    class Resolver:
        def __init__(self, client):
            pass

        def resolve(self, ids, *, tenant_id, corpus_id):
            assert tenant_id == "tenant-a"
            return {
                evidence_id: available[evidence_id]
                for evidence_id in ids
                if evidence_id in available
            }

    monkeypatch.setattr(api, "EvidenceGovernanceStore", Resolver)
    author = {"id": str(uuid4()), "tenant_id": "tenant-a"}
    reviewer = {"id": str(uuid4()), "tenant_id": "tenant-a"}
    foreign = {"id": str(uuid4()), "tenant_id": "tenant-b"}
    row = api.create_draft(api.DraftInput(title="Path", evidence_ids=["a"], **PACING), author)
    revision = UUID(row["revision_id"])
    with pytest.raises(HTTPException) as self_review:
        api.approve(revision, author)
    assert self_review.value.status_code == 403
    with pytest.raises(HTTPException) as cross_tenant:
        api.approve(revision, foreign)
    assert cross_tenant.value.status_code == 404
    api.approve(revision, reviewer)
    with pytest.raises(HTTPException) as duplicate:
        api.approve(revision, reviewer)
    assert duplicate.value.status_code == 409
    assert api.read_path(revision, Response(), author)["steps"][0]["evidence_id"] == "a"
    assert api.list_paths(Response(), foreign, 0, 20) == {
        "paths": [],
        "offset": 0,
        "limit": 20,
        "next_offset": None,
    }
    with pytest.raises(HTTPException) as cross_read:
        api.read_path(revision, Response(), foreign)
    assert cross_read.value.status_code == 404
    available["b"] = available["a"].model_copy(update={"evidence_id": "b"})
    another = api.create_draft(
        api.DraftInput(title="Still available", evidence_ids=["b"], **PACING), author
    )
    another_revision = UUID(another["revision_id"])
    api.approve(another_revision, reviewer)
    del available["a"]
    with pytest.raises(HTTPException) as withdrawn:
        api.read_path(revision, Response(), author)
    assert withdrawn.value.status_code == 404
    assert api.list_paths(Response(), author, 0, 1) == {
        "paths": [],
        "offset": 0,
        "limit": 1,
        "next_offset": 1,
    }
    assert api.list_paths(Response(), author, 1, 1)["paths"][0]["path_id"] == str(another_revision)


def test_http_admin_requires_aal2_and_learner_response_is_not_cached(monkeypatch):
    Store.revisions, Store.reviews = {}, {}
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    assert client.post(
        "/api/learning-paths/drafts", json={"title": "x", "evidence_ids": ["a"]}
    ).status_code in (401, 403)
    user = {"id": str(uuid4()), "tenant_id": "tenant-a"}
    app.dependency_overrides[api.get_current_user_from_supabase] = lambda: user
    monkeypatch.setattr(api, "_client", lambda: object())
    monkeypatch.setattr(api, "LearningPathStore", Store)
    response = client.get("/api/learning-paths")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    missing = client.get(f"/api/learning-paths/{uuid4()}")
    assert missing.status_code == 404
    assert missing.headers["cache-control"] == "private, no-store"
    draft = {"title": "Path", "evidence_ids": ["a"]}
    user.update(is_superuser=True, aal="aal1")
    assert client.post("/api/learning-paths/drafts", json=draft).status_code == 403
    user["aal"] = "aal2"
    invalid = client.post("/api/learning-paths/drafts", json={"title": "Path", "evidence_ids": []})
    assert invalid.status_code == 422
    assert invalid.headers["cache-control"] == "private, no-store"
    created = client.post("/api/learning-paths/drafts", json=draft)
    assert created.status_code == 201
    assert created.json()["tenant_id"] == "tenant-a"


def test_learning_progress_requires_active_consent_and_stays_tenant_scoped(monkeypatch):
    user_id = str(uuid4())
    revision_id = uuid4()
    recorded = []
    events = [
        {"evidence_id": "evidence-a", "event_type": "completed"},
        {"evidence_id": "evidence-b", "event_type": "completed"},
    ]

    class ProgressStore:
        def __init__(self, _client):
            pass

        def revision(self, tenant, revision):
            return {"tenant_id": tenant, "revision_id": revision} if tenant == "tenant-a" else None

        def decision(self, tenant, revision):
            return {"decision": "approved"} if tenant == "tenant-a" else None

        def progress_events(self, tenant, user, revision, receipt):
            assert (tenant, user, revision, receipt) == (
                "tenant-a",
                user_id,
                str(revision_id),
                "active-receipt",
            )
            return events

        def record_progress(self, row):
            recorded.append(row)
            return row

    class Consent:
        active = {"id": "active-receipt"}

        def __init__(self, supabase_client):
            assert supabase_client is marker

        async def active_consent(self, *, user_id, tenant_id):
            assert user_id == str(UUID(user_id))
            assert tenant_id == "tenant-a"
            return self.active

    marker = object()
    monkeypatch.setattr(api, "_client", lambda: marker)
    monkeypatch.setattr(api, "LearningPathStore", ProgressStore)
    monkeypatch.setattr(api, "MemoryOutbox", Consent)
    monkeypatch.setattr(
        api,
        "_compile",
        lambda *_args: {"steps": [{"evidence_id": "evidence-a"}]},
    )
    user = {"id": user_id, "tenant_id": "tenant-a"}
    response = Response()
    current = asyncio.run(api.read_progress(revision_id, response, user))
    assert current == {"revision_id": str(revision_id), "completed_evidence_ids": ["evidence-a"]}
    assert response.headers["Cache-Control"] == "private, no-store"

    saved = asyncio.run(
        api.record_progress(
            revision_id,
            api.ProgressInput(evidence_id="evidence-a", completed=False),
            Response(),
            user,
        )
    )
    assert saved == {"recorded": True, "event_type": "reopened", "evidence_id": "evidence-a"}
    assert recorded == [
        {
            "tenant_id": "tenant-a",
            "user_id": user_id,
            "revision_id": str(revision_id),
            "evidence_id": "evidence-a",
            "event_type": "reopened",
            "consent_receipt_id": "active-receipt",
        }
    ]

    Consent.active = None
    with pytest.raises(HTTPException) as no_consent:
        asyncio.run(api.read_progress(revision_id, Response(), user))
    assert no_consent.value.status_code == 403
    with pytest.raises(HTTPException) as foreign_teaching:
        asyncio.run(
            api.record_progress(
                revision_id,
                api.ProgressInput(evidence_id="evidence-b", completed=True),
                Response(),
                user,
            )
        )
    assert foreign_teaching.value.status_code == 404
    assert len(recorded) == 1


def test_approval_refused_without_objectives_and_pacing(monkeypatch):
    Store.revisions, Store.reviews = {}, {}
    monkeypatch.setattr(api, "LearningPathStore", Store)
    monkeypatch.setattr(api, "_client", lambda: object())
    author = {"id": str(uuid4()), "tenant_id": "tenant-a"}
    reviewer = {"id": str(uuid4()), "tenant_id": "tenant-a"}
    row = api.create_draft(api.DraftInput(title="Bare", evidence_ids=["a"]), author)
    with pytest.raises(HTTPException) as refused:
        api.approve(UUID(row["revision_id"]), reviewer)
    assert refused.value.status_code == 422
    assert not Store.reviews


def test_draft_objectives_are_bounded_per_string_and_in_count():
    from pydantic import ValidationError

    base = {"title": "Path", "evidence_ids": ["a"]}
    api.DraftInput(**base, objectives=["x" * 300] * 10)  # at the limits: accepted
    for bad in (["x" * 301], [""], ["ok"] * 11):
        with pytest.raises(ValidationError):
            api.DraftInput(**base, objectives=bad)

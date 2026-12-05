"""Research collections, comparisons, program plans, retreat resume and org writes (Lane 5).

What is real: the FastAPI router and its scope dependencies (including the real
require_organization_permission), EditorialIntelligenceService with its real state machine, the
real comparison/program logic, and the in-memory tenant filtering.

What is fixture-backed: Supabase. Organization membership is a scripted RPC fake, evidence
resolution is a dict that tests mutate to simulate withdrawal, and persistence uses the in-memory
editorial/workspace stores. SupabaseWorkspaceStore is checked against a recording fake client
(tenant filter on every statement) -- RLS and the real PostgREST path are NOT proven here; see
the disposable-Postgres verify script for that.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import editorial, organization_workspace
from app.api.organization_workspace import WorkspaceScope
from app.dependencies import get_container_async
from domain.evidence_contract import EvidenceCandidate
from services.editorial.editorial_service import EditorialIntelligenceService
from services.editorial.research_workspace import (
    EvidenceSet,
    InMemoryWorkspaceStore,
    SupabaseWorkspaceStore,
    WorkspaceConflict,
    compare_evidence_sets,
)
from services.evidence_governance import EvidenceGovernanceUnavailable
from services.tenant_context import TenantContext

USER = "11111111-1111-4111-8111-111111111111"
ORG_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ORG_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
HA = {"X-Organization-ID": ORG_A}
HB = {"X-Organization-ID": ORG_B}


def ev(eid: str, text: str = "Teaching", version: str = "1") -> EvidenceCandidate:
    return EvidenceCandidate(
        evidence_id=eid,
        source_id=f"src-{eid}",
        source_url="https://example.com/s",
        source_title="Source",
        source_version=version,
        content_hash=f"hash-{eid}-{version}",
        text=text,
        retrieval_source="fixture",
    )


class Members:
    """Scripted resolve_organization_access RPC: org -> permissions (absent = not a member)."""

    def __init__(self):
        self.perms = {ORG_A: ["editorial.read", "editorial.write"], ORG_B: ["editorial.read"]}

    def rpc(self, name, params):
        self.org = params["p_organization_id"]
        return self

    def execute(self):
        perms = self.perms.get(self.org)
        return SimpleNamespace(
            data=[{"tenant_id": f"org_{self.org}", "permissions": perms}] if perms else []
        )


@pytest.fixture
def env(monkeypatch):
    live = {e: ev(e, f"text {e}") for e in ("e1", "e2", "e3", "e4")}  # mutate to withdraw/change
    store = InMemoryWorkspaceStore()
    svc = EditorialIntelligenceService(
        search_fn=lambda topic, scope, limit: [live[k] for k in ("e1", "e2")],
        evidence_resolver=lambda ids: {i: live[i] for i in ids if i in live},
    )
    members = Members()
    user = {"id": USER, "aal": "aal2", "is_superuser": True, "tenant_id": "legacy"}
    app = FastAPI()
    app.dependency_overrides[editorial._require_admin] = lambda: user
    app.dependency_overrides[get_container_async] = lambda: object()
    app.include_router(editorial.router)
    monkeypatch.setattr("services.organization_access.telemetry_db._get_client", lambda: members)
    monkeypatch.setattr(
        organization_workspace.settings,
        "anon_session_hmac_secret",
        "research-view-test-signing-key-0123456789abcdef",
    )
    monkeypatch.setattr(editorial, "get_editorial_service", lambda _: svc)
    monkeypatch.setattr(editorial, "_workspace_store", lambda _: store)
    return SimpleNamespace(
        client=TestClient(app), live=live, svc=svc, members=members, user=user, store=store
    )


def _get(env, pid, tenant="legacy"):
    # The store is tenant-filtered, so direct reads need the same TenantContext as the request.
    with TenantContext.scope(tenant):
        return env.svc.get_project(pid)


def mk_project(env, headers=None, retreat=False):
    r = env.client.post(
        "/api/editorial/projects",
        headers=headers or {},
        json={
            "title": "Title",
            "topic": "Topic",
            "target_format": "retreat_session" if retreat else "youtube_video",
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["project_id"]


# ---- collections ----------------------------------------------------------------------------


def test_collection_lifecycle_in_org_scope_resolves_current_evidence(env):
    c = env.client
    col = c.post("/api/editorial/collections", headers=HA, json={"name": "Set"}).json()
    base = f"/api/editorial/collections/{col['id']}"
    assert (
        c.post(
            f"{base}/items", headers=HA, json={"kind": "evidence", "evidence_id": "e1"}
        ).status_code
        == 201
    )
    # duplicate -> 409, unknown/withdrawn evidence -> 422
    assert (
        c.post(
            f"{base}/items", headers=HA, json={"kind": "evidence", "evidence_id": "e1"}
        ).status_code
        == 409
    )
    assert (
        c.post(
            f"{base}/items", headers=HA, json={"kind": "evidence", "evidence_id": "nope"}
        ).status_code
        == 422
    )
    # malformed reference never reaches the store
    assert (
        c.post(
            f"{base}/items", headers=HA, json={"kind": "dossier", "evidence_id": "e1"}
        ).status_code
        == 422
    )
    got = c.get(base, headers=HA)
    assert got.headers["cache-control"] == "private, no-store"
    assert got.json()["items"][0]["evidence"]["text"] == "text e1"
    assert got.json()["evidence_view_token"].startswith("rv1.")
    del env.live["e1"]  # withdrawn after saving: refresh drops the text
    item = c.get(base, headers=HA).json()["items"][0]
    assert item["status"] == "unavailable" and item["evidence"] is None
    assert "text e1" not in c.get(base, headers=HA).text
    assert c.delete(f"{base}/items/{item['id']}", headers=HA).status_code == 204
    assert c.delete(base, headers=HA).status_code == 204
    assert c.get(base, headers=HA).status_code == 404


def test_org_and_personal_collections_are_isolated(env):
    c = env.client
    org = c.post("/api/editorial/collections", headers=HA, json={"name": "Org"}).json()
    own = c.post("/api/editorial/collections", json={"name": "Personal"}).json()
    assert [
        x["name"] for x in c.get("/api/editorial/collections", headers=HA).json()["collections"]
    ] == ["Org"]
    assert [x["name"] for x in c.get("/api/editorial/collections").json()["collections"]] == [
        "Personal"
    ]
    # Guessing IDs across scopes is a 404 in both directions, also for writes.
    assert c.get(f"/api/editorial/collections/{org['id']}").status_code == 404
    assert c.get(f"/api/editorial/collections/{own['id']}", headers=HA).status_code == 404
    assert c.delete(f"/api/editorial/collections/{own['id']}", headers=HA).status_code == 404
    assert (
        c.post(
            f"/api/editorial/collections/{own['id']}/items",
            headers=HA,
            json={"kind": "evidence", "evidence_id": "e1"},
        ).status_code
        == 404
    )
    # Another org (read-only member) sees nothing of org A.
    assert c.get("/api/editorial/collections", headers=HB).json()["collections"] == []


def test_write_needs_write_permission_and_membership_is_live(env):
    c = env.client
    assert c.get("/api/editorial/collections", headers=HB).status_code == 200  # read-only ok
    assert c.post("/api/editorial/collections", headers=HB, json={"name": "x"}).status_code == 403
    assert (
        c.post(
            "/api/editorial/projects", headers=HB, json={"title": "Tt", "topic": "Tt"}
        ).status_code
        == 403
    )
    env.members.perms.pop(ORG_A)  # revoked
    assert c.get("/api/editorial/collections", headers=HA).status_code == 403
    assert c.post("/api/editorial/collections", headers=HA, json={"name": "x"}).status_code == 403
    assert (
        c.get("/api/editorial/collections", headers={"X-Organization-ID": "bad"}).status_code == 400
    )


def test_org_tenant_claim_cannot_enter_via_legacy_path_and_learners_are_denied(env, monkeypatch):
    env.user["tenant_id"] = f"org_{ORG_A}"
    assert env.client.get("/api/editorial/collections").status_code == 403
    assert env.client.post("/api/editorial/collections", json={"name": "x"}).status_code == 403
    # Without the admin override a non-admin/anonymous caller never reaches the workspace.
    app = FastAPI()
    app.include_router(editorial.router)
    anon = TestClient(app)
    assert anon.get("/api/editorial/collections", headers=HA).status_code in (401, 403)


def test_dossier_items_use_saved_dossier_and_foreign_projects_are_rejected(env):
    c = env.client
    pid = mk_project(env, HA)
    col = c.post("/api/editorial/collections", headers=HA, json={"name": "S"}).json()
    url = f"/api/editorial/collections/{col['id']}/items"
    body = {"kind": "dossier", "project_id": pid}
    assert c.post(url, headers=HA, json=body).status_code == 422  # no dossier yet
    assert (
        c.post(
            f"/api/editorial/projects/{pid}/dossier", headers=HA, json={"topic": "Topic"}
        ).status_code
        == 200
    )
    assert c.post(url, headers=HA, json=body).status_code == 201
    # a personal project cannot be attached to an org collection
    personal = mk_project(env)
    c.post(f"/api/editorial/projects/{personal}/dossier", json={"topic": "Topic"})
    assert (
        c.post(url, headers=HA, json={"kind": "dossier", "project_id": personal}).status_code == 422
    )


# ---- comparison -----------------------------------------------------------------------------


def test_compare_logic_agreement_divergence_withdrawn_stale_conflicts():
    live = {"a": ev("a"), "b": ev("b"), "c": ev("c", version="2"), "d": ev("d")}
    resolve = lambda ids: {i: live[i] for i in ids if i in live}  # noqa: E731
    s1 = EvidenceSet(
        "one",
        ["a", "b", "gone", "c"],
        saved={"c": ev("c", version="1")},  # changed since saved -> stale
        conflicts=[
            {"evidence_a": "a", "evidence_b": "b"},
            {"evidence_a": "a", "evidence_b": "gone"},
        ],
    )
    s2 = EvidenceSet("two", ["b", "d"])
    out = compare_evidence_sets([s1, s2], resolve)
    one, two = out["sets"]
    assert out["agreement"] == ["b"]
    assert one["only_here"] == ["a"] and two["only_here"] == ["d"]
    assert one["withdrawn"] == ["gone"] and one["stale"] == ["c"]
    assert out["potential_conflicts"] == [{"set": "one", "evidence_a": "a", "evidence_b": "b"}]
    # Only currently resolved, non-stale evidence is shown.
    assert set(out["evidence"]) == {"a", "b", "d"}
    assert "gone" not in str(out["evidence"])


def test_compare_route_drops_withdrawn_evidence_on_refresh_and_is_scoped(env):
    c = env.client
    pid = mk_project(env, HA)
    c.post(f"/api/editorial/projects/{pid}/dossier", headers=HA, json={"topic": "Topic"})
    body = {
        "sets": [
            {"label": "dossier", "project_id": pid},
            {"label": "picked", "evidence_ids": ["e2", "e3"]},
        ]
    }
    first = c.post("/api/editorial/comparisons", headers=HA, json=body)
    assert first.status_code == 200 and first.headers["cache-control"] == "private, no-store"
    assert first.json()["agreement"] == ["e2"]
    assert first.json()["evidence_view_token"].startswith("rv1.")
    del env.live["e2"]
    again = c.post("/api/editorial/comparisons", headers=HA, json=body).json()
    assert again["agreement"] == [] and "e2" not in again["evidence"]
    assert again["sets"][0]["withdrawn"] == ["e2"]
    # Read-only member may compare; an outsider's project is a 404, not a leak.
    assert c.post("/api/editorial/comparisons", headers=HB, json=body).status_code == 404
    bad = {
        "sets": [
            {"label": "x", "project_id": pid, "evidence_ids": ["e1"]},
            {"label": "y", "evidence_ids": ["e1"]},
        ]
    }
    assert c.post("/api/editorial/comparisons", headers=HA, json=bad).status_code == 422
    assert (
        c.post(
            "/api/editorial/comparisons", headers=HA, json={"sets": [body["sets"][0]]}
        ).status_code
        == 422
    )


def test_open_research_view_revalidation_detects_withdrawal_and_changed_content(env):
    c = env.client
    col = c.post("/api/editorial/collections", headers=HA, json={"name": "Revalidate"}).json()
    for evidence_id in ("e1", "e2", "e3", "e4"):
        assert (
            c.post(
                f"/api/editorial/collections/{col['id']}/items",
                headers=HA,
                json={"kind": "evidence", "evidence_id": evidence_id},
            ).status_code
            == 201
        )
    view = c.get(f"/api/editorial/collections/{col['id']}", headers=HA)
    token = view.json()["evidence_view_token"]
    assert "text e1" not in token and "text e2" not in token

    env.live["e1"] = ev("e1", "corrected e1", version="2")
    del env.live["e2"]
    env.live["e3"] = env.live["e3"].model_copy(update={"content_hash": "corrected-hash-e3"})
    checked = c.post(
        "/api/editorial/research/views/revalidate",
        headers=HA,
        json={"view_token": token},
    )
    assert checked.status_code == 200, checked.text
    assert checked.headers["cache-control"] == "private, no-store"
    assert checked.json() == {
        "statuses": [
            {"evidence_id": "e1", "status": "changed"},
            {"evidence_id": "e2", "status": "unavailable"},
            {"evidence_id": "e3", "status": "changed"},
            {"evidence_id": "e4", "status": "available"},
        ]
    }
    assert "corrected e1" not in checked.text and "text e3" not in checked.text


def test_revalidation_token_is_bound_to_actor_tenant_and_live_membership(env):
    c = env.client
    col = c.post("/api/editorial/collections", headers=HA, json={"name": "Scoped"}).json()
    c.post(
        f"/api/editorial/collections/{col['id']}/items",
        headers=HA,
        json={"kind": "evidence", "evidence_id": "e1"},
    )
    token = c.get(f"/api/editorial/collections/{col['id']}", headers=HA).json()[
        "evidence_view_token"
    ]
    path = "/api/editorial/research/views/revalidate"
    assert c.post(path, headers=HB, json={"view_token": token}).status_code == 404
    env.user["id"] = "22222222-2222-4222-8222-222222222222"
    assert c.post(path, headers=HA, json={"view_token": token}).status_code == 404
    env.user["id"] = USER
    env.members.perms.pop(ORG_A)
    denied = c.post(path, headers=HA, json={"view_token": token})
    assert denied.status_code == 403


def test_revalidation_fails_closed_for_bad_expired_and_unavailable_views(env, monkeypatch):
    c = env.client
    col = c.post("/api/editorial/collections", headers=HA, json={"name": "Expiry"}).json()
    c.post(
        f"/api/editorial/collections/{col['id']}/items",
        headers=HA,
        json={"kind": "evidence", "evidence_id": "e1"},
    )
    token = c.get(f"/api/editorial/collections/{col['id']}", headers=HA).json()[
        "evidence_view_token"
    ]
    path = "/api/editorial/research/views/revalidate"
    assert c.post(path, headers=HA, json={"view_token": "not-a-token"}).status_code == 400

    issued_at = organization_workspace.time.time()
    monkeypatch.setattr(organization_workspace.time, "time", lambda: issued_at + 301)
    expired = c.post(path, headers=HA, json={"view_token": token})
    assert expired.status_code == 401
    assert expired.headers["cache-control"] == "private, no-store"
    monkeypatch.setattr(organization_workspace.time, "time", lambda: issued_at)

    def unavailable(_ids):
        raise EvidenceGovernanceUnavailable("fixture store offline")

    env.svc._evidence_resolver = unavailable
    failed = c.post(path, headers=HA, json={"view_token": token})
    assert failed.status_code == 503
    assert failed.headers["cache-control"] == "private, no-store"


def test_revalidation_batches_the_maximum_bound_view_and_rejects_overflow(env):
    c = env.client
    ids = [f"evidence-{i}" for i in range(1_000)]
    candidates = {evidence_id: ev(evidence_id) for evidence_id in ids}
    with organization_workspace.TenantContext.scope(f"org_{ORG_A}"):
        scope = WorkspaceScope(actor=USER, organization_id=UUID(ORG_A))
        token = organization_workspace._issue_evidence_view_token(scope, candidates)
        too_many = [*candidates.values(), ev("evidence-overflow")]
        with pytest.raises(EvidenceGovernanceUnavailable):
            organization_workspace._issue_evidence_view_token(scope, too_many)

    batches = []

    def resolve(batch):
        batches.append(len(batch))
        return {evidence_id: candidates[evidence_id] for evidence_id in batch}

    env.svc._evidence_resolver = resolve
    checked = c.post(
        "/api/editorial/research/views/revalidate",
        headers=HA,
        json={"view_token": token},
    )
    assert checked.status_code == 200, checked.text
    assert len(checked.json()["statuses"]) == 1_000
    assert len(batches) == 4 and max(batches) <= 256
    assert "Teaching" not in checked.text


def test_compare_collection_set(env):
    c = env.client
    col = c.post("/api/editorial/collections", headers=HA, json={"name": "S"}).json()
    c.post(
        f"/api/editorial/collections/{col['id']}/items",
        headers=HA,
        json={"kind": "evidence", "evidence_id": "e1"},
    )
    out = c.post(
        "/api/editorial/comparisons",
        headers=HA,
        json={
            "sets": [
                {"label": "c", "collection_id": col["id"]},
                {"label": "d", "evidence_ids": ["e1", "e3"]},
            ]
        },
    ).json()
    assert out["agreement"] == ["e1"]


# ---- organization project writes ------------------------------------------------------------


def test_org_project_writes_are_minimized_and_approval_stays_legacy_only(env):
    c = env.client
    r = c.post("/api/editorial/projects", headers=HA, json={"title": "Tt", "topic": "Tt"})
    assert r.status_code == 201
    assert set(r.json()) == {"project_id", "title", "topic", "status", "has_dossier"}
    pid = r.json()["project_id"]
    d = c.post(f"/api/editorial/projects/{pid}/dossier", headers=HA, json={"topic": "Topic"})
    assert d.json()["has_dossier"] is True and "text e1" not in d.text
    for path in ("approve", "publish"):
        assert (
            c.post(
                f"/api/editorial/projects/{pid}/{path}", headers=HA, json={"script_id": "s"}
            ).status_code
            == 400
        )
    # the org project is invisible to the personal scope
    assert c.get(f"/api/editorial/projects/{pid}").status_code == 404


def test_create_with_client_project_id_is_idempotent(env):
    pid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    body = {"title": "Tt", "topic": "Tt", "project_id": pid}
    a = env.client.post("/api/editorial/projects", json=body)
    b = env.client.post("/api/editorial/projects", json=body)
    assert a.status_code == b.status_code == 201 and b.json()["project_id"] == pid
    # same ID, different content is a conflict, never a silent overwrite
    assert (
        env.client.post("/api/editorial/projects", json={**body, "topic": "Other"}).status_code
        == 409
    )


# ---- retreat resume -------------------------------------------------------------------------


def test_resume_retreat_runs_only_missing_stages(env, monkeypatch):
    pid = mk_project(env, retreat=True)
    calls = {"dossier": 0}
    real = env.svc.generate_dossier

    def flaky(**kw):
        calls["dossier"] += 1
        return real(**kw)

    monkeypatch.setattr(env.svc, "generate_dossier", flaky)
    # Fail after the dossier is saved: brief generation blows up on the first attempt.
    real_brief = env.svc.generate_brief
    monkeypatch.setattr(
        env.svc, "generate_brief", lambda **kw: (_ for _ in ()).throw(RuntimeError("down"))
    )
    with pytest.raises(RuntimeError):
        env.client.post(f"/api/editorial/projects/{pid}/retreat/resume")
    assert _get(env, pid).dossier is not None  # progress was persisted
    monkeypatch.setattr(env.svc, "generate_brief", real_brief)
    done = env.client.post(f"/api/editorial/projects/{pid}/retreat/resume").json()
    assert (done["has_dossier"], done["has_brief"], done["has_outline"]) == (True, True, True)
    assert calls["dossier"] == 1  # the retry did not redo research
    # Non-retreat projects cannot be resumed.
    assert (
        env.client.post(f"/api/editorial/projects/{mk_project(env)}/retreat/resume").status_code
        == 422
    )


# ---- program plan ---------------------------------------------------------------------------


def test_program_requires_current_evidence_and_flags_withdrawn_later(env):
    c = env.client
    pid = mk_project(env, HA)
    url = f"/api/editorial/projects/{pid}/program"
    assert c.get(url, headers=HA).json()["program"] is None
    plan = {
        "sessions": [
            {"title": "Opening", "evidence_ids": ["e1", "e2"]},
            {"title": "Practice", "evidence_ids": ["e3"]},
        ]
    }
    assert (
        c.put(
            url, headers=HA, json={"sessions": [{"title": "x", "evidence_ids": ["nope"]}]}
        ).status_code
        == 422
    )
    dup = {
        "sessions": [{"title": "a", "evidence_ids": ["e1"]}, {"title": "b", "evidence_ids": ["e1"]}]
    }
    assert c.put(url, headers=HA, json=dup).status_code == 422
    assert c.put(url, headers=HB, json=plan).status_code == 403  # read-only member
    saved = c.put(url, headers=HA, json=plan).json()["program"]["sessions"]
    assert [s["title"] for s in saved] == ["Opening", "Practice"]
    assert [t["evidence_id"] for t in saved[0]["teachings"]] == ["e1", "e2"]
    del env.live["e2"]
    got = c.get(url, headers=HA)
    assert got.headers["cache-control"] == "private, no-store"
    t = got.json()["program"]["sessions"][0]["teachings"]
    assert t[0]["status"] == "available" and t[1] == {"evidence_id": "e2", "status": "unavailable"}
    assert "text e2" not in got.text
    # personal scope cannot read the org project's program
    assert c.get(url).status_code == 404


def test_program_edit_does_not_reset_approval_events(env):
    pid = mk_project(env)
    env.client.put(
        f"/api/editorial/projects/{pid}/program",
        json={"sessions": [{"title": "a", "evidence_ids": ["e1"]}]},
    )
    events = [e["event"] for e in _get(env, pid).audit_log]
    assert "program_updated" in events and not any(e == "program_attached" for e in events)


# ---- stores ---------------------------------------------------------------------------------


def test_in_memory_store_filters_by_tenant():
    s = InMemoryWorkspaceStore()
    with TenantContext.scope("t1"):
        col = s.create_collection("n", "", "u")
    with TenantContext.scope("t2"):
        assert s.list_collections() == [] and s.get_collection(col["id"]) is None
        assert s.delete_collection(col["id"]) is False
    with TenantContext.scope(f"org_{ORG_A}"):
        assert s.create_collection("o", "", "u")["organization_id"] == ORG_A


class Recorder:
    """Records every PostgREST call so tests can assert the tenant filter is always present."""

    def __init__(self, rows=None):
        self.calls, self.rows = [], rows or []

    def table(self, name):
        self.calls.append([("table", name)])
        return self

    def __getattr__(self, op):
        def step(*a):
            self.calls[-1].append((op, a))
            return self

        return step

    def execute(self):
        return SimpleNamespace(data=self.rows)


def test_supabase_store_applies_tenant_filter_to_every_statement():
    rec = Recorder()
    s = SupabaseWorkspaceStore(rec)
    with TenantContext.scope(f"org_{ORG_B}"):
        s.list_collections()
        s.get_collection("c")
        s.remove_item("c", "i")
        s.delete_collection("c")
    for call in rec.calls:
        assert ("eq", ("tenant_id", f"org_{ORG_B}")) in call, call
    rec.rows = [{"id": "c"}]
    with TenantContext.scope("t"):
        s.create_collection("n", "d", "u")
    insert = [c for c in rec.calls if any(op == "insert" for op, _ in c)][-1]
    payload = dict(insert)["insert"][0]
    assert payload["tenant_id"] == "t" and payload["organization_id"] is None


def test_supabase_store_maps_duplicates_and_outages():
    from postgrest.exceptions import APIError

    class Boom(Recorder):
        def __init__(self, exc):
            super().__init__()
            self.exc = exc

        def execute(self):
            raise self.exc

    s = SupabaseWorkspaceStore(Boom(APIError({"code": "23505", "message": "dup"})))
    with TenantContext.scope("t"), pytest.raises(WorkspaceConflict):
        s._run(s._table("research_collection_items").insert({}))
    from services.editorial.research_workspace import WorkspaceStoreError

    with pytest.raises(WorkspaceStoreError):
        SupabaseWorkspaceStore(None).list_collections()

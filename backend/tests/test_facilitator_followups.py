"""Facilitator follow-up routes (closure row X2).

Real: the FastAPI router, the real require_organization_permission, tenant filtering in the
in-memory store. Fixture-backed: Supabase membership (scripted RPC) and persistence. The
Supabase store is checked only against a recording fake; RLS / real PostgREST is NOT proven here.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.api import organization_workspace
from services.editorial.facilitator_followups import (
    MAX_FOLLOWUPS_PER_PROJECT,
    FollowupLimit,
    InMemoryFollowupStore,
    SupabaseFollowupStore,
)
from services.tenant_context import TenantContext
from tests.test_research_workspace_api import (  # noqa: F401  (env is a pytest fixture)
    HA,
    HB,
    ORG_A,
    ORG_B,
    env,
    mk_project,
)

PLAN = {"sessions": [{"session_id": "s1", "title": "Opening", "evidence_ids": ["e1"]}]}


@pytest.fixture
def fenv(env, monkeypatch):  # noqa: F811
    store = InMemoryFollowupStore()
    monkeypatch.setattr(organization_workspace, "get_followup_store", lambda _: store)
    env.members.perms[ORG_B] = ["editorial.read"]  # read-only member (the "learner" case)
    pid = mk_project(env, HA)
    assert (
        env.client.put(f"/api/editorial/projects/{pid}/program", headers=HA, json=PLAN).status_code
        == 200
    )
    env.pid = pid
    env.url = f"/api/editorial/projects/{pid}/followups"
    return env


def test_facilitator_create_list_complete(fenv):
    c = fenv.client
    r = c.post(
        fenv.url,
        headers=HA,
        json={"session_id": "s1", "action": " Send practice link ", "due_date": "2026-12-20"},
    )
    assert r.status_code == 201, r.text
    row = r.json()
    assert row["action"] == "Send practice link" and row["status"] == "open"
    assert row["due_date"] == "2026-12-20"
    listed = c.get(fenv.url, headers=HA)
    assert listed.headers["cache-control"] == "private, no-store"
    assert [f["id"] for f in listed.json()["followups"]] == [row["id"]]
    done = c.patch(f"{fenv.url}/{row['id']}", headers=HA, json={"status": "done"}).json()
    assert done["status"] == "done" and done["completed_at"]
    reopened = c.patch(f"{fenv.url}/{row['id']}", headers=HA, json={"status": "open"}).json()
    assert reopened["completed_at"] is None


def test_read_only_member_can_read_but_not_write(fenv):
    c = fenv.client
    fid = c.post(fenv.url, headers=HA, json={"session_id": "s1", "action": "x"}).json()["id"]
    # ORG_B is a member of its OWN org only: its tenant cannot see org A's project at all.
    assert c.get(fenv.url, headers=HB).status_code == 404
    assert c.post(fenv.url, headers=HB, json={"session_id": "s1", "action": "x"}).status_code == 403
    assert c.patch(f"{fenv.url}/{fid}", headers=HB, json={"status": "done"}).status_code == 403
    # Same org, read-only permission: reads allowed, writes denied.
    fenv.members.perms[ORG_A] = ["editorial.read"]
    assert c.get(fenv.url, headers=HA).status_code == 200
    assert c.post(fenv.url, headers=HA, json={"session_id": "s1", "action": "x"}).status_code == 403
    assert c.patch(f"{fenv.url}/{fid}", headers=HA, json={"status": "done"}).status_code == 403


def test_outsider_and_revoked_member_denied(fenv):
    c = fenv.client
    outsider = {"X-Organization-ID": "cccccccc-cccc-4ccc-8ccc-cccccccccccc"}
    assert c.get(fenv.url, headers=outsider).status_code == 403
    assert (
        c.post(fenv.url, headers=outsider, json={"session_id": "s1", "action": "x"}).status_code
        == 403
    )
    fenv.members.perms.pop(ORG_A)  # membership is checked live on every request
    assert c.get(fenv.url, headers=HA).status_code == 403


def test_cross_org_and_personal_scope_cannot_see_or_touch_followups(fenv):
    c = fenv.client
    fid = c.post(fenv.url, headers=HA, json={"session_id": "s1", "action": "x"}).json()["id"]
    fenv.members.perms[ORG_B] = [
        "editorial.read",
        "editorial.write",
    ]  # even with write: other tenant
    assert c.get(fenv.url, headers=HB).status_code == 404
    assert c.post(fenv.url, headers=HB, json={"session_id": "s1", "action": "x"}).status_code == 404
    assert c.patch(f"{fenv.url}/{fid}", headers=HB, json={"status": "done"}).status_code == 404
    assert c.get(fenv.url).status_code == 404  # legacy personal tenant
    assert c.get(fenv.url, headers=HA).json()["followups"][0]["status"] == "open"  # untouched


def test_store_level_tenant_isolation_for_followup_id_in_other_org(fenv):
    # Same project id but a different tenant must not resolve the row (guards the store filter).
    store = InMemoryFollowupStore()
    with TenantContext.scope(f"org_{ORG_A}"):
        row = store.create(fenv.pid, "s1", "x", None, "actor")
    with TenantContext.scope(f"org_{ORG_B}"):
        assert store.list(fenv.pid) == []
        assert store.set_status(fenv.pid, row["id"], "done") is None


def test_validation_unknown_session_extra_fields_and_blank_action(fenv):
    c = fenv.client
    assert (
        c.post(fenv.url, headers=HA, json={"session_id": "nope", "action": "x"}).status_code == 422
    )
    assert (
        c.post(fenv.url, headers=HA, json={"session_id": "s1", "action": "   "}).status_code == 422
    )
    assert (
        c.post(fenv.url, headers=HA, json={"session_id": "s1", "action": "x" * 501}).status_code
        == 422
    )
    # No learner identity can be attached.
    r = c.post(fenv.url, headers=HA, json={"session_id": "s1", "action": "x", "learner_id": "u1"})
    assert r.status_code == 422
    assert (
        c.patch(
            f"{fenv.url}/{'0' * 8}-0000-4000-8000-{'0' * 12}", headers=HA, json={"status": "done"}
        ).status_code
        == 404
    )
    assert c.patch(f"{fenv.url}/not-a-uuid", headers=HA, json={"status": "done"}).status_code == 422


def test_project_without_program_rejects_followup(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        organization_workspace, "get_followup_store", lambda _: InMemoryFollowupStore()
    )
    pid = mk_project(env, HA)
    r = env.client.post(
        f"/api/editorial/projects/{pid}/followups",
        headers=HA,
        json={"session_id": "s1", "action": "x"},
    )
    assert r.status_code == 422


def test_cap_per_project(monkeypatch):
    store = InMemoryFollowupStore()
    with TenantContext.scope(f"org_{ORG_A}"):
        for _ in range(MAX_FOLLOWUPS_PER_PROJECT):
            store.create("p", "s1", "x", None, "a")
        with pytest.raises(FollowupLimit):
            store.create("p", "s1", "x", None, "a")


class _Rec:
    """Recording PostgREST fake: captures every chained call so the tenant filter is asserted."""

    def __init__(self, data):
        self.calls, self.data = [], data

    def table(self, name):
        self.calls.append(("table", name))
        return self

    def __getattr__(self, op):
        def chain(*a):
            self.calls.append((op, a))
            return self

        return chain

    def execute(self):
        return SimpleNamespace(data=self.data)


def test_supabase_store_filters_every_statement_by_tenant():
    row = {
        "id": "i",
        "project_id": "p",
        "session_id": "s1",
        "action": "x",
        "due_date": None,
        "status": "open",
        "created_by": "a",
        "created_at": "t",
        "completed_at": None,
    }
    tenant = f"org_{ORG_A}"
    with TenantContext.scope(tenant):
        for op in (
            lambda s: s.list("p"),
            lambda s: s.set_status("p", "i", "done"),
            lambda s: s.delete("p", "i"),
            lambda s: s.delete_for_project("p"),
        ):
            rec = _Rec([row])
            op(SupabaseFollowupStore(rec))
            assert ("eq", ("tenant_id", tenant)) in rec.calls
            assert ("eq", ("project_id", "p")) in rec.calls
        rec = _Rec([row])
        SupabaseFollowupStore(rec).create("p", "s1", "x", None, "a")
        insert = next(c for c in rec.calls if c[0] == "insert")[1][0]
        assert insert["tenant_id"] == tenant and insert["organization_id"] == ORG_A
        rec_erase = _Rec([row])
        assert SupabaseFollowupStore(rec_erase).erase_by_actor("actor-1", all_tenants=True) == 1
        assert ("eq", ("created_by", "actor-1")) in rec_erase.calls


def test_delete_followup_route_and_org_isolation(fenv):
    c = fenv.client
    created = c.post(fenv.url, headers=HA, json={"session_id": "s1", "action": "Follow up"}).json()
    fid = created["id"]

    # Cross-org and read-only members cannot delete.
    fenv.members.perms[ORG_B] = ["editorial.read", "editorial.write"]
    assert c.delete(f"{fenv.url}/{fid}", headers=HB).status_code == 404
    assert c.delete(f"{fenv.url}/{fid}").status_code == 404
    fenv.members.perms[ORG_A] = ["editorial.read"]
    assert c.delete(f"{fenv.url}/{fid}", headers=HA).status_code == 403

    # Writer in owning org can delete once; repeat returns 404.
    fenv.members.perms[ORG_A] = ["editorial.read", "editorial.write"]
    deleted = c.delete(f"{fenv.url}/{fid}", headers=HA)
    assert deleted.status_code == 204
    assert deleted.headers["cache-control"] == "private, no-store"
    assert c.get(fenv.url, headers=HA).json()["followups"] == []
    assert c.delete(f"{fenv.url}/{fid}", headers=HA).status_code == 404


def test_followup_erasure_by_project_and_actor_across_cascade_and_memory(monkeypatch):
    import asyncio

    from app.api import memory as memory_api
    from services.personalization.cascade_erasure import (
        CASCADE_DELETION_ORDER,
        EXTENDED_USER_TABLES,
        hard_cascade_account_erasure,
    )

    assert "learning_path_progress" in EXTENDED_USER_TABLES
    assert "learning_path_progress" in CASCADE_DELETION_ORDER
    assert "facilitator_followups" in EXTENDED_USER_TABLES
    assert "facilitator_followups" in CASCADE_DELETION_ORDER

    store = InMemoryFollowupStore()
    with TenantContext.scope(f"org_{ORG_A}"):
        store.create("p1", "s1", "a1", None, "user-dead")
        store.create("p1", "s1", "a2", None, "user-keep")
        store.create("p2", "s1", "a3", None, "user-dead")
        assert store.delete_for_project("p2") == 1
        assert store.list("p2") == []
    with TenantContext.scope(f"org_{ORG_B}"):
        store.create("p3", "s1", "b1", None, "user-dead")
        assert store.erase_by_actor("user-dead", all_tenants=True) == 2
        assert store.list("p3") == []
    with TenantContext.scope(f"org_{ORG_A}"):
        assert [r["created_by"] for r in store.list("p1")] == ["user-keep"]

    # Verify cascade_erasure deletes both learning_path_progress (user_id) and
    # facilitator_followups (created_by) and verifies both at post-erasure audit.
    recorded_deletes: list[tuple[str, str, str]] = []
    recorded_verifies: list[tuple[str, str, str]] = []

    class _FakeTable:
        def __init__(self, name: str):
            self.name = name
            self.op = ""
            self.col = ""
            self.val = ""

        def select(self, *_a):
            self.op = "select"
            return self

        def delete(self):
            self.op = "delete"
            return self

        def eq(self, col: str, val: str):
            self.col = col
            self.val = val
            return self

        def in_(self, col: str, val):
            self.col = col
            self.val = str(val)
            return self

        def execute(self):
            if self.op == "delete":
                recorded_deletes.append((self.name, self.col, self.val))
            elif self.op == "select":
                recorded_verifies.append((self.name, self.col, self.val))
            return SimpleNamespace(data=[])

    receipt = asyncio.run(
        hard_cascade_account_erasure(
            "user-dead",
            supabase_client=SimpleNamespace(table=lambda n: _FakeTable(n)),
        )
    )
    assert receipt.status == "completed" and receipt.audit_verified is True
    assert ("learning_path_progress", "user_id", "user-dead") in recorded_deletes
    assert ("facilitator_followups", "created_by", "user-dead") in recorded_deletes
    assert ("learning_path_progress", "user_id", "user-dead") in recorded_verifies
    assert ("facilitator_followups", "created_by", "user-dead") in recorded_verifies

    # Memory-only erasure must NOT touch facilitator follow-ups: they are facilitator work product
    # that survives memory erasure and is removed only by full account erasure (cascade above).
    import inspect

    assert "facilitator_followups" not in inspect.getsource(memory_api.erase_all_memory)

"""Editorial store port, Supabase adapter, and author/approver separation (audit finding 7)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.api import editorial as editorial_api
from domain.evidence_contract import EvidenceCandidate
from services.editorial.editorial_service import (
    EditorialApprovalError,
    EditorialIntelligenceService,
    ScriptBlock,
)
from services.editorial.editorial_store import (
    EditorialStoreConflict,
    EditorialStoreError,
    InMemoryEditorialStore,
    SupabaseEditorialStore,
)


class FakeClient:
    """Minimal supabase-py lookalike: table().upsert/insert/select/eq/limit/execute."""

    def __init__(self, fail: bool = False) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.fail = fail
        self._t = ""
        self._op: tuple[str, Any] = ("select", None)
        self._filters: dict[str, Any] = {}

    def table(self, name: str) -> FakeClient:
        self._t, self._op, self._filters = name, ("select", None), {}
        return self

    def rpc(self, name: str, args: dict[str, Any]) -> FakeClient:
        assert name == "commit_editorial_project"
        self._op = ("commit", args)
        return self

    def select(self, _cols: str) -> FakeClient:
        return self

    def eq(self, col: str, val: Any) -> FakeClient:
        self._filters[col] = val
        return self

    def limit(self, _n: int) -> FakeClient:
        return self

    def execute(self) -> SimpleNamespace:
        if self.fail:
            raise ConnectionError("supabase down")
        rows = self.tables.setdefault(self._t, [])
        kind, row = self._op
        if kind == "commit":
            snapshot, entry = row["p_snapshot"], row["p_entry"]
            projects = self.tables.setdefault("editorial_projects", [])
            project_id = snapshot["project_id"]
            previous = next((r["snapshot"] for r in projects if r["id"] == project_id), None)
            expected = row["p_expected_updated_at"]
            if (previous["updated_at"].replace("Z", "+00:00") if previous else None) != expected:
                from postgrest.exceptions import APIError

                raise APIError({"code": "40001", "message": "stale snapshot"})
            projects[:] = [r for r in projects if r["id"] != project_id] + [
                {"id": project_id, "tenant_id": snapshot["tenant_id"], "snapshot": snapshot}
            ]
            self.tables.setdefault("editorial_audit_log", []).append(entry)
        elif self._filters:
            return SimpleNamespace(
                data=[
                    r for r in rows if all(r[key] == value for key, value in self._filters.items())
                ]
            )
        return SimpleNamespace(data=list(rows))


def _ev() -> EvidenceCandidate:
    return EvidenceCandidate(
        evidence_id="ev-1",
        source_id="src-1",
        source_title="T",
        source_url="https://www.youtube.com/watch?v=xyz98765432",
        source_type="video",
        teacher_id="preethaji",
        speaker_verified=True,
        text="Suffering is born from division within oneself.",
        start_time=30.0,
        end_time=45.0,
        retrieval_source="qdrant",
        rights_status="licensed",
        concepts=["Suffering State"],
    )


def _svc(store: Any = None) -> EditorialIntelligenceService:
    return EditorialIntelligenceService(
        search_fn=lambda t, s, n: [_ev()],
        evidence_resolver=lambda ids: {"ev-1": _ev()} if "ev-1" in ids else {},
        store=store,
    )


def _good_script(svc: EditorialIntelligenceService) -> Any:
    return svc.build_verified_script(
        title="D",
        topic="S",
        blocks=[
            ScriptBlock(
                block_id="b1",
                block_type="exact_quote",
                text="Suffering is born from division within oneself.",
                teacher_attributed="preethaji",
                evidence_ids=["ev-1"],
            )
        ],
    )


def test_direct_service_can_use_in_memory_store() -> None:
    assert isinstance(_svc()._store, InMemoryEditorialStore)


def test_http_service_uses_supabase_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(editorial_api, "_EDITORIAL_SINGLETON", None)
    client = FakeClient()
    container = SimpleNamespace(telemetry_sink=SimpleNamespace(client=client))
    svc = editorial_api.get_editorial_service(container)  # type: ignore[arg-type]
    assert isinstance(svc._store, SupabaseEditorialStore)
    monkeypatch.setattr(editorial_api, "_EDITORIAL_SINGLETON", None)


def test_supabase_round_trip_and_audit_rows() -> None:
    client = FakeClient()
    svc = _svc(SupabaseEditorialStore(client))
    proj = svc.create_project(title="Title", topic="S", author_id="alice")
    svc.attach_script(proj.project_id, _good_script(svc), actor_id="alice")

    loaded = svc.get_project(proj.project_id)
    assert loaded is not None and loaded.status == "review" and loaded.author_id == "alice"
    assert loaded.script is not None and loaded.script.verification.passed
    assert len(svc.list_projects()) == 1
    audit = client.tables["editorial_audit_log"]
    assert [(a["event"], a["from_state"], a["to_state"]) for a in audit] == [
        ("project_created", None, "idea"),
        ("script_attached", "idea", "review"),
    ]
    assert audit[1]["actor_id"] == "alice"


def test_supabase_project_revision_and_publication_reload_in_fresh_service() -> None:
    """A process restart must reload the published revision and its review trail."""
    client = FakeClient()
    first_process = _svc(SupabaseEditorialStore(client))
    project = first_process.create_project(title="Title", topic="S", author_id="alice")
    script = _good_script(first_process)
    first_process.attach_script(project.project_id, script, actor_id="alice")
    first_process.approve_project(
        project.project_id, reviewer_id="bob", expected_script_id=script.script_id
    )
    published = first_process.publish_project(project.project_id, publisher_id="bob")

    # A fresh adapter and service instance cannot observe process-local state.
    restarted_process = _svc(SupabaseEditorialStore(client))
    restored = restarted_process.get_project(project.project_id)

    assert restored is not None
    assert restored.status == "published"
    assert restored.author_id == "alice"
    assert restored.approved_by == "bob"
    assert restored.approved_script_id == script.script_id
    assert restored.script is not None and restored.script.script_id == script.script_id
    assert [entry["event"] for entry in restored.audit_log] == [
        "project_created",
        "script_attached",
        "human_approved",
        "published",
    ]
    assert restored.updated_at == published.updated_at


def test_adapter_error_is_raised_not_swallowed() -> None:
    svc = _svc(SupabaseEditorialStore(FakeClient(fail=True)))
    with pytest.raises(EditorialStoreError):
        svc.create_project(title="Title", topic="S", author_id="alice")


def test_adapter_without_client_raises() -> None:
    svc = _svc(SupabaseEditorialStore(None))
    with pytest.raises(EditorialStoreError):
        svc.create_project(title="Title", topic="S")


@pytest.mark.parametrize("store_kind", ["memory", "supabase"])
def test_author_cannot_approve_and_approver_is_recorded(store_kind: str) -> None:
    client = FakeClient()
    svc = _svc(SupabaseEditorialStore(client) if store_kind == "supabase" else None)
    proj = svc.create_project(title="Title", topic="S", author_id="Alice")
    svc.attach_script(proj.project_id, _good_script(svc), actor_id="Alice")

    for variant in (" alice ", "ALICE", "Alice"):
        with pytest.raises(EditorialApprovalError, match="must differ"):
            svc.approve_project(proj.project_id, reviewer_id=variant)
    assert svc.get_project(proj.project_id).status == "review"  # type: ignore[union-attr]

    approved = svc.approve_project(proj.project_id, reviewer_id="bob", notes="ok")
    assert approved.status == "approved" and approved.approved_by == "bob"
    last = approved.audit_log[-1]
    assert (last["event"], last["actor_id"], last["from_state"], last["to_state"]) == (
        "human_approved",
        "bob",
        "review",
        "approved",
    )
    published = svc.publish_project(proj.project_id, publisher_id="bob")
    assert published.audit_log[-1]["to_state"] == "published"
    if store_kind == "supabase":
        assert [a["event"] for a in client.tables["editorial_audit_log"]][-2:] == [
            "human_approved",
            "published",
        ]


def test_approval_still_requires_verified_claims() -> None:
    svc = _svc()
    proj = svc.create_project(title="Title", topic="S", author_id="alice")
    bad = svc.build_verified_script(
        title="D",
        topic="S",
        blocks=[
            ScriptBlock(
                block_id="b1",
                block_type="exact_quote",
                text="Suffering is born from division within oneself.",
                teacher_attributed="krishnaji",
                evidence_ids=["ev-1"],
            )
        ],
    )
    svc.attach_script(proj.project_id, bad)
    with pytest.raises(EditorialApprovalError):
        svc.approve_project(proj.project_id, reviewer_id="bob")


def test_script_attacher_cannot_approve_but_third_party_can() -> None:
    svc = _svc()
    proj = svc.create_project(title="Title", topic="S", author_id="A")
    svc.attach_script(proj.project_id, _good_script(svc), actor_id=" b ")
    with pytest.raises(EditorialApprovalError, match="must differ"):
        svc.approve_project(proj.project_id, reviewer_id="B")
    assert svc.approve_project(proj.project_id, reviewer_id="C").approved_by == "C"


@pytest.mark.parametrize("author", [None, "", "   "])
def test_unset_author_fails_closed(author: str | None) -> None:
    svc = _svc()
    proj = svc.create_project(title="Title", topic="S", author_id=author)
    svc.attach_script(proj.project_id, _good_script(svc), actor_id="b")
    with pytest.raises(EditorialApprovalError, match="no recorded author"):
        svc.approve_project(proj.project_id, reviewer_id="c")


def test_store_error_is_503_on_non_approve_route(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.admin import _require_admin
    from app.dependencies import get_container_async

    monkeypatch.setattr(
        editorial_api,
        "_EDITORIAL_SINGLETON",
        _svc(SupabaseEditorialStore(None)),
    )
    app = FastAPI()
    app.include_router(editorial_api.router)
    app.dependency_overrides[_require_admin] = lambda: {"id": "admin-1"}
    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace()
    r = TestClient(app, raise_server_exceptions=False).post(
        "/api/editorial/projects", json={"title": "Title", "topic": "Topic"}
    )
    assert r.status_code == 503


def test_migration_revokes_all_privileges_from_public_roles() -> None:
    """RLS does not stop TRUNCATE, and Supabase grants it to anon/authenticated by default.

    Verified against a scratch Supabase Postgres on 2026-11-26: with only UPDATE/DELETE revoked,
    both roles could TRUNCATE the audit log, which cascades into dossiers, scripts and approvals.
    """
    import re
    from pathlib import Path

    sql = (
        Path(__file__).resolve().parents[2]
        / "supabase"
        / "migrations"
        / "20261126120000_editorial_persistence.sql"
    ).read_text(encoding="utf-8")
    flat = re.sub(r"\s+", " ", sql)
    assert "REVOKE ALL ON public.editorial_audit_log FROM PUBLIC, anon, authenticated" in flat
    assert "REVOKE ALL ON SEQUENCE public.editorial_audit_log_id_seq" in flat
    assert (
        "REVOKE ALL ON public.editorial_projects, public.editorial_dossiers, "
        "public.editorial_scripts, public.editorial_approvals FROM PUBLIC, anon, authenticated"
    ) in flat


def test_stale_write_does_not_overwrite_review_or_append_audit() -> None:
    client = FakeClient()
    store = SupabaseEditorialStore(client)
    svc = _svc(store)
    proj = svc.create_project(title="Title", topic="S", author_id="alice")
    svc.attach_script(proj.project_id, _good_script(svc), actor_id="alice")
    with pytest.raises(EditorialStoreConflict):
        store.commit(proj, proj.audit_log[-1], previous=proj)
    assert svc.get_project(proj.project_id).status == "review"
    assert len(client.tables["editorial_audit_log"]) == 2


def test_replacement_invalidates_approval_and_prevents_approving_a_stale_revision() -> None:
    svc = _svc()
    proj = svc.create_project(title="Title", topic="S", author_id="alice")
    first = _good_script(svc)
    svc.attach_script(proj.project_id, first, actor_id="alice")
    svc.approve_project(proj.project_id, reviewer_id="bob", expected_script_id=first.script_id)
    revised = svc.attach_script(proj.project_id, _good_script(svc), actor_id="alice")
    assert revised.approved_by is None and revised.approved_at is None
    assert revised.approved_script_id is None
    with pytest.raises(EditorialApprovalError, match="revision changed"):
        svc.approve_project(proj.project_id, reviewer_id="bob", expected_script_id=first.script_id)
    with pytest.raises(EditorialApprovalError, match="approval"):
        svc.publish_project(proj.project_id, publisher_id="bob")

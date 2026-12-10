"""GET /memory/export must stay honest about completeness (2026-12-10).

Why: the endpoint reads sections independently (no snapshot) and covers only some
personal-data planes. ``snapshot_consistent`` and ``export_complete`` therefore
must stay False. This does not flip them; it makes flipping without reconciling
every plane fail. The unreconciled set is derived from the B2 registry
(tests/test_personal_data_plane_retention_registry_20261210.py): every registry
entry not marked ``exported`` is a plane the backend export does not carry.

REAL: the FastAPI handler ``export_canonical_memories`` driven through TestClient,
and an AST scan of app/api/canonical_memory.py. FIXTURES: the supabase fake and
container reused from tests/test_canonical_memory_api.py.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.test_personal_data_plane_retention_registry_20261210 import REGISTRY

SRC = Path(__file__).resolve().parents[1] / "app" / "api" / "canonical_memory.py"
FLAGS = ("snapshot_consistent", "export_complete")


def unreconciled_planes() -> list[str]:
    """Registry entries (excluding ledgers the export deliberately omits is NOT done: all count)."""
    return sorted(f"{r['kind']}:{r['key']}" for r in REGISTRY if not r["exported"])


def _is_false_literal_or_field(node: ast.AST | None) -> bool:
    """Return True only for literal False or Field(default=False, ...)."""
    if isinstance(node, ast.Constant) and node.value is False:
        return True
    if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Field" and not node.args:
        for kw in node.keywords:
            if kw.arg == "default":
                return isinstance(kw.value, ast.Constant) and kw.value.value is False
    return False


def _is_false(v: ast.AST | None) -> bool:
    """Literal False, or pydantic Field(default=False, ...)."""
    if isinstance(v, ast.Call) and getattr(v.func, "id", "") == "Field":
        d = next((k.value for k in v.keywords if k.arg == "default"), None)
        return _is_false(d)
    return isinstance(v, ast.Constant) and v.value is False


def _flag_true_sites(tree: ast.AST) -> list[str]:
    """Every place source could make a completeness flag truthy."""
    bad: list[str] = []
    for n in ast.walk(tree):
        if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", None) in FLAGS:
            if not _is_false_literal_or_field(n.value):
                bad.append(f"{n.target.id} default at line {n.lineno}")
        elif isinstance(n, ast.keyword) and n.arg in FLAGS:
            if not _is_false(n.value):
                bad.append(f"{n.arg}= kwarg at line {n.value.lineno}")
        elif isinstance(n, ast.Assign):
            for t in n.targets:
                if (
                    getattr(t, "attr", None) in FLAGS or getattr(t, "id", None) in FLAGS
                ) and not _is_false_literal_or_field(n.value):
                    bad.append(f"assignment at line {n.lineno}")
    return bad


def test_registry_reports_unreconciled_planes():
    planes = unreconciled_planes()
    # Second-brain ciphertext, caches, Qdrant, graph, telemetry... are not in this export.
    assert any(p.startswith("qdrant:") for p in planes)
    assert any(p.startswith("redis:") for p in planes)
    assert "postgres:user_brain_nodes" in planes


def test_completeness_flags_are_never_made_truthy_in_source():
    bad = _flag_true_sites(ast.parse(SRC.read_text()))
    assert not bad, (
        f"{bad}: export flags may only become True after EVERY plane is reconciled; "
        f"{len(unreconciled_planes())} planes unreconciled, e.g. {unreconciled_planes()[:5]}"
    )


def test_ast_guard_detects_a_flipped_flag():
    """RED proof kept in-suite: a flipped flag / default must be reported."""
    for src in (
        "class R:\n    export_complete: bool = True\n",
        "class R:\n    snapshot_consistent: bool = Field(default=True)\n",
        "class R:\n    snapshot_consistent: bool = Field(True)\n",
        "R(snapshot_consistent=True)\n",
        "R(export_complete=len(x) > 0)\n",
        "r.export_complete = True\n",
        "class R:\n    export_complete: bool = Field(default=True)\n",
    ):
        assert _flag_true_sites(ast.parse(src)), src


def test_endpoint_reports_both_flags_false_while_planes_unreconciled():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.canonical_memory import get_container, get_current_user_from_supabase, router
    from tests.test_canonical_memory_api import (
        _FakeContainer,
        _FakeSupabase,
        _GrantedConsentOutbox,
        _make_event_row,
        _make_memory_row,
        _make_user,
    )

    assert unreconciled_planes(), "precondition: some plane is unreconciled"
    app = FastAPI()
    app.include_router(router)
    container = _FakeContainer(
        supabase=_FakeSupabase(memories=[_make_memory_row()], events=[_make_event_row()]),
        memory_outbox=_GrantedConsentOutbox(),
    )

    async def _auth():
        return _make_user()

    async def _container():
        return container

    app.dependency_overrides[get_current_user_from_supabase] = _auth
    app.dependency_overrides[get_container] = _container
    resp = TestClient(app, raise_server_exceptions=False).get("/memory/export")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Even with every queried section complete, the flags must not claim more.
    assert body["section_counts_match"] is True
    assert body["snapshot_consistent"] is False
    assert body["export_complete"] is False
    assert body["completeness_limitation"], "limitation text must explain why"

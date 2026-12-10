"""Cross-tenant isolation, end to end through the chat memory path (2026-12-10).

Why: unit tests prove each lane filters by tenant in isolation. This drives the
path chat really takes, ``CanonicalMemoryIntegration.prepare_context`` ->
``CanonicalMemoryRetriever.retrieve`` -> both lanes, with two tenants that share
the SAME user_id, so the tenant filter is the only thing keeping them apart.

REAL components: CanonicalMemoryIntegration, CanonicalMemoryRetriever (semantic
+ lexical + hydration + last_used update), CanonicalMemoryVectorIndex (so the
real Qdrant ``Filter`` construction is exercised), TenantContext.
FIXTURES: the supabase client (a tiny query builder that honours eq/in_/ilike
exactly as Postgres would), the qdrant client (evaluates the real ``Filter.must``
FieldConditions against stored payloads), the embedder, the context
orchestrator (joins statements), the legacy memory service (empty).

The ``*_detected`` tests are the RED proof kept in the suite: they remove the
tenant filter (monkeypatch) and assert the leak checks FIRE.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from qdrant_client.models import FieldCondition, Filter, MatchValue

from app.config import settings
from services.canonical_memory import vector_index as vector_index_mod
from services.canonical_memory.chat_integration import CanonicalMemoryIntegration
from services.canonical_memory.retriever import CanonicalMemoryRetriever
from services.canonical_memory.vector_index import CanonicalMemoryVectorIndex
from services.tenant_context import TenantContext

USER = "user-shared-1"  # same user id in both tenants on purpose
TENANT_A, TENANT_B = "tenant-a", "tenant-b"
MEM_A = "11111111-1111-1111-1111-111111111111"
MEM_B = "22222222-2222-2222-2222-222222222222"
TEXT_A = "User likes mango lassi (tenant A secret)"
TEXT_B = "User likes mango pickle (tenant B secret)"


def _row(mid: str, tenant: str, statement: str) -> dict[str, Any]:
    return {
        "id": mid,
        "user_id": USER,
        "tenant_id": tenant,
        "statement": statement,
        "fact_key": "food_pref",
        "memory_type": "preference",
        "status": "active",
        "confidence": 0.9,
        "importance": 0.6,
        "evidence_count": 1,
        "source_conversation_id": None,
        "created_at": None,
        "updated_at": None,
    }


class _Query:
    def __init__(self, rows: list[dict[str, Any]], ignore_tenant: bool) -> None:
        self._rows, self._ignore_tenant, self._update = rows, ignore_tenant, None
        self._preds: list[Any] = []

    def select(self, *_a: Any) -> _Query:
        return self

    def update(self, values: dict[str, Any]) -> _Query:
        self._update = values
        return self

    def eq(self, col: str, val: Any) -> _Query:
        if not (col == "tenant_id" and self._ignore_tenant):
            self._preds.append(lambda r: r.get(col) == val)
        return self

    def in_(self, col: str, vals: list[Any]) -> _Query:
        self._preds.append(lambda r: r.get(col) in vals)
        return self

    def ilike(self, col: str, pat: str) -> _Query:
        needle = pat.strip("%").lower()
        self._preds.append(lambda r: needle in str(r.get(col, "")).lower())
        return self

    def limit(self, _n: int) -> _Query:
        return self

    def execute(self) -> SimpleNamespace:
        hit = [r for r in self._rows if all(p(r) for p in self._preds)]
        if self._update is not None:
            for r in hit:
                r.update(self._update)
        return SimpleNamespace(data=[dict(r) for r in hit])


class FakeSupabase:
    def __init__(self, rows: list[dict[str, Any]], ignore_tenant: bool = False) -> None:
        self.rows, self.ignore_tenant = rows, ignore_tenant

    def table(self, _name: str) -> _Query:
        return _Query(self.rows, self.ignore_tenant)


class FakeQdrant:
    """Applies the real Filter.must FieldConditions (MatchValue only) to payloads."""

    def __init__(self, points: list[tuple[str, dict[str, Any]]]) -> None:
        self.points = points
        self.filters: list[Filter] = []

    def query_points(self, *, query_filter: Filter, **_kw: Any) -> SimpleNamespace:
        self.filters.append(query_filter)
        out = []
        for pid, payload in self.points:
            ok = all(
                payload.get(c.key) == c.match.value
                for c in (query_filter.must or [])
                if isinstance(c, FieldCondition)
            )
            if ok:
                out.append(SimpleNamespace(id=pid, score=0.9, payload=payload))
        return SimpleNamespace(points=out)


class _Orchestrator:
    async def build_context(self, *, memories: list[dict[str, Any]], **_kw: Any) -> Any:
        content = "\n".join(m["statement"] for m in memories)
        return SimpleNamespace(
            memory_block=SimpleNamespace(included=bool(content), content=content)
        )


def _build(ignore_tenant_db: bool = False) -> tuple[CanonicalMemoryIntegration, FakeQdrant]:
    rows = [_row(MEM_A, TENANT_A, TEXT_A), _row(MEM_B, TENANT_B, TEXT_B)]
    qdrant = FakeQdrant(
        [
            (
                MEM_A,
                {
                    "user_id": USER,
                    "tenant_id": TENANT_A,
                    "memory_type": "preference",
                    "status": "active",
                },
            ),
            (
                MEM_B,
                {
                    "user_id": USER,
                    "tenant_id": TENANT_B,
                    "memory_type": "preference",
                    "status": "active",
                },
            ),
        ]
    )
    index = CanonicalMemoryVectorIndex(qdrant_client=qdrant, supabase_client=object())

    async def embed(_text: str) -> list[float]:
        return [0.0] * 4

    retriever = CanonicalMemoryRetriever(FakeSupabase(rows, ignore_tenant_db), index, embed)
    integ = CanonicalMemoryIntegration(
        context_orchestrator=_Orchestrator(),
        memory_retriever=retriever,
        extractor=None,
        judge=None,
        resolver=None,
        existing_memory_service=None,
    )
    return integ, qdrant


@pytest.fixture(autouse=True)
def _flags(monkeypatch: pytest.MonkeyPatch):
    for name, val in {
        "canonical_memory_enabled": True,
        "canonical_memory_retrieval": True,
        "memory_shadow": False,
        "memory_influence": True,
    }.items():
        monkeypatch.setattr(settings, name, val)
    TenantContext.reset()
    yield
    TenantContext.reset()


def _ask(integ: CanonicalMemoryIntegration, tenant: str | None) -> str:
    async def go() -> str:
        if tenant is not None:
            TenantContext.set(tenant, user_id=USER)
        return await integ.prepare_context(USER, "which mango food do I like?", "sess-1")

    return asyncio.run(go())


def _assert_isolated(integ: CanonicalMemoryIntegration, qdrant: FakeQdrant) -> None:
    ctx_a = _ask(integ, TENANT_A)
    assert TEXT_A in ctx_a, "tenant A must see its own memory (test would be vacuous otherwise)"
    assert TEXT_B not in ctx_a, f"LEAK: tenant B memory served to tenant A: {ctx_a!r}"
    ctx_b = _ask(integ, TENANT_B)
    assert TEXT_B in ctx_b
    assert TEXT_A not in ctx_b, f"LEAK: tenant A memory served to tenant B: {ctx_b!r}"
    # The vector lane really carried the tenant into the Qdrant filter.
    sent = {
        c.match.value
        for f in qdrant.filters
        for c in (f.must or [])
        if isinstance(c, FieldCondition) and c.key == "tenant_id"
    }
    assert sent == {TENANT_A, TENANT_B}, f"qdrant filter lacked tenant scoping: {sent}"


def test_tenant_a_and_b_never_see_each_others_memories_through_chat():
    integ, qdrant = _build()
    _assert_isolated(integ, qdrant)


def test_missing_tenant_fails_closed_through_chat():
    integ, qdrant = _build()
    # Unbound-but-empty tenant: set() normalises "" and the retriever must abstain.
    TenantContext.set("", user_id=USER)
    ctx = asyncio.run(integ.prepare_context(USER, "which mango food do I like?", "s"))
    assert TEXT_A not in ctx and TEXT_B not in ctx
    assert qdrant.filters == [], "no vector query may run without a tenant"


def test_missing_tenant_fails_closed_at_retriever():
    integ, qdrant = _build()
    TenantContext.set("", user_id=USER)
    res = asyncio.run(integ.memory_retriever.retrieve(USER, "mango food"))
    assert res.memories == [] and qdrant.filters == []


# --- RED proofs (kept in suite): remove the filter, the leak checks must fire ---


def test_leak_is_detected_when_postgres_tenant_filter_is_removed():
    integ, qdrant = _build(ignore_tenant_db=True)
    with pytest.raises(AssertionError, match="LEAK"):
        _assert_isolated(integ, qdrant)


def test_leak_is_detected_when_qdrant_tenant_filter_is_removed(monkeypatch: pytest.MonkeyPatch):
    real = vector_index_mod.FieldCondition

    def no_tenant(*a: Any, **kw: Any) -> Any:
        if kw.get("key") == "tenant_id":  # widen to match every point
            return real(key="memory_type", match=MatchValue(value="preference"))
        return real(*a, **kw)

    monkeypatch.setattr(vector_index_mod, "FieldCondition", no_tenant)
    integ, qdrant = _build()
    with pytest.raises(
        AssertionError
    ):  # filter-sent check fires even though DB hydration backstops
        _assert_isolated(integ, qdrant)

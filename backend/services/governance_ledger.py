"""Append-only governance ledger in Supabase (``public.governance_audit_ledger``).

Why: the Qdrant alias rollback ledger and the corpus takedown receipt lived on local disk, which
Railway wipes on every redeploy. Both now append here (owner decision 2026-12-08). Every append is
read back by id and compared, so a write the store silently dropped or altered is an error, never
a success. Reads page through all rows and raise on a malformed response instead of returning
an empty history (an empty history would wrongly look like "no predecessor").
"""

from __future__ import annotations

from typing import Any

TABLE = "governance_audit_ledger"
KINDS = frozenset({"qdrant_alias_swap", "corpus_takedown"})
_PAGE = 500


class GovernanceLedgerUnavailable(RuntimeError):
    """The durable ledger cannot be reached or returned something unverifiable."""


def default_client() -> Any:
    """Return the service-role Supabase client, or raise: no silent local-disk fallback."""
    from app.telemetry_db import _get_client

    client = _get_client()
    if client is None:
        raise GovernanceLedgerUnavailable("governance ledger store (Supabase) is unavailable")
    return client


def _check(kind: str, subject: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"unknown ledger kind: {kind!r}")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 512:
        raise ValueError("ledger subject must be a non-empty string of at most 512 characters")


def append(client: Any, kind: str, subject: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Insert one entry, read it back by id and return the stored row."""
    _check(kind, subject)
    if not isinstance(payload, dict):
        raise ValueError("ledger payload must be an object")
    res = (
        client.table(TABLE).insert({"kind": kind, "subject": subject, "payload": payload}).execute()
    )
    rows = getattr(res, "data", None)
    if not isinstance(rows, list) or len(rows) != 1 or "id" not in rows[0]:
        raise GovernanceLedgerUnavailable("governance ledger insert returned no row")
    back = client.table(TABLE).select("*").eq("id", rows[0]["id"]).execute()
    stored = getattr(back, "data", None)
    if (
        not isinstance(stored, list)
        or len(stored) != 1
        or stored[0].get("kind") != kind
        or stored[0].get("subject") != subject
        or stored[0].get("payload") != payload
    ):
        raise GovernanceLedgerUnavailable("governance ledger readback verification failed")
    return stored[0]


def entries(client: Any, kind: str, subject: str | None = None) -> list[dict[str, Any]]:
    """Return every entry of ``kind`` (optionally for one subject), oldest first."""
    if kind not in KINDS:
        raise ValueError(f"unknown ledger kind: {kind!r}")
    out: list[dict[str, Any]] = []
    start = 0
    while True:
        query = client.table(TABLE).select("*").eq("kind", kind)
        if subject is not None:
            query = query.eq("subject", subject)
        res = query.order("id").range(start, start + _PAGE - 1).execute()
        rows = getattr(res, "data", None)
        if not isinstance(rows, list) or not all(
            isinstance(r, dict) and isinstance(r.get("payload"), dict) for r in rows
        ):
            raise GovernanceLedgerUnavailable("malformed governance ledger response")
        out.extend(rows)
        if len(rows) < _PAGE:
            return out
        start += _PAGE


if __name__ == "__main__":
    # Self-check against an in-memory double of the PostgREST builder chain.
    class _Q:
        def __init__(self, store, op=None, row=None):
            self.store, self.op, self.row, self.filters, self.rng = store, op, row, [], None

        def insert(self, row):
            return _Q(self.store, "insert", row)

        def select(self, _cols):
            return _Q(self.store, "select")

        def eq(self, k, v):
            self.filters.append((k, v))
            return self

        def order(self, _k):
            return self

        def range(self, a, b):
            self.rng = (a, b)
            return self

        def execute(self):
            if self.op == "insert":
                row = {"id": len(self.store) + 1, **self.row}
                self.store.append(row)
                return type("R", (), {"data": [row]})()
            rows = [r for r in self.store if all(r.get(k) == v for k, v in self.filters)]
            if self.rng:
                rows = rows[self.rng[0] : self.rng[1] + 1]
            return type("R", (), {"data": rows})()

    class _C:
        def __init__(self):
            self.store: list[dict] = []

        def table(self, _t):
            return _Q(self.store)

    c = _C()
    append(c, "qdrant_alias_swap", "fp", {"to": "v2"})
    append(c, "qdrant_alias_swap", "other", {"to": "x"})
    assert [e["payload"]["to"] for e in entries(c, "qdrant_alias_swap", "fp")] == ["v2"]
    print("governance_ledger self-check ok")

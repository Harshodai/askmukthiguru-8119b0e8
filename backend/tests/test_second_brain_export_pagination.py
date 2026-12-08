"""/brain/export completeness: keyset paging by rows fetched, corruption counters.

Run: .venv/bin/pytest -q tests/test_second_brain_export_pagination.py
"""

from __future__ import annotations

import asyncio
import os

os.environ.setdefault("BRAIN_KEK", "dGVzdC1vcGVyYXRvci1rZWstMzItYnl0ZXMteHh4eHg=")

import pytest  # noqa: E402

from services.second_brain import second_brain_service as mod  # noqa: E402
from services.second_brain.crypto import encrypt_payload  # noqa: E402
from tests.test_second_brain import FakeDB, FakeEmbed, FakeLLM, FakeVaultIndex  # noqa: E402

UID = "u1"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(mod, "_EXPORT_PAGE_SIZE", 2)
    svc = mod.SecondBrainService(FakeDB(), FakeEmbed(), FakeLLM(), FakeVaultIndex())
    # Only .dek is read by export(); a stand-in avoids provisioning a vault.
    vault = type("V", (), {"dek": os.urandom(32)})()
    return svc, vault


def _node(vault, i, *, corrupt=False):
    nid = f"n{i:03d}"
    ct = encrypt_payload(vault.dek, f"text-{i}".encode(), aad=mod._aad(UID, "reflection", nid))
    if corrupt:
        ct = encrypt_payload(vault.dek, b"x", aad=b"wrong-aad")
    return {"id": nid, "user_id": UID, "kind": "reflection", "ciphertext": ct, "created_at": i}


def _edge(vault, i, *, corrupt=False):
    eid = f"e{i:03d}"
    aad = b"wrong-aad" if corrupt else mod._aad(UID, "edge", eid)
    return {
        "id": eid,
        "user_id": UID,
        "src": "a",
        "dst": "b",
        "weight": 1.0,
        "rel_cipher": encrypt_payload(vault.dek, f"REL{i}".encode(), aad=aad),
    }


def _seed(svc, vault, nodes, edges):
    # Insert in reverse so ordering must come from ORDER BY, not insertion.
    svc._db.store["user_brain_nodes"] = list(reversed(nodes))
    svc._db.store["user_brain_edges"] = list(reversed(edges))


def _run(svc, vault):
    return asyncio.run(svc.export(UID, vault=vault))


def test_clean_multi_page_is_complete_without_dupes(env):
    svc, v = env
    _seed(svc, v, [_node(v, i) for i in range(5)], [_edge(v, i) for i in range(5)])
    out = _run(svc, v)
    assert sorted(i["text"] for i in out["items"]) == [f"text-{i}" for i in range(5)]
    assert sorted(e["relation"] for e in out["edges"]) == [f"REL{i}" for i in range(5)]
    assert out["integrity"] == {"items_corrupt": 0, "edges_corrupt": 0}
    assert out["export_complete"] is True


@pytest.mark.parametrize("bad", [0, 2, 3])  # first of page, page boundary, mid-page
def test_corrupt_node_does_not_skew_paging(env, bad):
    svc, v = env
    _seed(svc, v, [_node(v, i, corrupt=(i == bad)) for i in range(5)], [_edge(v, 0)])
    out = _run(svc, v)
    got = sorted(i["text"] for i in out["items"])
    assert got == sorted(f"text-{i}" for i in range(5) if i != bad)  # no dupes, no extra omissions
    assert out["integrity"]["items_corrupt"] == 1
    assert out["export_complete"] is False


def test_corrupt_edges_across_pages_counted(env):
    svc, v = env
    _seed(svc, v, [_node(v, 0)], [_edge(v, i, corrupt=(i in (0, 3))) for i in range(5)])
    out = _run(svc, v)
    assert sorted(e["relation"] for e in out["edges"]) == ["REL1", "REL2", "REL4"]
    assert out["integrity"]["edges_corrupt"] == 2
    assert out["export_complete"] is False


def test_corrupt_rows_never_leak_in_output(env):
    svc, v = env
    n = _node(v, 0, corrupt=True)
    _seed(svc, v, [n], [])
    assert n["ciphertext"] not in repr(_run(svc, v))


def test_row_cap_hit_fails_closed(env, monkeypatch):
    svc, v = env
    monkeypatch.setattr(mod, "_EXPORT_ROW_CAP", 3)
    _seed(svc, v, [_node(v, i) for i in range(5)], [])
    out = _run(svc, v)
    assert len(out["items"]) == 3
    assert out["export_complete"] is False


def test_unreadable_count_fails_closed(env):
    svc, v = env
    _seed(svc, v, [_node(v, 0)], [])
    orig = svc._db.table

    def table(name):
        q = orig(name)
        q.select = lambda *a, **k: q  # PostgREST without count -> result.count is None
        return q

    svc._db.table = table
    assert _run(svc, v)["export_complete"] is False


def test_fetch_error_raises_not_complete(env):
    svc, v = env

    def boom(name):
        raise RuntimeError("db down")

    svc._db.table = boom
    with pytest.raises(RuntimeError):
        _run(svc, v)


def test_out_of_order_page_raises(env):
    svc, v = env
    _seed(svc, v, [_node(v, i) for i in range(3)], [])
    orig = svc._db.table

    def table(name):
        q = orig(name)
        q.order = lambda *a, **k: q  # DB ignores ORDER BY -> unsorted ids
        return q

    svc._db.table = table
    with pytest.raises(RuntimeError):
        _run(svc, v)

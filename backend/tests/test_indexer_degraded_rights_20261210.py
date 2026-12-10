"""A3 (2026-12-10): a source whose release-registry lookup degraded is never "licensed".

Real: services.qdrant.indexer.resolve_payload_rights_status (pure function).
Fixture: the rights-register lookup is monkeypatched to return "licensed", the
worst case, so the test proves the degraded stamp wins over a register hit.
"""

from __future__ import annotations

from services.qdrant import indexer


def test_degraded_release_lookup_forces_unverified(monkeypatch):
    monkeypatch.setattr(indexer, "resolve_source_rights_status", lambda **_: "licensed")
    payload = {"source_url": "https://youtu.be/abc", "source_release_lookup": "degraded_fallback"}
    assert indexer.resolve_payload_rights_status(payload) == "unverified"


def test_healthy_lookup_keeps_register_answer(monkeypatch):
    monkeypatch.setattr(indexer, "resolve_source_rights_status", lambda **_: "licensed")
    assert (
        indexer.resolve_payload_rights_status({"source_url": "https://youtu.be/abc"}) == "licensed"
    )

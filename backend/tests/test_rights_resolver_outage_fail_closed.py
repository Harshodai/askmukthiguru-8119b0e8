"""A rights-resolver outage must fail closed (never serve), not raise.

Why this pins the behavior: the live outage matrix (2026-12-04) showed a PostgREST-backed
resolver error is swallowed here and the clip is dropped, which the pipeline reports as "no
evidence". Production's resolver reads a static register file so it cannot hit this; the test
documents that fail-closed contract so nobody "fixes" it into serving unverified evidence.
"""

from services import first_person_rights
from services.qdrant import indexer


def test_resolver_exception_fails_closed(monkeypatch):
    def boom(url, video_id):
        raise ConnectionError("postgrest down")

    monkeypatch.setattr(indexer, "resolve_source_rights_status", boom)
    assert (
        first_person_rights.source_is_authoritatively_licensed(
            source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            video_id="dQw4w9WgXcQ",
            domain_rights_status="licensed",
        )
        is False
    )


def test_resolver_outage_is_counted_and_logged_without_message(monkeypatch, caplog):
    # Why: fail-closed alone makes an outage indistinguishable from "not licensed";
    # the counter lets operators alert on it, and the log must carry the type only.
    from app.metrics import CANONICAL_EVIDENCE_UNAVAILABLE_TOTAL as counter

    def boom(url, video_id):
        raise ConnectionError("postgrest://secret-host down")

    monkeypatch.setattr(indexer, "resolve_source_rights_status", boom)
    before = counter.labels(site="rights_resolver")._value.get()
    with caplog.at_level("WARNING"):
        ok = first_person_rights.source_is_authoritatively_licensed(
            source_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            video_id="dQw4w9WgXcQ",
            domain_rights_status="licensed",
        )
    assert ok is False
    assert counter.labels(site="rights_resolver")._value.get() == before + 1
    assert "ConnectionError" in caplog.text
    assert "secret-host" not in caplog.text

"""Pins the owner-accepted scope of the legacy first-person governance defaults.

Why: owner decision 2026-12-10 ("Document + constrain") accepts three permissive
defaults without changing served answers. This test stops them widening
silently. If it fails, read
docs/architecture/first-person-legacy-governance-policy-2026-12-10.md: a flip
changes served answers and needs a registered graded run plus owner sign-off,
then update the doc and this test together.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import Settings
from services import chat_evidence
from services.tenant_context import TenantContext

POLICY_DOC = Path(__file__).resolve().parents[2] / (
    "docs/architecture/first-person-legacy-governance-policy-2026-12-10.md"
)
HINT = f" -- see {POLICY_DOC.name}; changing this alters served answers (graded run + owner)."
URL = "https://www.youtube.com/watch?v=abcdefghijk"


@pytest.mark.parametrize(
    "name",
    [
        "first_person_canonical_adapter_enabled",
        "first_person_require_voice_method",
        "first_person_graph_expansion_enabled",
    ],
)
def test_documented_defaults_unchanged(name):
    assert Settings.model_fields[name].default is False, name + HINT


class _Registry:
    def __init__(self, rows):
        self.rows = rows

    def table(self, _n):
        return self

    def select(self, *_a):
        return self

    def in_(self, *_a):
        return self

    def eq(self, *_a):
        return self

    def execute(self):
        return SimpleNamespace(data=self.rows)


def _release(**kw):
    base = {
        "source_url": URL,
        "status": "active",
        "withdrawn_at": None,
        "rights_status": "licensed",
        "tenant_id": "oneness",
    }
    return {**base, **kw}


@pytest.mark.parametrize(
    ("rows", "served"),
    [
        ([], True),  # the ONLY permissive case: source never registered
        ([_release(withdrawn_at="2026-12-06T00:00:00Z")], False),
        ([_release(rights_status="revoked")], False),
        ([_release(status="superseded", rights_status="quarantined")], False),
    ],
)
def test_fence_blocks_registered_non_live_and_passes_only_unregistered(monkeypatch, rows, served):
    TenantContext.clear()
    monkeypatch.setattr("app.telemetry_db._get_client", lambda: _Registry(rows))
    clip = {"video_id": "abcdefghijk", "verbatim_text": "x"}
    assert bool(chat_evidence._fence_legacy_clips([clip])) is served, HINT


def _fence_count(reason):
    from app.metrics import LEGACY_FENCE_PASS_TOTAL

    return LEGACY_FENCE_PASS_TOTAL.labels(reason=reason)._value.get()


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        ([], "unregistered"),
        ([_release(status="pending")], "non_live_only"),
        ([_release(status="rejected")], "non_live_only"),
        ([_release(tenant_id="other")], "other_tenant"),
    ],
)
def test_fence_pass_counter_fires_per_reason(monkeypatch, rows, reason):
    TenantContext.clear()
    monkeypatch.setattr("app.telemetry_db._get_client", lambda: _Registry(rows))
    before = _fence_count(reason)
    clip = {"video_id": "abcdefghijk", "verbatim_text": "x"}
    assert chat_evidence._fence_legacy_clips([clip]) == [clip]  # served unchanged
    assert _fence_count(reason) == before + 1


@pytest.mark.parametrize(
    "rows",
    [[_release()], [_release(withdrawn_at="2026-12-06T00:00:00Z")]],
)
def test_fence_pass_counter_silent_for_registered(monkeypatch, rows):
    TenantContext.clear()
    monkeypatch.setattr("app.telemetry_db._get_client", lambda: _Registry(rows))
    before = {r: _fence_count(r) for r in ("unregistered", "non_live_only", "other_tenant")}
    chat_evidence._fence_legacy_clips([{"video_id": "abcdefghijk", "verbatim_text": "x"}])
    assert before == {r: _fence_count(r) for r in before}


def test_policy_doc_exists_and_names_each_setting():
    text = POLICY_DOC.read_text()
    for name in (
        "first_person_canonical_adapter_enabled",
        "first_person_require_voice_method",
        "first_person_graph_expansion_enabled",
        "_fence_legacy_clips",
    ):
        assert name in text, name + " missing from policy doc"

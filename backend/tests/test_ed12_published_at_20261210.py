"""ED-12: a real source date flows to EvidenceCandidate provenance; backfill is dry-run by default."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from scripts.ops import backfill_published_at as bf
from services.source_dates import date_provenance, normalize_published_at


def test_normalize_accepts_ytdlp_and_iso_and_drops_garbage():
    assert normalize_published_at("20230330") == "2023-03-30"
    assert normalize_published_at("2023-03-30T10:00:00Z").startswith("2023-03-30T10:00:00")
    for bad in (None, "", "unknown", "20231399", 5):
        assert normalize_published_at(bad) is None


def test_provenance_stamped_when_present_and_absent_otherwise():
    assert date_provenance({"published_at": "20200102"}) == {"published_at": "2020-01-02"}
    assert date_provenance({"video_id": "x", "published_at": None}) == {}


def test_adapter_carries_date_into_candidate_provenance():
    from services.evidence_adapters.qdrant_adapter import date_provenance as used

    assert used is date_provenance  # adapter provenance is built from this helper


def test_teaching_evolution_orders_by_stamped_date():
    from tests.test_editorial_clip_discovery_and_comparison_20261210 import _ev, _svc

    items = [
        _ev("late", prov=date_provenance({"published_at": "20240101"})),
        _ev("early", prov=date_provenance({"published_at": "20200102"})),
        _ev("none", prov=date_provenance({})),
    ]
    out = _svc(items).teaching_evolution("fear")
    assert [i["evidence_id"] for i in out["dated"]] == ["early", "late"]
    assert [i["evidence_id"] for i in out["undated"]] == ["none"]


class FakeClient:
    def __init__(self, payloads):
        self.recs = [SimpleNamespace(id=i, payload=p) for i, p in enumerate(payloads)]
        self.writes: list[dict] = []

    def scroll(self, **kw):
        return self.recs, None

    def set_payload(self, **kw):
        self.writes.append(kw)


PAYLOADS = [
    {"video_id": "a"},
    {"video_id": "a"},
    {"video_id": "b", "published_at": "2019-01-01"},
    {"video_id": "zzz"},
]


def test_backfill_dry_run_writes_nothing_and_reports():
    c = FakeClient(PAYLOADS)
    rep = bf.run(c, "col", {"a": "2023-03-30"})
    assert c.writes == []
    assert rep["mode"] == "DRY-RUN" and rep["to_stamp"] == 2
    assert rep["already_dated"] == 1 and rep["undated"] == 1


def test_backfill_apply_needs_snapshot_and_writes_only_published_at():
    c = FakeClient(PAYLOADS)
    with pytest.raises(SystemExit):
        bf.run(c, "col", {"a": "2023-03-30"}, apply=True)
    bf.run(c, "col", {"a": "2023-03-30"}, apply=True, snapshot_ref="snap1")
    assert [w["payload"] for w in c.writes] == [{"published_at": "2023-03-30"}]
    assert c.writes[0]["points"] == [0, 1]  # existing dated point never overwritten


def test_load_dates_from_info_json_and_conflict_raises(tmp_path):
    (tmp_path / "a.info.json").write_text(json.dumps({"id": "a", "upload_date": "20230330"}))
    (tmp_path / "inv.json").write_text(json.dumps({"rows": [{"video_id": "b", "title": "t"}]}))
    assert bf.load_dates([tmp_path]) == {"a": "2023-03-30"}  # b has no date: omitted
    (tmp_path / "z.json").write_text(json.dumps([{"video_id": "a", "published_at": "2020-01-01"}]))
    with pytest.raises(ValueError):
        bf.load_dates([tmp_path])

"""Governance regressions for search_routes, teachings tips, reconcile_stores, and ingestion fail-closed paths."""

from __future__ import annotations

import importlib.util
import io
import json
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import telemetry_db
from app.api import search_routes
from app.api import teachings as teachings_api
from app.dependencies import get_container_async
from domain.evidence_contract import SourceType, make_source_id
from ingest.social_media_loader import ingest_social_media
from ingest.video_pipeline import VideoPipeline
from services.auth_service import get_optional_user
from services.canonical_evidence_registry import CanonicalEvidenceRegistry

RECONCILE_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "reconcile_stores.py"


def _load_reconcile_module():
    spec = importlib.util.spec_from_file_location("reconcile_stores_20261205", RECONCILE_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _build_search_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    payloads: list[dict] | None = None,
    rights: str = "licensed",
    blocked_video: bool = False,
    blocked_source: bool = False,
    registry: CanonicalEvidenceRegistry | None = None,
) -> TestClient:
    monkeypatch.setattr(
        "services.first_person_video_decisions.video_is_blocked",
        lambda _v: blocked_video,
    )
    monkeypatch.setattr(
        "services.qdrant.indexer.resolve_source_rights_status",
        lambda *a, **kw: rights,
    )
    monkeypatch.setattr(search_routes, "is_blocked_source", lambda _p: blocked_source)

    points = [SimpleNamespace(id=f"pt-{i}", payload=p) for i, p in enumerate(payloads or [])]
    qc = MagicMock()
    qc.scroll.return_value = (points, None)
    container = SimpleNamespace(
        qdrant=SimpleNamespace(get_client=lambda: qc, collection_name="test_coll"),
        canonical_registry=registry,
    )

    async def _container():
        return container

    async def _user():
        return None

    app = FastAPI()
    app.include_router(search_routes.router)
    app.dependency_overrides[get_container_async] = _container
    app.dependency_overrides[get_optional_user] = _user
    app.state.limiter = search_routes.limiter
    return TestClient(app)


# ---------------------------------------------------------------------------
# 1. GET /api/search/inspect-source governance & canonical withdrawal
# ---------------------------------------------------------------------------


def test_inspect_source_refuses_withdrawn_source_release(monkeypatch, tmp_path):
    vid = "withdrwn123"
    url = f"https://www.youtube.com/watch?v={vid}"
    # Even if a local fallback transcript exists on disk, canonical withdrawal must refuse 403.
    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    (tdir / f"{vid}.md").write_text(
        "# Secret\n\n## Transcript\n\nWithdrawn body.", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)

    class _FakeTable:
        def __init__(self, rows):
            self._rows = rows

        def select(self, *_a):
            return self

        def in_(self, *_a):
            return self

        def eq(self, *_a):
            return self

        def execute(self):
            return SimpleNamespace(data=self._rows)

    fake_db = SimpleNamespace(
        table=lambda name: _FakeTable(
            [
                {
                    "id": "rel-1",
                    "status": "active",
                    "rights_status": "revoked",
                    "withdrawn_at": "2026-12-05T00:00:00Z",
                    "rights_basis_ref": "docs/rights/CONTENT-RIGHTS.md",
                }
            ]
            if name == "source_releases"
            else []
        )
    )
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: fake_db)

    client = _build_search_client(
        monkeypatch,
        payloads=[
            {"text": "Withdrawn Qdrant body", "chunk_index": 0, "domain_rights_status": "licensed"}
        ],
    )
    resp = client.get("/api/search/inspect-source", params={"url": url})
    assert resp.status_code == 403
    assert "Withdrawn" not in resp.text


def test_inspect_source_refuses_withdrawn_in_canonical_registry(monkeypatch):
    url = "https://ekam.org/books/inner-peace"
    reg = CanonicalEvidenceRegistry()
    src, _ = reg.register_and_ingest(
        canonical_uri=url,
        source_type=SourceType.BOOK,
        title="Inner Peace",
        teacher_id="preethaji",
        rights_status="licensed",
        rights_basis_ref="docs/rights/CONTENT-RIGHTS.md#book-1",
        segments=[{"original_text": "Peace begins when inner division ends."}],
    )
    reg.withdraw_source(src.source_id, reason="publisher takedown")

    client = _build_search_client(
        monkeypatch,
        payloads=[
            {
                "text": "Peace begins when inner division ends.",
                "source_type": "book",
                "source_url": url,
                "domain_rights_status": "licensed",
            }
        ],
        registry=reg,
    )
    resp = client.get("/api/search/inspect-source", params={"url": url})
    assert resp.status_code == 403
    assert "Peace begins" not in resp.text


@pytest.mark.parametrize(
    ("verification_status", "stale_text", "expected_status"),
    [("unverified", False, 403), ("human_verified", True, 403), ("human_verified", False, 200)],
)
def test_inspect_source_checks_canonical_record_and_served_text(
    monkeypatch, verification_status, stale_text, expected_status
):
    url = "https://www.youtube.com/watch?v=unverif1234"
    text = "A calm mind sees clearly without force or division."
    reg = CanonicalEvidenceRegistry()
    src, report = reg.register_and_ingest(
        canonical_uri=url,
        source_type=SourceType.VIDEO,
        title="Unverified fixture",
        teacher_id="preethaji",
        rights_status="licensed",
        rights_basis_ref="fixture/rights/unverified1234",
        segments=[{"original_text": text, "verification_status": verification_status}],
    )
    record = report.accepted_records[0]

    async def check_citation(citations, **_kwargs):
        [citation] = citations
        return citation["content_hash"] == record.content_hash

    monkeypatch.setattr(search_routes, "citations_current", check_citation)
    projected_text = f"{text} Stale projection." if stale_text else text
    client = _build_search_client(
        monkeypatch,
        payloads=[
            {
                "text": projected_text,
                "source_type": "video",
                "source_url": url,
                "source_id": src.source_id,
                "evidence_id": record.evidence_id,
                "source_version": record.source_version,
                "content_hash": record.content_hash,
                "domain_rights_status": "licensed",
                "speaker_verified": False,
                "is_verbatim": False,
            }
        ],
        registry=reg,
    )
    resp = client.get("/api/search/inspect-source", params={"url": url})
    assert resp.status_code == expected_status
    if expected_status == 403:
        assert projected_text not in resp.text
    else:
        assert resp.json()["chunks"][0]["text"] == projected_text


def test_inspect_source_filters_chunks_by_rights_and_citations_current_and_sets_epistemic_category(
    monkeypatch,
):
    url = "https://ekam.org/books/wisdom"
    expected_sid = make_source_id(url)

    async def _fake_citations_current(cits, *, verbatim=False):
        assert verbatim is False
        return cits[0].get("evidence_id") in {"ev-verbatim", "ev-paraphrase"}

    monkeypatch.setattr(search_routes, "citations_current", _fake_citations_current)

    payloads = [
        {
            "text": "Verified quote text.",
            "chunk_index": 0,
            "source_type": "book",
            "source_url": url,
            "source_id": expected_sid,
            "evidence_id": "ev-verbatim",
            "domain_rights_status": "licensed",
            "speaker_verified": True,
            "is_verbatim": True,
            "speaker": "Sri Preethaji",
        },
        {
            "text": "Unverified speaker text.",
            "chunk_index": 1,
            "source_type": "book",
            "source_url": url,
            "source_id": expected_sid,
            "evidence_id": "ev-paraphrase",
            "domain_rights_status": "licensed",
            "speaker_verified": False,
            "is_verbatim": True,
        },
        {
            "text": "Unlicensed chunk must be excluded.",
            "chunk_index": 2,
            "source_type": "book",
            "source_url": url,
            "evidence_id": "ev-verbatim",
            "domain_rights_status": "unverified",
        },
        {
            "text": "Withdrawn chunk must be excluded.",
            "chunk_index": 3,
            "source_type": "book",
            "source_url": url,
            "evidence_id": "ev-withdrawn",
            "domain_rights_status": "licensed",
        },
    ]

    client = _build_search_client(monkeypatch, payloads=payloads)
    resp = client.get("/api/search/inspect-source", params={"url": url})
    assert resp.status_code == 200
    body = resp.json()
    assert body["source_id"] == expected_sid
    assert body["total_chunks"] == 2
    assert [c["evidence_id"] for c in body["chunks"]] == ["ev-verbatim", "ev-paraphrase"]
    assert body["chunks"][0]["epistemic_category"] == "verbatim_evidence"
    assert body["chunks"][0]["source_id"] == expected_sid
    assert body["chunks"][1]["epistemic_category"] == "paraphrase"
    assert "Unlicensed chunk" not in body["full_text"]
    assert "Withdrawn chunk" not in body["full_text"]


def test_inspect_source_all_chunks_withdrawn_refuses_without_file_fallback(monkeypatch, tmp_path):
    vid = "allwd123456"
    url = f"https://www.youtube.com/watch?v={vid}"
    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    (tdir / f"{vid}.md").write_text(
        "# Fallback\n\n## Transcript\n\nSecret fallback.", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)

    async def _deny_all(_cits, *, verbatim=False):
        return False

    monkeypatch.setattr(search_routes, "citations_current", _deny_all)

    client = _build_search_client(
        monkeypatch,
        payloads=[
            {
                "text": "Withdrawn clip",
                "chunk_index": 0,
                "evidence_id": "ev-gone",
                "domain_rights_status": "licensed",
            }
        ],
    )
    resp = client.get("/api/search/inspect-source", params={"url": url})
    assert resp.status_code == 403
    assert "Secret fallback" not in resp.text


def test_inspect_source_fallback_file_and_non_yt_block(monkeypatch, tmp_path):
    vid = "okfile12345"
    url = f"https://www.youtube.com/watch?v={vid}"
    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    (tdir / f"{vid}.md").write_text(
        "# Clean Discourse\n**Speaker:** Sri Krishnaji\n\n## Transcript\n\nFirst paragraph.",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    client = _build_search_client(monkeypatch, payloads=[])
    resp = client.get("/api/search/inspect-source", params={"url": url})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_chunks"] == 1
    assert body["chunks"][0]["epistemic_category"] is None
    assert body["chunks"][0]["evidence_id"] is None
    assert body["chunks"][0]["source_id"] == make_source_id(url)
    assert body["chunks"][0]["speaker_verified"] is False

    blocked_client = _build_search_client(monkeypatch, blocked_source=True)
    resp_blocked = blocked_client.get(
        "/api/search/inspect-source", params={"url": "https://ekam.org/blocked-doc"}
    )
    assert resp_blocked.status_code == 404


# ---------------------------------------------------------------------------
# 2. /api/teachings/tips & _harvest_tip_pool governance
# ---------------------------------------------------------------------------


def test_teachings_tips_harvest_excludes_blocked_unlicensed_withdrawn_and_unverified_credit(
    monkeypatch,
):
    rows = [
        # 1. Blocked video -> drop
        {
            "content": "Blocked video teaching must never appear in wisdom tips.",
            "metadata": {
                "video_id": "blkvid12345",
                "start_ms": 1000,
                "domain_rights_status": "licensed",
                "speaker_verified": True,
                "teacher": "Sri Preethaji",
            },
        },
        # 2. Blocked source -> drop
        {
            "content": "Blocked source teaching must never appear in wisdom tips.",
            "metadata": {
                "video_id": "okvid123456",
                "source_url": "https://blocked.example/1",
                "start_ms": 1000,
                "domain_rights_status": "licensed",
                "speaker_verified": True,
                "teacher": "Sri Preethaji",
            },
        },
        # 3. Quarantined -> drop
        {
            "content": "Quarantined teaching must never appear in wisdom tips.",
            "metadata": {
                "video_id": "okvid123456",
                "start_ms": 2000,
                "domain_rights_status": "licensed",
                "quality_status": "quarantined",
                "speaker_verified": True,
                "teacher": "Sri Preethaji",
            },
        },
        # 4. Explicit unverified rights -> drop
        {
            "content": "Unverified rights teaching must never appear in wisdom tips.",
            "metadata": {
                "video_id": "okvid123456",
                "start_ms": 3000,
                "domain_rights_status": "unverified",
                "speaker_verified": True,
                "teacher": "Sri Preethaji",
            },
        },
        # 5. Authoritatively unlicensed -> drop
        {
            "content": "Authoritatively unlicensed teaching must never appear in wisdom tips.",
            "metadata": {
                "video_id": "unlic123456",
                "start_ms": 4000,
                "domain_rights_status": "licensed",
                "speaker_verified": True,
                "teacher": "Sri Preethaji",
            },
        },
        # 6. Withdrawn in canonical evidence -> drop
        {
            "content": "Withdrawn canonical teaching must never appear in wisdom tips.",
            "metadata": {
                "video_id": "okvid123456",
                "start_ms": 5000,
                "domain_rights_status": "licensed",
                "evidence_id": "ev-withdrawn",
                "speaker_verified": True,
                "teacher": "Sri Preethaji",
            },
        },
        # 7. Licensed & current with locator, speaker_verified=False -> kept WITHOUT teacher credit
        {
            "content": "Awareness dissolves division when observed quietly without resistance.",
            "metadata": {
                "video_id": "okvid123456",
                "start_ms": 6000,
                "domain_rights_status": "licensed",
                "evidence_id": "ev-unverified-speaker",
                "speaker_verified": False,
                "teacher": "Sri Preethaji",
            },
        },
        # 8. Licensed & current with locator AND speaker_verified=True -> kept WITH teacher credit
        {
            "content": "Living in a beautiful state transforms every relationship with grace.",
            "metadata": {
                "video_id": "okvid123456",
                "start_ms": 7000,
                "domain_rights_status": "licensed",
                "evidence_id": "ev-verified-speaker",
                "speaker_verified": True,
                "teacher": "Sri Krishnaji",
            },
        },
    ]

    async def _fake_citations_current(cits, *, verbatim=False):
        return cits[0].get("evidence_id") in {"ev-unverified-speaker", "ev-verified-speaker"}

    monkeypatch.setattr(teachings_api, "_get_redis", lambda: None)
    monkeypatch.setattr(teachings_api, "_get_curated_library", lambda: [])
    monkeypatch.setattr(teachings_api, "video_is_blocked", lambda v: v == "blkvid12345")
    monkeypatch.setattr(
        teachings_api,
        "is_blocked_source",
        lambda m: (m or {}).get("source_url") == "https://blocked.example/1",
    )
    monkeypatch.setattr(
        teachings_api,
        "source_is_authoritatively_licensed",
        lambda **kw: (
            kw.get("video_id") == "okvid123456" and kw.get("domain_rights_status") == "licensed"
        ),
    )
    monkeypatch.setattr(teachings_api, "citations_current", _fake_citations_current)

    qdrant = SimpleNamespace(
        scroll_content=lambda topic, limit=25: rows if topic == "beautiful state" else []
    )
    container = SimpleNamespace(qdrant=qdrant)

    app = FastAPI()
    app.include_router(teachings_api.router, prefix="/api")
    app.dependency_overrides[get_container_async] = lambda: container
    client = TestClient(app)

    resp = client.get("/api/teachings/tips")
    assert resp.status_code == 200
    tips = resp.json()["tips"]
    by_text = {t["text"]: t for t in tips}
    assert len(tips) == 2
    assert (
        by_text["Awareness dissolves division when observed quietly without resistance."]["teacher"]
        == ""
    )
    assert (
        by_text["Living in a Beautiful State transforms every relationship with grace."]["teacher"]
        == "Sri Krishnaji"
    )


def test_harvest_tip_pool_excludes_withdrawn_source_release(monkeypatch):
    class _FakeTable:
        def select(self, *_a):
            return self

        def in_(self, *_a):
            return self

        def eq(self, *_a):
            return self

        def execute(self):
            return SimpleNamespace(
                data=[
                    {
                        "id": "rel-wd",
                        "status": "active",
                        "rights_status": "revoked",
                        "withdrawn_at": "2026-12-05T00:00:00Z",
                        "rights_basis_ref": "docs/rights/CONTENT-RIGHTS.md",
                    }
                ]
            )

    monkeypatch.setattr(
        telemetry_db,
        "_get_client",
        lambda: SimpleNamespace(table=lambda _n: _FakeTable()),
    )
    monkeypatch.setattr(teachings_api, "video_is_blocked", lambda _v: False)
    monkeypatch.setattr(teachings_api, "is_blocked_source", lambda _m: False)
    monkeypatch.setattr(teachings_api, "source_is_authoritatively_licensed", lambda **_kw: True)
    qdrant = SimpleNamespace(
        scroll_content=lambda topic, limit=25: (
            [
                {
                    "content": "Quiet awareness reveals inner stillness without effort or struggle.",
                    "metadata": {
                        "video_id": "okvid123456",
                        "start_ms": 1000,
                        "domain_rights_status": "licensed",
                        "speaker_verified": True,
                        "teacher": "Sri Preethaji",
                    },
                }
            ]
            if topic == "stillness"
            else []
        )
    )
    assert teachings_api._harvest_tip_pool(qdrant) == []


# ---------------------------------------------------------------------------
# 3. reconcile_stores.py PG + Qdrant + Memgraph unit contract (0 / 1 / 2)
# ---------------------------------------------------------------------------


class _BytesResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None


def _install_three_store_fakes(
    monkeypatch: pytest.MonkeyPatch,
    mod,
    *,
    qdrant_points: list[dict],
    releases: list[dict],
    canonical_rows: list[dict],
    graph_reviews: list[dict] | None = None,
    memgraph_tus: list[dict] | None = None,
    memgraph_flagged: list[dict] | None = None,
    private_mixing: int = 0,
    postgrest_error: bool = False,
    memgraph_error: bool = False,
):
    facets = {
        "record_type": [("passage", len(qdrant_points))],
        "corpus_version": [("v1", len(qdrant_points))],
        "domain_rights_status": [("licensed", len(qdrant_points))],
        "speaker_verified": [(True, len(qdrant_points))],
        "source_type": [("document", len(qdrant_points))],
    }

    def fake_urlopen(req, timeout=5):
        url = req if isinstance(req, str) else req.full_url
        if "postgrest.invalid" in url:
            if postgrest_error:
                raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)
            if "/source_releases" in url:
                return _BytesResp(json.dumps(releases).encode())
            if "/canonical_evidence" in url:
                return _BytesResp(json.dumps(canonical_rows).encode())
            if "/evidence_graph_reviews" in url:
                if graph_reviews is None:
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
                return _BytesResp(json.dumps(graph_reviews).encode())
        if url.endswith("/facet"):
            key = json.loads(req.data)["key"]
            return _BytesResp(
                json.dumps(
                    {"result": {"hits": [{"value": v, "count": c} for v, c in facets[key]]}}
                ).encode()
            )
        if url.endswith("/points/count"):
            return _BytesResp(json.dumps({"result": {"count": 0}}).encode())
        if url.endswith("/points/scroll"):
            return _BytesResp(
                json.dumps({"result": {"points": qdrant_points, "next_page_offset": None}}).encode()
            )
        return _BytesResp(json.dumps({"result": {"points_count": len(qdrant_points)}}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(mod, "check_okf_drift", lambda: {"present": True, "entries": 1})

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def run(self, cypher, **_kw):
            if memgraph_error:
                raise RuntimeError("memgraph bolt down")
            if "count(r) AS cnt" in cypher:
                return SimpleNamespace(single=lambda: {"cnt": private_mixing})
            if "count(n) AS cnt" in cypher:
                return SimpleNamespace(single=lambda: {"cnt": 0})
            if "MATCH (u:TUTeachingUnit)" in cypher:
                return list(memgraph_tus or [])
            return list(memgraph_flagged or [])

    class _FakeDriver:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def session(self):
            return _FakeSession()

    fake_neo4j = SimpleNamespace(
        GraphDatabase=SimpleNamespace(driver=lambda *a, **kw: _FakeDriver())
    )
    monkeypatch.setitem(sys.modules, "neo4j", fake_neo4j)


def test_reconcile_stores_three_stores_clean_exits_zero(monkeypatch, capsys):
    mod = _load_reconcile_module()
    _install_three_store_fakes(
        monkeypatch,
        mod,
        qdrant_points=[
            {
                "id": "pt-1",
                "payload": {
                    "evidence_id": "ev-1",
                    "release_id": "rel-1",
                    "source_id": "src-1",
                    "domain_rights_status": "licensed",
                },
            }
        ],
        releases=[
            {
                "id": "rel-1",
                "status": "active",
                "rights_status": "licensed",
                "withdrawn_at": None,
            }
        ],
        canonical_rows=[
            {
                "evidence_id": "ev-1",
                "source_id": "src-1",
                "release_id": "rel-1",
                "verification_status": "human_verified",
                "rights_status": "licensed",
            }
        ],
        graph_reviews=[{"evidence_id": "ev-1", "review_status": "approved"}],
        memgraph_tus=[
            {
                "evidence_id": "ev-1",
                "release_id": "rel-1",
                "source_id": "src-1",
                "tenant_id": "oneness",
                "release_status": "active",
                "rights_status": "licensed",
            }
        ],
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "reconcile_stores.py",
            "--qdrant-url",
            "http://qdrant.invalid:6333",
            "--collection",
            "governed_evidence_test",
            "--postgrest-url",
            "http://postgrest.invalid:3000",
            "--memgraph-uri",
            "bolt://memgraph.invalid:7687",
            "--json",
        ],
    )
    assert mod.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["not_checked"] == []
    assert report["errors"] == []
    assert report["drift"] == []


def test_reconcile_stores_detects_all_cross_store_drifts_exit_one(monkeypatch, capsys):
    mod = _load_reconcile_module()
    _install_three_store_fakes(
        monkeypatch,
        mod,
        qdrant_points=[
            {
                "id": "pt-withdrawn",
                "payload": {
                    "evidence_id": "ev-withdrawn",
                    "release_id": "rel-withdrawn",
                    "source_id": "src-withdrawn",
                    "domain_rights_status": "licensed",
                },
            },
            {
                "id": "pt-unlicensed",
                "payload": {
                    "evidence_id": "ev-unlic",
                    "release_id": "rel-unlic",
                    "source_id": "src-unlic",
                    "domain_rights_status": "licensed",
                },
            },
        ],
        releases=[
            {
                "id": "rel-active",
                "status": "active",
                "rights_status": "licensed",
                "withdrawn_at": None,
            },
            {
                "id": "rel-withdrawn",
                "status": "active",
                "rights_status": "revoked",
                "withdrawn_at": "2026-12-05T00:00:00Z",
            },
            {
                "id": "rel-unlic",
                "status": "pending",
                "rights_status": "unverified",
                "withdrawn_at": None,
            },
        ],
        canonical_rows=[
            {
                "evidence_id": "ev-active",
                "source_id": "src-active",
                "release_id": "rel-active",
                "verification_status": "human_verified",
                "rights_status": "licensed",
            },
            {
                "evidence_id": "ev-withdrawn",
                "source_id": "src-withdrawn",
                "release_id": "rel-withdrawn",
                "verification_status": "human_verified",
                "rights_status": "revoked",
            },
            {
                "evidence_id": "ev-unlic",
                "source_id": "src-unlic",
                "release_id": "rel-unlic",
                "verification_status": "unverified",
                "rights_status": "unverified",
            },
        ],
        graph_reviews=[{"evidence_id": "ev-active", "review_status": "approved"}],
        memgraph_tus=[
            {
                "evidence_id": "ev-withdrawn",
                "release_id": "rel-withdrawn",
                "source_id": "src-withdrawn",
                "tenant_id": "oneness",
                "release_status": "active",
                "rights_status": "licensed",
            }
        ],
        private_mixing=2,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "reconcile_stores.py",
            "--qdrant-url",
            "http://qdrant.invalid:6333",
            "--collection",
            "governed_evidence_test",
            "--postgrest-url",
            "http://postgrest.invalid:3000",
            "--memgraph-uri",
            "bolt://memgraph.invalid:7687",
            "--json",
        ],
    )
    assert mod.main() == 1
    report = json.loads(capsys.readouterr().out)
    joined = "\n".join(report["drift"])
    assert "missing_active_evidence:" in joined
    assert "withdrawn_release_in_qdrant:" in joined
    assert "unlicensed_release_in_qdrant:" in joined
    assert "private_node_contamination_in_memgraph:" in joined
    assert "withdrawn_node_in_memgraph:" in joined
    assert "missing_active_evidence_in_memgraph:" in joined


def test_reconcile_stores_errors_and_check_all_missing_config_exit_two(monkeypatch, capsys):
    mod = _load_reconcile_module()
    _install_three_store_fakes(
        monkeypatch,
        mod,
        qdrant_points=[{"id": "pt-1", "payload": {"domain_rights_status": "licensed"}}],
        releases=[],
        canonical_rows=[],
        postgrest_error=True,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "reconcile_stores.py",
            "--qdrant-url",
            "http://qdrant.invalid:6333",
            "--postgrest-url",
            "http://postgrest.invalid:3000",
            "--json",
        ],
    )
    assert mod.main() == 2
    report_pg = json.loads(capsys.readouterr().out)
    assert report_pg["not_checked"] == ["memgraph"]
    assert any("postgres:" in e for e in report_pg["errors"])

    _install_three_store_fakes(
        monkeypatch,
        mod,
        qdrant_points=[{"id": "pt-1", "payload": {"domain_rights_status": "licensed"}}],
        releases=[],
        canonical_rows=[],
        memgraph_error=True,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "reconcile_stores.py",
            "--qdrant-url",
            "http://qdrant.invalid:6333",
            "--memgraph-uri",
            "bolt://memgraph.invalid:7687",
            "--json",
        ],
    )
    assert mod.main() == 2
    report_mg = json.loads(capsys.readouterr().out)
    assert report_mg["not_checked"] == ["postgres"]
    assert any("memgraph:" in e for e in report_mg["errors"])

    for var in (
        "RECONCILE_POSTGREST_URL",
        "POSTGREST_URL",
        "RECONCILE_MEMGRAPH_URI",
        "RECONCILE_NEO4J_URI",
        "MEMGRAPH_URI",
        "NEO4J_URI",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["reconcile_stores.py", "--qdrant-url", "http://qdrant.invalid:6333", "--check-all"],
    )
    assert mod.main() == 2


# ---------------------------------------------------------------------------
# 4. Ingestion pipeline fail-closed paths (VideoPipeline & social_media_loader)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_video_pipeline_empty_and_partial_upsert_fail_closed(monkeypatch, tmp_path):
    embedder = MagicMock()
    embedder.embed.return_value = [[0.1, 0.2, 0.3], [0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
    qdrant_svc = SimpleNamespace(_client=MagicMock())
    pipe = VideoPipeline(
        qdrant_service=qdrant_svc, embedding_service=embedder, whisper_service=MagicMock()
    )

    memgraph_calls: list[str] = []

    class _FakeMgSession:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def run(self, cypher, **_kw):
            memgraph_calls.append(cypher)

    monkeypatch.setattr(
        "app.dependencies.get_container",
        lambda: SimpleNamespace(memgraph_driver=SimpleNamespace(session=lambda: _FakeMgSession())),
    )

    # 1. Empty Qdrant upsert (0 written) must NOT write to Memgraph and must return chunks_rejected
    with patch("services.qdrant.indexer.QdrantIndexer.upsert_chunks", return_value=0):
        written, ids = await pipe._upsert_chunks(
            ["Spiritual teaching chunk one."], "https://youtube.com/watch?v=x"
        )
        assert written == 0 and ids == []
        assert memgraph_calls == []

    # 2. Partial upsert (2 of 3 chunks written, e.g. 1 duplicate collapsed) writes only 2 Memgraph units
    with patch("services.qdrant.indexer.QdrantIndexer.upsert_chunks", return_value=2):
        chunks = [
            "Observe the movement of thought without resistance.",
            "Observe the movement of thought without resistance.",
            "Awareness reveals inner division effortlessly.",
        ]
        written, ids = await pipe._upsert_chunks(chunks, "https://youtube.com/watch?v=part1234567")
        assert written == 2
        assert len(ids) == 2
        # 1 MERGE Video + 2 CREATE TeachingUnit = 3 calls (not 4!)
        assert sum("TeachingUnit" in c for c in memgraph_calls) == 2

    # 3. ingest_video surfaces status="partial" on partial write (never silent status="ok")
    video_file = tmp_path / "talk.mp4"
    video_file.write_bytes(b"fake video bytes")

    async def fake_extract(_vp, ap):
        with open(ap, "wb") as f:
            f.write(b"RIFFaudio")
        return 10.0

    async def fake_transcribe(_ap):
        return "Awareness dissolves suffering. " * 6

    pipe._extract_audio = fake_extract  # type: ignore[method-assign]
    pipe._transcribe = fake_transcribe  # type: ignore[method-assign]
    pipe._chunk_text_with_version = lambda _txt: (["chunk a", "chunk b"], "recursive_v1:test")  # type: ignore[method-assign]

    async def fake_partial_upsert(*_a, **_kw):
        return 1, ["pt-0"]

    pipe._upsert_chunks = fake_partial_upsert  # type: ignore[method-assign]
    res = await pipe.ingest_video(str(video_file))
    assert res.status == "partial"
    assert res.chunks_ingested == 1


@pytest.mark.asyncio
async def test_video_pipeline_whisper_none_and_speaker_spoof_fail_closed(monkeypatch):
    bad_whisper = SimpleNamespace(transcribe=lambda _path: None)
    embedder = MagicMock()
    embedder.embed.return_value = [[0.1, 0.2]]
    pipe = VideoPipeline(
        qdrant_service=SimpleNamespace(_client=MagicMock()),
        embedding_service=embedder,
        whisper_service=bad_whisper,
    )
    with pytest.raises(RuntimeError, match="None"):
        await pipe._transcribe_with_segments("/tmp/fake.wav", "vid12345678")

    # Spoofed speaker_verified=True without valid artifact must be demoted
    monkeypatch.setattr(
        "services.speaker_gate.annotate_chunks",
        lambda **_kw: [{"speaker_verified": True, "speaker_id": "preethaji"}],
    )
    captured_metas: list[dict] = []

    def _capture_upsert(*_a, **kw):
        captured_metas.extend(kw["metadatas"])
        return len(kw["metadatas"])

    with patch("services.qdrant.indexer.QdrantIndexer.upsert_chunks", side_effect=_capture_upsert):
        written, _ = await pipe._upsert_chunks(
            ["Awareness brings peace to the restless mind."],
            "https://unlisted.example.org/video.mp4",
            speaker="Sri Preethaji",
        )
    assert written == 1
    assert captured_metas[0]["domain_rights_status"] == "unverified"
    assert captured_metas[0]["speaker_verified"] is False


@pytest.mark.asyncio
async def test_social_media_loader_whisper_none_empty_and_zero_byte_audio_fail_closed():
    fake_addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]

    class _FakeYDL:
        def __init__(self, opts):
            self.outtmpl = opts["outtmpl"]

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def extract_info(self, _url, download=True):
            wav = self.outtmpl.replace("%(ext)s", "wav")
            with open(wav, "wb") as f:
                f.write(b"RIFF0000WAVE")
            return {"title": "Social Clip", "duration": 15, "uploader": "Channel"}

    yt_dlp_mock = SimpleNamespace(YoutubeDL=_FakeYDL)
    none_whisper = SimpleNamespace(transcribe=lambda _af: None)

    with (
        patch("socket.getaddrinfo", return_value=fake_addrinfo),
        patch.dict("sys.modules", {"yt_dlp": yt_dlp_mock, "faster_whisper": None}),
    ):
        res_none = await ingest_social_media(
            "https://www.instagram.com/reel/abc/",
            whisper_service=none_whisper,
        )
    assert res_none["text"] == ""
    assert res_none["method"] == "whisper_failed"
    assert "error" in res_none and res_none["error"]

    # Empty local whisper result must also report whisper_failed + error
    with (
        patch("socket.getaddrinfo", return_value=fake_addrinfo),
        patch("services.whisper_local_service.transcribe_with_whisper", return_value=None),
        patch.dict("sys.modules", {"yt_dlp": yt_dlp_mock, "faster_whisper": None}),
    ):
        res_local = await ingest_social_media("https://www.instagram.com/reel/abc/")
    assert res_local["text"] == ""
    assert res_local["method"] == "whisper_failed"
    assert "error" in res_local and res_local["error"]

    # Zero-byte extracted audio file must fail closed as no_audio_file
    class _ZeroByteYDL(_FakeYDL):
        def extract_info(self, _url, download=True):
            wav = self.outtmpl.replace("%(ext)s", "wav")
            open(wav, "wb").close()
            return {"title": "Empty Clip", "duration": 0, "uploader": "Channel"}

    with (
        patch("socket.getaddrinfo", return_value=fake_addrinfo),
        patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=_ZeroByteYDL)}),
    ):
        res_empty = await ingest_social_media("https://www.instagram.com/reel/empty/")
    assert res_empty["text"] == ""
    assert res_empty["method"] == "no_audio_file"
    assert "error" in res_empty and res_empty["error"]


def test_inspect_source_fails_closed_on_qdrant_outage_and_revoked_canonical_evidence(
    monkeypatch, tmp_path
):
    video_id = "qdrOutage01"
    url = f"https://www.youtube.com/watch?v={video_id}"
    transcript_dir = tmp_path / "transcripts"
    transcript_dir.mkdir(parents=True, exist_ok=True)
    (transcript_dir / f"{video_id}.md").write_text("LEAKED FALLBACK TEXT", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    class _ActiveRelTable:
        def select(self, *_a):
            return self

        def in_(self, *_a):
            return self

        def eq(self, *_a):
            return self

        def execute(self):
            return SimpleNamespace(
                data=[
                    {
                        "id": "rel-active",
                        "status": "active",
                        "rights_status": "licensed",
                        "withdrawn_at": None,
                        "rights_basis_ref": "docs/rights/CONTENT-RIGHTS.md",
                    }
                ]
            )

    class _RevokedEvTable:
        def select(self, *_a):
            return self

        def in_(self, *_a):
            return self

        def eq(self, *_a):
            return self

        def execute(self):
            return SimpleNamespace(
                data=[
                    {
                        "evidence_id": "ev-revoked",
                        "source_id": make_source_id(url),
                        "release_id": "rel-active",
                        "verification_status": "revoked",
                        "rights_status": "licensed",
                        "canonical_uri": url,
                    }
                ]
            )

    class _EmptyEvTable:
        def select(self, *_a):
            return self

        def in_(self, *_a):
            return self

        def eq(self, *_a):
            return self

        def execute(self):
            return SimpleNamespace(data=[])

    # 1. Active source_releases + revoked canonical_evidence -> 403 (even when Qdrant empty)
    db_revoked = SimpleNamespace(
        table=lambda name: _ActiveRelTable() if name == "source_releases" else _RevokedEvTable()
    )
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: db_revoked)
    monkeypatch.setattr(search_routes, "is_blocked_source", lambda _p: False)
    monkeypatch.setattr("services.first_person_video_decisions.video_is_blocked", lambda _v: False)
    monkeypatch.setattr(
        "services.qdrant.indexer.resolve_source_rights_status",
        lambda **_kw: "licensed",
    )

    q_empty = SimpleNamespace(
        get_client=lambda: SimpleNamespace(scroll=lambda **_kw: ([], None)),
        collection_name="c",
    )
    app = FastAPI()
    app.include_router(search_routes.router)
    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(qdrant=q_empty)
    app.dependency_overrides[get_optional_user] = lambda: None
    client = TestClient(app)

    r1 = client.get("/api/search/inspect-source", params={"url": url})
    assert r1.status_code == 403
    assert "LEAKED" not in r1.text

    # 2. Qdrant outage must raise 503 and never fall back to local transcript file
    db_ok = SimpleNamespace(
        table=lambda name: _ActiveRelTable() if name == "source_releases" else _EmptyEvTable()
    )
    monkeypatch.setattr(telemetry_db, "_get_client", lambda: db_ok)

    def _boom(**_kw):
        raise TimeoutError("qdrant timed out")

    q_down = SimpleNamespace(
        get_client=lambda: SimpleNamespace(scroll=_boom),
        collection_name="c",
    )
    app.dependency_overrides[get_container_async] = lambda: SimpleNamespace(qdrant=q_down)
    r2 = client.get("/api/search/inspect-source", params={"url": url})
    assert r2.status_code == 503
    assert "LEAKED" not in r2.text

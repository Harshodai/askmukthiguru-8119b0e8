"""OPEN-ENG-05 unit tests: bulk CLI & Colab scripts require explicit tenant_id and auth wiring."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.config import settings


@pytest.fixture(autouse=True)
def _script_import_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # The root bulk scripts read NEO4J_PASSWORD / REDIS_PASSWORD at import time and
    # raise without them. Locally backend/.env supplies them; CI has no .env, so the
    # module import failed before the behaviour under test ran. Dummy values only:
    # every store these tests touch is a stub.
    monkeypatch.setenv("NEO4J_PASSWORD", os.environ.get("NEO4J_PASSWORD", "test-only"))
    monkeypatch.setenv("REDIS_PASSWORD", os.environ.get("REDIS_PASSWORD", "test-only"))


ROOT = Path(__file__).resolve().parents[2]


def _load_script(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    with patch.dict(os.environ, clear=False), patch("dotenv.load_dotenv", lambda *a, **k: False):
        spec.loader.exec_module(mod)
    return mod


def test_bulk_ingest_video_refuses_tenantless_governed_ingestion(monkeypatch):
    monkeypatch.delenv("NEO4J_PASSWORD", raising=False)
    monkeypatch.delenv("INGEST_TENANT_ID", raising=False)
    monkeypatch.delenv("TENANT_ID", raising=False)
    mod = _load_script("open_eng_05_bulk_video", "backend/scripts/ingestion/bulk_ingest_video.py")

    monkeypatch.setattr(settings, "canonical_evidence_document_intake_enabled", True)
    with pytest.raises(ValueError, match="tenant_id"):
        asyncio.run(mod.bulk_ingest_async(["https://www.youtube.com/watch?v=abcdefghijk"]))


def test_bulk_ingest_video_passes_explicit_tenant_id(monkeypatch):
    monkeypatch.delenv("NEO4J_PASSWORD", raising=False)
    mod = _load_script(
        "open_eng_05_bulk_video_ok", "backend/scripts/ingestion/bulk_ingest_video.py"
    )
    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)

    seen_kwargs: list[dict] = []

    async def fake_ingest_url(_src, **kwargs):
        seen_kwargs.append(kwargs)
        return {"status": "success", "chunks_indexed": 1, "summaries_created": 0}

    qdrant = MagicMock()
    qdrant.check_source_exists.return_value = False
    monkeypatch.setattr(mod, "QdrantService", lambda: qdrant)
    monkeypatch.setattr(mod, "EmbeddingService", lambda: MagicMock())
    monkeypatch.setattr(mod, "OpenRouterService", lambda: MagicMock())
    ckpt = MagicMock(is_processed=lambda _s: False, acquire_lock=lambda _s: True)
    monkeypatch.setattr(mod, "IngestionCheckpoint", lambda filepath=None: ckpt)
    pipe = MagicMock(_raptor=None, ingest_url=fake_ingest_url)
    monkeypatch.setattr(mod, "IngestionPipeline", lambda **kwargs: pipe)

    res = asyncio.run(
        mod.bulk_ingest_async(
            ["https://www.youtube.com/watch?v=abcdefghijk"],
            tenant_id="tenant-alpha",
            # Governed intake now also requires an explicit corpus scope.
            corpus_id="corpus-alpha",
            enable_okf=False,
        )
    )
    assert res["status"] == "complete"
    assert seen_kwargs and seen_kwargs[0]["tenant_id"] == "tenant-alpha"


@pytest.mark.parametrize(
    "rel_path",
    [
        "scripts/ingestion/bulk_ingest_async.py",
        "scripts/ingestion/bulk_ingest_whisper.py",
    ],
)
def test_root_bulk_scripts_refuse_tenantless_governed_ingestion(monkeypatch, rel_path):
    monkeypatch.setenv("NEO4J_PASSWORD", "test-pass")
    monkeypatch.delenv("INGEST_TENANT_ID", raising=False)
    monkeypatch.delenv("TENANT_ID", raising=False)
    mod = _load_script(f"open_eng_05_{Path(rel_path).stem}", rel_path)

    monkeypatch.setattr(settings, "canonical_evidence_timed_caption_intake_enabled", True)
    with pytest.raises(ValueError, match="tenant_id"):
        mod.resolve_bulk_tenant_id(None)

    assert mod.resolve_bulk_tenant_id("tenant-beta") == "tenant-beta"


def test_colab_setup_requires_tenant_and_bearer_auth(monkeypatch):
    mod = _load_script("open_eng_05_colab_setup", "backend/colab/setup.py")
    monkeypatch.delenv("INGEST_TENANT_ID", raising=False)
    monkeypatch.delenv("TENANT_ID", raising=False)
    monkeypatch.delenv("API_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("SUPABASE_ACCESS_TOKEN", raising=False)

    with pytest.raises(ValueError, match="tenant_id"):
        mod.ingest_content("https://www.youtube.com/watch?v=abcdefghijk", auth_token="tok")

    with pytest.raises(ValueError, match="bearer token"):
        mod.ingest_content("https://www.youtube.com/watch?v=abcdefghijk", tenant_id="tenant-1")

    captured: dict = {}

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"status":"processing"}'

    def fake_urlopen(req, timeout=300):
        captured["url"] = req.full_url
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        captured["data"] = json.loads(req.data.decode("utf-8"))
        return FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    resp = mod.ingest_content(
        "https://www.youtube.com/watch?v=abcdefghijk",
        tenant_id="tenant-1",
        auth_token="secret-jwt",
    )
    assert resp == {"status": "processing"}
    assert captured["headers"]["authorization"] == "Bearer secret-jwt"
    assert captured["headers"]["x-tenant-id"] == "tenant-1"


def test_visual_guru_notebook_requires_tenant_id():
    nb = json.loads((ROOT / "backend/colab/visual_guru.ipynb").read_text(encoding="utf-8"))
    sources = "\n".join("".join(cell.get("source", [])) for cell in nb.get("cells", []))
    assert "Explicit tenant_id is required for Colab ingestion" in sources
    assert '"tenant_id": resolved_tenant' in sources

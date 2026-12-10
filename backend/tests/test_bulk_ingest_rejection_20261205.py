"""A pipeline "rejected" result is permanent: no retry, no sleep, no breaker failure.

Why: retrying a deterministic rejection 3x burned cooldown sleeps and (async script) tripped
the circuit breaker, halting healthy work. All I/O is mocked; scripts are loaded by path.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def _script_import_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # The root bulk scripts read NEO4J_PASSWORD / REDIS_PASSWORD at import time and
    # raise without them. Locally backend/.env supplies them; CI has no .env, so the
    # module import failed before the behaviour under test ran. Dummy values only:
    # every store these tests touch is a stub. `or`, not a get() default: an earlier test can leave
    # the variable set to "", which a get() default keeps and the script then rejects.
    monkeypatch.setenv("NEO4J_PASSWORD", os.environ.get("NEO4J_PASSWORD") or "test-only")
    monkeypatch.setenv("REDIS_PASSWORD", os.environ.get("REDIS_PASSWORD") or "test-only")


_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "ingestion"


def _load(name: str):
    """Import a script by path without leaking real config into the test process.

    The scripts call load_dotenv(backend/.env) and setdefault env vars at import.
    Unstubbed, that pulled the developer's real REDIS_URL/QDRANT_URL into os.environ
    and broke later tests' Redis safety check (and could reach real stores).
    """
    spec = importlib.util.spec_from_file_location(f"{name}_rejection_test", _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    with patch.dict(os.environ, clear=False), patch("dotenv.load_dotenv", lambda *a, **k: False):
        spec.loader.exec_module(module)
    return module


def _rejected_pipeline():
    pipeline = MagicMock()
    pipeline.ingest_url = AsyncMock(return_value={"status": "rejected", "message": "no captions"})
    return pipeline


def test_async_rejection_goes_to_dlq_without_retry_or_breaker_failure(monkeypatch):
    mod = _load("bulk_ingest_async")
    sleep = AsyncMock()
    monkeypatch.setattr(mod.asyncio, "sleep", sleep)
    breaker = MagicMock()
    breaker.wait_if_open = AsyncMock()
    monkeypatch.setattr(mod, "_circuit_breaker", breaker)
    pipeline = _rejected_pipeline()
    state = {"processed_videos": [], "metrics": {}, "dead_letter_queue": []}
    save = MagicMock()

    asyncio.run(
        mod.process_video_worker(
            "vid1",
            asyncio.Semaphore(1),
            pipeline,
            MagicMock(),
            state,
            save,
            Namespace(tags="general", skip_lightrag=True),
        )
    )

    assert pipeline.ingest_url.await_count == 1  # no retry
    sleep.assert_not_awaited()
    breaker.record_failure.assert_not_called()
    assert state["processed_videos"] == []
    (entry,) = state["dead_letter_queue"]
    assert entry["video_id"] == "vid1"
    assert entry["will_retry"] is False
    assert entry["error_category"] == "permanent"


def test_whisper_rejection_records_one_permanent_failure(monkeypatch, tmp_path):
    mod = _load("bulk_ingest_whisper")
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(mod, "STATE_FILE", str(state_file))
    sleep = AsyncMock()
    monkeypatch.setattr(mod.asyncio, "sleep", sleep)
    # Why: main() spawns caffeinate on macOS; keep the test free of subprocesses.
    monkeypatch.setattr(mod.subprocess, "Popen", MagicMock())
    monkeypatch.setattr(mod.signal, "signal", MagicMock())
    monkeypatch.setattr(
        sys, "argv", ["bulk_ingest_whisper.py", "--video-ids", "vid1", "--skip-book"]
    )
    pipeline = _rejected_pipeline()
    container = MagicMock()
    container.lightrag = None
    container.ingestion = pipeline
    monkeypatch.setattr("app.dependencies.get_container", lambda: container)

    # Why: main() exits 1 when any item failed (§26.4.5), so SystemExit is expected.
    try:
        asyncio.run(mod.main())
    except SystemExit as e:
        assert e.code == 1

    assert pipeline.ingest_url.await_count == 1  # no retry
    sleep.assert_not_awaited()
    import json

    metrics = json.loads(state_file.read_text())["metrics"]["vid1"]
    assert metrics["status"] == "failed"
    assert metrics["error_category"] == "permanent"

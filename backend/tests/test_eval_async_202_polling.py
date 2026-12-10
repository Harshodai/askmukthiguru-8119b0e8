"""Regression tests for async 202 /api/jobs polling in eval scripts & Indic follow-up translation."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import settings
from app.pipeline.stages import first_person_bridge as bridge_module
from app.pipeline.stages.context import PipelineContext
from app.pipeline.stages.first_person_bridge import FirstPersonBridgeStage

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_live_smoke_battery_polls_202_job(monkeypatch) -> None:
    mod = _load_module("live_smoke_battery_mod", "scripts/ops/live_smoke_battery.py")
    monkeypatch.setattr(mod.time, "sleep", lambda _: None)
    client = mod.Client("http://localhost:8000", "http://localhost:3000")
    calls: list[tuple[str, str]] = []

    def fake_call(method, path, body=None, headers=None):
        calls.append((method, path))
        if path == "/api/chat":
            return 202, {}, {"job_id": "job-1", "poll_url": "/api/jobs/job-1"}
        if path == "/api/jobs/job-1":
            if len(calls) == 2:
                return 200, {}, {"status": "running"}
            return (
                200,
                {},
                {
                    "status": "completed",
                    "result": {
                        "route_decision": "first_person_bridge",
                        "response": "Be still.",
                        "citations": [{"url": "https://youtu.be/abc"}],
                    },
                },
            )
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(client, "call", fake_call)
    res = client.ask("sess-1", "What is peace?", [])
    assert res["route_decision"] == "first_person_bridge"
    assert mod.served(res) is True


def test_verify_multilingual_polls_202_job(monkeypatch) -> None:
    mod = _load_module("verify_multilingual_mod", "scripts/verify_multilingual.py")
    monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock(return_value=None))

    post_resp = SimpleNamespace(
        status_code=202,
        json=lambda: {"job_id": "job-99", "poll_url": "/api/jobs/job-99"},
        text="queued",
    )
    poll_running = SimpleNamespace(status_code=200, json=lambda: {"status": "queued"})
    poll_done = SimpleNamespace(
        status_code=200,
        json=lambda: {
            "status": "completed",
            "result": {
                "route_decision": "first_person_bridge",
                "intent": "FIRST_PERSON",
                "response": "Observe the mind.",
                "cache_hit": False,
                "model_used": "test-model",
                "blocked": False,
            },
        },
    )
    fake_client = MagicMock()
    fake_client.post = AsyncMock(return_value=post_resp)
    fake_client.get = AsyncMock(side_effect=[poll_running, poll_done])

    result = asyncio.run(
        mod._fire_query(fake_client, "http://localhost:8000", "k1", "What is calm?", "en", 0, 1)
    )
    assert result.status == "ok"
    assert result.route == "first_person_bridge"
    assert result.response_len == len("Observe the mind.")


def test_run_conversation_cases_maps_completed_202_to_200(monkeypatch) -> None:
    mod = _load_module("run_conv_cases_mod", "scripts/ops/run_conversation_cases.py")
    monkeypatch.setattr(mod.time, "sleep", lambda _: None)

    post_resp = SimpleNamespace(
        status_code=202,
        json=lambda: {"job_id": "job-conv-1", "poll_url": "/api/jobs/job-conv-1"},
    )
    poll_done = SimpleNamespace(
        status_code=200,
        json=lambda: {
            "status": "completed",
            "result": {"response": "Quiet awareness.", "route_decision": "first_person_bridge"},
        },
    )
    fake_client = MagicMock()
    fake_client.post.return_value = post_resp
    fake_client.get.return_value = poll_done

    http, result, _ = mod._ask_turn(
        fake_client,
        "http://localhost:8000",
        {"token": "tok-1", "used": 0},
        [],
        "Tell me more",
    )
    assert http == 200
    assert result["response"] == "Quiet awareness."


def test_youtube_gap_manifest_has_no_qdrant_write_flag() -> None:
    manifest = json.loads(
        (REPO_ROOT / "docs" / "corpus" / "youtube_gap_candidates_2026-12-09.json").read_text()
    )
    assert manifest["qdrant_write_executed"] is False
    assert manifest["status"] == "staged_for_owner_approval"
    assert manifest["channel_id"] == "UCdvKxJ69nbOGNYPatfaMtpQ"


@pytest.mark.asyncio
async def test_bridge_translates_non_latin_prior_turn_before_prepending(monkeypatch) -> None:
    monkeypatch.setattr(settings, "first_person_chat_bridge_enabled", True)
    monkeypatch.setattr(settings, "first_person_route_enabled", True)
    monkeypatch.setattr(settings, "first_person_mode", "retrieval_only")
    monkeypatch.setattr(settings, "first_person_query_translation_enabled", True)
    monkeypatch.setattr(settings, "first_person_meta_followup_enabled", False)

    translated_queries: list[str] = []

    async def fake_translate(_container, **kwargs):
        translated_queries.append(kwargs["query"])
        if kwargs["query"] == "अशांत मन को कैसे शांत करें?":
            return "How do I calm a restless mind?"
        if kwargs["query"] == "इसके बारे में और बताइए":
            return "Tell me more about that"
        return kwargs["retrieval_query"]

    monkeypatch.setattr(
        "services.translation.query_translation.translate_retrieval_query",
        fake_translate,
    )

    pipeline = MagicMock()
    pipeline.execute = MagicMock(
        return_value=SimpleNamespace(
            answer_text="",
            citations=[],
            status="abstained",
            is_direct_answer=False,
            latency_ms=1.0,
            cached=False,
            error=None,
        )
    )
    monkeypatch.setattr(bridge_module, "_fp_pipeline", lambda _c: pipeline)

    container = MagicMock()
    container.embedding = AsyncMock()
    container.embedding.encode_single_full_async.return_value = {
        "dense": [0.0] * int(settings.embedding_dimension),
        "sparse": {},
    }
    container.serene_mind = None
    container.translation = None

    ctx = PipelineContext(
        container=container,
        coordinator=MagicMock(),
        request=MagicMock(),
        user_msg="इसके बारे में और बताइए",
        preferred_lang="hi",
        is_indic=True,
        trace_id="trace-hi-followup",
        start_time=0.0,
        state={"user_msg_en": "इसके बारे में और बताइए"},
        chat_body_messages=[
            {"role": "user", "content": "अशांत मन को कैसे शांत करें?"},
            {"role": "assistant", "content": "..."},
        ],
    )
    await FirstPersonBridgeStage().run(ctx)
    rq = pipeline.execute.call_args.kwargs["retrieval_query"]
    assert rq == "How do I calm a restless mind? — Tell me more about that"
    assert translated_queries == ["इसके बारे में और बताइए", "अशांत मन को कैसे शांत करें?"]

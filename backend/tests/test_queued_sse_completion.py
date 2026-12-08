from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.api.chat import chat_stream_poll
from app.config import settings
from app.orchestrator import _coerce_citations, queue_worker_factory
from services.tenant_context import TenantContext, get_tenant_id_from_user


class _ScriptedRedis:
    """Returns one batch of entries per xread call, then nothing."""

    def __init__(self, batches, *, prior=()) -> None:
        self.batches = list(batches)
        self.prior = list(prior)
        self.xread_calls = 0
        self.closed = False

    async def xread(self, *_args, **_kwargs):
        self.xread_calls += 1
        if self.batches:
            return [("job:stream:job-1:events", self.batches.pop(0))]
        return []

    async def hgetall(self, *_args, **_kwargs):
        return {}

    async def xrevrange(self, *_args, **_kwargs):
        return self.prior

    async def close(self) -> None:
        self.closed = True


def _entry(entry_id: str, event: str, data: str):
    return (entry_id, {"data": json.dumps({"event": event, "data": data})})


async def _run(redis, cursor="0"):
    container = SimpleNamespace(
        job_queue=SimpleNamespace(
            get_job=AsyncMock(
                return_value={"user_id": "user-1", "tenant_id": get_tenant_id_from_user(None)}
            )
        )
    )
    request = SimpleNamespace(headers={"last-event-id": cursor, "X-Session-Id": ""})
    with patch("redis.asyncio.from_url", return_value=redis):
        response = await chat_stream_poll(
            "job-1",
            request,
            container=container,
            user={"id": "user-1", "is_anonymous": False},
        )
        return [chunk async for chunk in response.body_iterator]


@pytest.mark.asyncio
async def test_queued_sse_delivers_final_text_after_done_and_stops():
    """T1-18: the worker publishes done (metadata) and then final (answer text).
    Stopping at done dropped the text and the browser re-sent the turn."""
    redis = _ScriptedRedis(
        [
            [_entry("1-0", "done", json.dumps({"intent": "QUERY"}))],
            [_entry("2-0", "final", json.dumps("the clip text"))],
        ]
    )
    events = await _run(redis)
    assert [("event: done" in e, "event: final" in e) for e in events] == [
        (True, False),
        (False, True),
    ]
    assert "the clip text" in events[1]
    assert redis.xread_calls == 2
    assert redis.closed is True


@pytest.mark.asyncio
async def test_queued_sse_does_not_hang_when_final_never_arrives(monkeypatch):
    import app.api.chat as chat_mod

    monkeypatch.setattr(chat_mod, "_FINAL_AFTER_DONE_GRACE_S", 0.0)
    redis = _ScriptedRedis([[_entry("1-0", "done", json.dumps({"intent": "QUERY"}))]])
    events = await _run(redis)
    assert len(events) == 1 and "event: done" in events[0]
    assert redis.xread_calls <= 2
    assert redis.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("resuming", [False, True])
@pytest.mark.parametrize("withdrawn", [False, True])
async def test_governed_queue_stream_checks_source_before_text(monkeypatch, resuming, withdrawn):
    monkeypatch.setattr(settings, "canonical_chat_local_enabled", True)
    citation = {
        "url": "https://example.org/teaching",
        "evidence_id": "passage-1",
        "source_version": "1",
        "content_hash": "test-sha",
        "speaker_verified": False,
    }
    records = (
        {}
        if withdrawn
        else {
            "passage-1": SimpleNamespace(
                rights_status="licensed",
                source_version="1",
                source_url=citation["url"],
                content_hash="test-sha",
                speaker_verified=False,
                teacher_id=None,
                provenance={},
            )
        }
    )
    lookup = AsyncMock(return_value=records)
    monkeypatch.setattr("services.chat_evidence.resolve_active_candidates", lookup)
    done = _entry("2-0", "done", json.dumps({"citations": _coerce_citations([citation])}))
    final = _entry("3-0", "final", json.dumps("stored answer"))
    token = _entry("1-0", "token", "stored token")
    redis = _ScriptedRedis([[final]] if resuming else [[token, done, final]], prior=[done])

    events = "".join(await _run(redis, cursor="2-0" if resuming else "0"))

    assert "stored token" not in events
    assert ("stored answer" in events) is not withdrawn
    assert ("event: error" in events) is withdrawn
    assert lookup.await_args.args == (["passage-1"],)


def test_queued_citations_preserve_distinct_passages_on_one_page():
    url = "https://example.org/teaching"
    citations = _coerce_citations(
        [{"url": url, "evidence_id": eid, "source_version": "1"} for eid in ("one", "two")]
    )
    assert [citation["evidence_id"] for citation in citations] == ["one", "two"]
    assert [citation["source_version"] for citation in citations] == ["1", "1"]


@pytest.mark.asyncio
async def test_queued_worker_restores_scope_after_concurrent_jobs(monkeypatch):
    async def execute(_request_data, _is_stream, _job_id, _user):
        await asyncio.sleep(0)
        return {"tenant": TenantContext.get(), "user": TenantContext.get_user_id()}

    monkeypatch.setattr("app.orchestrator._execute_queued_chat_job", execute)
    with TenantContext.scope("worker"):
        results = await asyncio.gather(
            queue_worker_factory({"user": {"tenant_id": "first", "id": "a"}}, True, "job-a"),
            queue_worker_factory({"user": {"tenant_id": "second", "id": "b"}}, False, "job-b"),
        )
        assert results == [{"tenant": "first", "user": "a"}, {"tenant": "second", "user": "b"}]
        assert TenantContext.get() == "worker"

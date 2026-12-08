"""Queued chat carries only trace context to its execution span."""

import asyncio

import pytest
from opentelemetry import baggage, trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.services.job_queue import JobQueueService, _InMemoryRedisFallback, _queue_execution_span


@pytest.mark.asyncio
async def test_queue_trace_parent_and_context_isolation(monkeypatch):
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("queue-test")
    monkeypatch.setattr(trace, "get_tracer", lambda *args, **kwargs: tracer)
    queue = JobQueueService("redis://unused")
    queue._redis = _InMemoryRedisFallback()
    monkeypatch.setattr(queue, "_record_job_cost", lambda *args: None)
    observed = []

    async def worker(request, is_stream, job_id):
        observed.append(
            (trace.get_current_span().get_span_context(), baggage.get_baggage("secret"))
        )
        return {"ok": True}

    with tracer.start_as_current_span("request") as parent:
        from opentelemetry import context

        token = context.attach(baggage.set_baggage("secret", "private question"))
        try:
            job_id, _ = await queue.enqueue({"message": "private question"}, "user")
        finally:
            context.detach(token)
        parent_id = parent.get_span_context()
    metadata = await queue._redis.hgetall(f"job:{job_id}:meta")
    assert "private question" not in metadata.get("traceparent", "")
    assert "tracestate" not in metadata
    await queue._process_job(job_id, worker, 0)
    child = next(
        span for span in exporter.get_finished_spans() if span.name == "chat.queue.execute"
    )
    assert child.parent.span_id == parent_id.span_id
    assert child.context.trace_id == parent_id.trace_id
    assert observed[0][0].span_id == child.context.span_id
    assert observed[0][1] is None
    assert "private question" not in str(child.attributes)
    assert not trace.get_current_span().get_span_context().is_valid
    provider.shutdown()


def test_queue_span_error_does_not_export_exception_text(monkeypatch):
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("queue-test")
    monkeypatch.setattr(trace, "get_tracer", lambda *args, **kwargs: tracer)
    with pytest.raises(ValueError, match="private question"):
        with _queue_execution_span("invalid"):
            raise ValueError("private question")
    span = exporter.get_finished_spans()[0]
    assert span.parent is None
    assert span.status.status_code == trace.StatusCode.ERROR
    assert not span.events
    assert "private question" not in str(span.status)
    provider.shutdown()


@pytest.mark.asyncio
async def test_concurrent_queued_stream_and_nonstream_keep_separate_parents(monkeypatch):
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("queue-test")
    monkeypatch.setattr(trace, "get_tracer", lambda *args, **kwargs: tracer)
    queue = JobQueueService("redis://unused")
    queue._redis = _InMemoryRedisFallback()
    monkeypatch.setattr(queue, "_record_job_cost", lambda *args: None)
    jobs = []
    for is_stream in (False, True):
        with tracer.start_as_current_span("request") as parent:
            parent_context = parent.get_span_context()
            job_id, _ = await queue.enqueue({"stream": is_stream}, "user", is_stream)
            jobs.append((job_id, parent_context, is_stream))

    seen = {}

    async def worker(request, is_stream, job_id):
        await asyncio.sleep(0)
        seen[job_id] = (trace.get_current_span().get_span_context(), is_stream)
        return {"ok": True}

    await asyncio.gather(
        *(queue._process_job(job_id, worker, i) for i, (job_id, _, _) in enumerate(jobs))
    )
    spans = {span.context.span_id: span for span in exporter.get_finished_spans()}
    for job_id, parent, is_stream in jobs:
        current, observed_stream = seen[job_id]
        assert observed_stream is is_stream
        assert current.trace_id == parent.trace_id
        assert spans[current.span_id].parent.span_id == parent.span_id
    provider.shutdown()

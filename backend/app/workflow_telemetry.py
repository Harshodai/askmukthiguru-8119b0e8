"""Spans, counters and request/job correlation for background workflows (26.9.3, 26.3.9).

Why this exists: the API, the Celery worker, the evidence outbox and the media renderer
each ran with no shared trace and no counters, so a slow or stuck delivery could not be
tied back to the request that enqueued it. This module gives them one small surface:

* ``record_event`` / ``workflow_span``: bounded-cardinality counter + span per workflow step.
* Celery signal handlers that carry W3C trace context and a correlation id from the
  enqueueing process (API or beat) into the worker, and put both on worker log lines.

Privacy rules, enforced here so call sites cannot forget them:
* Labels come from closed allowlists (a typo raises, it never mints a new series).
* Span attributes are scalars only; strings must look like ids or reason codes
  (``app.turn_trace._clean``). Exception MESSAGES are never put on a span, only the type,
  because messages can echo user text.
* Nothing here reads or stores user text.

Worker counters: the worker is not scraped (only the backend is), so ``record_event`` also
mirrors each count into a Redis hash that ``app/ops_gauges.py`` re-exports, using the same
best-effort pattern as ``tasks/celery_metrics.py``. A Redis outage never fails a task.
"""

from __future__ import annotations

import contextlib
import logging
import time
import uuid
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

import redis
from celery.signals import before_task_publish, task_postrun, task_prerun
from opentelemetry import context as otel_context
from opentelemetry import propagate, trace
from prometheus_client import Counter, Histogram

from app.turn_trace import _DROP, _clean

logger = logging.getLogger(__name__)

# Closed vocabularies: label cardinality is bounded by construction.
WORKFLOWS = frozenset(
    {
        "evidence_outbox.qdrant",
        "evidence_outbox.memgraph",
        "evidence_outbox.okf",
        "editorial_render",
        "celery_task",
    }
)
EVENTS = frozenset(
    {
        # outbox lifecycle: claim -> lease -> project -> ack, plus the failure edges
        "claimed",
        "projected",
        "acked",
        "retried",  # handler failed; the row is failed/retried, never acked
        "fence_rejected",  # projected but the lease/fence refused the ack
        "claim_error",  # the claim call itself failed
        "idle",
        # a whole drain pass ended with this target's projection failed (task then raises, so
        # Celery failure metrics see it; per-delivery "retried" alone is invisible to them)
        "projection_failed",
        # editorial render outcomes (values returned by run_one_render)
        "completed",
        "invalidated",
        "retry_or_failed",
        "disabled",
        "error",
        # a preview/download refused by the live authorization re-check (never by a store fault)
        "denied",
    }
)
_OUTCOMES = frozenset({"success", "failure", "retry", "ok", "error", "other"})

WORKFLOW_EVENTS = Counter(
    "guru_workflow_events_total",
    "Background workflow lifecycle events (outbox, media render) by workflow and event",
    ["workflow", "event"],
)
WORKFLOW_DURATION = Histogram(
    "guru_workflow_duration_seconds",
    "Background workflow step duration by workflow and outcome",
    ["workflow", "outcome"],
    buckets=[0.05, 0.25, 1, 5, 15, 60, 240],
)

# Redis mirror read by app/ops_gauges.py (worker facts, exported by the backend).
EVENT_HASH = "mukthi:celery:workflow_events"

correlation_id_var: ContextVar[str | None] = ContextVar("workflow_correlation_id", default=None)
_TRACER_NAME = "mukthiguru.workflow"


def record_event(workflow: str, event: str) -> None:
    """Count one workflow event. Unknown label values raise: they would mint new series."""
    if workflow not in WORKFLOWS or event not in EVENTS:
        raise ValueError(f"unknown workflow event: {workflow!r}/{event!r}")
    WORKFLOW_EVENTS.labels(workflow=workflow, event=event).inc()
    try:
        # Lazy import: celery_config imports this module, so a top-level import would cycle.
        from tasks.celery_metrics import _get_client

        _get_client().hincrby(EVENT_HASH, f"{workflow}|{event}", 1)
    # Redis outage or the lazy-import cycle; metrics must never fail the task.
    except (ImportError, OSError, redis.RedisError) as exc:
        logger.debug("workflow event not mirrored to redis: %s", type(exc).__name__)


@contextlib.contextmanager
def workflow_span(name: str, *, workflow: str | None = None, **attrs: Any) -> Iterator[trace.Span]:
    """Span around one workflow step; also observes its duration when ``workflow`` is given.

    Re-raises the body's exception unchanged after marking the span ERROR with the
    exception TYPE only.
    """
    tracer = trace.get_tracer(_TRACER_NAME)
    started = time.perf_counter()
    outcome = "ok"
    # record_exception/set_status_on_exception off: OTel would attach str(exc), which can
    # carry user text. We set status and error.type ourselves below.
    with tracer.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False
    ) as span:
        for key, value in attrs.items():
            cleaned = _clean(value)
            if cleaned is not _DROP and cleaned is not None:
                span.set_attribute(f"workflow.{key}", cleaned)
        cid = correlation_id_var.get()
        if cid:
            span.set_attribute("workflow.correlation_id", cid)
        try:
            yield span
        except BaseException as exc:
            outcome = "error"
            span.set_status(trace.StatusCode.ERROR)
            span.set_attribute("error.type", type(exc).__name__)
            raise
        finally:
            if workflow is not None:
                if workflow not in WORKFLOWS:
                    raise ValueError(f"unknown workflow: {workflow!r}")
                WORKFLOW_DURATION.labels(workflow=workflow, outcome=outcome).observe(
                    time.perf_counter() - started
                )


def log_context() -> str:
    """``correlation_id=... trace_id=...`` suffix so worker log lines join to the request."""
    ctx = trace.get_current_span().get_span_context()
    trace_id = f"{ctx.trace_id:032x}" if ctx.is_valid else "-"
    return f"correlation_id={correlation_id_var.get() or '-'} trace_id={trace_id}"


# ---- Celery propagation: API/beat enqueue -> worker run ----------------------------------

_active: dict[str, tuple[Any, Any, float, Any]] = {}


@before_task_publish.connect(weak=False)
def _inject_context(headers: dict | None = None, **_kw: Any) -> None:
    """Carry trace context and a correlation id in the message headers.

    Without a valid current span (tracing off, beat) the correlation id is still carried,
    so worker logs stay joinable even when no trace exists.
    """
    if headers is None:
        return
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    headers.update({k: v for k, v in carrier.items() if k in ("traceparent", "tracestate")})
    ctx = trace.get_current_span().get_span_context()
    # Namespaced: Celery's own AMQP ``correlation_id`` is the task id and the worker
    # overwrites request.correlation_id with it (worker/request.py), so a bare key is lost.
    headers["mg_correlation_id"] = correlation_id_var.get() or (
        f"{ctx.trace_id:032x}" if ctx.is_valid else uuid.uuid4().hex
    )


@task_prerun.connect(weak=False)
def _start_task_span(task_id: str | None = None, task: Any = None, **_kw: Any) -> None:
    """Open a consumer span parented on the enqueuer's trace and bind the correlation id."""
    request = getattr(task, "request", None)
    carrier = {
        key: value
        for key in ("traceparent", "tracestate")
        if isinstance(value := getattr(request, key, None), str)
    }
    parent = propagate.extract(carrier)
    # Same namespaced key as _inject_context; see the collision note there.
    cid = getattr(request, "mg_correlation_id", None)
    cid = cid if isinstance(cid, str) and cid else (task_id or uuid.uuid4().hex)
    name = str(getattr(task, "name", None) or "unknown")
    span = trace.get_tracer(_TRACER_NAME).start_span(
        f"celery.run {name}", context=parent, kind=trace.SpanKind.CONSUMER
    )
    span.set_attribute("celery.task_name", name)
    span.set_attribute("workflow.correlation_id", cid)
    token = otel_context.attach(trace.set_span_in_context(span, parent))
    cid_token = correlation_id_var.set(cid)
    _active[task_id or cid] = (span, token, time.perf_counter(), cid_token)
    logger.info("celery task start task=%s task_id=%s %s", name, task_id, log_context())


@task_postrun.connect(weak=False)
def _end_task_span(
    task_id: str | None = None, task: Any = None, state: str | None = None, **_kw: Any
) -> None:
    """Close the consumer span and record its duration, whatever the task outcome."""
    entry = _active.pop(task_id or "", None)
    if entry is None:
        return
    span, token, started, cid_token = entry
    outcome = {"SUCCESS": "success", "FAILURE": "failure", "RETRY": "retry"}.get(
        state or "", "other"
    )
    if outcome == "failure":
        span.set_status(trace.StatusCode.ERROR)
    logger.info(
        "celery task end task=%s task_id=%s state=%s %s",
        getattr(task, "name", "unknown"),
        task_id,
        outcome,
        log_context(),
    )
    span.end()
    otel_context.detach(token)
    correlation_id_var.reset(cid_token)
    WORKFLOW_DURATION.labels(workflow="celery_task", outcome=outcome).observe(
        time.perf_counter() - started
    )

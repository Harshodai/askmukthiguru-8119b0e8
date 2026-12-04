"""Disposable Celery worker task for the OTLP propagation integration check."""

from __future__ import annotations

from celery_config import celery_app


@celery_app.task(name="tests.integration.celery_otel_fixture_worker.emit_trace")
def emit_trace() -> dict[str, str]:
    # Import at task execution so the same worker telemetry module used in
    # production owns the child span and signal-managed Celery parent span.
    from opentelemetry import trace

    from app.workflow_telemetry import workflow_span

    with workflow_span("celery.otel.fixture", workflow="celery_task"):
        span = trace.get_current_span()
        span.set_attribute("user_id", "synthetic-identity-must-be-removed")
        span.set_attribute("status", "synthetic-status-must-be-preserved")
        context = span.get_span_context()
        return {"trace_id": f"{context.trace_id:032x}", "span_id": f"{context.span_id:016x}"}


def main() -> None:
    # celery_config connects init_worker_observability to worker_process_init.
    # Solo pool runs that signal in this disposable worker process.
    celery_app.worker_main(
        [
            "worker",
            "--loglevel=INFO",
            "--pool=solo",
            "--concurrency=1",
            "--queues=celery",
            "--hostname=otel-fixture@%h",
        ]
    )


if __name__ == "__main__":
    main()

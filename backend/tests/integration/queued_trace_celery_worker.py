"""Disposable worker for trace isolation and failure propagation checks."""

from celery_config import celery_app


@celery_app.task(name="tests.integration.queued_trace_celery_worker.probe")
def probe(fail: bool):
    from opentelemetry import baggage, trace

    from app.workflow_telemetry import workflow_span

    with workflow_span("queue.trace.fixture", workflow="celery_task"):
        if fail:
            raise ValueError("synthetic-private-error-4a02")
        return {
            "trace_id": f"{trace.get_current_span().get_span_context().trace_id:032x}",
            "baggage": baggage.get_baggage("private"),
        }


if __name__ == "__main__":
    celery_app.worker_main(
        ["worker", "--loglevel=WARNING", "--pool=solo", "--concurrency=1", "--queues=celery"]
    )

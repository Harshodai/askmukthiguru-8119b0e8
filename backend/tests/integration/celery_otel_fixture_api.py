"""Disposable HTTP enqueue fixture using the application's real telemetry middleware."""

from __future__ import annotations

import os

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from opentelemetry import trace

from app.observability import init_observability
from celery_config import celery_app

TASK = "tests.integration.celery_otel_fixture_worker.emit_trace"
app = FastAPI()


@app.get("/fixture/ready")
async def readiness() -> dict[str, str]:
    return {"status": "ready"}


@app.post("/api/chat")
async def enqueue_fixture_task(request: Request) -> JSONResponse:
    # Consume a synthetic private-data sentinel as request content, but do not
    # pass it to Celery, logs, response fields, span attributes, or persistence.
    await request.body()
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return JSONResponse({"error": "request span unavailable"}, status_code=503)

    result = celery_app.send_task(TASK, queue="celery")
    task_result = result.get(timeout=25, propagate=True)
    return JSONResponse(
        {
            "trace_id": f"{context.trace_id:032x}",
            "server_span_id": f"{context.span_id:016x}",
            "task_trace_id": task_result["trace_id"],
        }
    )


def main() -> None:
    if os.environ.get("OTEL_ENABLED") != "true":
        raise RuntimeError("fixture requires OTEL_ENABLED=true")
    if not init_observability(app):
        raise RuntimeError("application telemetry middleware failed to initialize")
    uvicorn.run(app, host="0.0.0.0", port=8081, log_level="warning")


if __name__ == "__main__":
    main()

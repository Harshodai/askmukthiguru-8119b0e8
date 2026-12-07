"""Disposable producer using the application's HTTP and Celery instrumentation."""

import uvicorn
from fastapi import FastAPI
from opentelemetry import trace

from app.observability import init_observability
from celery_config import celery_app

app = FastAPI()
TASK = "tests.integration.queued_trace_celery_worker.probe"


@app.get("/fixture/ready")
def ready():
    return {"ready": True}


@app.post("/api/chat")
def submit(fail: bool = False):
    ctx = trace.get_current_span().get_span_context()
    result = celery_app.send_task(TASK, args=[fail], queue="celery")
    value = result.get(timeout=25, propagate=False)
    return {
        "trace_id": f"{ctx.trace_id:032x}",
        "server_span_id": f"{ctx.span_id:016x}",
        "state": result.state,
        "result": value if result.successful() else None,
    }


if __name__ == "__main__":
    if not init_observability(app):
        raise RuntimeError("tracing did not initialize")
    uvicorn.run(app, host="0.0.0.0", port=8081, log_level="warning")

"""Synthetic HTTP producer and actual JobQueueService on disposable Redis."""

import asyncio
import os

import uvicorn
from fastapi import FastAPI
from opentelemetry import baggage, trace

from app.observability import init_observability
from app.services.job_queue import JobQueueService

app = FastAPI()
queue = JobQueueService(os.environ["REDIS_URL"], max_concurrency=3)
observed = {}


async def worker(request, is_stream, job_id):
    await asyncio.sleep(0.1)
    if request["fail"]:
        raise ValueError("synthetic-queue-private-error-710c")
    result = {
        "trace_id": f"{trace.get_current_span().get_span_context().trace_id:032x}",
        "baggage": baggage.get_baggage("private"),
        "stream": is_stream,
    }
    observed[job_id] = result
    return result


@app.on_event("startup")
async def start():
    await queue.start(worker)


@app.on_event("shutdown")
async def stop():
    await queue.stop()


@app.get("/fixture/ready")
async def ready():
    return {"ready": True}


@app.post("/api/chat")
async def submit(fail: bool = False, stream: bool = False):
    job_id, _ = await queue.enqueue({"fail": fail}, "synthetic-user", is_stream=stream)
    return {"job_id": job_id}


@app.get("/fixture/jobs/{job_id}")
async def job_status(job_id: str):
    job = await queue.get_job(job_id)
    return {"status": job["status"], "result": job["result"], "observed": observed.get(job_id)}


if __name__ == "__main__":
    if not init_observability(app):
        raise RuntimeError("tracing did not initialize")
    uvicorn.run(app, host="0.0.0.0", port=8081, log_level="warning")

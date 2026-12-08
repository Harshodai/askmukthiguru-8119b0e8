"""Disposable seeker fixture with the real Redis chat worker enabled."""

import os

from app import dependencies
from app.orchestrator import queue_worker_factory
from app.services.job_queue import JobQueueService
from tests.integration.observability_load_app import app


@app.on_event("startup")
async def start_queue():
    queue = JobQueueService(os.environ["REDIS_URL"])
    dependencies._container.job_queue = queue
    await queue.start(queue_worker_factory)


@app.on_event("shutdown")
async def stop_queue():
    await dependencies._container.job_queue.stop()

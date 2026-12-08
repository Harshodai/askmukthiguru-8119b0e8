"""Concurrent black-box trace checks against real Redis and Jaeger."""

import concurrent.futures
import json
import time
import uuid

import requests

API = "http://celery-otel-api:8081"
JAEGER = "http://jaeger-test:16686"


def run(case):
    fail, stream = case
    trace_id, parent = uuid.uuid4().hex, uuid.uuid4().hex[:16]
    response = requests.post(
        f"{API}/api/chat",
        params={"fail": str(fail).lower(), "stream": str(stream).lower()},
        headers={
            "traceparent": f"00-{trace_id}-{parent}-01",
            "baggage": "private=synthetic-queue-baggage-71a9",
        },
        timeout=20,
    )
    response.raise_for_status()
    job_id = response.json()["job_id"]
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        job = requests.get(f"{API}/fixture/jobs/{job_id}", timeout=5).json()
        if job["status"] in {"completed", "failed"}:
            break
        time.sleep(0.1)
    assert job["status"] == ("failed" if fail else "completed")
    if not fail:
        expected = {"trace_id": trace_id, "baggage": None, "stream": stream}
        assert job["observed"] == expected
        if not stream:
            assert job["result"] == expected
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        response = requests.get(f"{JAEGER}/api/traces/{trace_id}", timeout=5)
        if response.status_code == 200:
            payload = response.json()
            spans = [span for item in payload["data"] for span in item["spans"]]
            names = {span["operationName"]: span for span in spans}
            if {"POST /api/chat", "chat.queue.execute"} <= names.keys():
                break
        time.sleep(0.25)
    else:
        raise AssertionError("missing queue span")
    server, worker = names["POST /api/chat"], names["chat.queue.execute"]
    assert any(ref.get("spanID") == parent for ref in server["references"])
    assert any(ref.get("spanID") == server["spanID"] for ref in worker["references"])
    assert {span["traceID"] for span in spans} == {trace_id}
    dump = json.dumps(payload)
    assert "synthetic-queue-baggage-71a9" not in dump
    assert "synthetic-queue-private-error-710c" not in dump
    if fail:
        assert any(t["key"] == "error" and t["value"] is True for t in worker["tags"])
    return {"status": job["status"], "stream": stream, "span_count": len(spans)}


if __name__ == "__main__":
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        outcomes = list(executor.map(run, [(False, False), (False, True), (True, False)]))
    print(json.dumps({"concurrent_cases": outcomes, "privacy_leaks": 0}, indent=2))

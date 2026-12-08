"""Black-box Redis/Celery/Jaeger test; synthetic inputs only."""

import json
import time
import uuid

import requests

API = "http://celery-otel-api:8081/api/chat"
JAEGER = "http://jaeger-test:16686"
TASK = "celery.run tests.integration.queued_trace_celery_worker.probe"


def run(fail):
    trace_id, parent = uuid.uuid4().hex, uuid.uuid4().hex[:16]
    response = requests.post(
        API,
        params={"fail": str(fail).lower()},
        headers={
            "traceparent": f"00-{trace_id}-{parent}-01",
            "baggage": "private=synthetic-private-baggage-8877",
        },
        timeout=40,
    )
    response.raise_for_status()
    data = response.json()
    assert data["trace_id"] == trace_id
    assert data["state"] == ("FAILURE" if fail else "SUCCESS")
    if not fail:
        assert data["result"] == {"trace_id": trace_id, "baggage": None}
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        result = requests.get(f"{JAEGER}/api/traces/{trace_id}", timeout=5)
        if result.status_code == 200:
            payload = result.json()
            spans = [span for item in payload["data"] for span in item["spans"]]
            by_name = {span["operationName"]: span for span in spans}
            if {"POST /api/chat", TASK, "queue.trace.fixture"} <= by_name.keys():
                break
        time.sleep(0.25)
    else:
        raise AssertionError("expected spans did not reach collector")
    server, worker, step = by_name["POST /api/chat"], by_name[TASK], by_name["queue.trace.fixture"]
    assert any(ref.get("spanID") == parent for ref in server["references"])
    assert any(ref.get("spanID") == server["spanID"] for ref in worker["references"])
    assert any(ref.get("spanID") == worker["spanID"] for ref in step["references"])
    assert {span["traceID"] for span in spans} == {trace_id}
    dump = json.dumps(payload)
    assert "synthetic-private-baggage-8877" not in dump
    assert "synthetic-private-error-4a02" not in dump
    tags = {tag["key"]: tag["value"] for tag in step["tags"]}
    if fail:
        assert tags.get("error") is True
        assert tags.get("error.type") == "ValueError"
    return {"state": data["state"], "span_count": len(spans), "privacy_leaks": 0}


if __name__ == "__main__":
    print(
        json.dumps({"success": run(False), "failure": run(True), "recovery": run(False)}, indent=2)
    )

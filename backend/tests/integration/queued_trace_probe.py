"""Verify real queued chat and trace parentage in an isolated collector."""

import json
import time
import uuid

import httpx

from services.auth_service import issue_anon_session_token
from tests.integration.observability_trace_probe import API, JAEGER, fetch_trace


def main():
    trace_id = uuid.uuid4().hex
    caller_id = uuid.uuid4().hex[:16]
    marker = "private-queue-trace-marker-29b1"
    question = f"How do I notice the space between two breaths in daily meditation? {marker}"
    token = issue_anon_session_token()["token"]
    response = httpx.post(
        f"{API}/api/chat",
        json={"messages": [], "user_message": question, "session_id": token, "language": "en"},
        headers={"traceparent": f"00-{trace_id}-{caller_id}-01"},
        timeout=60,
    )
    assert response.status_code == 202, (
        f"chat returned {response.status_code}: {response.text[:300]}"
    )
    job_id = response.json()["job_id"]
    deadline = time.monotonic() + 60
    job = {}
    while time.monotonic() < deadline:
        response = httpx.get(
            f"{API}/api/jobs/{job_id}", headers={"X-Session-Id": token}, timeout=10
        )
        assert response.status_code == 200, f"poll returned {response.status_code}"
        job = response.json()
        if job["status"] in {"completed", "failed", "cancelled"}:
            break
        time.sleep(0.2)
    assert job.get("status") == "completed", f"job status: {job.get('status')}"
    result = job["result"]
    assert result.get("citations"), "queued response did not serve fixture evidence"
    spans = fetch_trace(trace_id, {"POST /api/chat", "chat.queue.execute", "first_person"})
    by_name = {span["operationName"]: span for span in spans}
    assert {"POST /api/chat", "chat.queue.execute", "first_person"} <= by_name.keys()
    server, worker = by_name["POST /api/chat"], by_name["chat.queue.execute"]
    assert any(ref.get("spanID") == caller_id for ref in server.get("references", []))
    assert any(ref.get("spanID") == server["spanID"] for ref in worker.get("references", []))
    assert {span["traceID"] for span in spans} == {trace_id}
    dump = httpx.get(f"{JAEGER}/api/traces/{trace_id}", timeout=10).text
    forbidden = [marker, question, token, token.split(".")[0]]
    forbidden += [c["text_snippet"][:40] for c in result["citations"] if c.get("text_snippet")]
    assert not any(secret and secret in dump for secret in forbidden), "private data in trace"
    print(
        json.dumps(
            {
                "chat_status": 202,
                "job_status": job["status"],
                "citations": len(result["citations"]),
                "span_count": len(spans),
                "span_names": sorted(by_name),
                "worker_child_of_server": True,
                "privacy_needles": len(forbidden),
                "privacy_leaks": 0,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()

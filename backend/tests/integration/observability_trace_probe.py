"""Collector-receipt probe for 26.3.9 / 26.9.3 (runs inside the disposable internal network).

Sends one real served /api/chat request (with a caller-chosen W3C traceparent) and one
first-person ingest-status request to the real API, then asks Jaeger's HTTP API for the
trace and asserts the spans and the absence of private content. Prints a JSON receipt;
any failed assertion exits non-zero. Never calls a provider (the network is internal).
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid

import httpx

from services.auth_service import issue_anon_session_token

API = os.environ["API_URL"].rstrip("/")
JAEGER = os.environ["JAEGER_URL"].rstrip("/")
SERVICE = os.environ["OTEL_SERVICE_NAME"]

EMAIL = "seeker.private+probe@example.org"
PHONE = "+91 98765 43210"
SENTINEL = "zxqv-private-seeker-phrase-7731"
QUESTION = (
    f"How do I notice the space between two breaths in daily meditation? {SENTINEL} "
    f"my email is {EMAIL} and my phone is {PHONE}"
)


def span_tags(span: dict) -> dict:
    return {t["key"]: t["value"] for t in span.get("tags", [])}


def fetch_trace(trace_id: str, want: set[str], timeout_s: float = 30.0) -> list[dict]:
    deadline = time.monotonic() + timeout_s
    spans: list[dict] = []
    while time.monotonic() < deadline:
        r = httpx.get(f"{JAEGER}/api/traces/{trace_id}", timeout=5)
        if r.status_code == 200:
            spans = [s for item in r.json().get("data", []) for s in item.get("spans", [])]
            if want <= {s["operationName"] for s in spans}:
                return spans
        time.sleep(0.5)
    return spans


def main() -> None:
    receipt: dict = {"service": SERVICE}
    trace_id = uuid.uuid4().hex
    parent_span_id = uuid.uuid4().hex[:16]
    token = issue_anon_session_token()["token"]

    # One served chat request, joined to a caller-supplied trace (proves context extraction).
    t0 = time.monotonic()
    chat = httpx.post(
        f"{API}/api/chat",
        json={"messages": [], "user_message": QUESTION, "session_id": token, "language": "en"},
        headers={"traceparent": f"00-{trace_id}-{parent_span_id}-01"},
        timeout=60,
    )
    receipt["chat_status"] = chat.status_code
    receipt["chat_wall_s"] = round(time.monotonic() - t0, 3)
    assert chat.status_code == 200, chat.text[:300]
    body = chat.json()
    assert body.get("citations"), "chat did not serve a clip (fixture corpus not retrieved)"
    receipt["chat_served_citations"] = len(body["citations"])
    clip_texts = [c["text_snippet"] for c in body["citations"] if c.get("text_snippet")]

    # One ingest-status request (route traced? default exclusion says no: record, do not assume).
    status_trace_id = uuid.uuid4().hex
    st = httpx.get(
        f"{API}/api/first-person/ingest/status/{uuid.uuid4()}",
        headers={
            "X-Session-Id": token,
            "traceparent": f"00-{status_trace_id}-{uuid.uuid4().hex[:16]}-01",
        },
        timeout=30,
    )
    receipt["ingest_status_http"] = st.status_code

    spans = fetch_trace(trace_id, {"POST /api/chat", "LangGraph", "first_person"})
    names = sorted({s["operationName"] for s in spans})
    receipt["trace_id"] = trace_id
    receipt["span_count"] = len(spans)
    receipt["span_names"] = names
    assert "POST /api/chat" in names, f"no API route span in collector: {names}"
    assert {"LangGraph", "first_person"} <= set(names), f"no pipeline spans: {names}"

    server = next(s for s in spans if s["operationName"] == "POST /api/chat")
    assert span_tags(server).get("span.kind") == "server"
    assert any(
        r.get("refType") == "CHILD_OF" and r.get("spanID") == parent_span_id
        for r in server.get("references", [])
    ), "server span is not a child of the caller's traceparent"
    assert {s["traceID"] for s in spans} == {trace_id}, "spans from a different trace mixed in"
    receipt["server_span_child_of_caller_traceparent"] = True

    # Privacy: nothing the seeker typed or was answered may appear in any exported span,
    # process tag or log field. Scan the whole serialised Jaeger payload.
    dump = httpx.get(f"{JAEGER}/api/traces/{trace_id}", timeout=10).text
    leaks = [
        label
        for label, needle in (
            ("email", EMAIL),
            ("email_local_part", EMAIL.split("@")[0]),
            ("phone", PHONE),
            ("phone_digits", "9876543210"),
            ("sentinel_phrase", SENTINEL),
            ("question_text", "space between two breaths in daily meditation?"),
            ("anon_token", token.split(".")[0]),
            *((f"clip_text_{i}", t[:40]) for i, t in enumerate(clip_texts)),
        )
        if needle in dump
    ]
    receipt["pii_scan_needles_checked"] = 7 + len(clip_texts)
    receipt["pii_leaks"] = leaks
    assert not leaks, f"private content exported in spans: {leaks}"
    blocked_keys = {"input.value", "output.value", "user_id"}
    present = sorted({k for s in spans for k in span_tags(s)} & blocked_keys)
    assert not present, f"blocked attribute keys exported: {present}"

    # Ingest-status: was any span for it ever exported?
    time.sleep(8)  # > BatchSpanProcessor schedule delay (5 s)
    r = httpx.get(f"{JAEGER}/api/traces/{status_trace_id}", timeout=5)
    receipt["ingest_status_trace_exported"] = r.status_code == 200
    r = httpx.get(
        f"{JAEGER}/api/traces",
        params={"service": SERVICE, "limit": 100, "lookback": "1h"},
        timeout=10,
    )
    ops = {s["operationName"] for item in r.json()["data"] for s in item["spans"]}
    receipt["any_ingest_status_span"] = any("ingest" in o for o in ops)
    receipt["store_span_operation_names_seen"] = sorted(
        o
        for o in ops
        if any(k in o.lower() for k in ("qdrant", "redis", "postgrest", "memgraph", "bolt"))
    )
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    try:
        main()
    except AssertionError as exc:
        print(f"PROBE FAILED: {exc}", file=sys.stderr)
        sys.exit(1)

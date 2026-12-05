"""
Client for the egress gateway (`POST /v1/fetch`), design step 2.

Contract: this module talks to the gateway and to nothing else. There is NO
fallback to a direct fetch on any failure: a gateway that is down, slow,
unconfigured or returns garbage raises ``EgressGatewayUnavailable`` and the
caller surfaces it (the existing ``WebFetchEgressUnavailable`` handlers map to
503). A silent direct fetch would defeat the whole isolation.

stdlib only on purpose: the drill client container and an ingest worker with a
minimal image can import it unchanged. No call site uses it yet (switching is a
separate, gated step).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field

__all__ = [
    "EgressBudgetExceeded",
    "EgressContentTypeRejected",
    "EgressDenied",
    "EgressGatewayError",
    "EgressGatewayUnavailable",
    "EgressUpstreamError",
    "FetchResult",
    "afetch",
    "fetch",
]


class EgressGatewayError(RuntimeError):
    """Base. ``code`` is the gateway's machine code; ``chain`` the hops walked before refusal."""

    def __init__(self, message: str, code: str = "", chain: list | None = None):
        super().__init__(message)
        self.code = code
        self.chain = chain or []


class EgressGatewayUnavailable(EgressGatewayError):
    """Gateway unconfigured/unreachable/timed out/invalid reply. Never retried via a direct path."""


class EgressDenied(EgressGatewayError):
    """Policy refused the target (IP policy, allowlist, TLS verify, redirect downgrade)."""


class EgressBudgetExceeded(EgressGatewayError):
    """Byte/time/redirect budget hit (code names which)."""


class EgressContentTypeRejected(EgressGatewayError):
    pass


class EgressUpstreamError(EgressGatewayError):
    """The gateway reached a policy-approved upstream but the fetch itself failed."""


_BY_CODE: dict[str, type[EgressGatewayError]] = {
    "denied": EgressDenied,
    "budget_exceeded": EgressBudgetExceeded,
    "timeout": EgressBudgetExceeded,
    "content_type": EgressContentTypeRejected,
    "upstream": EgressUpstreamError,
    "bad_request": EgressUpstreamError,
}


@dataclass(frozen=True)
class FetchResult:
    final_url: str
    status: int
    content: bytes
    content_type: str
    sha256: str
    chain: list = field(default_factory=list)  # per hop: url, status, ip, sni, cert_sha256


def _gateway_url(explicit: str | None) -> str:
    url = explicit or os.environ.get("EGRESS_GATEWAY_URL", "")
    if not url:
        raise EgressGatewayUnavailable("EGRESS_GATEWAY_URL is not set", "unconfigured")
    return url.rstrip("/")


def fetch(
    url: str,
    *,
    gateway_url: str | None = None,
    job_id: str | None = None,
    max_bytes: int | None = None,
    accept: list[str] | None = None,
    timeout: float = 45.0,
) -> FetchResult:
    body = {"url": url, "job_id": job_id, "max_bytes": max_bytes, "accept": accept}
    req = urllib.request.Request(
        _gateway_url(gateway_url) + "/v1/fetch",
        data=json.dumps({k: v for k, v in body.items() if v is not None}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # An env proxy would send the call somewhere other than the gateway.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:  # gateway refused: structured error body
        try:
            err = json.loads(exc.read())["error"]
        except (ValueError, KeyError, TypeError) as inner:
            raise EgressGatewayUnavailable(
                f"gateway HTTP {exc.code} with unreadable body", "bad_reply"
            ) from inner
        cls = _BY_CODE.get(err.get("code", ""), EgressUpstreamError)
        raise cls(err.get("detail", ""), err.get("code", ""), err.get("chain")) from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise EgressGatewayUnavailable(
            f"gateway unreachable: {type(exc).__name__}", "unreachable"
        ) from exc
    try:
        data = json.loads(raw)
        content = base64.b64decode(data["body_b64"], validate=True)
        result = FetchResult(
            data["final_url"],
            int(data["status"]),
            content,
            data["content_type"],
            data["sha256"],
            data["chain"],
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise EgressGatewayUnavailable(
            "gateway reply is not a valid fetch result", "bad_reply"
        ) from exc
    # A mismatch means a broken or impostor gateway, not a fetch failure.
    if hashlib.sha256(content).hexdigest() != result.sha256:
        raise EgressGatewayUnavailable("gateway body hash mismatch", "bad_reply")
    return result


async def afetch(url: str, **kwargs) -> FetchResult:
    return await asyncio.to_thread(fetch, url, **kwargs)


if __name__ == "__main__":
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Stub(BaseHTTPRequestHandler):
        def do_POST(self):
            n = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["url"]
            if n == "ok":
                b = b"hi"
                out = {
                    "final_url": "https://x/",
                    "status": 200,
                    "body_b64": base64.b64encode(b).decode(),
                    "content_type": "text/html",
                    "sha256": hashlib.sha256(b).hexdigest(),
                    "chain": [],
                }
                code = 200
            else:
                out, code = {"error": {"code": n, "detail": "d", "chain": [{"url": "u"}]}}, 403
            body = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    gw = f"http://127.0.0.1:{srv.server_port}"
    assert fetch("ok", gateway_url=gw).content == b"hi"
    for code, exc in (
        ("denied", EgressDenied),
        ("budget_exceeded", EgressBudgetExceeded),
        ("content_type", EgressContentTypeRejected),
    ):
        try:
            fetch(code, gateway_url=gw)
        except exc as e:
            assert e.code == code and e.chain
        else:
            raise AssertionError(code)
    srv.shutdown()
    srv.server_close()
    try:
        fetch("ok", gateway_url=gw, timeout=1)
    except EgressGatewayUnavailable:
        pass
    else:
        raise AssertionError("down gateway must raise, not fall back")
    print("egress_gateway_client self-check OK")

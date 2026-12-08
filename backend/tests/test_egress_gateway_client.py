"""
Fast, Docker-free tests for the egress gateway client and the gateway's own logic.
The full allow/deny drill (real sockets, internal networks) is
tests/integration/test_egress_drill_disposable.py.

Gateway fetch logic is exercised in-process against a local server with ONLY
DNS stubbed (``gateway.resolve``); the IP policy itself is covered by literals,
which never reach DNS, and by the disposable drill.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(
    0, str(ROOT / "backend" / "services")
)  # gateway imports `egress_policy` flat, as in its image
import egress_gateway_client as client  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "egress_gateway_gateway", ROOT / "infrastructure/egress-gateway/gateway.py"
)
gateway = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gateway  # dataclasses resolve annotations through sys.modules
_spec.loader.exec_module(gateway)


# ---- client ---------------------------------------------------------------------------------


class _Stub(BaseHTTPRequestHandler):
    reply: tuple[int, bytes] = (200, b"")

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        code, body = type(self).reply
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def stub():
    srv = HTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


def _ok(body: bytes, sha: str | None = None) -> bytes:
    return json.dumps(
        {
            "final_url": "https://a/",
            "status": 200,
            "body_b64": base64.b64encode(body).decode(),
            "content_type": "text/html",
            "sha256": sha or hashlib.sha256(body).hexdigest(),
            "chain": [],
        }
    ).encode()


def test_client_success(stub):
    _Stub.reply = (200, _ok(b"hello"))
    assert client.fetch("https://a/", gateway_url=stub).content == b"hello"


@pytest.mark.parametrize(
    "code,status,exc",
    [
        ("denied", 403, client.EgressDenied),
        ("budget_exceeded", 413, client.EgressBudgetExceeded),
        ("timeout", 504, client.EgressBudgetExceeded),
        ("content_type", 415, client.EgressContentTypeRejected),
        ("upstream", 502, client.EgressUpstreamError),
    ],
)
def test_client_maps_gateway_errors(stub, code, status, exc):
    _Stub.reply = (
        status,
        json.dumps({"error": {"code": code, "detail": "d", "chain": [{"url": "u"}]}}).encode(),
    )
    with pytest.raises(exc) as info:
        client.fetch("https://a/", gateway_url=stub)
    assert info.value.code == code and info.value.chain == [{"url": "u"}]


@pytest.mark.parametrize(
    "reply", [(200, b"not json"), (200, b"{}"), (500, b"<html>"), (200, _ok(b"x", sha="0" * 64))]
)
def test_client_bad_gateway_reply_is_unavailable(stub, reply):
    _Stub.reply = reply
    with pytest.raises(client.EgressGatewayUnavailable):
        client.fetch("https://a/", gateway_url=stub)


def test_client_never_falls_back(monkeypatch):
    monkeypatch.delenv("EGRESS_GATEWAY_URL", raising=False)
    with pytest.raises(client.EgressGatewayUnavailable) as unconfigured:
        client.fetch("https://example.com/")
    assert unconfigured.value.code == "unconfigured"
    with pytest.raises(client.EgressGatewayUnavailable):  # nothing listens on port 9
        client.fetch("https://example.com/", gateway_url="http://127.0.0.1:9", timeout=1)


# ---- gateway: config guards --------------------------------------------------------------------


def test_drill_profile_refused_without_confirmation_or_on_railway():
    with pytest.raises(gateway.ConfigError):
        gateway.load_config({"EGRESS_PROFILE": "drill"})
    with pytest.raises(gateway.ConfigError):
        gateway.load_config(
            {
                "EGRESS_PROFILE": "drill",
                "EGRESS_DRILL_CONFIRM": "disposable-drill",
                "RAILWAY_ENVIRONMENT": "production",
            }
        )
    assert gateway.load_config(
        {"EGRESS_PROFILE": "drill", "EGRESS_DRILL_CONFIRM": "disposable-drill"}
    ).allowlist == ("*.drill.test",)
    with pytest.raises(gateway.ConfigError):
        gateway.load_config({"EGRESS_PROFILE": "provider"})  # not built until phase 3


# ---- gateway: literal denials (no DNS, no sockets) -----------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "10.0.0.5",
        "127.0.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "64:ff9b::7f00:1",
        "2002:7f00:1::",
        "fd00:ec2::254",
        "0x7f.1",
        "2130706433",
        "0177.0.0.1",
        "127.1",
        "8.8.8.8",
    ],
)  # even a PUBLIC literal is not allowlisted
def test_literals_denied(host):
    with pytest.raises(gateway.Denied):
        asyncio.run(gateway.validate_target(host, gateway.load_config({})))


def test_hostname_not_on_allowlist_never_resolved(monkeypatch):
    async def boom(host):
        raise AssertionError("resolved a disallowed name")

    monkeypatch.setattr(gateway, "resolve", boom)
    with pytest.raises(gateway.Denied, match="host_not_allowed"):
        asyncio.run(gateway.validate_target("evil.example", gateway.load_config({})))


# ---- gateway: SNI parser ---------------------------------------------------------------------------------


def _hello(sni: str | None, ech: bool = False) -> bytes:
    ext = b""
    if sni:
        name = sni.encode()
        sn = b"\x00" + len(name).to_bytes(2, "big") + name
        lst = len(sn).to_bytes(2, "big") + sn
        ext += b"\x00\x00" + len(lst).to_bytes(2, "big") + lst
    if ech:
        ext += b"\xfe\x0d\x00\x01\x00"
    body = (
        b"\x03\x03"
        + b"\x00" * 32
        + b"\x00"
        + b"\x00\x02\x13\x01"
        + b"\x01\x00"
        + len(ext).to_bytes(2, "big")
        + ext
    )
    hs = b"\x01" + len(body).to_bytes(3, "big") + body
    return b"\x16\x03\x01" + len(hs).to_bytes(2, "big") + hs


def test_sni_parser():
    assert gateway.parse_client_hello_sni(_hello("Pub.Drill.Test")) == "pub.drill.test"
    for bad in (_hello(None), _hello("a.test", ech=True), b"\x17garbage", b""):
        with pytest.raises(gateway.Denied):
            gateway.parse_client_hello_sni(bad)


# ---- gateway: fetch mechanics against a local server, DNS stubbed ----------------------------------------------


class _Up(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path == "/redir":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/chunked":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in (b"abc", b"defg"):
                self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            return
        body = b"x" * (5000 if self.path == "/big" else 5)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def local_gateway(monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Up)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    cfg = gateway.load_config({"EGRESS_HOST_ALLOWLIST": "up.test"})

    async def fake_resolve(host):  # DNS only; the dial still goes through _dial -> 127.0.0.1
        return ["127.0.0.1"]

    monkeypatch.setattr(gateway, "resolve", fake_resolve)

    def run(path, **req):
        # Port 80 is the only http port the gateway allows, so point the dialled port at the fixture.
        real = asyncio.open_connection

        async def redirect(ip, port, **kw):
            return await real(ip, srv.server_port, **kw)

        monkeypatch.setattr(gateway.asyncio, "open_connection", redirect)
        return asyncio.run(gateway.fetch({"url": f"http://up.test{path}", **req}, cfg))

    yield run
    srv.shutdown()
    srv.server_close()


def test_fetch_follows_redirect_and_records_chain(local_gateway):
    out = local_gateway("/redir")
    assert out["final_url"] == "http://up.test/ok" and [h["status"] for h in out["chain"]] == [
        302,
        200,
    ]
    assert (
        base64.b64decode(out["body_b64"]) == b"x" * 5
        and out["sha256"] == hashlib.sha256(b"x" * 5).hexdigest()
    )


def test_fetch_chunked_and_budget(local_gateway):
    assert base64.b64decode(local_gateway("/chunked")["body_b64"]) == b"abcdefg"
    with pytest.raises(gateway.BudgetExceeded):
        local_gateway("/big", max_bytes=100)


def test_fetch_content_type_rejected(local_gateway):
    with pytest.raises(gateway.ContentTypeRejected):
        local_gateway("/ok", accept=["application/pdf"])


def test_max_concurrent_config_validation():
    assert gateway.load_config({}).max_concurrent == 64
    assert gateway.load_config({"EGRESS_GATEWAY_MAX_CONCURRENT": "12"}).max_concurrent == 12
    for bad in ("0", "-1"):
        with pytest.raises(gateway.ConfigError):
            gateway.load_config({"EGRESS_GATEWAY_MAX_CONCURRENT": bad})


def test_tunnel_lifetime_cap_default_and_override():
    assert gateway.load_config({}).tunnel_max_s == 300.0
    assert gateway.load_config({"EGRESS_TUNNEL_MAX_S": "7"}).tunnel_max_s == 7.0


def test_resolve_times_out_instead_of_hanging(monkeypatch):
    """A stalled resolver thread must not pin the request past the connect budget."""
    import time

    monkeypatch.setattr(
        gateway.policy, "resolve_pinned", lambda host: time.sleep(1.0) or ["1.1.1.1"]
    )
    monkeypatch.setattr(gateway, "_RESOLVE_TIMEOUT_S", 0.05)
    with pytest.raises(gateway.GatewayError, match="timed out"):
        asyncio.run(gateway.resolve("slow.example"))


def test_client_maps_over_capacity_to_unavailable(stub):
    _Stub.reply = (
        503,
        json.dumps({"error": {"code": "over_capacity", "detail": "busy"}}).encode(),
    )
    with pytest.raises(client.EgressGatewayUnavailable) as info:
        client.fetch("https://a/", gateway_url=stub)
    assert info.value.code == "over_capacity"


def test_client_proxy_url_formats_credentials(monkeypatch):
    monkeypatch.setenv("EGRESS_GATEWAY_URL", "http://egress-gateway:3128/")
    assert client.proxy_url() == "http://egress-gateway:3128"
    assert (
        client.proxy_url(job_id="job1", secret="sec/1") == "http://job1:sec%2F1@egress-gateway:3128"
    )
    assert client.httpx_proxy_kwargs()["trust_env"] is False


def test_global_concurrency_limit_and_healthz_exempt(monkeypatch):
    async def _run():
        cfg = gateway.load_config(
            {"EGRESS_HOST_ALLOWLIST": "up.test", "EGRESS_GATEWAY_MAX_CONCURRENT": "1"}
        )
        gate = gateway._ConcurrencyGate(cfg.max_concurrent)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_fetch(_req, _cfg):
            entered.set()
            await release.wait()
            return {
                "final_url": "https://up.test/",
                "status": 200,
                "chain": [],
                "bytes": 0,
                "sha256": hashlib.sha256(b"").hexdigest(),
                "content_type": "text/html",
                "body_b64": "",
            }

        monkeypatch.setattr(gateway, "fetch", slow_fetch)
        srv = await asyncio.start_server(
            lambda r, w: gateway.handle(r, w, cfg, gate=gate), "127.0.0.1", 0
        )
        port = srv.sockets[0].getsockname()[1]

        async def raw_req(raw: bytes) -> tuple[int, bytes]:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(raw)
            await w.drain()
            # Why bounded: a gateway regression must fail this test fast, not hang CI.
            data = await asyncio.wait_for(r.read(), 10)
            w.close()
            head, _, body = data.partition(b"\r\n\r\n")
            status = int(head.split(b" ", 2)[1])
            return status, body

        try:
            body_bytes = json.dumps({"url": "https://up.test/"}).encode()
            fetch_req = (
                b"POST /v1/fetch HTTP/1.1\r\nHost: localhost\r\n"
                + f"Content-Length: {len(body_bytes)}\r\n\r\n".encode()
                + body_bytes
            )
            in_flight = asyncio.create_task(raw_req(fetch_req))
            await asyncio.wait_for(entered.wait(), 10)

            # Saturated: second fetch and CONNECT both receive deterministic 503 immediately.
            st2, b2 = await raw_req(fetch_req)
            assert st2 == 503
            assert json.loads(b2)["error"]["code"] == "over_capacity"

            st_conn, b_conn = await raw_req(
                b"CONNECT up.test:443 HTTP/1.1\r\nHost: up.test:443\r\n\r\n"
            )
            assert st_conn == 503
            assert json.loads(b_conn)["error"]["code"] == "over_capacity"

            # /healthz is exempt from the concurrency limit and returns 200 immediately.
            st_hz, b_hz = await raw_req(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
            assert st_hz == 200
            assert json.loads(b_hz)["status"] == "ok"

            release.set()
            st1, _ = await in_flight
            assert st1 == 200
            assert gate.active == 0

            # Slot released: next request succeeds.
            st3, _ = await raw_req(fetch_req)
            assert st3 == 200
        finally:
            # Why: on Python 3.12 ``async with srv`` waits for every client connection to close
            # (Server.wait_closed); close explicitly and bound the wait instead of hanging on exit.
            srv.close()
            await asyncio.wait_for(srv.wait_closed(), 10)

    asyncio.run(_run())


def test_connect_tunnel_pops_zeroed_jobs_conns(monkeypatch):
    async def _run():
        cfg = gateway.load_config({"EGRESS_HOST_ALLOWLIST": "up.test"})
        gateway.JOBS.conns.clear()

        async def fake_validate(_host, _cfg):
            return "up.test", ["93.184.216.34"]

        monkeypatch.setattr(gateway, "validate_target", fake_validate)

        class FakeReader:
            async def readexactly(self, _n):
                raise asyncio.IncompleteReadError(b"", 5)

        class FakeWriter:
            def write(self, _d):
                pass

            async def drain(self):
                pass

            def close(self):
                pass

        with pytest.raises(asyncio.IncompleteReadError):
            await gateway.connect_tunnel(
                "up.test:443",
                {"proxy-authorization": "Basic " + base64.b64encode(b"job-x:sec").decode()},
                FakeReader(),
                FakeWriter(),
                cfg,
            )
        assert "job-x" not in gateway.JOBS.conns
        assert gateway.JOBS.conns == {}

    asyncio.run(_run())


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))

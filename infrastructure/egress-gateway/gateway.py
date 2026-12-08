"""
Egress gateway (steps 2 and 4 of docs/architecture/egress-gateway-and-media-sandbox-design-2026-12-05.md).

One asyncio process, one port, three doors:
  GET  /healthz     policy version (feeds the later attestation gate)
  POST /v1/fetch    HTTP(S) fetch, redirects followed by hand, every hop re-validated
  CONNECT host:443  tunnel for yt-dlp / Chromium, SNI must equal the CONNECT host

Why Python and not Squid/Envoy: the policy (``egress_policy``) is the product and
it is already Python; the gateway only adds "resolve once, dial the pinned IP".
The Docker ``internal: true`` network is the enforcement layer, this process is
the policy layer; neither is sufficient alone.

The IP policy is imported from ``egress_policy`` (copied next to this file in the
image), never re-implemented here.

ponytail: single process asyncio, hundreds of tunnels not thousands; the body is
returned base64 inside JSON (fine for the 5/25 MB caps), stream it if audio
(200 MB) is ever routed through /v1/fetch instead of CONNECT.
"""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import hashlib
import json
import os
import re
import ssl
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import egress_policy as policy  # flat import: the image copies backend/services/egress_policy.py here

# ---- profiles ---------------------------------------------------------------

# Proposal only (design O3 needs a human to confirm): official channel + YouTube hosts.
_UNTRUSTED_FETCH_ALLOWLIST = (
    "youtube.com",
    "*.youtube.com",
    "youtu.be",
    "*.googlevideo.com",
    "img.youtube.com",
    "ekam.org",
    "*.ekam.org",
    "theonenessmovement.org",
    "*.theonenessmovement.org",
    "ekamworldpeacefestival.com",
    "*.ekamworldpeacefestival.com",
)
_DRILL_CONFIRM = "disposable-drill"


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    profile: str
    allowlist: tuple[str, ...]
    ca_pem: str | None  # extra trust root, drill only
    max_redirects: int = 5
    connect_timeout: float = 5.0
    first_byte_timeout: float = 10.0
    total_timeout: float = 30.0
    slow_floor_bps: int = 8 * 1024
    slow_window_s: float = 15.0
    default_max_bytes: int = 5 * 1024 * 1024
    hard_max_bytes: int = 25 * 1024 * 1024  # mirrors OCR's existing cap
    max_job_connections: int = 200
    tunnel_idle_s: float = 30.0
    tunnel_max_bytes: int = 200 * 1024 * 1024
    # Wall-clock cap per CONNECT tunnel. Idle (30 s) and byte caps alone let a client
    # trickle one byte every 29 s and hold a concurrency slot indefinitely.
    tunnel_max_s: float = 300.0
    max_concurrent: int = 64


def load_config(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    profile = env.get("EGRESS_PROFILE", "untrusted_fetch")
    ca_pem = None
    if profile == "drill":
        # Why double-guarded: the drill profile trusts a throwaway CA and a test TLD.
        # It must be impossible to enable it by accident on Railway or in prod.
        if env.get("EGRESS_DRILL_CONFIRM") != _DRILL_CONFIRM or any(
            k.startswith("RAILWAY_") for k in env
        ):
            raise ConfigError("drill profile refused: not a disposable drill environment")
        # Why an env extension: production code builds hard-coded www.youtube.com URLs, so the
        # drill must let that NAME through to its in-drill fixture (resolved by the drill DNS to
        # a 45.200.200.x fixture, never the real YouTube). Still behind the drill double guard
        # above; the allowlist is the only thing widened, the IP policy is untouched.
        drill_extra = tuple(
            h.strip().lower()
            for h in env.get("EGRESS_DRILL_EXTRA_HOSTS", "").split(",")
            if h.strip()
        )
        allowlist: tuple[str, ...] = ("*.drill.test", *drill_extra)
        ca_pem = env.get("DRILL_CA_PEM") or None
    elif profile == "untrusted_fetch":
        extra = tuple(
            h.strip().lower() for h in env.get("EGRESS_HOST_ALLOWLIST", "").split(",") if h.strip()
        )
        allowlist = extra or _UNTRUSTED_FETCH_ALLOWLIST
    else:
        raise ConfigError(f"unknown profile {profile!r}")  # no 'provider' profile until phase 3
    overrides: dict[str, float | int] = {}
    for key, cast in (
        ("EGRESS_SLOW_WINDOW_S", float),
        ("EGRESS_TOTAL_TIMEOUT_S", float),
        ("EGRESS_HARD_MAX_BYTES", int),
        ("EGRESS_MAX_JOB_CONNECTIONS", int),
        ("EGRESS_GATEWAY_MAX_CONCURRENT", int),
        ("EGRESS_TUNNEL_MAX_S", float),
    ):
        if env.get(key):
            overrides[
                {
                    "EGRESS_SLOW_WINDOW_S": "slow_window_s",
                    "EGRESS_TOTAL_TIMEOUT_S": "total_timeout",
                    "EGRESS_HARD_MAX_BYTES": "hard_max_bytes",
                    "EGRESS_MAX_JOB_CONNECTIONS": "max_job_connections",
                    "EGRESS_GATEWAY_MAX_CONCURRENT": "max_concurrent",
                    "EGRESS_TUNNEL_MAX_S": "tunnel_max_s",
                }[key]
            ] = cast(env[key])
    max_concurrent = overrides.get("max_concurrent", 64)
    if not isinstance(max_concurrent, int) or max_concurrent < 1:
        raise ConfigError(f"EGRESS_GATEWAY_MAX_CONCURRENT must be >= 1, got {max_concurrent!r}")
    return Config(profile=profile, allowlist=allowlist, ca_pem=ca_pem, **overrides)  # type: ignore[arg-type]


# ---- errors (map 1:1 to HTTP status + a machine-readable code) -------------------


class GatewayError(Exception):
    status = 502
    code = "upstream"

    def __init__(self, detail: str = "", chain: list | None = None):
        super().__init__(detail)
        self.detail = detail
        self.chain = chain or []


class Denied(GatewayError):
    status, code = 403, "denied"


class BudgetExceeded(GatewayError):
    status, code = 413, "budget_exceeded"


class Timeout(GatewayError):
    status, code = 504, "timeout"


class ContentTypeRejected(GatewayError):
    status, code = 415, "content_type"


class BadRequest(GatewayError):
    status, code = 400, "bad_request"


# ---- metrics: counters keyed by profile/outcome, hostnames never URLs --------------

METRICS: dict[str, int] = {}


def _count(name: str, **labels: str) -> None:
    key = name + (
        "{" + ",".join(f'{k}="{v}"' for k, v in sorted(labels.items())) + "}" if labels else ""
    )
    METRICS[key] = METRICS.get(key, 0) + 1


def _log(**fields: object) -> None:
    print(json.dumps({"ts": round(time.time(), 3), **fields}, default=str), flush=True)


# ---- shared checks ----------------------------------------------------------------


def _host_allowed(host: str, cfg: Config) -> bool:
    return any(fnmatch.fnmatchcase(host, pat) for pat in cfg.allowlist)


_RESOLVE_TIMEOUT_S = Config.connect_timeout  # same budget as a TCP connect (5 s)


async def resolve(host: str) -> list[str]:
    """Name -> validated pinned IPs. Module attribute so unit tests can stub DNS only."""
    # Why wait_for: resolve_pinned runs getaddrinfo in a thread, which has no timeout of its
    # own; a stalled resolver would otherwise pin the request (and its concurrency slot)
    # until the outer total_timeout. The abandoned thread finishes harmlessly on its own.
    try:
        return await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(None, policy.resolve_pinned, host),
            _RESOLVE_TIMEOUT_S,
        )
    except TimeoutError as exc:
        raise GatewayError("dns resolution timed out") from exc


async def validate_target(host: str, cfg: Config) -> tuple[str, list[str]]:
    """
    Apply the full policy to one host: strict parse, IP policy, allowlist.

    Literals hit the IP policy first so a denied literal is reported as
    ip_policy (not masked by the allowlist). Hostnames hit the allowlist
    BEFORE any DNS lookup so a disallowed name never costs a resolution.
    """
    try:
        parsed = policy.parse_host(host)
    except policy.EgressPolicyError as exc:
        raise Denied(f"parse: {exc}") from exc
    if not isinstance(parsed, str):
        try:
            await resolve(str(parsed))
        except policy.EgressPolicyError as exc:
            _count("egress_denied_total", reason="ip_policy")
            raise Denied(f"ip_policy: {exc}") from exc
        raise Denied(
            "host_not_allowed: IP literals are never on an allowlist"
        )  # even a public literal
    if not _host_allowed(parsed, cfg):
        _count("egress_denied_total", reason="host_not_allowed")
        raise Denied(f"host_not_allowed: {parsed}")
    try:
        return parsed, await resolve(parsed)
    except policy.UnresolvableHost as exc:
        raise GatewayError(str(exc)) from exc
    except policy.EgressPolicyError as exc:
        _count("egress_denied_total", reason="ip_policy")
        raise Denied(f"ip_policy: {exc}") from exc


async def _dial(ips: list[str], port: int, host: str, tls: bool, cfg: Config):
    """Connect to a VALIDATED ip (never the name); TLS SNI + cert check use the name."""
    ctx = None
    if tls:
        ctx = (
            ssl.create_default_context(cadata=cfg.ca_pem)
            if cfg.ca_pem
            else ssl.create_default_context()
        )
    last: Exception | None = None
    for ip in ips:  # only validated addresses, no Happy Eyeballs
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(ip, port, ssl=ctx, server_hostname=host if tls else None),
                cfg.connect_timeout,
            )
        except ssl.SSLCertVerificationError as exc:
            raise Denied(f"tls_verify: {exc.verify_message}") from exc  # wrong-host / expired cert
        except (TimeoutError, OSError) as exc:
            last = exc
    raise GatewayError(f"connect failed: {type(last).__name__}")


# ---- /v1/fetch -----------------------------------------------------------------------


@dataclass
class _Resp:
    status: int
    headers: dict[str, str]
    body: bytes = b""


async def _read_head(reader: asyncio.StreamReader, timeout: float) -> bytes:
    try:
        raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
    except TimeoutError as exc:
        raise Timeout("first_byte") from exc
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
        raise GatewayError("malformed upstream response head") from exc
    return raw


async def _body_chunks(reader: asyncio.StreamReader, headers: dict[str, str], cfg: Config):
    """Yield body pieces; framing is Content-Length, chunked, or until EOF."""
    if "chunked" in headers.get("transfer-encoding", "").lower():
        while True:
            size_line = await asyncio.wait_for(reader.readline(), cfg.first_byte_timeout)
            try:
                size = int(size_line.split(b";")[0].strip() or b"0", 16)
            except ValueError as exc:
                raise GatewayError("bad chunk size") from exc
            if size == 0:
                return
            remaining = size
            while remaining:
                piece = await asyncio.wait_for(
                    reader.read(min(remaining, 8192)), cfg.first_byte_timeout
                )
                if not piece:
                    raise GatewayError("truncated chunk")
                remaining -= len(piece)
                yield piece
            await reader.readexactly(2)
    else:
        content_remaining = int(headers["content-length"]) if "content-length" in headers else None
        while content_remaining is None or content_remaining > 0:
            piece = await asyncio.wait_for(
                reader.read(8192 if content_remaining is None else min(content_remaining, 8192)),
                cfg.first_byte_timeout,
            )
            if not piece:
                if content_remaining:
                    raise GatewayError("truncated body")
                return
            if content_remaining is not None:
                content_remaining -= len(piece)
            yield piece


async def _read_body(reader, headers, cfg: Config, max_bytes: int) -> bytes:
    declared = headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise BudgetExceeded("max_bytes (declared)")
    out = bytearray()
    window_start, window_bytes = time.monotonic(), 0
    async for piece in _body_chunks(reader, headers, cfg):
        out += piece
        window_bytes += len(piece)
        if len(out) > max_bytes:
            raise BudgetExceeded("max_bytes")
        elapsed = time.monotonic() - window_start
        if elapsed >= cfg.slow_window_s:
            if window_bytes / elapsed < cfg.slow_floor_bps:
                raise BudgetExceeded("slow_body")
            window_start, window_bytes = time.monotonic(), 0
    # A trickle that never fills a window is caught by the total timeout.
    return bytes(out)


async def _one_hop(
    url: str, cfg: Config, max_bytes: int, accept: tuple[str, ...]
) -> tuple[_Resp, dict]:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise Denied(f"scheme {parts.scheme!r}")
    if parts.username is not None or parts.password is not None:
        raise Denied("userinfo in URL")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise Denied("bad port") from exc
    if port not in (80, 443):
        raise Denied(f"port {port}")
    if not parts.hostname:
        raise BadRequest("no host")
    host, ips = await validate_target(parts.hostname, cfg)
    reader, writer = await _dial(ips, port, host, parts.scheme == "https", cfg)
    try:
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        host_hdr = host if port in (80, 443) else f"{host}:{port}"
        writer.write(
            (
                f"GET {path} HTTP/1.1\r\nHost: {host_hdr}\r\nUser-Agent: egress-gateway/1\r\n"
                "Accept-Encoding: identity\r\nConnection: close\r\n\r\n"
            ).encode()
        )
        await writer.drain()
        head = (await _read_head(reader, cfg.first_byte_timeout)).decode("latin-1").split("\r\n")
        try:
            status = int(head[0].split(" ", 2)[1])
        except (IndexError, ValueError) as exc:
            raise GatewayError("bad status line") from exc
        headers = {
            k.strip().lower(): v.strip()
            for k, _, v in (h.partition(":") for h in head[1:] if ":" in h)
        }
        hop = {
            "url": f"{parts.scheme}://{host_hdr}{path.split('?')[0]}",
            "status": status,
            "ip": ips[0],
            "sni": host if parts.scheme == "https" else None,
        }
        if parts.scheme == "https":
            cert = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
            hop["cert_sha256"] = hashlib.sha256(cert).hexdigest()
        if 300 <= status < 400 and "location" in headers:
            return _Resp(status, headers), hop
        ctype = headers.get("content-type", "").split(";")[0].strip().lower()
        if not any(ctype.startswith(a) for a in accept):
            raise ContentTypeRejected(f"content-type {ctype!r}")
        return _Resp(status, headers, await _read_body(reader, headers, cfg, max_bytes)), hop
    finally:
        writer.close()


async def fetch(req: dict, cfg: Config) -> dict:
    url = req.get("url")
    if not isinstance(url, str) or not url or len(url) > 4096:
        raise BadRequest("url")
    max_bytes = min(int(req.get("max_bytes") or cfg.default_max_bytes), cfg.hard_max_bytes)
    accept = tuple(
        str(a).lower() for a in (req.get("accept") or ["text/", "application/json", "image/"])
    )
    chain: list[dict] = []
    started = time.monotonic()

    async def run() -> dict:
        cur = url
        for _ in range(cfg.max_redirects + 1):
            try:
                resp, hop = await _one_hop(cur, cfg, max_bytes, accept)
            except GatewayError as exc:
                exc.chain = chain  # final identity is NOT recorded for a denied chain; the caller gets the hops walked
                raise
            chain.append(hop)
            if not (300 <= resp.status < 400 and "location" in resp.headers):
                digest = hashlib.sha256(resp.body).hexdigest()
                return {
                    "final_url": hop["url"],
                    "status": resp.status,
                    "chain": chain,
                    "bytes": len(resp.body),
                    "sha256": digest,
                    "content_type": resp.headers.get("content-type", ""),
                    "body_b64": base64.b64encode(resp.body).decode(),
                }
            nxt = urljoin(cur, resp.headers["location"])
            if urlsplit(cur).scheme == "https" and urlsplit(nxt).scheme != "https":
                raise Denied("https to http downgrade", chain)
            cur = nxt
        raise BudgetExceeded("max_redirects", chain)

    try:
        async with asyncio.timeout(cfg.total_timeout):
            out = await run()
    except TimeoutError as exc:  # asyncio.TimeoutError is the same class on 3.11+
        raise Timeout("total_or_idle_timeout", chain) from exc
    _count("egress_bytes_total", profile=cfg.profile)
    job = req.get("job_id")
    if isinstance(job, str) and job.strip():
        for hop in chain:
            hop_host = urlsplit(hop["url"]).hostname
            if hop_host:
                JOBS.record_host(job.strip()[:64], hop_host.lower())
    out["elapsed_s"] = round(time.monotonic() - started, 3)
    return out


# ---- CONNECT tunnel ---------------------------------------------------------------------


def parse_client_hello_sni(record: bytes) -> str:
    """SNI from one TLS ClientHello record. Raises Denied for no/odd SNI or ECH (fail closed)."""
    try:
        if record[0] != 22 or record[5] != 1:
            raise ValueError("not a ClientHello")
        i = 5 + 4 + 2 + 32  # record hdr, handshake hdr, version, random
        i += 1 + record[i]  # session id
        i += 2 + int.from_bytes(record[i : i + 2], "big")  # cipher suites
        i += 1 + record[i]  # compression
        end = i + 2 + int.from_bytes(record[i : i + 2], "big")
        i += 2
        sni = None
        while i + 4 <= end:
            etype = int.from_bytes(record[i : i + 2], "big")
            elen = int.from_bytes(record[i + 2 : i + 4], "big")
            body = record[i + 4 : i + 4 + elen]
            if etype == 0xFE0D:  # encrypted_client_hello: the real SNI is hidden from us
                raise Denied("ech")
            if etype == 0 and len(body) >= 5 and body[2] == 0:
                nlen = int.from_bytes(body[3:5], "big")
                sni = body[5 : 5 + nlen].decode("ascii").lower()
            i += 4 + elen
    except (IndexError, ValueError, UnicodeDecodeError) as exc:
        raise Denied(f"bad ClientHello: {exc}") from exc
    if not sni:
        raise Denied("missing SNI")
    return sni


_MAX_JOB_HISTORIES = 2048
_MAX_HOSTS_PER_JOB = 256
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


@dataclass
class JobBook:
    conns: dict[str, int] = field(default_factory=dict)
    hosts: OrderedDict[str, set[str]] = field(default_factory=OrderedDict)

    def record_host(self, job: str, host: str) -> None:
        if not job or not host:
            return
        bucket = self.hosts.get(job)
        if bucket is None:
            if len(self.hosts) >= _MAX_JOB_HISTORIES:
                self.hosts.popitem(last=False)
            bucket = set()
            self.hosts[job] = bucket
        else:
            self.hosts.move_to_end(job)
        if len(bucket) < _MAX_HOSTS_PER_JOB:
            bucket.add(host.lower())

    def hosts_for(self, job: str) -> list[str]:
        return sorted(self.hosts.get(job, ()))


JOBS = JobBook()


def _job_id(headers: dict[str, str]) -> str:
    auth = headers.get("proxy-authorization", "")
    if auth.lower().startswith("basic "):
        try:
            return base64.b64decode(auth[6:]).decode().split(":", 1)[0][:64] or "anon"
        except (ValueError, UnicodeDecodeError):
            pass
    return "anon"


async def _pipe(src, dst, budget: list[int], cfg: Config) -> None:
    try:
        while True:
            data = await asyncio.wait_for(src.read(16384), cfg.tunnel_idle_s)
            if not data:
                break
            budget[0] -= len(data)
            if budget[0] < 0:
                _count("egress_budget_exceeded_total", budget="tunnel_bytes")
                break
            dst.write(data)
            await dst.drain()
    except (TimeoutError, ConnectionError, OSError):
        pass
    finally:
        dst.close()


async def connect_tunnel(target: str, headers: dict[str, str], reader, writer, cfg: Config) -> None:
    job = _job_id(headers)
    host, _, port_s = target.rpartition(":")
    if port_s != "443":
        raise Denied(f"CONNECT port {port_s!r}")
    host, ips = await validate_target(host.strip("[]"), cfg)
    if JOBS.conns.get(job, 0) >= cfg.max_job_connections:
        _count("egress_budget_exceeded_total", budget="job_connections")
        raise BudgetExceeded("job_connections")
    JOBS.conns[job] = JOBS.conns.get(job, 0) + 1
    try:
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        # Peek, never terminate, the client's TLS: only the SNI is inspected.
        hdr = await asyncio.wait_for(reader.readexactly(5), cfg.first_byte_timeout)
        hello = hdr + await asyncio.wait_for(
            reader.readexactly(int.from_bytes(hdr[3:5], "big")), cfg.first_byte_timeout
        )
        sni = parse_client_hello_sni(hello)
        if sni != host:  # blocks domain fronting / SNI-to-other-host through an allowed CONNECT
            _count("egress_denied_total", reason="sni_mismatch")
            raise Denied(f"sni_mismatch: {sni} != {host}")
        up_r, up_w = await _dial(
            ips, 443, host, False, cfg
        )  # raw TCP: the client does TLS end to end
        up_w.write(hello)
        budget = [cfg.tunnel_max_bytes]
        JOBS.record_host(job, host)
        _log(event="tunnel", job=job, host=host, ip=ips[0])
        # Why wait_for around the pair: a hard wall-clock ceiling per tunnel; on expiry
        # gather() is cancelled and each _pipe's finally closes its destination.
        try:
            await asyncio.wait_for(
                asyncio.gather(_pipe(reader, up_w, budget, cfg), _pipe(up_r, writer, budget, cfg)),
                cfg.tunnel_max_s,
            )
        except TimeoutError:
            _count("egress_budget_exceeded_total", budget="tunnel_seconds")
            _log(event="tunnel_lifetime_cap", job=job, host=host)
    finally:
        remaining = JOBS.conns.get(job, 0) - 1
        if remaining <= 0:
            JOBS.conns.pop(job, None)
        else:
            JOBS.conns[job] = remaining


# ---- HTTP front door -----------------------------------------------------------------------

_STATUS = {
    200: "OK",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    413: "Payload Too Large",
    415: "Unsupported Media Type",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


class _ConcurrencyGate:
    """Non-blocking atomic slot tracker on the asyncio event loop."""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("concurrency limit must be >= 1")
        self.limit = limit
        self.active = 0

    def try_acquire(self) -> bool:
        if self.active >= self.limit:
            return False
        self.active += 1
        return True

    def release(self) -> None:
        if self.active > 0:
            self.active -= 1


def _respond(writer, status: int, payload: dict | bytes, ctype: str = "application/json") -> None:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    writer.write(
        f"HTTP/1.1 {status} {_STATUS.get(status, 'Error')}\r\nContent-Type: {ctype}\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
        + body
    )


def policy_version() -> str:
    with open(policy.__file__, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()[:16]


async def handle(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    cfg: Config,
    gate: _ConcurrencyGate | None = None,
) -> None:
    try:
        head = (
            (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10))
            .decode("latin-1")
            .split("\r\n")
        )
        method, target, _ = head[0].split(" ", 2)
        headers = {
            k.strip().lower(): v.strip()
            for k, _, v in (h.partition(":") for h in head[1:] if ":" in h)
        }
        if method == "GET" and target == "/healthz":
            _respond(
                writer,
                200,
                {"status": "ok", "profile": cfg.profile, "policy_version": policy_version()},
            )
        elif method == "GET" and target == "/metrics":
            _respond(
                writer,
                200,
                "".join(f"{k} {v}\n" for k, v in sorted(METRICS.items())).encode(),
                "text/plain",
            )
        elif method == "GET" and target.startswith("/v1/jobs/"):
            job = target[len("/v1/jobs/") :]
            if not _JOB_ID_RE.fullmatch(job):
                raise BadRequest("job_id")
            _respond(writer, 200, {"job_id": job, "hosts": JOBS.hosts_for(job)})
        elif method == "POST" and target == "/v1/fetch":
            if gate is not None and not gate.try_acquire():
                _count("egress_requests_total", profile=cfg.profile, outcome="over_capacity")
                _log(event="over_capacity", method=method, target=target)
                _respond(
                    writer,
                    503,
                    {
                        "error": {
                            "code": "over_capacity",
                            "detail": "egress gateway at global concurrency limit",
                        }
                    },
                )
                return
            try:
                length = int(headers.get("content-length", "0"))
                if not 0 < length <= 65536:
                    raise BadRequest("body size")
                try:
                    req = json.loads(await asyncio.wait_for(reader.readexactly(length), 10))
                except ValueError as exc:
                    raise BadRequest("json") from exc
                result = await fetch(req, cfg)
                _count("egress_requests_total", profile=cfg.profile, outcome="ok")
                _log(
                    event="fetch",
                    job=req.get("job_id"),
                    hosts=[h["url"].split("/")[2] for h in result["chain"]],
                )
                _respond(writer, 200, result)
            finally:
                if gate is not None:
                    gate.release()
        elif method == "CONNECT":
            if gate is not None and not gate.try_acquire():
                _count("egress_requests_total", profile=cfg.profile, outcome="over_capacity")
                _log(event="over_capacity", method=method, target=target[:120])
                _respond(
                    writer,
                    503,
                    {
                        "error": {
                            "code": "over_capacity",
                            "detail": "egress gateway at global concurrency limit",
                        }
                    },
                )
                return
            try:
                await connect_tunnel(target, headers, reader, writer, cfg)
            finally:
                if gate is not None:
                    gate.release()
        else:
            _respond(writer, 404, {"error": {"code": "not_found"}})
    except GatewayError as exc:
        _count("egress_requests_total", profile=cfg.profile, outcome=exc.code)
        _log(event="refused", code=exc.code, detail=exc.detail[:200])
        _respond(
            writer,
            exc.status,
            {"error": {"code": exc.code, "detail": exc.detail, "chain": exc.chain}},
        )
    except (
        TimeoutError,
        asyncio.IncompleteReadError,
        ValueError,
        ConnectionError,
        asyncio.LimitOverrunError,
    ):
        _respond(writer, 400, {"error": {"code": "bad_request", "detail": "malformed request"}})
    finally:
        try:
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        writer.close()


async def serve(host: str, port: int = 3128) -> None:
    cfg = load_config()
    gate = _ConcurrencyGate(cfg.max_concurrent)
    server = await asyncio.start_server(lambda r, w: handle(r, w, cfg, gate=gate), host, port)
    _log(event="start", profile=cfg.profile, policy_version=policy_version(), port=port)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    if os.environ.get("EGRESS_GATEWAY_SELFCHECK"):
        assert policy_version()
        for name in ("127.0.0.1", "169.254.169.254", "::ffff:127.0.0.1", "0x7f.1", "2130706433"):
            try:
                asyncio.run(validate_target(name, load_config({})))
            except Denied:
                continue
            raise AssertionError(name)
        print("egress_gateway self-check OK")
    else:
        # Why required, no 0.0.0.0 default: the gateway container also sits on the
        # "outside" networks; binding all interfaces would expose the fetch door there.
        # Fail closed: the operator must name the client-side (internal) interface address.
        bind = os.environ.get("EGRESS_BIND_ADDR", "").strip()
        if not bind:
            raise SystemExit("EGRESS_BIND_ADDR is required (the gateway's client-side address)")
        asyncio.run(serve(bind, port=int(os.environ.get("EGRESS_PORT", "3128"))))

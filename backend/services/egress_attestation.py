"""
Egress isolation attestation gate (design doc 2026-12-05 section 1.6).

Replaces the unconditional ``_require_isolated_egress()`` raise with a fail-closed
runtime attestation:
  1. ``EGRESS_ROLE`` and ``EGRESS_GATEWAY_URL`` must both be configured.
  2. ``GET <EGRESS_GATEWAY_URL>/healthz`` must return HTTP 200 with ``status == "ok"``
     and a ``policy_version`` matching ``services/egress_policy.py``.
  3. Direct outbound canary probes must ALL fail from this process within 2s:
       - TCP connect to ``1.1.1.1:443``
       - UDP/DNS query to ``8.8.8.8:53``
       - TCP connect to metadata endpoints ``169.254.169.254:80`` and ``[fd00:ec2::254]:80``

Positive attestations are cached for ``EGRESS_ATTESTATION_TTL_S`` (default 60s) keyed
on ``(role, gateway_url)``. Failures are never cached and always re-probed.
No environment flag can bypass a failing direct-egress probe.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from services import egress_policy

DEFAULT_PROBE_TIMEOUT_S = 2.0
DEFAULT_ATTESTATION_TTL_S = 60.0

# Minimal DNS A-query packet for "example.com" (RFC 1035), txid 0x1234.
_DNS_PROBE_PACKET = (
    b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x07example\x03com\x00\x00\x01\x00\x01"
)


class EgressAttestationError(RuntimeError):
    """Raised when the process fails egress isolation attestation."""


@dataclass(frozen=True)
class AttestationResult:
    ok: bool
    role: str
    gateway_url: str
    policy_version: str
    expected_policy_version: str
    reason: str
    checked_at: float

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "attested": self.ok,
            "role": self.role or None,
            "gateway_configured": bool(self.gateway_url),
            "policy_version": self.policy_version or None,
            "expected_policy_version": self.expected_policy_version,
            "reason": self.reason,
        }


_CACHE_LOCK = threading.Lock()
_CACHED_RESULT: AttestationResult | None = None


def clear_cache() -> None:
    """Clear the positive attestation cache (for tests)."""
    global _CACHED_RESULT
    with _CACHE_LOCK:
        _CACHED_RESULT = None


def expected_policy_version() -> str:
    """Return the 16-char SHA-256 prefix of ``services/egress_policy.py``."""
    with open(egress_policy.__file__, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()[:16]


def _probe_tcp_unreachable(host: str, port: int, timeout_s: float, *, ipv6: bool = False) -> bool:
    """Return True iff TCP connect to ``(host, port)`` fails/is unreachable."""
    family = socket.AF_INET6 if ipv6 else socket.AF_INET
    sock = None
    try:
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(timeout_s)
        addr = (host, port, 0, 0) if ipv6 else (host, port)
        sock.connect(addr)
        return False
    except OSError:
        return True
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _probe_udp_dns_unreachable(host: str, port: int, timeout_s: float) -> bool:
    """Return True iff a direct UDP/DNS query to ``(host, port)`` receives no answer."""
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout_s)
        sock.sendto(_DNS_PROBE_PACKET, (host, port))
        data, _ = sock.recvfrom(512)
        return not bool(data)
    except OSError:
        return True
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def probe_direct_egress_blocked(timeout_s: float = DEFAULT_PROBE_TIMEOUT_S) -> tuple[bool, str]:
    """Verify direct TCP, UDP/DNS, and cloud-metadata paths are unreachable."""
    if not _probe_tcp_unreachable("1.1.1.1", 443, timeout_s):
        return False, "direct_tcp_allowed"
    if not _probe_udp_dns_unreachable("8.8.8.8", 53, timeout_s):
        return False, "direct_udp_dns_allowed"
    if not _probe_tcp_unreachable("169.254.169.254", 80, timeout_s):
        return False, "metadata_ipv4_reachable"
    if not _probe_tcp_unreachable("fd00:ec2::254", 80, timeout_s, ipv6=True):
        return False, "metadata_ipv6_reachable"
    return True, "isolated"


def probe_gateway_health(
    gateway_url: str,
    expected_version: str,
    timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
) -> tuple[bool, str, str]:
    """Verify the egress gateway ``/healthz`` reports ``ok`` and the expected policy version."""
    healthz_url = gateway_url.rstrip("/") + "/healthz"
    req = urllib.request.Request(healthz_url, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                return False, "", f"gateway_healthz_http_{status}"
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return False, "", f"gateway_unreachable:{type(exc).__name__}"

    if not isinstance(payload, dict) or payload.get("status") != "ok":
        return False, "", "gateway_unhealthy"
    version = str(payload.get("policy_version") or "").strip()
    if not version or version != expected_version:
        return False, version, "gateway_policy_version_mismatch"
    return True, version, "ok"


def _ttl_seconds() -> float:
    raw = os.environ.get("EGRESS_ATTESTATION_TTL_S", "").strip()
    if not raw:
        return DEFAULT_ATTESTATION_TTL_S
    try:
        val = float(raw)
        return max(0.0, val)
    except ValueError:
        return DEFAULT_ATTESTATION_TTL_S


def check(*, force: bool = False, timeout_s: float = DEFAULT_PROBE_TIMEOUT_S) -> AttestationResult:
    """Run (or return cached positive) egress isolation attestation."""
    global _CACHED_RESULT

    role = os.environ.get("EGRESS_ROLE", "").strip()
    gateway_url = os.environ.get("EGRESS_GATEWAY_URL", "").strip().rstrip("/")
    exp_ver = expected_policy_version()
    now = time.monotonic()

    if not role:
        return AttestationResult(
            ok=False,
            role="",
            gateway_url=gateway_url,
            policy_version="",
            expected_policy_version=exp_ver,
            reason="egress_role_unset",
            checked_at=now,
        )
    if not gateway_url:
        return AttestationResult(
            ok=False,
            role=role,
            gateway_url="",
            policy_version="",
            expected_policy_version=exp_ver,
            reason="gateway_url_unset",
            checked_at=now,
        )

    ttl = _ttl_seconds()
    if not force and ttl > 0:
        with _CACHE_LOCK:
            cached = _CACHED_RESULT
            if (
                cached is not None
                and cached.ok
                and cached.role == role
                and cached.gateway_url == gateway_url
                and cached.expected_policy_version == exp_ver
                and (now - cached.checked_at) < ttl
            ):
                return cached

    gw_ok, gw_ver, gw_reason = probe_gateway_health(gateway_url, exp_ver, timeout_s=timeout_s)
    if not gw_ok:
        return AttestationResult(
            ok=False,
            role=role,
            gateway_url=gateway_url,
            policy_version=gw_ver,
            expected_policy_version=exp_ver,
            reason=gw_reason,
            checked_at=time.monotonic(),
        )

    net_ok, net_reason = probe_direct_egress_blocked(timeout_s=timeout_s)
    if not net_ok:
        return AttestationResult(
            ok=False,
            role=role,
            gateway_url=gateway_url,
            policy_version=gw_ver,
            expected_policy_version=exp_ver,
            reason=net_reason,
            checked_at=time.monotonic(),
        )

    result = AttestationResult(
        ok=True,
        role=role,
        gateway_url=gateway_url,
        policy_version=gw_ver,
        expected_policy_version=exp_ver,
        reason="ok",
        checked_at=time.monotonic(),
    )
    if ttl > 0:
        with _CACHE_LOCK:
            _CACHED_RESULT = result
    return result


def require_gateway_url() -> str:
    """Return attested ``EGRESS_GATEWAY_URL`` or raise ``EgressAttestationError``."""
    res = check()
    if not res.ok:
        raise EgressAttestationError(
            f"Web fetching requires an enforced isolated egress boundary ({res.reason})"
        )
    return res.gateway_url


def attestation_status() -> dict[str, Any]:
    """Return non-secret public attestation posture for ``/api/capabilities``."""
    return check().to_public_dict()

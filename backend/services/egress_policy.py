"""
Mukthi Guru: egress policy (step 1 of the egress gateway design,
docs/architecture/egress-gateway-and-media-sandbox-design-2026-12-05.md).

One place decides whether a destination address may be contacted. OCR imports
it today; the gateway and the drills import it later. The policy is an
explicit deny table PLUS the stdlib flags, never the stdlib alone: Python's
``is_global`` tables differ by version and some embedded-IPv4 forms (NAT64,
6to4, Teredo) were reported global on some releases.

Flow: ``parse_host`` (reject odd IPv4 spellings before any resolver sees the
string) -> ``resolve_pinned`` (resolve once, EVERY answer must pass, return
the addresses to connect to). Callers connect to the returned IP, never to
the hostname again, so a second DNS answer cannot matter.
"""

from __future__ import annotations

import ipaddress
import re
import socket

__all__ = [
    "EgressPolicyError",
    "UnresolvableHost",
    "is_allowed_ip",
    "parse_host",
    "resolve_pinned",
]

_BLOCKED_MESSAGE = "URL resolves to a non-public/private/internal address"


class EgressPolicyError(ValueError):
    """Destination refused by policy (ValueError so existing callers keep working)."""


class UnresolvableHost(EgressPolicyError):
    """DNS returned nothing usable; kept distinct so callers can word the error."""


def _nets(*cidrs: str) -> tuple[ipaddress._BaseNetwork, ...]:
    return tuple(ipaddress.ip_network(c) for c in cidrs)


# Explicit deny table. Each entry is also covered by a stdlib flag on most
# Python versions; listing them makes the policy independent of that table.
_DENY_V4 = _nets(
    "0.0.0.0/8",  # "this network", unspecified
    "10.0.0.0/8",
    "100.64.0.0/10",  # CGNAT
    "127.0.0.0/8",
    "169.254.0.0/16",  # link-local incl. 169.254.169.254 metadata
    "172.16.0.0/12",
    "192.0.0.0/24",  # IETF protocol assignments
    "192.0.2.0/24",  # documentation
    "192.88.99.0/24",  # 6to4 relay anycast (deprecated)
    "192.168.0.0/16",
    "198.18.0.0/15",  # benchmarking
    "198.51.100.0/24",  # documentation
    "203.0.113.0/24",  # documentation
    "224.0.0.0/4",  # multicast
    "240.0.0.0/4",  # reserved incl. 255.255.255.255 broadcast
)
_DENY_V6 = _nets(
    "::/96",  # unspecified, loopback, IPv4-compatible
    "::ffff:0:0/96",  # IPv4-mapped
    "64:ff9b::/96",  # NAT64
    "64:ff9b:1::/48",  # local-use NAT64
    "100::/64",  # discard-only
    "2001::/32",  # Teredo
    "2001:2::/48",  # benchmarking
    "2001:db8::/32",  # documentation
    "2002::/16",  # 6to4: embeds an arbitrary IPv4, so refuse the whole range
    "3fff::/20",  # documentation (RFC 9637)
    "fc00::/7",  # ULA (covers fd00:ec2::254 AWS metadata)
    "fe80::/10",  # link-local
    "fec0::/10",  # deprecated site-local
    "ff00::/8",  # multicast
)


def is_allowed_ip(ip: object) -> bool:
    """True only for a publicly routable unicast address. Anything odd fails closed."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id is not None:  # a zoned address is by definition local
            return False
        if ip.ipv4_mapped is not None:  # unwrap & refuse IPv4-mapped IPv6
            return False
        denied = _DENY_V6
    elif isinstance(ip, ipaddress.IPv4Address):
        denied = _DENY_V4
    else:
        return False
    if any(ip in net for net in denied):
        return False
    # Belt and braces: if this runtime flags the address as anything
    # non-public, believe the flag even when it also claims is_global.
    return bool(
        ip.is_global
        and not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
            or getattr(ip, "is_site_local", False)
        )
    )


_HOST_CHARS = re.compile(r"[a-z0-9_.-]+")
# inet_aton / WHATWG treat a numeric last label as an IPv4 spelling
# (2130706433, 0x7f.1, 0177.0.0.1, 127.1). Real TLDs are never numeric.
_NUMERIC_LABEL = re.compile(r"0x[0-9a-f]*|[0-9]+")


def parse_host(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | str:
    """
    Return a strictly parsed IP object, or a normalised lowercase hostname.

    Raises EgressPolicyError for anything ambiguous. Alternative IPv4
    encodings are rejected (not normalised): no legitimate fetch target needs
    them, and refusing is cheaper than agreeing with every resolver's parser.
    """
    if not host or not isinstance(host, str):
        raise EgressPolicyError("URL has no hostname")
    candidate = host.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if "%" in candidate:
        raise EgressPolicyError(f"Zoned address not allowed: {host!r}")
    try:
        return ipaddress.ip_address(candidate)  # strict canonical literal
    except ValueError:
        pass
    if ":" in candidate:
        raise EgressPolicyError(f"Malformed IPv6 literal: {host!r}")
    try:
        # IDNA also folds full-width digits to ASCII so they hit the checks below.
        name = candidate.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise EgressPolicyError(f"Invalid hostname: {host!r}") from exc
    name = name.removesuffix(".")
    if not name or not _HOST_CHARS.fullmatch(name):
        raise EgressPolicyError(f"Invalid hostname: {host!r}")
    try:
        # Folded form may now be a canonical dotted quad.
        return ipaddress.ip_address(name)
    except ValueError:
        pass
    if _NUMERIC_LABEL.fullmatch(name.rsplit(".", 1)[-1]):
        raise EgressPolicyError(f"Non-canonical IPv4 address not allowed: {host!r}")
    return name


def resolve_pinned(host: str) -> list[str]:
    """
    Resolve ``host`` once; return the validated addresses to connect to.

    Every answer must pass: one bad record rejects the whole host, so a
    mixed public+private response cannot be exploited by a later "pick".
    """
    parsed = parse_host(host)
    if isinstance(parsed, str):
        try:
            infos = socket.getaddrinfo(parsed, None, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise UnresolvableHost(f"Cannot resolve hostname: {host}") from exc
        answers = [info[4][0] for info in infos]
    else:
        answers = [str(parsed)]
    if not answers:
        raise UnresolvableHost(f"Cannot resolve hostname: {host}")
    pinned: list[str] = []
    for raw in answers:
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise EgressPolicyError(f"{_BLOCKED_MESSAGE}: {raw}") from exc
        if not is_allowed_ip(ip):
            raise EgressPolicyError(f"{_BLOCKED_MESSAGE}: {ip}")
        if str(ip) not in pinned:
            pinned.append(str(ip))
    return pinned


if __name__ == "__main__":
    assert is_allowed_ip(ipaddress.ip_address("8.8.8.8"))
    for bad in ("127.0.0.1", "169.254.169.254", "100.64.0.1", "::ffff:8.8.8.8", "64:ff9b::808:808"):
        assert not is_allowed_ip(ipaddress.ip_address(bad)), bad
    for odd in ("2130706433", "0x7f.0.0.1", "0177.0.0.1", "127.1"):
        try:
            parse_host(odd)
        except EgressPolicyError:
            continue
        raise AssertionError(odd)
    print("egress_policy self-check OK")

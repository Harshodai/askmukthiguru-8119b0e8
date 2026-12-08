"""Table-driven tests for services.egress_policy (no network: getaddrinfo is mocked)."""

import ipaddress
import socket
from unittest.mock import patch

import pytest

from services.egress_policy import (
    EgressPolicyError,
    UnresolvableHost,
    is_allowed_ip,
    parse_host,
    resolve_pinned,
)

# One row per address class from the design doc; every class must stay refused
# regardless of what this Python's is_global table says.
DENIED = [
    "10.0.0.1",
    "172.16.0.1",
    "192.168.1.1",  # RFC1918
    "127.0.0.1",
    "::1",  # loopback
    "169.254.169.254",
    "169.254.1.1",
    "fe80::1",  # link-local / metadata
    "fd00:ec2::254",  # AWS IPv6 metadata (ULA)
    "100.64.0.1",
    "100.127.255.255",  # CGNAT
    "224.0.0.1",
    "ff02::1",  # multicast
    "240.0.0.1",
    "192.0.0.1",  # reserved / IETF
    "0.0.0.0",
    "::",  # unspecified
    "255.255.255.255",  # broadcast
    "192.0.2.1",
    "198.51.100.1",
    "203.0.113.1",
    "2001:db8::1",  # documentation
    "198.18.0.1",
    "198.19.255.255",
    "2001:2::1",  # benchmarking
    "::ffff:8.8.8.8",
    "::ffff:127.0.0.1",  # IPv4-mapped
    "::8.8.8.8",
    "::808:808",  # IPv4-compatible
    "64:ff9b::808:808",
    "64:ff9b::7f00:1",
    "64:ff9b:1::1",  # NAT64
    "2002:808:808::1",
    "2002:7f00:1::",  # 6to4
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
    "fc00::1",
    "fdff::1",  # ULA
    "fec0::1",  # site-local
    "100::1",  # discard
]
ALLOWED = ["8.8.8.8", "93.184.216.34", "1.1.1.1", "2606:4700:4700::1111", "2001:4860:4860::8888"]


@pytest.mark.parametrize("ip", DENIED)
def test_denied_ip(ip):
    assert not is_allowed_ip(ipaddress.ip_address(ip))


@pytest.mark.parametrize("ip", ALLOWED)
def test_allowed_ip(ip):
    assert is_allowed_ip(ipaddress.ip_address(ip))


def test_non_ip_object_fails_closed():
    assert not is_allowed_ip("8.8.8.8")


def test_runtime_that_marks_reserved_as_global_is_rejected():
    class Lying(ipaddress.IPv4Address):
        is_global = True
        is_reserved = True

    assert not is_allowed_ip(Lying("8.8.8.8"))


@pytest.mark.parametrize(
    "host",
    [
        "2130706433",
        "0x7f000001",
        "0x7f.0.0.1",
        "0177.0.0.1",
        "127.1",
        "127.0.1",
        "1.2.3.04",
        "10.0.0.0x1",
        "",
        "a..b",
        "foo bar",
        "fe80::1%eth0",
        "[::1%1]",
        "ex/ample.com",
        "[zz::1]",
    ],
)
def test_parse_host_rejects_ambiguous(host):
    with pytest.raises(EgressPolicyError):
        parse_host(host)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("Example.COM.", "example.com"),
        ("sub_domain.example.org", "sub_domain.example.org"),
        ("[2606:4700:4700::1111]", ipaddress.ip_address("2606:4700:4700::1111")),
        ("8.8.8.8", ipaddress.ip_address("8.8.8.8")),
    ],
)
def test_parse_host_normalises(host, expected):
    assert parse_host(host) == expected


def test_fullwidth_digits_fold_to_ascii_then_policy_rejects():
    # IDNA folds full-width digits, so the resolver never sees a lookalike.
    assert parse_host("\uff11\uff12\uff17.0.0.1") == ipaddress.ip_address("127.0.0.1")
    with pytest.raises(EgressPolicyError):
        resolve_pinned("\uff11\uff12\uff17.0.0.1")


def _infos(*ips):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in ips]


def test_resolve_returns_all_pinned_deduped():
    with patch(
        "services.egress_policy.socket.getaddrinfo",
        return_value=_infos("8.8.8.8", "1.1.1.1", "8.8.8.8"),
    ):
        assert resolve_pinned("example.com") == ["8.8.8.8", "1.1.1.1"]


def test_resolve_rejects_mixed_answers():
    with patch(
        "services.egress_policy.socket.getaddrinfo",
        return_value=_infos("8.8.8.8", "10.0.0.5"),
    ):
        with pytest.raises(EgressPolicyError, match="non-public"):
            resolve_pinned("example.com")


def test_resolve_literal_never_touches_resolver():
    with patch("services.egress_policy.socket.getaddrinfo") as gai:
        assert resolve_pinned("8.8.8.8") == ["8.8.8.8"]
        with pytest.raises(EgressPolicyError):
            resolve_pinned("127.0.0.1")
        with pytest.raises(EgressPolicyError):
            resolve_pinned("2130706433")
    gai.assert_not_called()


def test_resolve_unresolvable_and_empty():
    with patch("services.egress_policy.socket.getaddrinfo", side_effect=socket.gaierror):
        with pytest.raises(UnresolvableHost):
            resolve_pinned("nx.example")
    with patch("services.egress_policy.socket.getaddrinfo", return_value=[]):
        with pytest.raises(UnresolvableHost):
            resolve_pinned("nx.example")

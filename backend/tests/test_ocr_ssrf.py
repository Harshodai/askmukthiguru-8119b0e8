"""
OCR SSRF protections (P1-SEC-2): DNS-rebinding-safe resolution + 25MB download cap.

Pure unit tests — no network or Docker. DNS resolution and the httpx client
are mocked; the SSRF-guarding network backend is exercised directly so the
connection-time pinning behavior is verified against real code.
"""

import asyncio
import ipaddress
import socket
import time
from unittest.mock import patch

import httpx
import pytest

from services import ocr_service
from services.egress_policy import resolve_pinned
from services.ocr_service import SSRFBlockingNetworkBackend


# getaddrinfo returns 5-tuples: (family, type, proto, canonname, sockaddr)
def _addrinfo(ip: str) -> list:
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443))]


@pytest.mark.parametrize(
    "ip",
    [
        "10.0.0.1",
        "169.254.169.254",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:8.8.8.8",
        "fc00::1",
        "fe80::1",
        "2001:db8::1",
        "224.0.0.1",
        "0.0.0.0",
    ],
)
def test_dns_resolver_rejects_every_non_global_address(ip):
    with patch("services.egress_policy.socket.getaddrinfo", return_value=_addrinfo(ip)):
        with pytest.raises(ValueError, match="non-public"):
            resolve_pinned("fixture.example")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://[fc00::1]/image.png",
        "http://[fe80::1]/image.png",
        "http://[::ffff:169.254.169.254]/image.png",
        "http://[2001:db8::1]/image.png",
    ],
)
async def test_extract_text_from_url_rejects_reserved_and_mapped_ipv6_literals(url):
    with (
        patch("services.ocr_service.httpx.AsyncClient") as client,
        patch.object(ocr_service.OCRService, "_extract_from_file") as infer,
    ):
        result = await ocr_service.OCRService().extract_text_from_url(url)

    assert result["error"]
    assert "non-public" in result["error"].lower()
    client.assert_not_called()
    infer.assert_not_called()


def test_dns_resolver_rejects_reserved_even_if_runtime_marks_it_global():
    class LyingAddress(ipaddress.IPv4Address):
        # A runtime whose tables call a reserved address global must still be refused.
        is_global = True
        is_reserved = True

    with (
        patch("services.egress_policy.socket.getaddrinfo", return_value=_addrinfo("8.8.8.8")),
        patch(
            "services.egress_policy.ipaddress.ip_address",
            return_value=LyingAddress("8.8.8.8"),
        ),
        pytest.raises(ValueError, match="non-public"),
    ):
        resolve_pinned("fixture.example")


class _RecordingBackend:
    """Fake parent network backend: records the host it was asked to connect to."""

    def __init__(self):
        self.connected_hosts = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connected_hosts.append(host)
        return object()


class _FakeClient:
    """Async context manager standing in for httpx.AsyncClient (no network)."""

    def __init__(self, response: httpx.Response):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    class _Stream:
        def __init__(self, response, kwargs):
            self.response = response
            self.kwargs = kwargs

        async def __aenter__(self):
            return self.response

        async def __aexit__(self, *_exc):
            return False

    def stream(self, method, url, **kwargs):
        self.stream_call = (method, url, kwargs)
        return self._Stream(self._response, kwargs)


def _image_response(url: str, headers: dict, content: bytes) -> httpx.Response:
    return httpx.Response(200, headers=headers, content=content, request=httpx.Request("GET", url))


@pytest.mark.asyncio
async def test_private_ip_rejected():
    """Loopback resolution must be rejected at connection time."""
    backend = SSRFBlockingNetworkBackend(parent=_RecordingBackend())
    with patch("services.egress_policy.socket.getaddrinfo", return_value=_addrinfo("127.0.0.1")):
        with pytest.raises(ValueError, match="private/internal"):
            await backend.connect_tcp("evil.example.com", 443)


@pytest.mark.asyncio
async def test_slow_dns_does_not_hold_event_loop():
    backend = SSRFBlockingNetworkBackend(parent=_RecordingBackend())

    def slow_resolve(*_args, **_kwargs):
        time.sleep(0.2)
        return _addrinfo("93.184.216.34")

    with patch("services.egress_policy.socket.getaddrinfo", side_effect=slow_resolve):
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(backend.connect_tcp("example.com", 443), timeout=0.03)
    assert time.monotonic() - started < 0.15


@pytest.mark.asyncio
async def test_metadata_endpoint_rejected():
    """Cloud metadata endpoint (link-local) must be rejected at connection time."""
    backend = SSRFBlockingNetworkBackend(parent=_RecordingBackend())
    with patch(
        "services.egress_policy.socket.getaddrinfo",
        return_value=_addrinfo("169.254.169.254"),
    ):
        with pytest.raises(ValueError, match="private/internal"):
            await backend.connect_tcp("evil.example.com", 443)


@pytest.mark.asyncio
async def test_dns_rebinding_rejected():
    """First resolution public, second private (classic rebinding): the connection
    pins the first public IP and DNS is resolved exactly once — the window where
    a second resolution could land on a private address never opens."""
    parent = _RecordingBackend()
    backend = SSRFBlockingNetworkBackend(parent=parent)
    with patch(
        "services.egress_policy.socket.getaddrinfo",
        side_effect=[_addrinfo("93.184.216.34"), _addrinfo("169.254.169.254")],
    ) as getaddrinfo:
        await backend.connect_tcp("example.com", 443)
    assert parent.connected_hosts == ["93.184.216.34"]
    assert getaddrinfo.call_count == 1


@pytest.mark.asyncio
async def test_large_download_rejected():
    """A declared Content-Length above the 25MB cap must abort the download."""
    response = _image_response(
        "https://example.com/image.png",
        {"Content-Type": "image/png", "Content-Length": str(100 * 1024 * 1024)},
        b"x",
    )
    with (
        patch("services.ocr_service.httpx.AsyncClient", return_value=_FakeClient(response)),
        patch.object(
            ocr_service.OCRService,
            "_extract_from_file",
            return_value={"error": "unexpected success path"},
        ),
    ):
        result = await ocr_service.OCRService().extract_text_from_url(
            "https://example.com/image.png"
        )
    assert result["error"]
    assert "too large" in result["error"].lower()


@pytest.mark.asyncio
async def test_stream_cap_enforced():
    """A stream without Content-Length must be cut off once the cap is exceeded."""
    response = _image_response(
        "https://example.com/image.png",
        {"Content-Type": "image/png"},
        b"x" * (8192 * 3),
    )
    with (
        patch("services.ocr_service.httpx.AsyncClient", return_value=_FakeClient(response)),
        patch("services.ocr_service.MAX_IMAGE_BYTES", 8192),
        patch.object(
            ocr_service.OCRService,
            "_extract_from_file",
            return_value={"error": "unexpected success path"},
        ),
    ):
        result = await ocr_service.OCRService().extract_text_from_url(
            "https://example.com/image.png"
        )
    assert result["error"]
    assert "too large" in result["error"].lower()


@pytest.mark.asyncio
async def test_redirect_response_is_not_followed():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(
            302,
            headers={"location": "http://169.254.169.254/latest/meta-data/"},
            request=request,
        )

    transport = httpx.MockTransport(respond)
    with (
        patch("services.ocr_service.SSRFBlockingTransport", return_value=transport),
        patch.object(ocr_service.OCRService, "_extract_from_file") as infer,
    ):
        result = await ocr_service.OCRService().extract_text_from_url(
            "https://example.com/image.png"
        )

    assert result["error"]
    assert len(requests) == 1
    assert requests[0].url.host == "example.com"
    infer.assert_not_called()


@pytest.mark.asyncio
async def test_oversized_stream_stops_before_consuming_tail():
    yielded = []

    class StreamingResponse:
        status_code = 200
        headers = {"content-type": "image/png"}

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, chunk_size=8192):
            for index in range(4):
                yielded.append(index)
                yield b"x" * 4096

    response = StreamingResponse()
    with (
        patch("services.ocr_service.httpx.AsyncClient", return_value=_FakeClient(response)),
        patch("services.ocr_service.MAX_IMAGE_BYTES", 4096),
    ):
        result = await ocr_service.OCRService().extract_text_from_url(
            "https://example.com/image.png"
        )

    assert "too large" in result["error"].lower()
    assert yielded == [0, 1]


@pytest.mark.asyncio
async def test_redirects_are_explicitly_disabled():
    response = _image_response(
        "https://example.com/image.png",
        {"Location": "http://127.0.0.1/internal", "Content-Type": "text/html"},
        b"redirect",
    )
    fake = _FakeClient(response)
    with patch("services.ocr_service.httpx.AsyncClient", return_value=fake):
        result = await ocr_service.OCRService().extract_text_from_url(
            "https://example.com/image.png"
        )
    assert result["error"]
    assert fake.stream_call[0] == "GET"
    assert fake.stream_call[2]["follow_redirects"] is False


@pytest.mark.asyncio
async def test_stalled_body_hits_overall_deadline_and_skips_ocr(monkeypatch):
    class StalledResponse:
        headers = {"content-type": "image/png"}

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, chunk_size=8192):
            await asyncio.sleep(1)
            yield b"never reached"

    fake = _FakeClient(StalledResponse())
    monkeypatch.setattr(ocr_service, "OCR_OPERATION_TIMEOUT_SECONDS", 0.03)
    with (
        patch("services.ocr_service.httpx.AsyncClient", return_value=fake),
        patch.object(ocr_service.OCRService, "_extract_from_file") as extract,
    ):
        result = await ocr_service.OCRService().extract_text_from_url(
            "https://example.com/image.png"
        )
    assert "timed out" in result["error"].lower()
    extract.assert_not_called()


@pytest.mark.asyncio
async def test_octet_stream_rejected_without_opt_in():
    """application/octet-stream must be rejected unless the caller opts in."""
    response = _image_response(
        "https://example.com/image.bin",
        {"Content-Type": "application/octet-stream"},
        b"x",
    )
    with (
        patch("services.ocr_service.httpx.AsyncClient", return_value=_FakeClient(response)),
        patch.object(
            ocr_service.OCRService,
            "_extract_from_file",
            return_value={"error": "unexpected success path"},
        ),
    ):
        result = await ocr_service.OCRService().extract_text_from_url(
            "https://example.com/image.bin"
        )
    assert "does not point to an image" in result["error"]

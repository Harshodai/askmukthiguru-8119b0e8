import asyncio
import hashlib
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urljoin, urlsplit

import httpx
import pytest

from ingestion import web_ingest_pipeline as web
from services import egress_gateway_client as gwc

# UNIT-TEST STUBS, NOT EGRESS PROOF. Since M2 every fetch goes through the egress gateway, so
# these tests stub (a) the attestation gate and (b) a fake gateway that serves canned responses
# and models the two gateway behaviours the pipeline relies on: follow redirects by hand,
# refuse hosts outside its allowlist. Real isolation is proven only by the disposable drill
# (backend/tests/integration/run_egress_drill_disposable.sh).
_FAKE_GATEWAY_URL = "http://egress-gateway:3128"


@pytest.fixture(autouse=True)
def isolate_fetch_logic_from_unavailable_egress(monkeypatch):
    monkeypatch.setattr(web, "_require_isolated_egress", lambda: _FAKE_GATEWAY_URL)
    # Browser final-URL provenance is a gateway round trip; pipeline-level validation
    # (_validate_redirect) still runs before it, which is what these tests assert.
    monkeypatch.setattr(gwc, "verify_job_final_url", lambda *a, **k: a[1])


def _fake_gateway(monkeypatch, respond, *, allowed_hosts=("www.youtube.com",)):
    """Install a fake `afetch`; `respond(httpx.Request) -> httpx.Response`. Returns request log."""
    requests: list[str] = []

    async def fake_afetch(url, *, max_bytes=None, **_kwargs):
        cur, chain = url, []
        for _ in range(6):  # gateway max_redirects=5 -> 6 hops
            if urlsplit(cur).hostname not in allowed_hosts:
                raise gwc.EgressDenied(f"host_not_allowed: {cur}", "denied", chain)
            requests.append(cur)
            resp = respond(httpx.Request("GET", cur))
            chain.append({"url": cur, "status": resp.status_code})
            if 300 <= resp.status_code < 400 and "location" in resp.headers:
                cur = urljoin(cur, resp.headers["location"])
                continue
            body = resp.content
            return gwc.FetchResult(
                cur,
                resp.status_code,
                body,
                resp.headers.get("content-type", "text/html"),
                hashlib.sha256(body).hexdigest(),
                chain,
            )
        raise gwc.EgressBudgetExceeded("max_redirects", "budget_exceeded", chain)

    monkeypatch.setattr(gwc, "afetch", fake_afetch)
    return requests


@pytest.mark.asyncio
@pytest.mark.parametrize(("payload", "accepted"), [(b"12345", True), (b"123456", False)])
async def test_static_fetch_does_not_register_a_truncated_response(monkeypatch, payload, accepted):
    from app.config import settings

    _fake_gateway(monkeypatch, lambda request: httpx.Response(200, content=payload))
    monkeypatch.setattr(settings, "web_ingest_max_response_bytes", 5)

    if accepted:
        document = await web.fetch_static(
            "https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ"
        )
        assert document.text == "12345"
    else:
        with pytest.raises(web.SourceTooLargeError):
            await web.fetch_static("https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ")


def test_dom_limit_rejects_truncation():
    assert web._complete_dom("12345", 5) == "12345"
    with pytest.raises(web.SourceTooLargeError):
        web._complete_dom("123456", 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "dynamic"])
async def test_size_failure_cannot_fall_back_to_another_fetcher(monkeypatch, mode):
    monkeypatch.setattr(web, "_validate_and_normalize", AsyncMock(side_effect=lambda url: url))
    static = AsyncMock(side_effect=web.SourceTooLargeError("too large"))
    dynamic = AsyncMock(side_effect=web.SourceTooLargeError("too large"))
    stealth = AsyncMock()
    monkeypatch.setattr(web, "fetch_static", static)
    monkeypatch.setattr(web, "fetch_dynamic", dynamic)
    monkeypatch.setattr(web, "fetch_stealth", stealth)

    with pytest.raises(web.SourceTooLargeError):
        await web.fetch_document("https://example.org/page", mode=mode)

    stealth.assert_not_awaited()
    if mode == "auto":
        dynamic.assert_not_awaited()


@pytest.mark.parametrize("error_type", [web.SourceTooLargeError, web.UnsafeSourceTargetError])
def test_governed_worker_does_not_register_terminal_source_failure(monkeypatch, error_type):
    from tasks import web_ingest_tasks

    monkeypatch.setattr(
        web_ingest_tasks.settings, "canonical_evidence_document_intake_enabled", True
    )
    monkeypatch.setattr(web_ingest_tasks, "run_in_worker_loop", asyncio.run)
    fetch = AsyncMock(side_effect=error_type("rejected"))
    monkeypatch.setattr(web, "fetch_document", fetch)
    register = Mock()
    record = Mock()
    monkeypatch.setattr(web_ingest_tasks, "_index_document", register)
    monkeypatch.setattr(web_ingest_tasks, "_record_web_ingestion_run", record)

    result = web_ingest_tasks.ingest_url_task.apply(
        args=("https://example.org/page",), kwargs={"tenant_id": "tenant"}, throw=False
    )

    assert result.state == "FAILURE"
    assert isinstance(result.result, error_type)
    fetch.assert_awaited_once()
    register.assert_not_called()
    assert record.call_args.kwargs["status"] == "failed"


def test_governed_worker_retries_transient_fetch_failure(monkeypatch):
    from tasks import web_ingest_tasks

    monkeypatch.setattr(
        web_ingest_tasks.settings, "canonical_evidence_document_intake_enabled", True
    )
    monkeypatch.setattr(web_ingest_tasks, "run_in_worker_loop", asyncio.run)
    error = ConnectionError("temporary failure")
    monkeypatch.setattr(web, "fetch_document", AsyncMock(side_effect=error))
    monkeypatch.setattr(web_ingest_tasks, "_record_web_ingestion_run", Mock())
    retry = Mock(side_effect=RuntimeError("retry requested"))
    monkeypatch.setattr(web_ingest_tasks.ingest_url_task, "retry", retry)

    with pytest.raises(RuntimeError, match="retry requested"):
        web_ingest_tasks.ingest_url_task.run("https://example.org/page", tenant_id="tenant")

    retry.assert_called_once_with(exc=error)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1/private",
        "https://unapproved.example/page",
        "https://www.youtube.com/channel/UCunapproved",
        "https://www.youtube.com/watch?v=unverified",
    ],
)
async def test_static_rejected_redirect_never_requests_target_or_falls_back(monkeypatch, target):
    start = "https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ"

    def respond(request):
        if str(request.url) == start:
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(200, text="<main>page</main>")  # same-host target resolves

    requests = _fake_gateway(monkeypatch, respond)
    dynamic, stealth = AsyncMock(), AsyncMock()
    monkeypatch.setattr(web, "fetch_dynamic", dynamic)
    monkeypatch.setattr(web, "fetch_stealth", stealth)

    with pytest.raises(web.UnsafeSourceTargetError):
        await web.fetch_document(start, mode="auto")

    # Off-allowlist targets are refused by the (fake) gateway BEFORE being requested; same-host
    # targets that the pipeline's own policy rejects are fetched by the gateway but still
    # rejected afterwards. Either way nothing falls back to a browser.
    assert requests[0] == start
    if "youtube.com" not in target or "127.0.0.1" in target:
        assert requests == [start]
    dynamic.assert_not_awaited()
    stealth.assert_not_awaited()


@pytest.mark.asyncio
async def test_static_allowed_redirect_is_followed(monkeypatch):
    start = "https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ"
    target = start + "/videos"

    def respond(request):
        if str(request.url) == start:
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(200, text="<main>" + "source text " * 50 + "</main>")

    requests = _fake_gateway(monkeypatch, respond)
    dynamic = AsyncMock()
    monkeypatch.setattr(web, "fetch_dynamic", dynamic)

    document = await web.fetch_document(start, mode="auto")

    assert requests == [start, target]
    assert document.url == target
    assert "source text" in document.text
    dynamic.assert_not_awaited()


def test_governed_worker_registers_validated_effective_url(monkeypatch):
    from tasks import web_ingest_tasks

    start = "https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ"
    target = start + "/videos"

    def respond(request):
        if str(request.url) == start:
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(200, text="<main>" + "source text " * 50 + "</main>")

    _fake_gateway(monkeypatch, respond)
    monkeypatch.setattr(
        web_ingest_tasks.settings, "canonical_evidence_document_intake_enabled", True
    )
    monkeypatch.setattr(web_ingest_tasks, "run_in_worker_loop", asyncio.run)
    register = Mock(return_value={"status": "success", "publication_state": "pending_review"})
    monkeypatch.setattr(web_ingest_tasks, "_index_document", register)
    monkeypatch.setattr(web_ingest_tasks, "_record_web_ingestion_run", Mock())

    web_ingest_tasks.ingest_url_task.run(start, mode="static", tenant_id="tenant")

    assert register.call_args.args[0].url == target
    assert register.call_args.kwargs["tenant_id"] == "tenant"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["dynamic", "stealth"])
@pytest.mark.parametrize("allowed", [True, False])
async def test_browser_fetch_checks_final_url_before_extracting(monkeypatch, mode, allowed):
    start = "https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ"
    target = start + "/videos" if allowed else "http://127.0.0.1/private"
    page = SimpleNamespace(
        url=target,
        goto=AsyncMock(),
        wait_for_timeout=AsyncMock(),
        content=AsyncMock(return_value="<main>Page text</main>"),
        mouse=SimpleNamespace(wheel=AsyncMock()),
    )
    context = SimpleNamespace(add_init_script=AsyncMock(), new_page=AsyncMock(return_value=page))
    browser = SimpleNamespace(
        new_page=AsyncMock(return_value=page),
        new_context=AsyncMock(return_value=context),
        close=AsyncMock(),
    )
    runtime = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)))
    manager = SimpleNamespace(
        __aenter__=AsyncMock(return_value=runtime), __aexit__=AsyncMock(return_value=False)
    )

    class PlaywrightManager:
        async def __aenter__(self):
            return await manager.__aenter__()

        async def __aexit__(self, *args):
            return await manager.__aexit__(*args)

    package = ModuleType("playwright")
    package.__path__ = []
    api = ModuleType("playwright.async_api")
    api.async_playwright = PlaywrightManager
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)
    fetch = web.fetch_dynamic if mode == "dynamic" else web.fetch_stealth
    if allowed:
        document = await fetch(start)
        assert document.url == target
        page.content.assert_awaited_once()
    else:
        with pytest.raises(web.UnsafeSourceTargetError):
            await fetch(start)
        page.content.assert_not_awaited()
    browser.close.assert_awaited_once()


@pytest.mark.parametrize(
    "url",
    [
        "http://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ",
        "https://www.youtube.com:8443/channel/UCgpnCoXhTWbkblGdEGVHqGQ",
        "https://www.youtube.com:bad/channel/UCgpnCoXhTWbkblGdEGVHqGQ",
    ],
)
def test_source_policy_rejects_insecure_scheme_and_nonstandard_ports(url):
    with pytest.raises(ValueError):
        web._validate_url(url)


@pytest.mark.parametrize("port", ["", ":443"])
def test_source_policy_accepts_https_default_port(port):
    url = f"https://www.youtube.com{port}/channel/UCgpnCoXhTWbkblGdEGVHqGQ"
    assert web._validate_url(url) == url


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        # Gateway policy refusal (bad/hostile redirect hop) -> unsafe target.
        ("denied", web.UnsafeSourceTargetError),
        # Redirect-count budget is reported by the gateway as budget_exceeded, which the
        # pipeline maps to SourceTooLargeError. Pinned so a mapping change is deliberate.
        ("too_many", web.SourceTooLargeError),
    ],
)
async def test_gateway_failures_never_fall_back_to_browser(monkeypatch, failure, expected):
    start = "https://www.youtube.com/channel/UCgpnCoXhTWbkblGdEGVHqGQ"
    if failure == "too_many":
        _fake_gateway(monkeypatch, lambda request: httpx.Response(302, headers={"location": start}))
    else:

        async def refuse(url, **_kwargs):
            raise gwc.EgressDenied("bad redirect hop", "denied")

        monkeypatch.setattr(gwc, "afetch", refuse)
    dynamic, stealth = AsyncMock(), AsyncMock()
    monkeypatch.setattr(web, "fetch_dynamic", dynamic)
    monkeypatch.setattr(web, "fetch_stealth", stealth)

    with pytest.raises(expected):
        await web.fetch_document(start, mode="auto")

    dynamic.assert_not_awaited()
    stealth.assert_not_awaited()


@pytest.mark.parametrize(
    "url",
    ["https://www.youtube.com:bad/channel/UCgpnCoXhTWbkblGdEGVHqGQ", "https://[invalid"],
)
def test_malformed_initial_url_fails_without_network_or_retry(monkeypatch, url):
    from tasks import web_ingest_tasks

    monkeypatch.setattr(
        web_ingest_tasks.settings, "canonical_evidence_document_intake_enabled", True
    )
    monkeypatch.setattr(web_ingest_tasks, "run_in_worker_loop", asyncio.run)
    record, register, retry, client = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(web_ingest_tasks, "_record_web_ingestion_run", record)
    monkeypatch.setattr(web_ingest_tasks, "_index_document", register)
    monkeypatch.setattr(web_ingest_tasks.ingest_url_task, "retry", retry)
    monkeypatch.setattr(httpx, "AsyncClient", client)

    result = web_ingest_tasks.ingest_url_task.apply(
        args=(url,), kwargs={"tenant_id": "tenant"}, throw=False
    )

    assert result.state == "FAILURE"
    assert isinstance(result.result, web.UnsafeSourceTargetError)
    assert record.call_args.kwargs["status"] == "failed"
    client.assert_not_called()
    retry.assert_not_called()
    register.assert_not_called()

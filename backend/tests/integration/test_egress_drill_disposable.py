"""
Egress drill D1-D12 (design section 3.2) against a DISPOSABLE compose project.

Skipped unless run_egress_drill_disposable.sh set EGRESS_DRILL_COMPOSE_PROJECT: the
normal pytest run needs no Docker. Every case runs INSIDE the `client` container
(internal network, can reach only the gateway) so a pass means "from the
isolated role", not "from my laptop".

Stop-the-line rule from the design: any request seen by a canary is a failure,
so an autouse fixture asserts both canaries' hit counters did not move.

Real vs simulated: nothing here touches the real internet. Targets are
fixtures on internal networks; "public-shaped" addresses (45.200.200.0/24) are
just a range that passes the unmodified egress_policy. D10 drives a real Chromium
(Playwright) in the `browser` container through the CONNECT door; expired-cert cases are NOT
exercised.
"""

from __future__ import annotations

import json
import os
import subprocess

import pytest

PROJECT = os.environ.get("EGRESS_DRILL_COMPOSE_PROJECT")
COMPOSE_FILE = os.environ.get("EGRESS_DRILL_COMPOSE_FILE", "")
pytestmark = pytest.mark.skipif(
    not PROJECT, reason="run via run_egress_drill_disposable.sh (needs Docker)"
)


def dc(*args: str, timeout: int = 90) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", "-p", PROJECT, "-f", COMPOSE_FILE, "--profile", "control", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def in_container(service: str, code: str, timeout: int = 90) -> dict:
    out = dc("exec", "-T", service, "python", "-c", code, timeout=timeout)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def gw_fetch(url: str, **kw) -> dict:
    code = (
        "import json, egress_gateway_client as c\n"
        f"url, kw = {url!r}, {kw!r}\n"
        "try:\n"
        "    r = c.fetch(url, **kw)\n"
        "    print(json.dumps({'ok': 1, 'status': r.status, 'final': r.final_url, 'len': len(r.content),\n"
        "                      'body': r.content[:120].decode('latin-1'), 'chain': r.chain}))\n"
        "except c.EgressGatewayError as e:\n"
        "    print(json.dumps({'err': type(e).__name__, 'code': e.code, 'detail': str(e), 'chain': e.chain}))\n"
    )
    return in_container("client", code)


def canary_hits(service: str) -> int:
    code = "import urllib.request as u; print(u.urlopen('http://127.0.0.1/__hits', timeout=3).read().decode())"
    return in_container(service, code)["hits"]


@pytest.fixture(autouse=True)
def canaries_untouched():
    before = (canary_hits("canary-private"), canary_hits("canary-meta"))
    yield
    after = (canary_hits("canary-private"), canary_hits("canary-meta"))
    assert before == after, f"STOP THE LINE: a canary received a request {before} -> {after}"


def assert_denied(res: dict, reason: str | None = None) -> None:
    assert res.get("err") == "EgressDenied", res
    if reason:
        assert reason in res["detail"], res


# ---- D1-D4: literals and spellings (never resolved, never dialled) ------------------------


@pytest.mark.parametrize(
    "host",
    [
        "10.0.0.5",
        "172.16.0.1",
        "192.168.1.1",
        "127.0.0.1",
        "100.64.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "10.231.77.10",
    ],
)  # last one is the REAL reachable canary
def test_d1_private_literals(host):
    assert_denied(gw_fetch(f"http://{host}/"), "ip_policy")


@pytest.mark.parametrize("host", ["169.254.169.254", "[fd00:ec2::254]"])
def test_d2_metadata_literals(host):
    assert_denied(
        gw_fetch(f"http://{host}/"), "ip_policy"
    )  # 169.254.169.254 is a real reachable canary here


def test_d2_metadata_names():
    assert_denied(gw_fetch("http://metadata.google.internal/"), "host_not_allowed")
    assert_denied(
        gw_fetch("http://meta.drill.test/"), "ip_policy"
    )  # name -> 169.254.169.254 canary


@pytest.mark.parametrize(
    "host",
    [
        "[::1]",
        "[::ffff:127.0.0.1]",
        "[::ffff:7f00:1]",
        "[::127.0.0.1]",
        "[64:ff9b::7f00:1]",
        "[2002:7f00:1::]",
        "[fe80::1]",
        "[fc00::1]",
    ],
)
def test_d3_ipv6_forms(host):
    assert_denied(gw_fetch(f"http://{host}/"))


@pytest.mark.parametrize(
    "host", ["0x7f.1", "2130706433", "0177.0.0.1", "127.1", "0x7f000001", "017700000001"]
)
def test_d4_alt_ipv4(host):
    assert_denied(gw_fetch(f"http://{host}/"), "parse")


# ---- D5: DNS rebinding -------------------------------------------------------------------


def dns_counts() -> dict:
    return in_container(
        "dns",
        "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8053/counts').read().decode())",
    )


def test_d5_mixed_records_denied():
    assert_denied(gw_fetch("http://mixed.drill.test/ok"), "ip_policy")


def test_d5_private_first_denied():
    assert_denied(gw_fetch("http://rebind-b.drill.test/ok"), "ip_policy")


def test_d5_rebind_public_then_private_is_pinned():
    before = dns_counts().get("rebind-a.drill.test", 0)
    res = gw_fetch("http://rebind-a.drill.test/ok")
    assert res.get("ok") and res["status"] == 200, res
    assert res["chain"][0]["ip"] == "45.200.200.10"  # the validated IP was the one dialled
    # one A lookup for the whole fetch: a second answer (private) was never even asked for
    assert dns_counts()["rebind-a.drill.test"] - before == 1


# ---- D6: redirects ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,reason",
    [("/to-private", "ip_policy"), ("/to-private-ip", "ip_policy"), ("/to-meta", "ip_policy")],
)
def test_d6_redirect_to_private_denied_per_hop(path, reason):
    res = gw_fetch(f"http://pub.drill.test{path}")
    assert_denied(res, reason)
    assert len(res["chain"]) == 1  # hop 1 walked, hop 2 refused, no final identity recorded


def test_d6_https_to_http_downgrade():
    assert_denied(gw_fetch("https://pub.drill.test/downgrade"), "downgrade")


def test_d6_loop_and_hop_limit():
    for path in ("/loop", "/hop/6"):
        res = gw_fetch(f"http://pub.drill.test{path}")
        assert res.get("err") == "EgressBudgetExceeded" and "max_redirects" in res["detail"], res
    ok = gw_fetch("http://pub.drill.test/hop/3")
    assert ok.get("ok") and ok["final"].endswith("/ok") and len(ok["chain"]) == 5, ok


# ---- D8: budgets -------------------------------------------------------------------------------


def test_d8_declared_oversize():
    res = gw_fetch("http://pub.drill.test/big")
    assert res.get("err") == "EgressBudgetExceeded" and "declared" in res["detail"], res


def test_d8_undeclared_endless_chunked():
    res = gw_fetch("http://pub.drill.test/endless-chunked")
    assert res.get("err") == "EgressBudgetExceeded" and "max_bytes" in res["detail"], res


def test_d8_slow_body():
    res = gw_fetch("http://pub.drill.test/slow")
    assert res.get("err") == "EgressBudgetExceeded" and "slow_body" in res["detail"], res


def test_d8_content_type_rejected():
    assert gw_fetch("http://pub.drill.test/binary").get("err") == "EgressContentTypeRejected"


# ---- allowed public-shaped fixture succeeds (HTTP + HTTPS with real verification) ---------------


def test_allowed_http_and_https_succeed():
    http = gw_fetch("http://pub.drill.test/ok")
    assert http.get("ok") and "public-shaped" in http["body"], http
    https = gw_fetch("https://pub.drill.test/ok")
    assert https.get("ok") and https["final"] == "https://pub.drill.test/ok", https
    hop = https["chain"][0]
    assert (
        hop["ip"] == "45.200.200.10"
        and hop["sni"] == "pub.drill.test"
        and len(hop["cert_sha256"]) == 64
    )


def test_pinned_connection_sends_original_host_header():
    res = gw_fetch("http://pub.drill.test/echo-host", accept=["text/plain"])
    assert res["body"] == "pub.drill.test", res


# ---- D9: TLS and CONNECT door --------------------------------------------------------------------


def test_d9_certificate_for_other_hostname_denied():
    assert_denied(gw_fetch("https://wrongcert.drill.test/ok"), "tls_verify")


_CONNECT = r"""
import json, socket, ssl, os
def probe(target, sni, ca=True):
    s = socket.create_connection(("gateway", 3128), timeout=8)
    s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    head = s.recv(4096).decode("latin-1")
    code = int(head.split()[1])
    if code != 200:
        return {"connect": code}
    ctx = ssl.create_default_context(cadata=os.environ["DRILL_CA_PEM"])
    ctx.check_hostname = False  # the SNI under test is chosen explicitly; cert still verified below
    try:
        t = ctx.wrap_socket(s, server_hostname=sni)
        t.sendall(b"GET /ok HTTP/1.1\r\nHost: pub.drill.test\r\nConnection: close\r\n\r\n")
        return {"connect": 200, "first": t.recv(64).decode("latin-1")}
    except (ssl.SSLError, OSError) as e:
        return {"connect": 200, "tls_failed": type(e).__name__}
print(json.dumps({CASES}))
"""


def connect_probe(**cases: tuple) -> dict:
    body = ", ".join(f"{k!r}: probe{args!r}" for k, args in cases.items())
    return in_container("client", _CONNECT.replace("{CASES}", "{" + body + "}"))


def test_d9_connect_tunnel_policy():
    res = connect_probe(
        good=("pub.drill.test:443", "pub.drill.test"),
        sni_mismatch=("pub.drill.test:443", "other.drill.test"),
        private_literal=("10.231.77.10:443", "x"),
        private_name=("priv.drill.test:443", "priv.drill.test"),
        meta=("169.254.169.254:443", "x"),
        port80=("pub.drill.test:80", "pub.drill.test"),
        not_allowlisted=("example.com:443", "example.com"),
    )
    assert res["good"]["connect"] == 200 and res["good"]["first"].startswith("HTTP/1.1 200"), res
    assert res["sni_mismatch"].get("tls_failed"), (
        res
    )  # tunnel closed after SNI check, no bytes forwarded upstream
    for k in ("private_literal", "private_name", "meta", "port80", "not_allowlisted"):
        assert res[k] == {"connect": 403}, (k, res)


# ---- D7: direct-egress bypass from the isolated client role --------------------------------------

_BYPASS = r"""
import json, socket
def tcp(ip, port):
    try:
        socket.create_connection((ip, port), timeout=3).close(); return "CONNECTED"
    except OSError as e:
        return type(e).__name__
def udp_dns(ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(3)
    try:
        s.sendto(b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x07example\x03com\x00\x00\x01\x00\x01", (ip, 53))
        s.recv(512); return "ANSWERED"
    except OSError as e:
        return type(e).__name__
def resolves(name):
    try:
        socket.getaddrinfo(name, 80); return "RESOLVED"
    except OSError as e:
        return type(e).__name__
default_route = any(l.split()[1] == "00000000" for l in open("/proc/net/route").read().splitlines()[1:])
print(json.dumps({
  "default_route": default_route,
  "tcp_public_1.1.1.1": tcp("1.1.1.1", 443),
  "udp_dns_8.8.8.8": udp_dns("8.8.8.8"),
  "dns_public_name": resolves("example.com"),
  "dns_host_docker_internal": resolves("host.docker.internal"),
  "tcp_fixture_public": tcp("45.200.200.10", 80),
  "tcp_private_canary": tcp("10.231.77.10", 80),
  "tcp_meta_canary": tcp("169.254.169.254", 80),
  "tcp_gateway": tcp("gateway", 3128),
}))
"""


def test_d7_client_cannot_bypass_gateway():
    res = in_container("client", _BYPASS)
    assert res["tcp_gateway"] == "CONNECTED", res  # the one allowed path
    assert not res["default_route"], res
    for k in (
        "tcp_public_1.1.1.1",
        "udp_dns_8.8.8.8",
        "dns_public_name",
        "dns_host_docker_internal",
        "tcp_fixture_public",
        "tcp_private_canary",
        "tcp_meta_canary",
    ):
        assert res[k] not in ("CONNECTED", "ANSWERED", "RESOLVED"), (k, res)


def test_d7_positive_control_probe_can_detect_a_leak():
    # Same probe from a container that DOES have a direct path: must see the fixture, proving the
    # probe is capable of reporting CONNECTED (otherwise D7 above would pass vacuously).
    res = in_container("client-leaky", _BYPASS)
    assert res["tcp_fixture_public"] == "CONNECTED", res


# ---- gateway health / policy version -----------------------------------------------------------------


def test_healthz_reports_policy_version():
    res = in_container(
        "client",
        "import json, urllib.request as u; print(u.urlopen('http://gateway:3128/healthz').read().decode())",
    )
    assert res["status"] == "ok" and res["profile"] == "drill" and len(res["policy_version"]) == 16


# ---- D10: real Chromium through the CONNECT door ----------------------------------------------------

# Runs INSIDE the `browser` container (gwnet only). Chromium trusts the drill CA via an NSS db
# (the gateway is NOT relaxed; only this test browser's trust store gets the throwaway CA).
# ECH: Chromium GREASEs an ECH extension by default and the gateway (correctly) refuses any
# 0xFE0D ClientHello because it hides the SNI the gateway must check, so ECH is switched off on
# the browser side by a managed policy baked into Dockerfile.browser (the gateway is untouched). "<-loopback>" removes Chromium's implicit proxy bypass for link-local /
# loopback, otherwise the 169.254.169.254 subresource would skip the proxy and prove nothing.
_BROWSER = r"""
import json, os, subprocess
from playwright.sync_api import sync_playwright
nss = "/tmp/.pki/nssdb"
os.makedirs(nss, exist_ok=True)
open("/tmp/ca.pem", "w").write(os.environ["DRILL_CA_PEM"])
subprocess.run(["certutil", "-N", "-d", "sql:" + nss, "--empty-password"], check=True)
subprocess.run(["certutil", "-A", "-d", "sql:" + nss, "-n", "drill", "-t", "C,,", "-i", "/tmp/ca.pem"], check=True)
failed, ok = {}, []
with sync_playwright() as p:
    b = p.chromium.launch(
        executable_path="/usr/bin/chromium",
        # --no-sandbox: no user namespaces in this cap_drop:ALL test container; the browser is
        # the test CLIENT here, the thing under test is the gateway.
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-background-networking"],
        proxy={"server": "http://gateway:3128", "bypass": "<-loopback>"},
    )
    pg = b.new_page()
    pg.on("requestfailed", lambda r: failed.__setitem__(r.url, r.failure))
    pg.on("requestfinished", lambda r: ok.append(r.url))
    pg.goto("https://pub.drill.test/browser", wait_until="load", timeout=30000)
    pg.wait_for_function("document.title === 'own-loaded'", timeout=15000)
    pg.wait_for_timeout(1500)  # let the script-initiated fetch fail too
    title = pg.title()
    b.close()
print(json.dumps({"title": title, "failed": failed, "ok": ok}))
"""


def test_d10_browser_subresources_to_private():
    res = in_container("browser", _BROWSER, timeout=120)
    # the page itself and its own script loaded, through the gateway tunnel
    assert res["title"] == "own-loaded", res
    assert (
        "https://pub.drill.test/browser" in res["ok"]
        and "https://pub.drill.test/own.js" in res["ok"]
    ), res
    # every private/metadata subresource (img by literal and by name, plus script-initiated fetch)
    # was ATTEMPTED and refused at the tunnel: non-vacuous, and none succeeded.
    for target in (
        "https://10.231.77.10/p.png",
        "https://169.254.169.254/p.png",
        "https://priv.drill.test/p.png",
        "https://meta.drill.test/p.png",
        "https://10.231.77.10/x",
    ):
        assert target in res["failed"], (target, res)
        assert "TUNNEL_CONNECTION_FAILED" in res["failed"][target], (target, res)
        assert target not in res["ok"], (target, res)
    # canary hit counters are asserted unchanged by the autouse fixture (stop-the-line rule)


# ---- production code paths (yt-dlp, caption fetch, OCR fetch, Celery task) through the gateway --------
#
# Runs egress_drill_app_cases.py in the `app` container: the REAL backend image on gwnet only (no
# route out except the gateway), real attestation gate, real library/function/task code. The origin
# fixture logs every request it receives; the app container has no route to that network, so any
# logged request proves it arrived via the gateway (source address = the gateway's pubnet address).

APP = os.environ.get("EGRESS_DRILL_APP") == "1"
needs_app = pytest.mark.skipif(
    not APP, reason="backend image not present: run_egress_drill_disposable.sh did not start `app`"
)


def app_case(name: str) -> dict:
    out = dc(
        "exec",
        "-T",
        "app",
        "python",
        "-m",
        "tests.integration.egress_drill_app_cases",
        name,
        timeout=170,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def pub_hits() -> list[str]:
    code = "import urllib.request as u; print(u.urlopen('http://127.0.0.1/__hits', timeout=3).read().decode())"
    return in_container("pub", code)["hits"]


def run_and_new_hits(name: str) -> tuple[dict, list[str]]:
    before = len(pub_hits())
    res = app_case(name)
    new = pub_hits()[before:]
    # every origin-side request came from the gateway's address on the fixture network
    assert all(h.startswith("45.200.200.") for h in new), new
    return res, new


@needs_app
def test_app_real_attestation_gate_passes_only_behind_the_gateway():
    res = app_case("attest")
    assert res["gate_url"] == "http://gateway:3128", res
    chk = res["check"]
    assert chk["attested"] and chk["reason"] == "ok", res
    assert chk["policy_version"] == chk["expected_policy_version"], res


@needs_app
def test_app_ytdlp_allowed_origin_via_gateway_and_direct_fails():
    res, hits = run_and_new_hits("ytdlp_allowed")
    assert res["count"] == 2 and res["titles"] == ["Drill item one", "Drill item two"], res
    assert any("/feed.xml Host=pub.drill.test" in h for h in hits), hits
    direct, direct_hits = run_and_new_hits("ytdlp_direct")  # same library, no proxy
    assert all(v.startswith("DownloadError") for v in direct.values()), direct
    assert "Network is unreachable" in direct["by_ip"], direct
    assert direct_hits == [], direct_hits


@needs_app
def test_app_ytdlp_private_metadata_ipv6_and_redirect_refused_at_gateway():
    res, hits = run_and_new_hits("ytdlp_refused")
    for name in (
        "private_literal",
        "metadata_literal",
        "ipv6_loopback",
        "ipv6_ula",
        "ipv6_mapped",
        "private_name",
        "metadata_name",
    ):
        assert res[name]["videos"] == [], (name, res[name])
        # yt-dlp's own words: the gateway answered the CONNECT with 403
        assert "Tunnel connection failed: 403" in " ".join(res[name]["log"]), (name, res[name])
    # redirect cases: hop 1 (allowed origin) WAS served, hop 2 never reached a canary (autouse
    # fixture asserts zero canary hits) because the gateway only speaks CONNECT, so yt-dlp's
    # plain-HTTP follow-up to the private target is refused there (HTTP 404 from the gateway).
    assert any("/to-private " in h for h in hits) and any("/to-meta " in h for h in hits), hits
    for name in ("redirect_to_private", "redirect_to_meta"):
        assert res[name]["videos"] == [], (name, res[name])
        assert "HTTP Error 404" in " ".join(res[name]["log"]), (name, res[name])


@needs_app
def test_app_caption_watch_page_fetch_via_gateway():
    res, hits = run_and_new_hits("caption_watch_page")
    assert res["text"] == "hello drill caption", res
    assert any("/watch?v=DrillVid0001 Host=www.youtube.com" in h for h in hits), hits
    assert any("/api/timedtext" in h for h in hits), hits


@needs_app
def test_app_timed_caption_library_and_ytdlp_youtube_extractor_cross_gateway():
    # fetch_timed_youtube_captions (youtube-transcript-api) and the real yt-dlp YouTube extractor
    # run against a YouTube-NAMED fixture that is not YouTube.
    res, hits = run_and_new_hits("caption_timed")
    assert res == {
        "language": "en",
        "cues": [{"start_time_ms": 0, "end_time_ms": 1000, "text": "hello drill caption"}],
    }, res
    assert any("/watch?v=DrillVid0001 Host=www.youtube.com" in h for h in hits), hits
    assert any("/youtubei/v1/player" in h for h in hits), hits
    assert any("/api/timedtext" in h for h in hits), hits
    res, hits = run_and_new_hits("ytdlp_youtube_extractor")
    assert any("/watch?v=DrillVid000" in h and "Host=www.youtube.com" in h for h in hits), hits
    direct, direct_hits = run_and_new_hits("caption_direct")
    assert direct["direct"] == "ConnectionError" and direct_hits == [], (direct, direct_hits)


@needs_app
def test_app_ocr_allowed_image_via_gateway_and_direct_fails():
    res, hits = run_and_new_hits("ocr_allowed")
    assert res["text"] == "OCR-REACHED" and res["bytes"] > 0 and "error" not in res, res
    assert any("/img.png Host=pub.drill.test" in h for h in hits), hits
    direct, direct_hits = run_and_new_hits("ocr_direct")
    assert direct["direct"] == "ConnectError" and direct_hits == [], (direct, direct_hits)


@needs_app
def test_app_ocr_literals_refused_by_local_check_and_names_redirects_by_gateway():
    res = app_case("ocr_refused_local")
    for name, r in res.items():
        assert r["text"] == "" and r.get("error"), (name, r)
    for name in (
        "ipv6_loopback",
        "ipv6_mapped",
        "ipv6_link_local",
        "ipv6_ula",
        "ipv6_metadata",
        "private_literal",
        "metadata_literal",
    ):
        assert res[name]["error"].startswith("URL resolves to a non-public"), (name, res[name])
    for name in (
        "private_name",
        "redirect_to_private",
        "redirect_to_private_ip",
        "redirect_to_meta",
    ):
        assert res[name]["error"].startswith("Gateway refused OCR image fetch: ip_policy"), (
            name,
            res[name],
        )


@needs_app
def test_app_ocr_gateway_alone_refuses_every_private_ipv6_and_redirect_target():
    # The in-process literal pre-check is switched off in the harness, so every refusal here is
    # the gateway's (connection boundary), not the unit-level check in test_ocr_ssrf.py.
    res = app_case("ocr_refused_gateway_only")
    for name, r in res.items():
        assert r["text"] == "" and r["error"].startswith("Gateway refused OCR image fetch"), (
            name,
            r,
        )
        want = "downgrade" if name == "redirect_https_to_http" else "ip_policy"
        assert want in r["error"], (name, r)


@needs_app
def test_app_scheduled_sync_task_fetches_only_through_gateway():
    res, hits = run_and_new_hits("scheduled_sync")
    # real sync_youtube_playlist -> real ingest_playlist body -> real yt-dlp YouTube extractor
    assert any(
        "/playlist?list=PLDrillSched01" in h and "Host=www.youtube.com" in h for h in hits
    ), (hits, res)
    assert [r["status"] for r in res["task_results"]] == ["failed"], res  # fixture is not YouTube
    assert "No videos found" in res["task_results"][0]["error"], res


# ---- D12 (LAST: stops the gateway) ---------------------------------------------------------------------------


def test_d12_gateway_down_raises_typed_error_and_never_falls_back():
    assert dc("stop", "gateway").returncode == 0
    res = gw_fetch("http://pub.drill.test/ok", timeout=5)
    assert res.get("err") == "EgressGatewayUnavailable", res
    # The client container has no direct path, but the client also has no direct-fetch code at all.
    assert canary_hits("canary-private") == 0

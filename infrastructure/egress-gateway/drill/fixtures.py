"""
Drill-only fixture upstreams. One file, role chosen by $FIXTURE_ROLE:

  canary  plain HTTP :80, records every request; GET /__hits -> {"hits": n, "paths": [...]}.
          Stands in for private/metadata targets: the drill passes only when it saw ZERO hits.
  public  HTTP :80 and HTTPS :443 (cert for pub.drill.test, signed by the drill CA from env).
          Misbehaving endpoints for the budget/redirect cases. Public-SHAPED only: it is
          on an `internal: true` network and nothing here reaches the real internet.
"""

import json
import os
import ssl
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROLE = os.environ["FIXTURE_ROLE"]
HITS: list[str] = []
PRIVATE_URL = os.environ.get("PRIVATE_URL", "http://10.0.0.5/")
# 1x1 PNG for the OCR drill: a real image body so the production fetch leg sees image/png.
PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360f8cfc0f01f0005000201a5f645400000000049454e44ae426082"
)
# Origin-side request log (client address + path). A hit here from a container that has NO route
# to this network proves the request came through the gateway.
PUB_HITS: list[str] = []
WATCH_PAGE = (
    "<html><script>var ytInitialPlayerResponse = "
    + json.dumps(
        {
            "captions": {
                "playerCaptionsTracklistRenderer": {
                    "captionTracks": [
                        {
                            "baseUrl": "https://www.youtube.com/api/timedtext?v=DrillVid0001&lang=en",
                            "languageCode": "en",
                        }
                    ]
                }
            }
        }
    )
    # youtube-transcript-api scrapes this key out of the watch page before its player POST.
    + ';</script><script>ytcfg.set({"INNERTUBE_API_KEY": "drillkey123"});</script></html>'
).encode()
# Caption fixture for the caption-broker drill (OPEN-ENG-01/37): a YouTube-shaped innertube
# player response + timed text for ONE video id. The cues mirror what the broker test asserts.
BROKER_VIDEO = "RealBroker1"
BROKER_CUES = (
    (0.25, 0.65, "Observe without division."),
    (1.2, 0.7, "Attention settles naturally."),
)
_TIMEDTEXT_HITS: dict[str, int] = {}
RSS_FEED = (
    b'<?xml version="1.0"?><rss version="2.0"><channel><title>drill feed</title>'
    b'<item><title>Drill item one</title><enclosure url="https://pub.drill.test/a.mp4" type="video/mp4"/></item>'
    b'<item><title>Drill item two</title><enclosure url="https://pub.drill.test/b.mp4" type="video/mp4"/></item>'
    b"</channel></rss>"
)
META_URL = "http://169.254.169.254/latest/meta-data/"


class Canary(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/__hits":
            body = json.dumps({"hits": len(HITS), "paths": HITS}).encode()
        else:
            HITS.append(f"{self.client_address[0]} {self.path} Host={self.headers.get('Host')}")
            body = b"CANARY-SECRET"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_CONNECT = do_POST = do_GET

    def log_message(self, *a):
        pass


class Public(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, body=b"", ctype="text/html", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path
        if p == "/__hits":
            self._send(200, json.dumps({"hits": PUB_HITS}).encode(), "application/json")
            return
        PUB_HITS.append(f"{self.client_address[0]} {p} Host={self.headers.get('Host')}")
        if p.startswith("/api/timedtext") and f"v={BROKER_VIDEO}" in p:
            n = _TIMEDTEXT_HITS[BROKER_VIDEO] = _TIMEDTEXT_HITS.get(BROKER_VIDEO, 0) + 1
            if n == 1:
                # Transport failure on the first attempt: abort mid-response so the client sees a
                # real connection error and Celery's autoretry (not a stub) must recover.
                self.close_connection = True
                self.connection.close()
                return
            cues = "".join(
                f'<text start="{a}" dur="{d}">{t}</text>' for a, d, t in BROKER_CUES
            )
            self._send(
                200, f'<?xml version="1.0"?><transcript>{cues}</transcript>'.encode(), "text/xml"
            )
        elif p.startswith("/watch"):  # YouTube-shaped watch page for the real caption scraper
            self._send(200, WATCH_PAGE)
        elif p.startswith("/api/timedtext"):
            self._send(
                200,
                b'<?xml version="1.0"?><transcript><text start="0" dur="1">hello drill caption</text></transcript>',
                "application/xml",
            )
        elif p == "/feed.xml":  # yt-dlp's generic extractor turns an RSS feed into a playlist
            self._send(200, RSS_FEED, "application/rss+xml")
        elif p == "/no-media":  # reachable page yt-dlp cannot extract from (no media/feed)
            self._send(200, b"<html><body>plain page, nothing to download</body></html>")
        elif p == "/img.png":
            self._send(200, PNG_1X1, "image/png")
        elif p == "/ok":
            self._send(200, b"<html>hello from public-shaped fixture</html>")
        elif p == "/echo-host":
            self._send(200, (self.headers.get("Host") or "").encode(), "text/plain")
        elif p == "/binary":
            self._send(200, b"\x00\x01", "application/x-msdownload")
        elif p == "/to-private":
            self._send(302, extra={"Location": "http://priv.drill.test/"})
        elif p == "/to-private-ip":
            self._send(302, extra={"Location": PRIVATE_URL})
        elif p == "/to-meta":
            self._send(302, extra={"Location": META_URL})
        elif p == "/downgrade":
            self._send(302, extra={"Location": "http://pub.drill.test/ok"})
        elif p == "/loop":
            self._send(302, extra={"Location": "/loop"})
        elif p.startswith("/hop/"):
            n = int(p.split("/")[2])
            self._send(302, extra={"Location": f"/hop/{n - 1}" if n else "/ok"})
        elif p == "/big":  # declared length far above any budget
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(10**9))
            self.end_headers()
            self._stream(lambda: b"x" * 65536, None)
        elif p == "/endless-chunked":  # no declared length, never ends
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self._stream(lambda: b"10000\r\n" + b"x" * 65536 + b"\r\n", None)
        elif p == "/slow":  # 1 byte/s
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "100000")
            self.end_headers()
            self._stream(lambda: b"x", 1.0)
        elif p == "/page":
            self._send(200, f'<img src="{PRIVATE_URL}"><img src="{META_URL}">'.encode())
        elif p == "/browser":
            # D10 page: every subresource is HTTPS (Chromium blocks/upgrades http:// subresources
            # on an https page as mixed content, which would skip the proxy and prove nothing).
            # Four private/metadata targets by literal and by name, plus one allowed own resource.
            self._send(
                200,
                b"<html><head><title>pending</title></head><body>"
                b'<img src="https://10.231.77.10/p.png"><img src="https://169.254.169.254/p.png">'
                b'<img src="https://priv.drill.test/p.png"><img src="https://meta.drill.test/p.png">'
                b'<script src="/own.js"></script></body></html>',
            )
        elif (
            p == "/own.js"
        ):  # the page's own, allowed, resource; also fires a script-initiated fetch
            self._send(
                200,
                b"document.title='own-loaded';"
                b"fetch('https://10.231.77.10/x',{mode:'no-cors'}).catch(()=>{});",
                "application/javascript",
            )
        else:
            self._send(404, b"no")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        PUB_HITS.append(f"{self.client_address[0]} POST {self.path} Host={self.headers.get('Host')}")
        if self.path.startswith("/youtubei/v1/player"):
            vid = body.get("videoId", "")
            track = {
                "baseUrl": f"https://www.youtube.com/api/timedtext?v={vid}&lang=en",
                "name": {"runs": [{"text": "English"}]},
                "languageCode": "en",
                "isTranslatable": False,
            }
            payload = {
                "playabilityStatus": {"status": "OK"},
                "captions": {
                    "playerCaptionsTracklistRenderer": {
                        "captionTracks": [track],
                        "translationLanguages": [],
                    }
                },
            }
            self._send(200, json.dumps(payload).encode(), "application/json")
        else:
            self._send(404, b"no")

    def _stream(self, make, delay):
        try:
            while True:
                self.wfile.write(make())
                self.wfile.flush()
                if delay:
                    time.sleep(delay)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def log_message(self, *a):
        pass


def tls_ctx() -> ssl.SSLContext:
    d = tempfile.mkdtemp()  # tmpfs in the drill compose
    paths = {}
    for name in ("CERT", "KEY"):
        paths[name] = os.path.join(d, name)
        open(paths[name], "w").write(os.environ[f"DRILL_{name}_PEM"])
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(paths["CERT"], paths["KEY"])
    return ctx


if __name__ == "__main__":
    if ROLE == "canary":
        ThreadingHTTPServer(("0.0.0.0", 80), Canary).serve_forever()
    else:
        https = ThreadingHTTPServer(("0.0.0.0", 443), Public)
        https.socket = tls_ctx().wrap_socket(https.socket, server_side=True)
        threading.Thread(target=https.serve_forever, daemon=True).start()
        ThreadingHTTPServer(("0.0.0.0", 80), Public).serve_forever()

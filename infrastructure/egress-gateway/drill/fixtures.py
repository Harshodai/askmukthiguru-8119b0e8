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
        if p == "/ok":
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

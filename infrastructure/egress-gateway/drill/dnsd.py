"""
Drill-only DNS server (UDP). Answers per-name scripts so rebinding is testable:

  name -> list of "answer sets"; the Nth query for a name gets set N (last one repeats).
  Config is JSON in $DRILL_DNS_ZONE: {"pub.drill.test": [["45.200.200.10"]], ...}
  AAAA always gets an empty NOERROR (glibc then does not wait on it).
  HTTP :8053 GET /counts returns {name: queries} so the drill can prove "resolved once".
"""

import json
import os
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

ZONE = json.loads(os.environ["DRILL_DNS_ZONE"])
COUNTS: dict[str, int] = {}
LOCK = threading.Lock()


def answer(data: bytes) -> bytes:
    tid = data[:2]  # drill DNS answers exactly one question; qdcount is not read
    i, labels = 12, []
    while data[i]:
        labels.append(data[i + 1 : i + 1 + data[i]].decode())
        i += 1 + data[i]
    qname, qtype = ".".join(labels).lower(), struct.unpack(">H", data[i + 1 : i + 3])[0]
    question = data[12 : i + 5]
    ips: list[str] = []
    if qtype == 1 and qname in ZONE:
        with LOCK:
            n = COUNTS.get(qname, 0)
            COUNTS[qname] = n + 1
        sets = ZONE[qname]
        ips = sets[min(n, len(sets) - 1)]
    rcode = 0 if (qname in ZONE) else 3
    rrs = b"".join(
        b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 0, 4) + socket.inet_aton(ip) for ip in ips
    )  # TTL 0
    return tid + struct.pack(">HHHHH", 0x8180 | rcode, 1, len(ips), 0, 0) + question + rrs


class Counts(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(COUNTS).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(
        target=HTTPServer(("0.0.0.0", 8053), Counts).serve_forever, daemon=True
    ).start()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", 53))
    while True:
        data, peer = s.recvfrom(512)
        try:
            s.sendto(answer(data), peer)
        except (IndexError, struct.error):
            pass

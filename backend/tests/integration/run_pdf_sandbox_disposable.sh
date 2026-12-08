#!/usr/bin/env bash
# Real PDF ingestion drill: governed upload -> network-less read-only pdf-sandbox parse -> atomic
# registration in disposable PostgreSQL. Everything is a uniquely named project, torn down on exit.
set -euo pipefail
export PATH="$HOME/.docker/bin:$PATH"

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-pdf-sandbox-$$-$(date +%s)"
base="$(mktemp -d "${TMPDIR:-/tmp}/pdf-sandbox.XXXXXX")"
mkdir "$base/inbox" "$base/outbox"
chmod 777 "$base/inbox" "$base/outbox"  # test runner writes inbox; sandbox uid 10001 writes outbox
export PDF_INBOX_DIR="$base/inbox" PDF_OUTBOX_DIR="$base/outbox"
compose=(
  docker compose --env-file /dev/null --project-name "$project"
  -f "$script_dir/compose.evidence.yml" -f "$script_dir/compose.pdf-sandbox.yml"
)
cleanup() {
  "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
  rm -rf "$base"
}
trap cleanup EXIT INT TERM

"${compose[@]}" up -d --build --wait db editorial-integration-rest pdf-sandbox

# --- Container-level proofs: the parser's own container has no route out and no writable rootfs. ---
sbx() { "${compose[@]}" exec -T pdf-sandbox python3 -I -c "$1"; }
pass=0
refuse() {  # $1 label, $2 python that must FAIL (non-zero exit)
  if sbx "$2" >/dev/null 2>&1; then echo "FAIL: $1 was NOT refused"; exit 1; fi
  echo "ok: $1 refused"; pass=$((pass + 1))
}
refuse "outbound TCP to a public IP" "import socket;s=socket.socket();s.settimeout(3);s.connect(('1.1.1.1',53))"
refuse "DNS resolution" "import socket;socket.getaddrinfo('example.com',443)"
refuse "reaching the db service" "import socket;s=socket.socket();s.settimeout(3);s.connect(('db',5432))"
refuse "writing the root filesystem" "open('/opt/x','w').write('x')"
refuse "writing the read-only inbox" "open('/inbox/x','w').write('x')"
# No route and no non-loopback address means no way out, not merely a firewall rule. Kernel fallback
# tunnel devices (gre0, sit0...) are listed even under network_mode none; they are down and addressless,
# so the proof is "every UP interface is lo, and the routing table is empty", not "only lo exists".
state="$(sbx "
import os
up=[n for n in os.listdir('/sys/class/net') if n!='lo' and os.path.isdir('/sys/class/net/'+n) and open('/sys/class/net/'+n+'/operstate').read().strip() not in ('down','unknown') ]
routes=open('/proc/net/route').read().splitlines()[1:]
v6=[l for l in open('/proc/net/if_inet6').read().splitlines() if not l.endswith(' lo')]
print('up=%s routes=%d v6=%d'%(up,len(routes),len(v6)))
")"
[ "$state" = "up=[] routes=0 v6=0" ] || { echo "FAIL: network state is '$state'"; exit 1; }
echo "ok: no UP interface besides lo, no routes, no non-loopback address"; pass=$((pass + 1))
echo "container proofs passed: $pass"

"${compose[@]}" run --no-deps --rm pdf-tests tests/integration/test_pdf_sandbox_disposable.py -q -p no:cacheprovider

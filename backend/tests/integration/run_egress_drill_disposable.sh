#!/usr/bin/env bash
# Runs the egress drill against a throwaway compose project, then tears it down.
# Touches no existing container/volume/network; needs no internet (all images are
# built FROM the local python:3.12-slim and every drill network is internal). Exception:
# the D10 `browser` image apt/pip-installs Chromium + Playwright at BUILD time (needs the
# internet once, then it is cached); at run time it is on the internal gwnet only.
# Usage: backend/tests/integration/run_egress_drill_disposable.sh [pytest args]
set -euo pipefail
export PATH="$HOME/.docker/bin:$PATH"
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../../.." && pwd)"
COMPOSE="$HERE/compose.egress-drill.yml"
PROJECT="egressdrill-$$-$(date +%s)"   # unique: never collides with a real stack
STAGE="$(mktemp -d)"
dc() { docker compose -p "$PROJECT" -f "$COMPOSE" --profile control --profile app "$@"; }
cleanup() { dc down -v --remove-orphans --rmi local >/dev/null 2>&1 || true; rm -rf "$STAGE"; }
trap cleanup EXIT

# Stage build contexts so the gateway image gets a COPY of egress_policy.py (shared, not forked).
mkdir -p "$STAGE/gateway" "$STAGE/tools"
cp "$ROOT/infrastructure/egress-gateway/Dockerfile" "$ROOT/infrastructure/egress-gateway/gateway.py" "$STAGE/gateway/"
cp "$ROOT/backend/services/egress_policy.py" "$STAGE/gateway/"
cp "$ROOT/infrastructure/egress-gateway/drill/"{Dockerfile,Dockerfile.browser,fixtures.py,dnsd.py} "$STAGE/tools/"
cp "$ROOT/backend/services/egress_gateway_client.py" "$STAGE/tools/"

# Throwaway CA + leaf for pub.drill.test (lives only in this process's env and the staged dir).
C="$STAGE/certs"; mkdir -p "$C"
openssl req -x509 -newkey rsa:2048 -nodes -keyout "$C/ca.key" -out "$C/ca.pem" -days 2 -subj "/CN=drill-ca" \
  -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign" 2>/dev/null
openssl req -newkey rsa:2048 -nodes -keyout "$C/leaf.key" -out "$C/leaf.csr" -subj "/CN=pub.drill.test" 2>/dev/null
printf 'subjectAltName=DNS:pub.drill.test,DNS:www.youtube.com\nbasicConstraints=CA:FALSE\n' > "$C/ext"
openssl x509 -req -in "$C/leaf.csr" -CA "$C/ca.pem" -CAkey "$C/ca.key" -CAcreateserial -out "$C/leaf.pem" -days 2 -extfile "$C/ext" 2>/dev/null
export DRILL_STAGE="$STAGE" DRILL_CA_PEM="$(cat "$C/ca.pem")" DRILL_CERT_PEM="$(cat "$C/leaf.pem")" DRILL_KEY_PEM="$(cat "$C/leaf.key")"

dc up -d --build dns pub canary-private canary-meta gateway client browser
dc up -d client-leaky
# App cases need the existing backend image; never build it here (17 GB, needs the internet).
APP_IMAGE="${DRILL_APP_IMAGE:-backend-backend:latest}"
if docker image inspect "$APP_IMAGE" >/dev/null 2>&1; then
  dc up -d app
  export EGRESS_DRILL_APP=1
else
  echo "WARN: $APP_IMAGE not found: app cases (yt-dlp/caption/OCR/Celery) will SKIP" >&2
fi
for i in $(seq 1 30); do
  dc exec -T client python -c "import urllib.request as u;print(u.urlopen('http://gateway:3128/healthz',timeout=2).read().decode())" 2>/dev/null && break
  sleep 1
done
export EGRESS_DRILL_COMPOSE_PROJECT="$PROJECT" EGRESS_DRILL_COMPOSE_FILE="$COMPOSE"
cd "$ROOT/backend"
.venv/bin/pytest "$HERE/test_egress_drill_disposable.py" -v -p no:cacheprovider "$@"

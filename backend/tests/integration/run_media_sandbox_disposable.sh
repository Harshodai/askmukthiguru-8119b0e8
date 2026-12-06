#!/usr/bin/env bash
# Builds the media sandbox image, starts it under a unique disposable compose project, runs the
# integration test, then tears everything down (trap) including the temp exchange dirs.
set -euo pipefail
export PATH="$HOME/.docker/bin:$PATH"

repo_root="$(cd "$(dirname "$0")/../../.." && pwd)"
compose_file="$repo_root/backend/tests/integration/compose.media-sandbox.yml"
project="media-sandbox-${RANDOM}-$$"
base="$(mktemp -d "${TMPDIR:-/tmp}/media-sandbox.XXXXXX")"
mkdir "$base/inbox" "$base/outbox" "$base/scratch"
chmod 755 "$base/inbox"
chmod 777 "$base/outbox" "$base/scratch"  # sandbox uid 10001 writes outbox; scratch holds reference ffmpeg output
export MEDIA_INBOX_DIR="$base/inbox" MEDIA_OUTBOX_DIR="$base/outbox"

cleanup() {
  docker compose -p "$project" -f "$compose_file" down --volumes --remove-orphans >/dev/null 2>&1 || true
  rm -rf "$base"
}
trap cleanup EXIT

docker compose -p "$project" -f "$compose_file" up -d --build
export MEDIA_SANDBOX_CONTAINER="$(docker compose -p "$project" -f "$compose_file" ps -q media-sandbox)"
export MEDIA_SANDBOX_IMAGE="media-sandbox-test:disp" MEDIA_SANDBOX_SCRATCH="$base/scratch"
cd "$repo_root/backend"
.venv/bin/pytest tests/integration/test_media_sandbox_disposable.py -q -p no:cacheprovider "$@"

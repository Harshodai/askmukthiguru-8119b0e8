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

# Media fixtures are generated here, with the sandbox image's own ffmpeg, instead of being committed
# as binaries: the repo stays free of media files (L-PUBLIC-REPO-1) and the inputs are reproducible.
# Only the two hostile playlists are checked in, because they are small text.
mkdir "$base/fixtures"
chmod 777 "$base/fixtures"
cp "$repo_root/backend/tests/fixtures/media_sandbox/hostile_hls_http.m3u8" \
   "$repo_root/backend/tests/fixtures/media_sandbox/hostile_concat.txt" "$base/fixtures/"
docker run --rm --network none -v "$base/fixtures:/o" --entrypoint sh "$MEDIA_SANDBOX_IMAGE" -c '
set -e; cd /o
V="-f lavfi -i testsrc=size=160x120:rate=10:duration=3"
A="-f lavfi -i sine=frequency=440:duration=3"
ffmpeg -nostdin -v error $V $A -c:v libx264 -c:a aac -ar 44100 -ac 1 -shortest tone_h264_aac.mp4
ffmpeg -nostdin -v error $V $A -c:v libvpx -c:a libopus -ac 1 -shortest tone_vp8_opus.webm
ffmpeg -nostdin -v error $V $A -c:v libx264 -c:a libopus -ac 1 -shortest tone_h264_opus.mkv
ffmpeg -nostdin -v error $A -ar 16000 -ac 1 -c:a pcm_s16le tone_16k_mono.wav
ffmpeg -nostdin -v error $A -ar 44100 -ac 2 -c:a pcm_s16le tone_44k_stereo.wav
# moov is written at the end, so the first 20000 bytes are an mp4 with no index: malformed.
head -c 20000 tone_h264_aac.mp4 > malformed_truncated.mp4
# A valid ftyp box followed by random bytes: looks like mp4, is not.
python3 -c "import os;open(\"malformed_garbage.mp4\",\"wb\").write(bytes.fromhex(\"000000186674797070346d7032000000006d703432000000\")+os.urandom(3000))"
'
export MEDIA_FIXTURE_DIR="$base/fixtures"
cd "$repo_root/backend"
.venv/bin/pytest tests/integration/test_media_sandbox_disposable.py -q -p no:cacheprovider "$@"

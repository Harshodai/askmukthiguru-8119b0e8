#!/usr/bin/env bash
# Run the two-process canonical-to-projection restart drill on disposable services only.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
project="amg-versioned-replay-$$-$(date +%s)"
compose=(
  docker compose --env-file /dev/null --project-name "$project"
  -f "$script_dir/compose.evidence.yml"
)

cleanup() {
  "${compose[@]}" down --volumes --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

export VERSIONED_EVIDENCE_REPLAY=1
"${compose[@]}" up -d --wait db editorial-integration-rest qdrant memgraph chat-redis

# Each command starts a fresh pytest container. The service containers retain only this run's
# tmpfs data, allowing phase two to recover canonical commits from phase one's process exit.
"${compose[@]}" run --no-deps --rm -e VERSIONED_EVIDENCE_REPLAY=1 tests \
  tests/integration/test_versioned_governed_projection_replay.py::test_canonical_commit_is_left_pending_for_a_new_projection_process \
  -q -p no:cacheprovider
"${compose[@]}" run --no-deps --rm -e VERSIONED_EVIDENCE_REPLAY=1 tests \
  tests/integration/test_versioned_governed_projection_replay.py::test_fresh_projection_consumers_resume_correct_and_withdraw_idempotently \
  -q -p no:cacheprovider
"${compose[@]}" run --no-deps --rm -e VERSIONED_EVIDENCE_REPLAY=1 tests \
  tests/integration/test_versioned_governed_projection_replay.py::test_timed_first_person_span_version_tracks_active_release \
  -q -p no:cacheprovider
"${compose[@]}" run --no-deps --rm -e VERSIONED_EVIDENCE_REPLAY=1 tests \
  tests/integration/test_versioned_governed_projection_replay.py::test_dead_letter_is_superseded_only_by_a_strictly_newer_delivery \
  -q -p no:cacheprovider
"${compose[@]}" run --no-deps --rm -e VERSIONED_EVIDENCE_REPLAY=1 tests \
  tests/integration/test_versioned_governed_projection_replay.py::test_enqueue_successor_concurrent_race_supersede_and_memgraph_recovery \
  -q -p no:cacheprovider
"${compose[@]}" run --no-deps --rm -e VERSIONED_EVIDENCE_REPLAY=1 tests \
  tests/integration/test_versioned_governed_projection_replay.py::test_enqueue_successor_link_ordering_leases_and_role_grants \
  -q -p no:cacheprovider

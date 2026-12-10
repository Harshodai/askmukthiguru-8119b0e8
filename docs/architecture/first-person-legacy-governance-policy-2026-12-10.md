# First-person legacy governance policy (2026-12-10)

Owner decision 2026-12-10: "Document + constrain". Served answers do not change.
This file records what the legacy-permissive defaults pass today, the accepted
scope, and what it takes to flip each one. The test
`backend/tests/test_first_person_legacy_policy_20261210.py` pins all of it.

## Accepted scope

- Legacy path: only the frozen P&K corpus (tenant `oneness`, corpus `askmukthiguru`).
- A source that has a registered release is always fenced.
- No new unregistered source may enter a serving collection.

## 1. Legacy fence passes unregistered sources

Code: `backend/services/chat_evidence.py:264` `_fence_legacy_clips`, docstring at
lines 275-282, decision at lines 339-344.

What passes today:

- A clip with no `evidence_id` whose watch URL has no row in `source_releases`
  (for the active corpus) is served. Only registered sources can be blocked.
- A release row counts as registered only if status is `active` or `superseded`,
  or it has `withdrawn_at`. Rows in `pending`, `approved` or `rejected` do not
  register the source, so those sources also pass.
- Rows of another tenant are ignored.

What is blocked: a registered source with no live release. Live means status
`active`, no `withdrawn_at`, `rights_status == "licensed"`. Withdrawn,
un-licensed, and superseded-with-no-active-release sources are refused.

Also blocked: clips naming another tenant or corpus (line 307), a registry
lookup failure (raises `CanonicalRegistryUnavailable`), and a missing registry
client under the governed posture (`_governed_posture`, line 238).

Telemetry (added 2026-12-10, observability only, served answers unchanged): each
legacy clip served without a live registered release increments
`guru_legacy_fence_pass_total{reason}` (`app/metrics.py`) and emits one INFO log
line per reason per minute (`Legacy fence pass without live release: reason=...`).
Reasons: `unregistered` (no `source_releases` row at all), `non_live_only` (only
pending/approved/rejected rows), `other_tenant` (rows exist only for another
tenant). Clips whose source is registered (live or blocked) never count. Pinned by
`test_fence_pass_counter_fires_per_reason`. The separate dev-only warning "Legacy
source fence skipped: canonical registry client not configured" is unchanged.

Exit criteria to make unregistered sources fail closed:

1. The canonical registry holds a release for every source in each serving collection.
2. A registered graded run compares served answers before and after.
3. Owner sign-off.

Flipping changes served answers (sources now unregistered would drop out).

## 2. Canonical adapter is off

Code: `backend/app/config.py:440` `first_person_canonical_adapter_enabled: bool = False`.
Reader: `backend/services/first_person_pipeline.py:6275` calls
`_canonical_adapt_spans` (defined at line 3293) only when the flag is exactly `True`.
Other readers: `first_person_bridge.py:632`, `cache_stage.py:214/594`, `api/first_person.py:417`,
and the strict-provenance check in `chat_evidence.py:225`.

Today with the flag off: served spans are not re-mapped through the registry.
Spans do not need an `evidence_id` or a registry row to be served. When on, any
missing scope, `evidence_id`, active registry row, or mismatch rejects the whole
context. The adapter only tightens; later gates still run.

Exit criteria:

1. Canonical registry populated (active rows with `evidence_id`) for the serving collection.
2. Registered graded run comparison.
3. Owner sign-off.

Flipping changes served answers.

## 3. Legacy centroid speaker records accepted

Code: `backend/app/config.py:376` `first_person_require_voice_method: bool = False`.
Reader: `backend/services/first_person_context_harness.py:315` sets the policy;
line 368 passes `allow_legacy_centroid=not policy.require_voice_method` to
`speaker_write_violations`.

Today: that check runs only inside `if policy.require_speaker_verified`
(line 364). `first_person_require_speaker_verified` is `False` in
`backend/app/config.py:271`. The IaC (`.railway/railway.ts:173`) sets it `true`,
so the live posture depends on the environment. With the speaker gate on and
`require_voice_method` off, a span with a legacy centroid-only verification
record passes. The citation shows "unverified" for a bare flag.

Exit criteria:

1. Every span in the serving collection carries a recorded voice verification method (re-count first).
2. Registered graded run comparison; the config comment records that turning it on costs coverage.
3. Owner sign-off.

Flipping changes served answers.

## 4. Graph expansion off

`backend/app/config.py:434` `first_person_graph_expansion_enabled: bool = False`,
read at `first_person_pipeline.py:3437`. It adds candidates only; it is never
LLM generation. Same flip rule: registered graded run and owner sign-off.

## 5. Personal-KG retrieval signal (off; decisions recorded 2026-12-10)

`personal_kg_retrieval_signal_enabled` stays `False` (pinned in `PRODUCTION_POSTURE`
as `PERSONAL_KG_RETRIEVAL_SIGNAL_ENABLED=false`, commented in `backend/.env.example`,
listed in `QUALITY_FLAGS_OFF`). Retrieval only; never a gate or citation.

- Multipart: `_serve_question_parts` embeds each part from its own text, so the
  expansion built for the whole question does not reach served clips. The turn now
  reports `personal_kg_status="skipped_multipart"` instead of `applied`. Expanding
  per part was not done: it would change served answers.
- Cold-build latency (1.5 s timeout, `KG_TIMEOUT_S`): NOT measured. The local stack
  was up, but a meaningful p50/p95 needs a real consented user's graph and reading
  one would touch private data; an empty-user call only measures the floor.
  Mitigation already exists: `MemoryServiceV2.build_personal_knowledge_graph` keeps a
  60 s TTL cache keyed by (tenant, user, view, limit, query), so a second cache here
  would duplicate it and add cross-user risk. A timeout fails open to the original
  query (`failed`). Measure on a consented test account before enabling.

## Rule for any flip

Each flip changes which answers are served. Run it only through a registered
graded run, then update this file and the pinned test in the same change.

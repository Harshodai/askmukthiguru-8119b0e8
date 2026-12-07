# Railway egress gateway plan (OPEN-ENG-01 / OPEN-ENG-37) — design only, 2026-12-07

**Status:** plan only. No Railway change, deploy or setting was made. Hosted enforcement stays unproven; OPEN-ENG-01/37 stay open. Local evidence: `infrastructure/egress-gateway/VALIDATION-2026-12-07.md`, drill 56/0, caption broker role drill 1 passed.

## Decision this plan hangs on (OPEN-HUM-02, owner)
Can Railway deny a service's direct outbound internet? **Unverified.** The gateway alone is not enforcement: a worker that can still open a socket to the internet bypasses it. The runtime attestation (`services/egress_attestation.py`) is the test: it probes `1.1.1.1:443`, UDP `8.8.8.8:53` and the metadata endpoints directly. If any succeeds the gate stays closed and untrusted ingest fails closed. No flag overrides this. So the plan is safe to prepare: if Railway cannot isolate, nothing opens.

## Target topology (Railway services, one project/environment)
| Service | Role | Network | Notes |
|---|---|---|---|
| `egress-gateway` | Only service allowed public egress | public egress + private network | Image from `infrastructure/egress-gateway/Dockerfile.compose`; profile `untrusted_fetch`; allowlist from `OFFICIAL_ALLOWED_DOMAINS` + YouTube hosts; bind to private-network address only; 256 MB; no volume. |
| `celery-ingest-untrusted` | Consumes only `ingest_untrusted` | private network only, **no public egress** (requires the platform capability above) | `EGRESS_ROLE=ingest_worker`, `EGRESS_GATEWAY_URL=http://egress-gateway.railway.internal:3128`. Start command `celery -A celery_config worker --queues=ingest_untrusted`. |
| existing `celery-worker` | General queues | unchanged | Must NOT list `ingest_untrusted`; `start_railway._CELERY_ALLOWED_QUEUES` already excludes it (test pins this). |
| API | Dispatch only | unchanged | `_require_untrusted_ingest_worker` refuses YouTube ingest unless a consumer exists; the worker re-attests itself per task. |

## Open requirements before any hosted step
1. **Platform capability:** documented, testable way to deny outbound for one service (else needs an external firewall/VPC egress control). Verify read-only first, then by running the attestation from a disposable service in the pre-release environment.
2. **Provider traffic (OPEN-HUM-02 O2):** the isolated worker cannot reach LLM providers or hosted Supabase directly. Either accept routing them through the gateway (design phase 3, `provider` profile, not built) or keep those steps off that worker. Until decided, the worker can only do fetch plus local-store work.
3. **Rights-approved allowlist (OPEN-HUM-03/05):** owner approves hosts before the gateway profile is widened.
4. **State access:** worker needs Redis, Qdrant, Memgraph over the private network only; confirm no public proxy URLs are configured for it.
5. **Observability:** scrape `egress_requests_total`, `egress_denied_total`; alert on any `budget_exceeded` or attestation failure; `celery_queue_length{queue="ingest_untrusted"}` already exported.

## Rollout order (each step needs explicit owner authorization; none taken here)
1. Read-only audit with `scripts/ops/railway_live_audit.py`.
2. Create `egress-gateway` in the pre-release environment; check `/healthz` policy version.
3. Create a throwaway worker with no public egress; run the attestation; record result. If it fails, stop: platform cannot isolate.
4. Create `celery-ingest-untrusted`; run one synthetic playlist against the gateway; confirm origin logs show the gateway as source.
5. Only then consider enabling any real source.

## Rollback
Delete or scale `celery-ingest-untrusted` to 0: dispatch refuses (no consumer) and the task-side gate refuses; nothing falls back to direct fetch. Gateway removal has the same effect.

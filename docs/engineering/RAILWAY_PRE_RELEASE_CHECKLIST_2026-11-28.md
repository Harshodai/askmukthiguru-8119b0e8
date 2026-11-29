# Railway pre-release validation

The project is `resilient-embrace`. The existing `production`-named environment is the pre-release target. On November 29, the app and cron worker were both observed on `53dbb7dc1fbc35c798151358c4c77470ee667441`. At inspection, PR #130 was at `9d1051fbc5d76c1bada5a1c5bf53d0032237a2f3`. Both service sources track `main` with Railway check-suite gating disabled. Treat a merge as a deployment decision. The staged environment patch was left untouched.

## Read-only baseline

- The documented Lovable frontend and Railway app root returned HTTP 200. Railway `/api/healthz` returned HTTP 200 with `status=alive`. The custom API domain is configured in Railway, but it and the apex domain failed to resolve from the verification host. These endpoint observations apply to the deployed baseline.
- The worker was `cronReady` with schedule `0 0 * * *`. Neither the app nor worker had a volume. Redis, Qdrant and Memgraph each reported online with a volume. Managed canonical evidence and editorial media settings were absent by name on both app and worker.
- Supabase reported 165 applied migrations. None of the 13 migration versions introduced by PR #130 appeared in the hosted migration list. `public.canonical_evidence` and `public.editorial_projects` already existed, while `public.evidence_speaker_reviews` and `public.editorial_media_jobs` did not. Reconcile actual object definitions against the migration history on an isolated hosted backup before applying the ordered migrations. Table existence alone does not establish migration compatibility.

## Cutover order

1. Obtain approval for the deployment window, candidate SHA, migration and rollback plan. Record both deployed image digests, the existing staged patch, and the database recovery point. Establish control of automatic deploys before merging.
2. Rehearse all 13 candidate migrations against an isolated backup of the hosted schema, including its preexisting canonical table. Verify table definitions, journal alignment, grants, tenant boundaries, and rollback binary compatibility. Rehearse hosted backup restoration separately.
3. Provision the dedicated governed collection and graph uniqueness constraint. Configure a continuously running worker with a single Beat scheduler. Verify the API and worker can both read the intended media source and deliver the same artifact. Keep retention disabled.
4. Apply approved schema and service configuration in the rehearsed order. Verify both deployed SHAs and protected readiness, then smoke-test signed-in retrieval, rights and withdrawal, queue recovery, and editorial approval and delivery using isolated synthetic data. Check error, queue, and latency metrics.
5. If verification fails, stop new rollout and render jobs and return both binaries and configuration to the rehearsed rollback target. Preserve withdrawal exclusions and use the documented recovery point if the migration requires data restoration.


## Candidate configuration

- [ ] Record the candidate Git SHA, image digests, active app and worker deployment IDs, schema versions, and last known good rollback target before any change.
- [ ] Confirm `DEFAULT_TENANT_ID` and `DEFAULT_CORPUS_ID` match the intended data scope. Configure an explicit dedicated governed Qdrant collection with the correct named vectors, dimensions and payload filters.
- [ ] Verify PostgreSQL/PostgREST credentials and grants without printing values. Have app and worker point to the same intended registry, graph, and broker. Confirm Memgraph uniqueness and Neo4j compatibility behavior on the installed version.
- [ ] Verify the planned values for `CANONICAL_EVIDENCE_COLLECTION`, `CANONICAL_EVIDENCE_DOCUMENT_INTAKE_ENABLED`, `CANONICAL_EVIDENCE_TIMED_CAPTION_INTAKE_ENABLED`, `CANONICAL_EVIDENCE_OKF_PROJECTION_ENABLED`, `CANONICAL_EVIDENCE_MEMGRAPH_PROJECTION_ENABLED`, `CANONICAL_CHAT_LOCAL_ENABLED` and `EDITORIAL_PERSISTENCE_ENABLED`. Keep intake opt-in and retention disabled with both TTLs unset.
- [ ] Choose and test durable media access. The API and render worker currently exchange source and artifact paths under `EDITORIAL_MEDIA_ROOT`. Neither active service has a mount. Separate service-local volumes cannot satisfy that path contract by themselves. Validate a single media service with both operations or an authenticated shared storage implementation. [Railway volumes guide](https://docs.railway.com/volumes)
- [ ] Verify a continuously running worker subscribed to the outbox and editorial queues and one Beat scheduler. The current cron worker is idle between runs. Test immediate wake, scheduled recovery, retries and worker termination while a render lease is held.

## Migration and smoke

- [ ] Rehearse the full ordered migration set on a verified backup in isolation, including tenant-scoped history, WhatsApp consent, evidence outbox, indexed releases, media and timed captions. Check row counts, grants, RLS, index/constraint readiness, and no tenant inference for historical history rows.
- [ ] After authorization to deploy and migrate, verify the intended SHA on both services. Require `/api/healthz` to return 2xx, then check protected dependency health and `/api/ready`. Railway deployment health alone covers startup only. [Railway healthchecks](https://docs.railway.com/deployments/healthchecks)
- [ ] Run synthetic signed-in batch and streaming chat, SSE resume after withdrawal, consent and tenant switching, author and independent AAL2 reviewer, render retry, MP4/VTT/SRT/JSON authorization, and revocation after an artifact exists.
- [ ] Capture load, queue lag, service failure, recovery and alert evidence. Prove an encrypted scheduled backup restores against the intended hosted topology.

## Rollback

- [ ] Rehearse app and worker rollback to the recorded deployment and configuration, including broker/Beat compatibility. Preserve snapshots and queues. Review additive migration compatibility before switching binaries.
- [ ] Restore prior selection and configuration only with authorization. A production setting can enforce canonical retrieval independently of the local flag. A flag flip alone is insufficient proof of a safe rollback.
- [ ] Preserve withdrawn-release exclusions, existing artifacts and tenant data. Verify health, query, withdrawal, job state and metrics after rollback.

No deployment, hosted migration, variable change or retention activation was authorized or performed during this review.

# Railway pre-release validation

The project is `resilient-embrace`. The existing `production`-named environment is the pre-release target. The November 29 read-only lookup returned successful app and worker deployments on `bbfc627124924e01e679ff89c9d169badbf9e007`. Verify the reconciled candidate's migration and media capabilities on that target.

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

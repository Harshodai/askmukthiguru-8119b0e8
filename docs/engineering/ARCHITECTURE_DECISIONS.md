# Governed evidence architecture

## Source lifecycle

PostgreSQL owns the source release, immutable passage, rights decision and span-specific speaker review. A correction registers a new release and keeps the original available for audit. Activating the correction supersedes the prior release. Withdrawal removes serving eligibility immediately and queues downstream reconciliation.

```mermaid
flowchart LR
    Doc[Authorized document] --> Register[Register pending source and passages]
    Register --> Review[Review rights and source]
    Review --> Active[Activate release]
    Active --> PG[(PostgreSQL canonical evidence)]
    PG --> Outbox[Per-store delivery with lease]
    Outbox --> Q[(Qdrant passage index)]
    Outbox --> M[(Memgraph reviewed relationships)]
    Outbox --> O[(OKF reviewed note index)]
    PG --> Resolve[Resolve current passage]
    Q --> Resolve
    M --> Resolve
    O --> Resolve
    Resolve --> Chat[Chat evidence and citations]
    Resolve --> Editorial[Editorial verification]
```

Redis schedules work. The PostgreSQL outbox tracks each delivery and controls retries. Workers reconcile the current release and acknowledge under a lease token. A projection may lag after a source changes, so the chat and editorial consumers read current canonical evidence before use. The disposable recovery drill restores one connected fixture across PostgreSQL, Qdrant, Memgraph and Redis. Hosted scheduled backup recovery and release fingerprints remain open.

## Serving boundaries

- Acute-safety checks precede teaching retrieval. The existing first-person path adds a current release, attribution and passage check at quote assembly. The normal teaching graph uses the shared retrieval harness in production and with explicit local opt-in.
- Queue admission copies the tenant from the verified identity into the Redis job. The worker restores that tenant for retrieval and uses the same identity for cost attribution.
- Graph and OKF return passage identifiers for discovery. Canonical hydration supplies the text and disclosure fields. The test stack uses fixed vectors for reproducible lifecycle checks.
- Editorial research and claim verification use the canonical lookup. A project snapshot and its audit event commit together. A durable approval belongs to the specific script revision. The publish transaction rechecks source rights and speaker decisions.
- Seeker feedback stays scoped to an active consent receipt, tenant and user. Another-example feedback changes candidate order on later eligible turns. The answer still passes its normal relevance and safety checks.
- Media rendering binds an approved script revision to registered assets and render grants. The worker verifies each asset once, then renders the ordered ranges on a shared audio and video clock. It rechecks every source and the script revision before committing the artifact. The artifact endpoint validates the independent preview grants before delivery.

See the [implementation register](IMPLEMENTATION_MASTER_REGISTER.md) for verified journeys and the remaining release conditions, and the [Railway pre-release runbook](RAILWAY_PRERELEASE_RUNBOOK_PR130.md) for verified deployment settings and blocked external operations.

---

## Verified runtime and lifecycle diagrams (actual code on PR #130)

### 1. Current production runtime (`main` @ `53dbb7dc1` + live Railway)

```mermaid
flowchart TB
    Client["Web / Capacitor Client"] -->|HTTPS| API["Railway API: askmukthiguru-8119b0e8 (53dbb7dc1, sleepApplication=true)"]
    API -->|Auth / History| Supa["Supabase PostgreSQL + Auth"]
    API -->|Queue / Cache / Rate Limit| Redis["Railway Redis"]
    API -->|Legacy / First-Person Vector Read| Qdrant["Railway Qdrant (first_person_* / spiritual_wisdom_contextual)"]
    API -->|Graph Discovery| Memgraph["Railway Memgraph"]
    API -->|Generation / Rerank| Providers["OpenRouter / Sarvam / Local ONNX"]
    Cron["Railway Cron 0 0 * * *"] --> Worker["Railway celery-worker (SERVICE_TYPE=celery-on-demand, restartPolicyType=NEVER)"]
    Worker --> Redis
    Worker --> Qdrant
```

### 2. Reconciled candidate target architecture (PR #130 when provisioned)

```mermaid
flowchart TB
    Client["Seeker / AAL2 Editorial UI"] -->|HTTPS + JWT + tenant_id| API["FastAPI API (CANONICAL_EVIDENCE_* + EDITORIAL_MEDIA_*)"]
    API -->|Canonical Registry / RLS / Outbox| PG["Supabase PostgreSQL (20261126*–20261128* migrations)"]
    PG -->|corpus_sync_outbox + lease| Workers["Continuous Celery Worker + Shared Volume"]
    Workers -->|licensed + verified| QdrantGov["Qdrant governed_evidence_* (passage_dense 1024-dim)"]
    Workers -->|reviewed relationships| MemgraphGov["Memgraph w/ PROJECTION_CONSTRAINT"]
    Workers -->|reviewed OKF notes| PG_OKF["PG evidence_okf_reviews Projection"]
    API -->|Chat Harness| Harness["UnifiedEvidenceHarness (fusion + claim_verifier)"]
    Harness --> QdrantGov
    Harness --> MemgraphGov
    Harness --> PG_OKF
    Harness -->|Fresh canonical check| PG
    Workers -->|FFmpeg Render| SharedVol["Shared EDITORIAL_MEDIA_ROOT -> Signed Preview Grants"]
    API --> SharedVol
```

### 3. Data-flow diagram (request -> retrieval -> verification -> persistence)

```mermaid
flowchart LR
    Req["User Query + Verified JWT (tenant_id, user_id)"] --> Cache["CacheCheckStage (Hot / Vector P90 / Scoped Exact / Semantic)"]
    Cache -->|Miss / Stale Citation| Guard["InputGuardrailStage (X38) -> DistressStage -> CircuitBreakerStage"]
    Guard -->|Safe Query| Graph["GraphStage (LangGraph / UnifiedEvidenceHarness)"]
    Graph -->|first_person / legacy| FP["FirstPersonStore / Contract Gate"]
    Graph -->|canonical chat| Multi["Qdrant + Memgraph + OKFDiscovery"]
    Multi -->|evidence_id set| Resolve["PG CanonicalEvidenceRegistry.resolve"]
    Resolve --> Verify["ClaimVerificationService (source_id, attribution, licensed)"]
    Verify --> Gen["Generation + Output Rail + Public Citation / ReleaseManifestPublic"]
    Gen --> Async["PostgreSQL Scoped History + Feedback"]
```

### 4. Ingestion lifecycle

```mermaid
flowchart TD
    In["Document / YouTube Playlist / Timed Captions"] --> Check{"Canonical Flag Enabled?"}
    Check -->|No| Legacy["Legacy ingest/pipeline.py (mixed playlist -> 'partial' -> job 'failed')"]
    Check -->|Yes & tenant_id present| Gate["Canonical Intake (document / timed-caption)"]
    Check -->|Yes & missing tenant_id| Abort["SafeIngestionAbort + corpus_gate_rejections (X40)"]
    Gate -->|Overlap / Gap / Policy Fail| Reject["Record corpus_gate_rejections + mark job failed"]
    Gate -->|Valid| Register["PG register_evidence_* (pending release, immutable spans, audio offsets)"]
```

### 5. Evidence lifecycle (register -> review -> activate -> correction -> withdrawal)

```mermaid
stateDiagram-v2
    [*] --> PendingReview: register_evidence_source()
    PendingReview --> RightsApproved: approve_source_release() + evidence_speaker_reviews
    RightsApproved --> Active: activate_source_release() -> Enqueue corpus_sync_outbox
    Active --> Superseded: activate correction release (original preserved read-only)
    Active --> Withdrawn: withdraw_evidence_release() -> immediate canonical block + outbox delete
    Superseded --> Withdrawn: withdraw_evidence_release()
```

### 6. Runtime harness flow (`UnifiedEvidenceHarness` & `ChatRequestOrchestrator`)

```mermaid
flowchart TD
    Q["Query + Embedding + Scope (tenant_id, corpus_id, knowledge_tags)"] --> Lanes["Parallel Bounded Lookup (store_timeout_s)"]
    Lanes --> L1["QdrantEvidenceAdapter"]
    Lanes --> L2["MemgraphEvidenceAdapter (optional)"]
    Lanes --> L3["GovernedOKFEvidenceAdapter (optional)"]
    L1 & L2 & L3 --> Fusion["EvidenceFusionEngine (dedup by evidence_id, keep fresher source_version)"]
    Fusion --> Canon["PG Canonical Resolution"]
    Canon -->|Canonical PG Unavailable| FailClosed["Abstain: stores_unavailable"]
    Canon -->|Empty + No Optional Faults| EmptyAbstain["Abstain: no_verified_evidence"]
    Canon -->|Active Licensed Spans| TagCheck["Tag Filter (tagless allowed when knowledge_tags empty)"]
    TagCheck --> Disagreement{"Conflicting Active Sources?"}
    Disagreement -->|Yes| Qualify["Status: CONFLICTING_SOURCES_QUALIFIED"]
    Disagreement -->|No| ClaimVerify["ClaimVerificationService -> Response + ReleaseManifestPublic"]
```

### 7. Memory, consent & seeker learning lifecycle

```mermaid
flowchart LR
    Turn["Authenticated Turn (tenant_id, user_id)"] --> Mode{"Incognito Mode?"}
    Mode -->|Yes| NoWrite["Skip Queue/History/Feedback (403 on feedback writes)"]
    Mode -->|No| Consent{"Active Seeker Consent Receipt?"}
    Consent -->|Revoked / Erased| Reset["cascade_erasure.py -> Clear weights; baseline order restored"]
    Consent -->|Active| Feedback["Comprehension Feedback (understood / needs_example)"]
    Feedback --> Adapt["ComprehensionRecoveryService adapts ranking within tenant & user scope"]
    Consent -->|Tenant Swap| Scope["conversations.tenant_id RLS + Frontend chatHistoryScope remount"]
```

### 8. Editorial intelligence workflow (two-actor AAL2)

```mermaid
flowchart TD
    Author["Author (Supabase AAL2)"] --> Project["Create/Update editorial_projects (tenant_id NOT NULL CHECK)"]
    Project --> Research["Server-Authoritative Dossier (503 if canonical store absent)"]
    Research --> Draft["Outline & Script Revision (script_id, claim/evidence map)"]
    Draft --> Reviewer["Separate Reviewer (Supabase AAL2 != Author)"]
    Reviewer -->|409 on stale script_id| Approve["Approve Revision (atomic project + audit snapshot tx)"]
    Approve --> Publish{"Recheck Source Rights & Speaker Decisions"}
    Publish -->|Valid| Published["status=published + script_evidence_status=eligible"]
    Publish -->|Withdrawn| Blocked["Publish / Export Denied"]
```

### 9. Media rendering & delivery workflow

```mermaid
flowchart LR
    Pub["Published Script + Registered Media Assets + Render Grant"] --> Enq["Enqueue editorial_media_jobs & segments"]
    Enq --> Claim["Celery Worker Claims Lease (EDITORIAL_MEDIA_ROOT)"]
    Claim -->|Worker Crashes| Reclaim["Lease Expiry Reclaim"]
    Claim --> FFmpeg["Single/Multi-Clip FFmpeg Render + VTT/SRT/JSON Cues"]
    FFmpeg --> FinalCheck{"Re-verify Sources & Revision Before Commit"}
    FinalCheck -->|Withdrawn| Deny["Deny Playback & Export on Video + Captions"]
    FinalCheck -->|Eligible| Serve["Signed Preview Grant Stream/Download (Retention Disabled Until Owner TTLs)"]
```

### 10. Railway deployment topology & merge trigger (`resilient-embrace` / `production`)

```mermaid
flowchart LR
    PR["GitHub PR #130"] -->|Merge to main| Main["GitHub main Branch (protected=False)"]
    Main -->|Auto-Trigger /backend/**| API["Railway askmukthiguru-8119b0e8 (2 vCPU / 6 GB, sleep=true, /api/healthz)"]
    Main -->|Auto-Trigger /backend/**| Worker["Railway celery-worker (2 vCPU / 3 GB, cronSchedule='0 0 * * *')"]
    API & Worker --> Redis["Railway Redis (0.5 vCPU / 500 MB)"]
    API & Worker --> Mem["Railway Memgraph (1 vCPU / 1 GB)"]
    API & Worker --> Qdr["Railway Qdrant (1 vCPU / 1.5 GB)"]
    API & Worker --> SupaExt["External Managed Supabase PostgreSQL + Auth"]
```

### 11. Failure, withdrawal propagation & recovery flows

```mermaid
flowchart TD
    Withdrawal["Source Withdrawal / Outage Event"] --> Canon["PG Release Marked Withdrawn Immediately"]
    Canon -->|Fresh Chat / Editorial| DenyImmediate["Server Re-check Denies Before Answer / Render"]
    Canon -->|Cached Response| CacheCheck["CacheCheckStage -> citations_current / response_evidence_current Miss"]
    Canon -->|Queued SSE Reconnect| SSEReconnect["chat.py Last-Event-ID Revalidates Citations w/ evidence_id"]
    Canon -->|Stale Qdrant / Memgraph| OutboxRetry["PostgreSQL Outbox Lease Replay -> Deletes Stale Projections"]
    Outage["Host/Store Backup Recovery"] --> Restore["Ordered Restore: PG Dump/Roles -> Qdrant -> Memgraph -> Redis"]
```

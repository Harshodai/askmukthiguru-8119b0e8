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

See the [implementation register](IMPLEMENTATION_MASTER_REGISTER.md) for verified journeys and the remaining release conditions.

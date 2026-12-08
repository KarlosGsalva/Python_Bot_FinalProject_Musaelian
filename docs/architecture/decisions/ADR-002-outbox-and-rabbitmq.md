# ADR-002: PostgreSQL Transactional Outbox and RabbitMQ

**Status:** Accepted architectural decision; not implemented. Detailed transport and recovery design remains open.

## Context

Required notification and publication work must survive failures after committing marketplace business state. NFR-01/02, FR-NTF, FR-PUB and Requirements §5 require durable asynchronous processing without coupling business transaction success to Telegram or broker availability. External Telegram acceptance may be ambiguous.

## Alternatives

- Direct synchronous Telegram calls or direct broker publishing alongside database writes: simpler initially, but a crash or network failure can separate the committed business change from its required external effect.
- Volatile pub/sub alone: does not meet durable recovery requirements.
- Transactional outbox plus durable broker: makes the business change and required intent atomic locally, with independent recoverable delivery.
- Kafka-based event streaming: additional infrastructure and operational complexity outside the approved initial architecture.

## Decision

Use a PostgreSQL transactional outbox with RabbitMQ. Commit required outgoing intent in the same local transaction as the originating business state. A recoverable relay publishes committed work using publisher confirmations and reliable routing. Do not treat an unconfirmed or unroutable publication as completed. Consumers must durably accept/deduplicate logical work before acknowledging broker delivery; exact acknowledgement timing and consumer persistence protocol are to be designed under OQ-035. Repeated publication or delivery must not cause duplicate internal effects. Use stable logical identities, bounded retries, observable outcomes and recoverable pending work.

Keep business notification intent in Marketplace, durable delivery work and attempts in Notification Service, with separate databases per ADR-003. Revalidate current business/recipient eligibility under approved contracts; do not access another service's database. Business reminder/timeout transitions remain in Marketplace. Publication synchronization uses durable intent and authoritative revalidation; its worker owner and external identity design remain OQ-034/OQ-037.

Marketplace Service owns its originating outbox for required notification and publication intent. Notification Service owns a transactional outbox in its own PostgreSQL database for required delivery-outcome events. Notification persists each required return-event intent in the same local transaction as the corresponding recorded delivery outcome. It owns outbox persistence, migrations and recoverable relay processing under [ADR-003](ADR-003-database-ownership.md). The Notification-owned relay publishes committed versioned return events durably through RabbitMQ. Marketplace processes them idempotently within its own consistency boundary and remains authoritative for business decisions based on the returned evidence.

For ordinary notifications, preserve NTF-005–007: Telegram acknowledgement establishes API acceptance, not read status. Unknown outcomes may be retried under an approved bounded policy, with possible duplicate external sends. Do not retry acknowledged sends solely because read state is unknown. This duplicate-risk policy does not automatically apply to ambiguous channel posts/comments (PUB-008). No exactly-once Telegram delivery guarantee.

## Rationale and consequences

Local atomicity prevents loss of required intent on rollback/commit boundaries. Asynchronous delivery isolates external availability from marketplace business state. Duplicate broker messages and relay/consumer crashes remain possible; durable deduplication, safe acknowledgement and recovery are essential. Additional persistence, worker processing, observability and operational recovery are necessary. Broker publisher confirmation alone does not prove consumer processing or Telegram acceptance.

## Limitations and reconsideration

[System Architecture](../SYSTEM_ARCHITECTURE.md#41-notification-delivery-and-outcome-feedback) records the approved HTTP revalidation and durable outcome feedback routes within this decision.

Exact return-event contracts, acknowledgement mechanics, retry policies and recovery configuration remain under OQ-034 and OQ-035.

OQ-034–038 govern contracts, topology, claims, leases/locking, retry budgets and backoff, dead-letter/recovery handling, deduplication retention, scheduling, persistence and operational metrics. Resolve only relevant details before each adapter slice. Verify the guarantees with real PostgreSQL/RabbitMQ integration tests and controlled failure scenarios; no broker topology, numerical SLA, exact-once guarantee or completed implementation is claimed. Reconsider broker or delivery architecture only on evidenced requirements the accepted approach cannot reasonably meet, through a separate ADR.

Source: [Requirements](../../product/REQUIREMENTS.md) NFR-01–02 and §5; [Notifications](../../product/specifications/notifications.md) NTF-003–009; [Telegram Publications](../../product/specifications/telegram-publications.md) PUB-007–009; [Open Questions](../../product/OPEN_QUESTIONS.md) OQ-034–038 and accepted decisions.

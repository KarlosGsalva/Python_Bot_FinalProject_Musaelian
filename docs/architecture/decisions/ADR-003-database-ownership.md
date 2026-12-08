# ADR-003: Service-Owned Persistence

**Status:** Accepted architectural decision; not implemented.

## Context

Independent deployability and authoritative data ownership require explicit persistence boundaries. Marketplace needs durable business consistency and spatial search; Notification Service needs durable delivery work, attempts and deduplication. Gateway interaction state is not authoritative marketplace history. Requirements §5 and ADR-001 establish these responsibilities.

## Alternatives

- Shared tables, ORM entities or unrestricted database access across services: initially convenient but couples schema evolution, ownership, transactions and deployment.
- Separate logical databases and service credentials, optionally colocated on one PostgreSQL server: preserves ownership with lower initial infrastructure overhead.
- Separate physical database servers from the outset: stronger infrastructure isolation, with added operational cost; not required for initial logical independence.

## Decision

Marketplace Service and Notification Service own separate logical PostgreSQL databases, credentials, persistence adapters/DAL and Alembic migration histories. Marketplace owns its authoritative business records, audit data and originating outbox; use PostGIS for approved spatial-search behavior. Notification Service owns its delivery records, attempts, durable deduplication and recovery state. Telegram Gateway owns its Redis FSM state and must not use it as business persistence. Each data owner controls access and evolution of its own storage. Separate logical databases may be hosted on the same PostgreSQL instance for development; physical topology is a deployment decision.

Notification Service owns the persistence, migrations and recoverable relay processing for its local PostgreSQL transactional outbox. It persists each required delivery-outcome event intent atomically with the corresponding recorded delivery outcome. Its relay publishes committed return events durably through RabbitMQ under [ADR-002](ADR-002-outbox-and-rabbitmq.md). Marketplace processes returned events idempotently within its own local transaction boundaries and remains authoritative for business decisions based on delivery evidence.

No cross-service database queries, shared domain models or shared ORM entities. Use explicit versioned contracts to access another service's capabilities. Use asynchronous SQLAlchemy 2 and psycopg 3 as the sole PostgreSQL driver; explicit transactions and reviewed Alembic migrations. Keep domain/application code independent of storage frameworks. Enforce exact monetary representation, UTC timestamps, appropriate database constraints and concurrency-safe writes per NFR-01. No distributed transaction or direct foreign-table join is assumed.

## Rationale and consequences

Ownership limits the blast radius of schema changes and access grants, and enables service-specific migrations and independent deployment. Cross-service collaboration requires contracts, idempotency and recovery instead of foreign database joins. Within Marketplace, coordinate strongly coupled invariants using explicit local consistency boundaries; service-owned databases do not prescribe separate databases per bounded context. A common development server remains a shared infrastructure failure domain even with distinct logical databases.

## Limitations and reconsideration

Exact schemas, constraints, indexes, aggregate transaction boundaries, isolation/locking, retention/deletion handling and publication external-identity ownership remain OQ-020, OQ-031, OQ-033–037. Deployment credentials, backup/restore and physical isolation remain OQ-041. Review relevant migrations and test actual transaction, concurrency and spatial behavior when adapters are introduced. Reconsider physical isolation or service ownership only with evidence of a concrete isolation, scale, operational or business requirement and a separate accepted decision. Do not interpret this ADR as approval of additional databases, services or schema details.

Source: [Requirements](../../product/REQUIREMENTS.md) §5, NFR-01–04; [Open Questions](../../product/OPEN_QUESTIONS.md) OQ-037; [ADR-001](ADR-001-initial-service-boundaries.md).

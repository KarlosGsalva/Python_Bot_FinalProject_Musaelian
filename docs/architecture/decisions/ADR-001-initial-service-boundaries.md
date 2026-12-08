# ADR-001: Initial Service Boundaries

**Status:** Accepted architectural decision; not implemented. This record consolidates the earlier accepted service-boundary decision, without reopening it.

## Context

The project is a rebuild of a peer-to-peer rental classifieds bot, not a transactional booking/payment system. Requirements §5 and NFR-05 establish core-first DDD, service independence, explicit ownership and incremental integration. Marketplace business capabilities share consistency requirements; Telegram interaction and asynchronous delivery have distinct responsibilities.

## Alternatives

- A single deployable service: operationally simpler but combines interaction, authoritative business state and delivery lifecycle.
- Three independently deployable services: separates these responsibilities while retaining closely related business capabilities within Marketplace.
- Five or more services, extracting identity, interaction business capabilities or individual features immediately: potentially more independent scaling, but adds distributed authorization, consistency, integration and operational overhead before concrete need.

## Decision

Preserve three independently deployable services:

1. Telegram Gateway — Telegram transport, Russian UI, native aiogram FSM and Redis interaction state. No authoritative marketplace business records.
2. Marketplace Service — authoritative business state, domain rules, application use cases, authorization and business notification/publication intent.
3. Notification Service — accepted notification work, delivery jobs, retries, deduplication and attempt/outcome state. No marketplace business decision authority.

Each service owns its core and any persistence it uses. Use authenticated versioned HTTP for gateway commands/queries and explicit versioned integration events for required asynchronous effects. Follow [ADR-003](ADR-003-database-ownership.md) for persistence boundaries and [ADR-002](ADR-002-outbox-and-rabbitmq.md) for reliable delivery. Do not equate every bounded context or worker with a deployable service.

## Rationale and consequences

Keep shared marketplace invariants within one authoritative business owner, isolate Telegram framework concerns and separate delivery retries from business transactions. Independent deployment introduces network contracts, failure modes, authentication and contract testing; these must be addressed incrementally. Internal domain/application cores remain independent of infrastructure. Future extraction is possible through explicit boundaries but is not automatic.

## Limitations and reconsideration

The [Context Map](../CONTEXT_MAP.md) records accepted strategic boundaries within Marketplace. Tactical aggregate and transaction boundaries remain OQ-033. Exact contracts, publication-worker ownership, scheduling and infrastructure design remain OQ-034–037. Earlier broker-selection uncertainty is resolved by ADR-002. Reconsider service count only upon concrete business, isolation, scaling or independent deployment needs and a separate accepted ADR covering migration and consistency consequences. No such extraction is approved here.

Source: [Requirements](../../product/REQUIREMENTS.md) §5 and [Open Questions](../../product/OPEN_QUESTIONS.md) §3–4. Related target design: [System Architecture](../SYSTEM_ARCHITECTURE.md).

# System Architecture

**Status:** Target architecture aligned with product baseline v0.2. The strategic contexts, service and database boundaries, and delivery direction described here are accepted. Tactical design and exact contracts remain open as identified below.

## 1. Scope and authority

The [product requirements](../product/REQUIREMENTS.md) and owning feature specifications define MVP behavior. [Accepted service boundaries](decisions/ADR-001-initial-service-boundaries.md), [reliable delivery](decisions/ADR-002-outbox-and-rabbitmq.md) and [database ownership](decisions/ADR-003-database-ownership.md) govern its architecture. The [context map](CONTEXT_MAP.md) records accepted strategic ownership. The [domain model](DOMAIN_MODEL.md) describes conceptual candidates and required invariants. Remaining policies and design decisions are tracked in the [open questions register](../product/OPEN_QUESTIONS.md).

## 2. Service topology

```mermaid
flowchart LR
    T[Telegram Bot API] <--> G[Telegram Gateway]
    G <--> R[(Redis FSM)]
    G <-->|Versioned authenticated HTTP| M[Marketplace Service]
    M <--> P[(Marketplace PostgreSQL / PostGIS)]
    M -->|Durable notification intent| B[RabbitMQ]
    B -->|Versioned notification intent| N[Notification Service]
    N -->|Authenticated HTTP pre-attempt revalidation| M
    N -->|Durable delivery-outcome events| B
    B -->|Versioned delivery-outcome events| M
    N <--> D[(Notification PostgreSQL)]
    N -->|Notification delivery| T
```

This diagram shows the logical MVP target. Channel publication is an asynchronous capability within the three-service boundary. Its external-call worker and external identity storage remain open under OQ-029, OQ-034 and OQ-037. Exact notification revalidation and outcome contracts remain open under OQ-034 and OQ-035.

- Telegram Gateway is the sole logical owner of inbound Telegram updates for the marketplace bot, including in horizontally scaled deployments. Notification Service and publication workers leave consumption of those updates to the Gateway. The Gateway adapts trusted Telegram input, renders Russian UI, maintains native FSM interaction state and calls Marketplace through versioned contracts. It does not own authoritative marketplace identity, eligibility or business history.
- Marketplace Service owns authoritative business state through its six contexts. This includes identity and permissions, sanctions, listings and protective moderation, safety/privacy reports, discovery, inquiries, rental confirmations, disputes and appeals, reputation and reviews. Marketplace decides scheduled business transitions, owns delivery eligibility and authorized destination decisions, and originates business notification and publication intent. It records administrative audit data, including the manual dispute-decision fallback workflow, and owns appeal timing.
- Notification Service owns accepted delivery work, Telegram attempts and evidence, its local outbox for required delivery-outcome events, durable deduplication, bounded retries and recovery. It revalidates with Marketplace before an applicable attempt and returns required outcomes as versioned events. Marketplace applies its business rules to that evidence.

Each of the three services is independently deployable. Marketplace and Notification Service retain separate logical PostgreSQL databases, credentials, data access layers and migration histories. PostGIS supports Marketplace spatial queries. Telegram Gateway's Redis state serves its interaction workflow. Workers run within their owning service boundaries.

Resolve bot-token ownership and access boundaries (OQ-041), outbound rate-limit coordination, handling of throttling responses, and retry coordination and priorities (OQ-034) before implementing the relevant Telegram transport.

## 3. Internal dependency design

Organize modules by feature/context and then responsibility, following [Code Standards](../engineering/CODE_STANDARDS.md). Do not create a directory tree before the corresponding behavior is needed.

- Domain: pure Python business entities, value objects, policies and invariants; no transport, ORM, database, cache or broker imports.
- Application: use cases, authorization, orchestration, transaction intent and justified ports. Depend inward on domain behavior. Use clock inputs for time-sensitive rules.
- Adapters: translate transport and persistence representations, implement ports, manage concrete I/O and transactions. ORM entities are persistence representations, not domain objects by default.
- Composition root: wires approved concrete adapters and configuration. It is the boundary for framework-dependent initialization.

Gateway and Notification retain their own application cores and policies. Services collaborate through versioned contracts. Cross-service database access and shared domain or ORM models are prohibited. Internal Marketplace collaboration uses explicit interfaces and stable identities within the existing service and its local consistency boundaries.

## 4. Consistency and communication

Use authenticated versioned HTTP for synchronous gateway commands and queries. Validate both service and actor authority. Do not accept client-supplied actor, owner or recipient identity as proof. Exact endpoints, authentication mechanisms, error schemas and version-compatibility policy are OQ-034.

Use explicit transactions, database constraints and concurrency-safe writes for invariants (NFR-01). In particular:

- Controlled bootstrap binds the sole supermoderator to the project owner's trusted Telegram identity and grants all defined administrative permissions, including moderator permission management (ID-007). Ordinary moderators cannot revoke that role or its permissions, or impose restrictions or sanctions on the supermoderator (ID-010). Explicit permission checks, domain invariants, privacy, owner-exclusive operations and applicable automatic preventive controls still apply. Bootstrap integration and deployment mechanics remain OQ-034/OQ-041.
- A report under MOD-011–014 does not by itself hide content or impose a sanction. Authorized protective restrictions affect authoritative visibility. LST-005 governs public listing eligibility, including new inquiries and stale links. Preserve a consistent ordering with eligibility changes and independently synchronize Telegram publications. LST-003 and SRC-005 use exact decimal amounts with explicit currency and rental-period unit, including zero-price rentals under the same compatibility rules.
- Case-specific access to private in-bot evidence requires explicit authorization for a dispute or safety/privacy report under INQ-007, INQ-010 and MOD-014. Scope access to relevant material, audit it, and enforce participant authorization independently for messaging.
- An open rental-confirmation dispute suspends automatic confirmation. Scheduled work revalidates eligibility and cannot overwrite administrative rejection. Existing cases, applicable dispute rights, historical associations and user reputation survive listing deletion under LST-011, RNT-010 and DSP-013.
- Evaluate the review edit lock against authoritative open case and active appeal state at mutation under REV-005. Authorized deletion preserves the case, respondent and applicable limits under DSP-013. Ordinary review dispute opening alone leaves rating eligibility unchanged. Apply the distinct visibility and listing-rating rules for rental-confirmation disputes under REV-007–008.

Marketplace owns reminder and timeout eligibility. Schedule durable recoverable work and revalidate current state when executing it. Exact scheduling implementation and exceptional transition rules remain OQ-015–018 and OQ-036. Do not introduce a scheduling service or use Telegram acknowledgement as a business clock.

### 4.1. Notification delivery and outcome feedback

Persist required Marketplace intent atomically with the business change and use the ADR-002 outbox and RabbitMQ route to Notification Service. Immediately before each applicable attempt, Notification calls Marketplace over authenticated internal HTTP for current eligibility and the authorized destination under NTF-002. A denial or unavailable check gives no authority to send. The external API attempt cannot be atomic with Marketplace state.

Notification durably records its attempts and atomically persists the required return-event intent in its own PostgreSQL transactional outbox with the recorded outcome. A recoverable Notification-owned relay publishes those committed events to RabbitMQ under the same reliable publication and recovery principles established by ADR-002. Notification Service owns this outbox and its recovery state under ADR-003; Marketplace retains ownership of its originating outbox and applies returned outcomes idempotently within its own consistency boundary. Use versioned RabbitMQ events, stable delivery and attempt identities, and minimal broker payloads. Acknowledge broker work after durable acceptance. Distinguish broker acknowledgement, Telegram API acceptance and unknown or failed outcomes. Marketplace remains the authority for business state, including appeal eligibility. Exact contracts, outcome evidence correlation, retry budgets and recovery remain under OQ-027–028 and OQ-034–035.

### 4.2. Manual dispute-decision fallback

Telegram is primary. After a qualifying failure, an administrator with explicit permission uses the Marketplace workflow in DSP-014 and NTF-010. Revalidate the alternative destination and communication authorization before use. The administrator accesses only the voluntarily provided authorized email address or phone number needed for the decision, attempts contact manually, and records the outcome and available permitted evidence. Audit contact access and the attempt. When no authorized alternative is available, retain Telegram-only handling. The MVP uses manual fallback for dispute decisions and keeps contact details private. Automated alternative-channel providers remain outside the MVP.

Marketplace applies DSP-011 to returned Telegram evidence and recorded manual fallback evidence. A broker acknowledgement, failed send or manual attempt alone does not establish notification or start an appeal period. Exact fallback activation, priority where both contacts exist, sufficient notification evidence, the deadline boundary and all-channel-failure handling remain open under OQ-027–028 and OQ-043.

## 5. Technology and implementation approach

Follow the mandatory stack in Requirements §5 and owner-approved constraints. The integration stack includes native aiogram 3 FSM, FastAPI, Pydantic v2, async SQLAlchemy 2, psycopg 3 as sole PostgreSQL driver, PostgreSQL/PostGIS, Alembic, Redis, RabbitMQ, Docker Compose and GitHub Actions. Standard Python logging only. No aiogram-dialog (including transitively), structlog, loguru or Kafka in the initial architecture. Verify compatibility when introducing dependencies. [Initial Marketplace core tooling](../engineering/CODE_STANDARDS.md#initial-marketplace-core-tooling)

Use a uv workspace in the monorepo for dependency resolution and shared development tooling. Each service owns its package, runtime dependencies and production image, and deploys independently. Verify each service's installation and imports in isolation with only its required runtime dependencies. Service-owned databases, credentials and migrations, versioned integration contracts and the cross-service dependency restrictions in Section 3 apply across workspace members. [Workspace and service packages](../engineering/CODE_STANDARDS.md#workspace-and-service-packages)

Begin with approved domain/application behavior, deterministic tests and in-memory adapters. Introduce a minimal executable interface and production adapters when justified by the current slice. Repeat this incrementally, rather than finishing the entire domain or infrastructure upfront. Product milestone order is distinct from implementation order. See [Testing Strategy](../engineering/TESTING_STRATEGY.md).

## 6. Deferred design and verification

Data architecture will own physical schema, database constraints, indexes and transaction implementation (OQ-037). Integration contracts will own HTTP/event schemas, delivery revalidation and authentication (OQ-034–035). Scheduling, operational logging, configuration, deployment and recovery are elaborated only as needed (OQ-036, OQ-038, OQ-041). Telegram channel/comment/pin feasibility requires controlled evidence (OQ-039). No numerical performance, availability or retention targets are established here (OQ-032). No runtime services, migrations or deployment have been verified by this design.

# Context Map

**Status:** The six strategic Marketplace contexts and the responsibilities and collaboration described here are accepted for product baseline v0.2. Tactical aggregate and transaction boundaries remain open under OQ-033. Service ownership follows ADR-001 and ADR-003.

## 1. Purpose

Define business vocabulary, policy ownership and collaboration boundaries inside the three-service architecture. Use the [Glossary](../product/GLOSSARY.md) and [Requirements](../product/REQUIREMENTS.md) for product meaning. These boundaries are logical, not package names, database schemas or additional deployment units.

## 2. Accepted context boundaries

| Context / service | Owns | Requirement references |
|---|---|---|
| Identity and Access / Marketplace | Trusted identity, registration, consent, authorized contact data, explicit administrative grants and single-supermoderator bootstrap and protections. Owns administrative sanctions and automatic preventive controls. Owning feature use cases enforce current resource-specific authorization and applicable restrictions. | FR-ID, ID-007, ID-010 |
| Listings and Moderation / Marketplace | Listing content, price and lifecycle, current-content approval and public eligibility, content moderation, safety/privacy reports and protective measures. Coordinates applicable account sanctions with Identity and review moderation effects with Reputation and Reviews. | FR-LST, FR-MOD, LST-003, LST-005, MOD-011–014 |
| Discovery / Marketplace | Search criteria, city catalog and geographic policy, compatible price matching including free rentals, pagination, saved searches and alert eligibility. Consumes authoritative eligibility from Listings. | FR-SRC, FR-GEO, FR-SAV, SRC-005 |
| Inquiries / Marketplace | Permitted contact disclosure, in-bot conversations, messages and replies, participant authorization and purpose-limited inquiry evidence reads for authorized dispute and safety/privacy report cases. | FR-INQ, INQ-007, INQ-010 |
| Rental Confirmation and Disputes / Marketplace | Participant claims, rental references, scheduled confirmation transitions, rental disputes and version-specific ordinary public review disputes and appeals. Owns case and respondent associations, dispute outcomes, case eligibility and appeal timing. Preserves necessary historical listing associations and applicable dispute rights after permanent listing deletion. Owns the case-side workflow for manual dispute-decision fallback and its evidence. | FR-RNT, FR-DSP, LST-011, RNT-010, DSP-010–014, NTF-010 |
| Reputation and Reviews / Marketplace | Listing reviews, contextual owner and renter reputation and private bot feedback. Owns review edit/deletion rules, publication eligibility, distinct rating calculations and application of authorized rating decisions using case facts. | FR-REV, REV-005, REV-007–008, REV-012–014 |
| Interaction / Telegram Gateway | Telegram transport, UI, native FSM and translation to/from application contracts. | FR-ID, NFR-08; all bot-facing features |
| Delivery / Notification Service | Durable accepted notification work, Telegram attempts and evidence, deduplication, bounded retries and recovery. Requests current eligibility and authorized destination from Marketplace and returns required outcomes as durable events. | FR-NTF, NTF-002–005, NFR-02 |

Geolocation and saved searches are capabilities of Discovery, not independent deployable services. Publication synchronization (FR-PUB) is a cross-boundary integration capability: Marketplace decides desired state and originates durable intent; exact worker and external representation persistence ownership remain OQ-034/OQ-037. Do not create a new bounded context solely to accommodate this capability.

## 3. Context relationships

```mermaid
flowchart TD
    I[Identity and Access] -->|Administrative grants and restrictions| L[Listings and Moderation]
    L -->|Authoritative listing eligibility and content| D[Discovery]
    L -->|Listing eligibility and owner identity| Q[Inquiries]
    Q -->|Authorized report evidence| L
    Q -->|Authorized dispute evidence| C[Rental Confirmation and Disputes]
    I -->|Authorized fallback destination| C
    C -->|Confirmation and case facts| V[Reputation and Reviews]
    L -->|Review moderation and protective decisions| V
    V -->|Target review and published version| C
```

The diagram illustrates primary business policy and information flows within Marketplace. The context responsibilities and their owning product specifications describe additional cross-context relationships. Identity and consent apply to every protected use case. Contexts collaborate through explicit application interfaces and stable references. Logical bidirectional collaboration must not introduce cyclic module dependencies and must preserve authoritative transactional invariants. Preserve local consistency where policy must take effect at the mutation. Aggregate placement, transaction design and code structure remain tactical decisions.

- Discovery, Inquiries and publication synchronization use LST-005 for authoritative public eligibility. Listings and Moderation owns the protective visibility decision. Identity owns account sanctions. A report alone changes neither eligibility nor sanction state.
- Inquiries allows only explicitly authorized dispute and safety/privacy report workflows to read relevant private messages and necessary case context, with attributable audit. Participant messaging permissions remain independent. Off-bot messages are unavailable for automatic retrieval.
- Rental Confirmation and Disputes owns claims, timeouts, disputes and appeals. Reputation and Reviews uses authoritative case state at the edit mutation under REV-005 and preserves independent deletion under DSP-013. It applies the distinct rental-dispute and ordinary review-dispute rating rules. Listings and Moderation reviews public content, including public reviews in all three categories. Private bot feedback stays within Reputation and Reviews.

The service-facing links below summarize the [System Architecture](SYSTEM_ARCHITECTURE.md) delivery routes. The Marketplace boundary represents its six contexts acting through service contracts.

```mermaid
flowchart LR
    G[Gateway Interaction] -->|Authenticated commands and queries| M[Marketplace application boundary]
    M -->|Durable notification intent via RabbitMQ| N[Notification Delivery]
    N -->|Authenticated HTTP eligibility and destination revalidation| M
    N -->|Durable delivery-outcome events via RabbitMQ| M
```

Marketplace makes authorization and eligibility decisions using owning context policies. Delivery requests current revalidation immediately before applicable attempts and returns required outcomes through versioned contracts with stable delivery and attempt identities. Marketplace applies the evidence under DSP-011. An authorized administrator performs and records qualifying manual fallback with a current communication-authorized destination from Identity under NTF-010.

## 4. Boundary evolution

The accepted strategic grouping keeps strongly related invariants close while separating vocabulary and change drivers. Apply the boundaries incrementally as relevant behavior is implemented. Context collaboration does not prescribe a package layout or separate databases inside Marketplace.

OQ-033 tracks remaining decisions on tactical aggregate ownership, port placement and local transaction coordination. Future service extraction requires a separately approved architecture decision, explicit contracts and data ownership migration. Cross-service database queries and shared domain or ORM models are prohibited.

See [Domain Model](DOMAIN_MODEL.md), [System Architecture](SYSTEM_ARCHITECTURE.md) and the [open questions register](../product/OPEN_QUESTIONS.md).

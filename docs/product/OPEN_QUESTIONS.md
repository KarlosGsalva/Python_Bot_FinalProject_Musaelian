# Open Questions Register

**Project:** `Python_Bot_FinalProject_Musaelian`  
**Intended path:** `docs/product/OPEN_QUESTIONS.md`  
**Version:** 0.1  
**Date:** 2026-11-27  
**Status:** Draft register for owner review; individual questions remain unresolved unless explicitly identified as settled.  
**Audience:** Product owner, developers and reviewers.  
**Distribution:** Tracked project documentation after approval; no private agent instructions or sensitive data.

## 1. Purpose and usage

Track unresolved business policies, implementation-relevant architectural decisions and external feasibility questions. This register identifies decisions that must be made before implementing the affected behavior; it does not establish new requirements or expand the MVP.

- `OPEN`: an owner decision is required.
- `NEEDS_EVIDENCE`: an external capability, source or assumption needs verification before the decision can be made.
- `RESOLVED`: the owner has approved a decision and its authoritative document has been updated or explicitly identified. Record the decision date and reference when closing an entry.

Identifiers are stable. The parent requirement links to the corresponding section of [REQUIREMENTS.md](REQUIREMENTS.md); section 9 of that document identifies the intended feature specification. NFR questions are cross-cutting. Architecture and engineering decisions are recorded in their respective owning documents, not normatively in this register.

A question blocks only behavior that depends on its answer. Independent work may proceed if its approved scope is sufficient. A proposed default, sample value, historical design or current code is not approval. Do not create runtime configuration defaults or hard-code business policy merely to bypass an open question.

## 2. Business questions

All entries in this section are `OPEN` unless stated otherwise. The owner of the decision is the project owner; the document column identifies where the eventual rule belongs. Feature paths are relative to `docs/product/specifications/` and may not yet exist.

### 2.1. Identity, listings, discovery and contact

| ID / requirement | Status and remaining decision | Owning specification |
|---|---|---|
| OQ-001 / FR-ID | What registration/profile data is mandatory, and which consent versions and withdrawal effects must be recorded? | `identity-and-access.md` |
| OQ-002 / FR-ID, FR-MOD, NFR-03 | Partial. Owner and authorized administrator unpublishing is settled. Unpublish permission does not grant hard-delete authority. Decide restriction removal, administrator hard-delete authority if any, review-deletion grants, and dispute access. | [Identity and access](specifications/identity-and-access.md), [Moderation](specifications/moderation.md) |
| OQ-003 / FR-LST | Partial. FR-LST establishes mandatory listing content for submission. Clarify additional fields, validation rules and limits for all fields, and which information may be omitted from an incomplete draft. | `listings.md` |
| OQ-004 / FR-LST, FR-SRC, FR-SAV | Partial. Exact decimal price per one selected rental-period unit is settled, with no automatic period conversion, duration/date-range calculation or transaction total. Incompatible currencies and rental-period units cannot be compared directly. Decide supported currencies and units, bounds, precision, rounding, and filtering and sorting across currencies or units. | [Listings](specifications/listings.md), [Search](specifications/listing-search.md) |
| OQ-005 / FR-MOD | Partial. Current approval, no republication while restricted, and renewed moderation for material edits are settled. Decide queue priority, assignment and conflicts of interest, rejection reasons, and concurrent edit, withdrawal and resubmission rules. | [Moderation](specifications/moderation.md) |
| OQ-006 / FR-GEO | Which countries and cities are supported, what is the curated catalog source, and how will it be maintained and updated? | `geolocation.md` |
| OQ-007 / FR-GEO, FR-SRC | Which coordinate precision is retained and exposed? How are city-only locations, search centers and city-center approximations represented? Exact private coordinates must not become public. | `geolocation.md` |
| OQ-008 / FR-GEO, FR-SRC | What radius default, minimum, maximum and permitted increments apply? Define exact boundary semantics for a matching distance. | `geolocation.md` |
| OQ-009 / FR-SRC | Open. Decide whether to support unfiltered browsing, default ordering, keyword semantics, pagination and query/result limits. Use consistent matching for saved searches. | [Search](specifications/listing-search.md) |
| OQ-010 / FR-SAV | When does a repeated approval, material edit or republication generate another matching alert? Define the deduplication scope and the effect of changing a saved search. | `saved-searches.md` |
| OQ-011 / FR-SAV | Define saved-search limits, alert subscription defaults and behavior on opt-out or deletion when an alert is already queued. | `saved-searches.md` |
| OQ-012 / FR-INQ | Partial. Unpublishing and permanent deletion block new inquiries. Decide permitted contacts and consent, inquiry/reply limits, and historical conversation access and replies after either action. | [Inquiries](specifications/inquiries.md) |

### 2.2. Rental confirmation and disputes

| ID / requirement | Status and remaining decision | Owning specification |
|---|---|---|
| OQ-013 / FR-RNT | Partial. Unrelated off-bot transactions cannot be registered retroactively, and possession of a reference cannot authorize an action. Decide reference issuance, participant binding, initiation authority and resulting notification triggers for eligible marketplace-linked interactions. Contact tracking and both-party initiation remain proposals. | [Rental confirmation](specifications/rental-confirmation.md), [Notifications](specifications/notifications.md) |
| OQ-014 / FR-RNT | Define reference validity, cancellation, and handling of repeated rentals or abandoned confirmation attempts. Do not introduce a full booking or payment subsystem. | `rental-confirmation.md` |
| OQ-015 / FR-RNT, FR-DSP | If the 14-day deadline passes during an open dispute, what happens after withdrawal or resolution? Define whether processing resumes, executes immediately or is terminated by the decision. Administrative rejection must not be silently overridden. | `rental-confirmation.md`; `disputes.md` owns dispute outcomes |
| OQ-016 / FR-RNT | How are late participant confirmations handled after timeout, an administrative decision, or rejection? Define permitted transitions and timestamp semantics. | `rental-confirmation.md` |
| OQ-017 / FR-DSP | What is the exact anchor for the approved 90-day dispute window: first confirmation, mutual/timeout confirmation, or another defined confirmation event? Do subsequent changes of method reset the window? Define the exact deadline boundary. | `disputes.md` |
| OQ-018 / FR-DSP | Define withdrawal, reopening, repeated disputes and whether multiple historical disputes may exist for one rental confirmation. Define permissible transitions and concurrency rules. | `disputes.md` |
| OQ-019 / FR-DSP | What happens when the administrator finds insufficient evidence? Is further evidence requested, the claim rejected, or a separate final outcome recorded? Define the effect on confirmation and review eligibility. | `disputes.md` |
| OQ-020 / FR-DSP, NFR-04 | Which evidence types, sizes and sources are permitted, who can access them, and what retention and deletion policy applies? Off-bot messages are not automatically available to the system. | `disputes.md`; cross-cutting privacy rules in `docs/engineering/SECURITY_STANDARDS.md` |

Previously proposed (not accepted) options include a fixed first-confirmation anchor with no reset for OQ-017. The approved 90-day duration is not in question. The 24/72-hour reminders and 14-day timeout are already accepted; OQ-015 concerns only exceptional processing after a dispute intervenes.

### 2.3. Reviews, ratings and notifications

| ID / requirement | Status and remaining decision | Owning specification |
|---|---|---|
| OQ-021 / FR-REV, FR-DSP | What happens to a review awaiting its first publication when a dispute opens? An already published review must remain visible with an open-dispute label and be excluded from the rating. | `reviews.md` |
| OQ-022 / FR-REV, FR-DSP | What happens to public visibility, editing and future eligibility of an existing review when its rental confirmation is rejected or the case ends with insufficient evidence? Ineligible reviews must not affect the rating. | `reviews.md` |
| OQ-023 / FR-REV | Partial. One logical listing review per author/listing and one private bot review per author are settled. Decide eligibility, qualifying interaction, repeat interactions and uniqueness for user reviews, and deletion/recreation and association rules where several rentals exist. | [Reviews](specifications/reviews.md) |
| OQ-024 / FR-REV, FR-MOD | Partial. Authors alone may edit reviews. Decide text limits, edited-public-review moderation, whether the previous approved version remains visible and contributes while an edit is pending, and resubmission rules. | [Reviews](specifications/reviews.md), [Moderation](specifications/moderation.md) |
| OQ-025 / FR-REV | Partial. Owner, renter and listing ratings are separate. Equal weighting for qualifying listing reviews is settled. Decide how owner and renter reputation ratings are calculated. For each applicable rating, decide display precision, rounding, how to show the absence of a rating, and how to distinguish visible review counts from contributing review counts. | [Reviews](specifications/reviews.md) |
| OQ-026 / FR-REV | Partial. Bot feedback is private, with one logical review per author and the same author-only editing and authorized deletion rule. Decide additional eligibility, text limits and administrative handling. | [Reviews](specifications/reviews.md) |
| OQ-027 / FR-NTF | Define the notification categories, recipients, opt-out eligibility, mandatory transactional notices and behavior when recipient consent or business eligibility changes before delivery. | `notifications.md` |
| OQ-028 / FR-NTF | Partial. Bounded retries may duplicate ordinary notifications with ambiguous Telegram outcomes. Acknowledged sends do not retry based on unknown read state. Decide retryable and terminal classifications, limits, backoff, expiry, and operational recovery. Channel posts require their own policy. | [Notifications](specifications/notifications.md) |
| OQ-029 / FR-PUB | Partial. Update the existing publication to indicate permanent deletion and block new inquiries. Decide destination, post and comment content, replacement and ambiguous-send policy, handling of external media, and fallback based on OQ-039 evidence. | [Telegram publications](specifications/telegram-publications.md) |

Previously proposed (not accepted) options: suspend first publication during an open dispute (OQ-021); remove a published review from public visibility if it becomes ineligible after a final decision (OQ-022); display no rating rather than zero when no reviews qualify (OQ-025). These are candidates for owner approval, not current requirements.

### 2.4. Cross-cutting product policies

| ID / requirement | Status and remaining decision | Owning document |
|---|---|---|
| OQ-030 / NFR-03 | Determine abuse-control limits by action and actor, including inquiries, reviews, confirmations, dispute submissions and search. Define behavior when the rate-limit backend is unavailable. | `docs/engineering/SECURITY_STANDARDS.md`; applicable feature specifications |
| OQ-031 / FR-LST, FR-REV, NFR-04 | Partial. Authorized owner-requested listing deletion is physical and irreversible. User reputation survives, and deleted listings cannot be exposed or accept new inquiries. Decide dependent listing-review, conversation, reply, case evidence, audit, moderation, outbox, publication-reference, and media retention or anonymization. Account removal remains open. | [Listings](specifications/listings.md), [Reviews](specifications/reviews.md), [Inquiries](specifications/inquiries.md) |
| OQ-032 / NFR-05–07 | Define which quantitative latency, capacity, availability, recovery-time and retention targets are needed for the MVP, with measurement conditions. No numerical performance or service-level target has been approved. | `docs/product/REQUIREMENTS.md`; relevant engineering/operations documents |

## 3. Architecture and technical decision gaps

These entries concern design, not new business requirements. The three-service target, PostgreSQL/PostGIS, separate logical databases, Transactional Outbox and RabbitMQ are already accepted. Do not reconsider those choices merely because their details remain open.

| ID / status | Decision or verification needed | Owning document |
|---|---|---|
| OQ-033 / OPEN | Final bounded-context relationships and aggregate/transaction boundaries within Marketplace; retain the accepted three-service deployment boundary. | `docs/architecture/CONTEXT_MAP.md`, `DOMAIN_MODEL.md` |
| OQ-034 / OPEN | Define versioned HTTP and integration-event contracts, service authentication, error semantics, compatibility rules, and which component owns outbound Telegram publication calls. | `docs/architecture/INTEGRATION_CONTRACTS.md` |
| OQ-035 / OPEN | Specify outbox relay claims, RabbitMQ topology, publisher-confirm and unroutable-message handling, durable consumer deduplication, acknowledgement timing, bounded retries and recovery. | Pending architecture decision and integration contract write-ups |
| OQ-036 / OPEN | Specify durable scheduling of 24/72-hour reminders and 14-day transitions, clock/deadline semantics, concurrency with dispute creation and recovery after downtime. Keep business transitions in Marketplace. | `docs/architecture/SYSTEM_ARCHITECTURE.md`; `DATA_ARCHITECTURE.md` |
| OQ-037 / OPEN | Define database constraints, indexes, schema evolution, concurrent updates and transaction boundaries; separate Marketplace and Notification Service ownership is not open. | `docs/architecture/DATA_ARCHITECTURE.md` |
| OQ-038 / OPEN | Define exact notification observability metrics and operational handling of ambiguous Telegram sends. Report observed unknown outcomes and reported duplicates, not a falsely precise count of all duplicates. | `docs/engineering/LOGGING_STANDARDS.md`; `docs/operations/RECOVERY.md` |
| OQ-039 / NEEDS_EVIDENCE | Verify actual Telegram channel editing, linked discussion-group comment and per-thread pinning behavior with authorized test resources and relevant permissions; define fallback when an operation is unavailable. | `specifications/telegram-publications.md`; `docs/architecture/INTEGRATION_CONTRACTS.md` |
| OQ-040 / OPEN | Select the compatible type checker, quality-tool configuration and exact dependency versions when introducing each component; preserve the approved Python 3.14.x/uv, native aiogram FSM and standard logging constraints. | `docs/engineering/CODE_STANDARDS.md`; `docs/operations/LOCAL_DEVELOPMENT.md` |
| OQ-041 / OPEN | Define deployment secrets, configuration, environment isolation, backup/restore and failure recovery procedures without claiming deployment verification. | `docs/operations/CONFIGURATION.md`, `DEPLOYMENT.md`, `RECOVERY.md` |
| OQ-042 / NEEDS_EVIDENCE | Obtain the exact original assignment and separate pre-review checklist, then map their wording and numbering to requirement and acceptance IDs. Verify whether items 3 and 7 are missing from the source. Keep source distribution and final release phasing pending owner review. This evidence gap does not block approved documentation reconciliation. | `docs/product/REQUIREMENTS.md`; `docs/engineering/DOCUMENTATION_POLICY.md` |

Architecture paths abbreviated within an entry are relative to `docs/architecture/`; `specifications/` paths are relative to `docs/product/`. Entries OQ-001–012, OQ-014, OQ-023–024, OQ-026–029 and OQ-033–041 include implementation-relevant gaps identified during preparation of this register. They are questions to validate, not additional mandatory features. Exact implementation mechanisms may be resolved through a bounded architecture review rather than a new business policy.

## 4. Decisions already accepted — do not reopen by default

This section is a routing aid, not an alternative normative specification. Detailed accepted rules belong in the applicable feature specifications or ADRs; until those are approved, retain the existing owner-approved decision record.

| Accepted decision | Canonical destination |
|---|---|
| Public discovery exposes only approved active listings; material public edits require renewed moderation and immediate removal from discovery; unpublishing prevents new inquiries; republication requires valid approval and clearance of applicable restrictions. | FR-LST / `listings.md` |
| City catalog and voluntary Telegram coordinates; no external geocoding provider for the initial release. | FR-GEO / `geolocation.md` |
| Distinguish unilateral, mutual, timeout-based and administrative confirmation; reminders at 24 and 72 hours; automatic confirmation after 14 days without response or open dispute; silence is not independent verification. | FR-RNT / `rental-confirmation.md` |
| Either participant may open a dispute within 90 days after confirmation; explicit dispute marker; administrative resolution with an audit record. | FR-DSP / `disputes.md` |
| Renter may submit a review immediately after confirming, subject to pre-moderation; one logical review per author/listing and one bot review per author; ratings 1–5; self-review is prohibited; authors alone may edit, and authors and authorized administrators may delete. Owner and renter reputation are separate from listing ratings and survive listing deletion. | FR-REV / `reviews.md` |
| Published listing reviews stay visible with a dispute label during an open dispute. Their scores are excluded from the listing rating during that period. Qualifying listing reviews carry equal weight. | FR-REV / `reviews.md` |
| Synchronize external listing publications on unpublishing. A permanently deleted listing requires a deleted notice on the existing post and no new inquiries. Pinning remains subject to actual support. PostgreSQL business state remains authoritative. | FR-PUB / `telegram-publications.md` |
| PostgreSQL Transactional Outbox + RabbitMQ; MVP accepts possible duplicate external sends on ambiguous outcomes and monitors them; acknowledged sends are not retried just because read state is unknown. | NFR-02 in [Requirements](REQUIREMENTS.md) and FR-NTF in [Notifications](specifications/notifications.md) |
| Three initial logical services, separate business data ownership, core-first DDD, no aiogram-dialog, standard Python logging only. | `REQUIREMENTS.md` section 5; applicable architecture and engineering documents |

Broker selection is settled by the owner-approved technical constraints in the [main specification](REQUIREMENTS.md). OQ-035 concerns delivery design. The architecture decision document is pending.

## 5. Resolving a question

1. Identify the affected requirement, current approved constraints and alternative behaviors. Gather evidence if the entry is `NEEDS_EVIDENCE`.
2. Obtain explicit owner approval of the decision, including applicable boundary cases. Keep proposals visibly separate from approved rules.
3. Update the canonical feature specification, ADR, engineering standard or main specification. Update related references and acceptance criteria only where affected.
4. Mark the register entry `RESOLVED` with the approval date, a short outcome summary and a reference to the authoritative rule. Keep historical IDs stable; do not maintain a second full copy of the rule here.
5. Verify document consistency and review the proposed Git diff before integrating any tracked change. Tests should verify the approved behavior when implemented; do not claim unexecuted tests or completed features.

Suggested resolution record:

```text
Question: OQ-NNN
Status: RESOLVED
Approval date: YYYY-MM-DD
Decision summary: <short approved outcome>
Canonical reference: <document path and requirement/section ID>
Affected references: <documents or requirements, if any>
```

## 6. Basis and limitations

This register reflects the owner-confirmed decisions and remaining questions. OQ-042 tracks exact source traceability. OQ-039 requires controlled Telegram evidence.

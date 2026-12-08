# Domain Model

**Status:** Conceptual model aligned with product baseline v0.2 and the accepted strategic Context Map. Tactical candidates, aggregate boundaries and local transaction design remain open under OQ-033.

## 1. Modeling rules

Use [canonical terminology](../product/GLOSSARY.md) and the [context map](CONTEXT_MAP.md). Entities have stable business identities; value objects represent validated domain concepts; aggregates protect invariants through a consistency boundary. Do not equate every table, feature or noun with an aggregate. Application use cases own authorization, orchestration and transaction intent; entities/policies own behavior. Use references by identity across aggregate boundaries, without requiring ORM relationships in the core.

The table records domain concepts and candidate boundaries for the relevant implementation slices. OQ-033 governs whether any candidate warrants a distinct aggregate. Product specifications own eligibility, lifecycle transitions, limits and permissions. Defer behavior that depends on unresolved policies.

## 2. Concepts and candidate boundaries

| Candidate / context | Owned concepts and invariants | Source / gate |
|---|---|---|
| User, administrative grant and sanction concepts / Identity and Access | Trusted identity, profile, contextual owner/renter roles, consent, explicit grants, restrictions and sanctions. The sole supermoderator receives all defined administrative permissions at controlled bootstrap. Ordinary moderators cannot revoke that role or its permissions, restrict the supermoderator administratively or impose a sanction on them. Authorized resource rules, privacy and automatic preventive controls still apply. | ID-001–010; OQ-001–002, OQ-030–031, OQ-034, OQ-041, OQ-045 |
| Listing / Listings and Moderation | Owner identity, offer content, exact non-negative price including zero with currency and rental-period unit, location, activation, current approval and restrictions. Enforce all LST-005 conditions and owner-exclusive permanent deletion. | LST-001–011; OQ-003–005 |
| Moderation submission / Listings and Moderation | Target content/revision and attributable decision history. A decision cannot approve obsolete content. Coordinate with the listing or review owning the public state. Exact submission/history aggregate placement remains a design decision. | MOD-001–014; OQ-005, OQ-024 |
| Safety/privacy report and protective measure concepts / Listings and Moderation | Reporter, applicable target, category, reason, optional evidence, priority, decision and any authorized protective measure. Report submission alone neither hides content nor imposes a sanction. Preserve case lifecycle independently of content deletion. Coordinate authorized visibility effects with the owning content and account sanctions with Identity and Access. | MOD-011–014; OQ-020, OQ-030–031, OQ-043–046 |
| City catalog entry / Discovery | Stable city identity and approved geographic representation; do not confuse catalog center with actual item position. Separate catalog lifecycle as justified by OQ-006. | GEO-001–009 |
| Saved search / Discovery | Owner, validated criteria and subscription policy. Matching reuses interactive search semantics; alert identity and repeat policy are separate from transport retry. | SRC-006, FR-SAV; OQ-010–011 |
| Inquiry conversation / Inquiries | Listing association, participant messages and replies, and purpose-limited evidence access. Separate recorded participant authorization from explicitly authorized dispute or safety/privacy report evidence reads. Audit sensitive access. Threading, history after deletion and message limits remain open. | INQ-001–010; OQ-012, OQ-020, OQ-031, OQ-045–046 |
| Rental confirmation / Rental Confirmation and Disputes | Stable reference, recorded owner/renter, original listing association, individual statements, confirmation method and timing. Preserve existing confirmations and applicable dispute rights across listing deletion. | RNT-001–010; OQ-013–016 |
| Rental dispute case / Rental Confirmation and Disputes | Confirmation identity, initiating participant, respondent, case-specific evidence references, open state and attributable outcome. Preserve participant statements. Coordinate changes with confirmation transitions. | DSP-001–009, DSP-013–014; OQ-017–020, OQ-027–028 |
| Public review / Reputation and Reviews | Review identity, author, category, target, supporting interaction, content/version, moderation state, edit eligibility and rating eligibility. Rating rules are category-specific. Coordinate authoritative dispute state at edit and preserve authorized deletion independently of case state. | REV-001–008, REV-010–014; OQ-021–025, OQ-043–046 |
| Ordinary review dispute and appeal concepts / Rental Confirmation and Disputes | Review identity and disputed published version, eligible affected party, respondent, attributable decisions, and the version-specific initial dispute and appeal limits. Retain the case association after review deletion. Track decision notification evidence for appeal eligibility. | DSP-010–014, REV-005, REV-013; OQ-020, OQ-023–024, OQ-027–028, OQ-043–044 |
| Private bot feedback / Reputation and Reviews | Author, rating and text, restricted access, one logical feedback record per author. Separate from public reviews and aggregate ratings. | REV-002–005, REV-009; OQ-026 |
| Delivery job and outcome evidence / Notification Delivery | Stable logical delivery and attempt identities, authorized Telegram destination, acceptance evidence, retry and recovery. Preserve failure and unknown outcomes separately. Record applicable return-event intent with the outcome and publish it durably for Marketplace to consume idempotently. | NTF-001–010; OQ-027–028, OQ-034–035 |
| Dispute-decision notification evidence / Rental Confirmation and Disputes | Evidence associated with the decision and recipient, drawn from relevant Telegram outcomes and audited manual fallback attempts. Marketplace owns interpretation for case and appeal timing. Preserve private contact data in Identity and Access and keep purpose-limited handling of evidence. | DSP-011, DSP-014, NTF-010, ID-003–004; OQ-027–028, OQ-031, OQ-034–035 |

Catalog entries, moderation submissions and delivery attempts need not each become separate aggregate roots; evaluate ownership and contention in the relevant implementation slice. Gateway interaction state is not a Marketplace domain aggregate. Listing rating and reputation ratings are derived values/read models, not mutable independent truth. Query and projection implementations may be optimized later without changing the business rules.

## 3. Value objects and policies

Candidate value objects include stable typed identities where useful, exact rental price (`Decimal`, currency, one rental-period unit), geographic coordinates, geographic search criteria, price range, integer review rating and UTC time/deadline values. Zero is a valid free rental with explicit currency and period. Apply the same strict currency and period compatibility checks to zero-price matching as to every other price under LST-003 and SRC-005. Currency lists, technical precision and rounding, radius defaults and text limits remain open where the feature specifications say so.

Candidate policies include current listing eligibility, resource and administrative permission checks, purpose-limited case evidence access, public review eligibility and edit restrictions, matching, confirmation transitions, dispute/appeal eligibility and rating inclusion. Implement each in the simplest appropriate form. Provide an explicit time input or clock for deadline-sensitive rules.

## 4. Consistency boundaries that must be preserved

- Listing content revision, current approval and activation/restriction state must not expose unapproved or restricted content. New inquiries must be accepted only while the authoritative listing is eligible. A stale moderation decision cannot approve a later revision.
- Rental confirmation and open rental dispute must be coordinated in a transaction or equivalent proven consistency mechanism; scheduled automatic confirmation cannot commit against an open dispute or silently override rejection. Do not defer this invariant to eventually consistent event consumers.
- Public review eligibility, version moderation, public visibility and aggregate contribution are separate concepts. Preserve existing one-logical-review limits for listing reviews and private bot feedback only. Do not apply those limits or listing-rating arithmetic to user reputation without an approved policy.
- Deny a review edit against authoritative open ordinary dispute or active appeal state at mutation under REV-005. Coordinate any race with case opening or appeal acceptance. Authorized deletion remains available and preserves the case, respondent association and applicable version-specific limits under DSP-013. The interaction with edits already awaiting publication remains OQ-024/OQ-043.
- For a published listing review under an open rental confirmation dispute, preserve the approved visible indicator and rating exclusion (REV-007/008). For an ordinary review dispute, keep the current contribution unchanged on submission alone; administrative exclusion requires authorized grounds. Independent restrictions continue to apply. Do not use a generic `is_disputed` flag to conflate the two policies.
- Listing hard deletion must not erase existing confirmations, dispute cases or applicable participant rights, or reset user reputation. Keep stable historical associations and only the permitted minimum context necessary to resolve cases. Do not make dispute existence depend on a live listing or choose cascading deletion of dispute history. The exact retained fields, access and retention remain OQ-020/OQ-031. No listing-deletion lock or soft-delete substitute is proposed.
- Check current administrative grants and applicable sanctions at protected mutations. Deny an ordinary moderator's attempt to revoke the supermoderator's role or permissions or impose an administrative restriction or sanction, leaving the target's state unchanged. Scope sensitive evidence reads to the authorized case and purpose, preserve attributable audit and enforce participant authorization separately.
- Apply authorized protective measures to authoritative public eligibility independently of Telegram synchronization. Preserve existing safety/privacy reports when reported content is deleted.
- Persist required business changes, audit records and outbox intent atomically as applicable. Deduplication must preserve distinct legitimate operations. Notification or publication failure cannot revert business state.

Evaluate local consistency for rental cases and confirmation state, and for ordinary review cases and review mutations, in their respective implementation slices. Do not use an unbounded history as an aggregate collection. Exact transactional strategy and physical constraints remain OQ-033/OQ-037.

## 5. Case lifecycle and remaining decisions

Follow DSP-001–009 for rental disputes, DSP-010–014 for version-specific ordinary public review disputes and appeals, and MOD-011–014 for independent safety/privacy reports. Marketplace uses relevant Telegram outcomes and audited manual fallback evidence for ordinary review appeal eligibility under DSP-011. An unsuccessful attempt, broker acknowledgement or manual attempt alone does not establish notification.

OQ-023–024 and OQ-043–046 track remaining review recreation, versioning, dispute lifecycle, rating exclusion, sanctions and report operations. Notification evidence, fallback activation and appeal handling if all authorized channels fail remain under OQ-027–028. Evidence selection and retention remain under OQ-020/OQ-031.

## 6. Business events and outward effects

Illustrative facts/intent triggers (not final event class names or schemas):

| Committed business fact | Required collaboration or outward effect |
|---|---|
| Listing submitted, approved, rejected, changed, unpublished or deleted | Update authoritative eligibility synchronously; moderation notices, qualifying alert evaluation and publication synchronization as specified. |
| Safety/privacy report handled or protective measure applied | Preserve the report and audit, apply authorized visibility effects in authoritative state and persist required notices or synchronization intent under FR-MOD, FR-LST, FR-REV and FR-PUB. |
| Administrative sanction imposed or lifted | Enforce the approved restriction and persist the attributable decision and any required notice. Effects remain subject to FR-ID and applicable feature policies. |
| Inquiry or reply accepted | Persist message and intended participant notification. |
| First confirmation recorded or reminder due | Maintain authoritative deadlines and emit each eligible reminder intent once. |
| Rental dispute opened or resolved | Coordinate confirmation transitions and applicable review effects; notify under approved policy. |
| Public review dispute opened or resolved / appeal accepted | Apply the appropriate case policy and required notices; no rating change on opening alone. |
| Review moderation or deletion | Update applicable public visibility and rating eligibility; produce required notices. |
| Required delivery outcome recorded in Notification Service | Persist return-event intent in the same local transaction. Use RabbitMQ and stable correlation to apply outcomes idempotently in Marketplace under NTF-003. |

Do not create domain events for every method or publish all internal domain events to RabbitMQ. Use versioned integration events only for required cross-boundary effects, with stable identity and minimal payloads. Outbox and consumer guarantees are in [ADR-002](decisions/ADR-002-outbox-and-rabbitmq.md). Exact contracts, scheduling and storage are deferred to OQ-034–037.

## 7. Implementation readiness

Strategic boundaries are accepted. OQ-033 remains open for tactical aggregates and local transaction boundaries. Start each approved slice with independently specified domain/application behavior, deterministic tests and in-memory adapters. Introduce persistence and transport when the slice requires them. Physical storage remains under OQ-037.

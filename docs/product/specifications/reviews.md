# Feature Specification — Reviews and Ratings

**Project:** `Python_Bot_FinalProject_Musaelian`  
**Intended path:** `docs/product/specifications/reviews.md`  
**Parent requirement:** FR-REV  
**Related requirements:** FR-ID, FR-LST, FR-MOD, FR-RNT, FR-DSP, FR-NTF; NFR-01–06, NFR-08; AC-07, AC-09  
**Version:** 0.1  
**Date:** 2026-11-27  
**Status:** Draft for owner approval; incorporates accepted business decisions and identifies unresolved policies.

## 1. Purpose and scope

Support four review categories: owner reputation, renter reputation, listing reviews, and private bot feedback. Owner and renter are contextual roles of one user account. Keep their reputation ratings independent of each other and of listing ratings. Listing deletion does not remove either reputation rating.

This specification owns review eligibility, logical uniqueness, rating and text validation, author editing and deletion, public review presentation, listing rating eligibility and private bot feedback. FR-RNT owns rental confirmation methods and participant statements; FR-DSP owns disputes and administrative decisions; FR-MOD owns content moderation; FR-NTF owns notification delivery. Use the terminology in [GLOSSARY.md](../GLOSSARY.md).

A confirmation label describes the basis of a rental claim, not independent proof of physical handover, payment or contract performance. The review capability does not require a full booking or payment subsystem.

## 2. Actors and permissions

| Actor | Permitted responsibility |
|---|---|
| Eligible renter | Submit a listing review and edit or delete their own review, subject to applicable lifecycle rules. |
| Listing owner | Read public reviews and exercise participant dispute rights under FR-DSP; cannot review their own listing or themselves, or edit another author’s review. |
| Registered user | Submit and manage their own private bot feedback, subject to the approved eligibility policy. |
| Authorized moderator | Moderate submitted public review content within granted permissions under FR-MOD. |
| Authorized administrator | With the applicable permission, delete reviews, access private bot feedback, or resolve rental disputes. Only the author may edit a review. |
| Public reader | Read published review content, its applicable confirmation/dispute labels and public rating information. |
| System worker | Process authorized event and delivery work; cannot impersonate authors, approve content or resolve disputes. |

Apply resource-specific authorization in application logic. A review identifier, rental reference, Telegram callback or access to an administrative menu is not sufficient authority. Role granularity follows FR-ID and OQ-002. The additional eligibility conditions for bot feedback remain OQ-026.

## 3. Business requirements and invariants

### REV-001 — Listing review eligibility

A listing review shall be associated with its authenticated author, the reviewed listing and an applicable rental confirmation belonging to that listing and renter. Validate these relationships against authoritative records rather than trusting client-supplied identifiers or labels. The recorded owner cannot review their own listing.

A recorded renter who has personally confirmed rental completion may submit a listing review immediately, without waiting for owner confirmation or the automatic confirmation timeout. Submission remains subject to eligibility, validation and pre-moderation. An owner's confirmation alone does not establish that the renter personally confirmed completion.

Opening a dispute does not itself grant review eligibility. Administrative confirmation is not content approval. Eligibility without a personal renter statement after timeout-based or administrative confirmation requires explicit clarification with FR-RNT (OQ-021–024; additional clarification, not a new accepted rule). Post-rejection and insufficient-evidence outcomes follow OQ-022. Do not silently infer eligibility from the confirmation method alone.

### REV-002 — Logical uniqueness

Allow one logical listing review per author and listing, regardless of the number of rentals between the participants. Allow one logical bot review per author. Repeated submissions, concurrent requests or different rental references must not bypass either invariant.

The listing-review and private bot feedback limits apply only to their respective categories. Eligibility, uniqueness, and repeat interactions for reviews of owner and renter reputation remain open under OQ-023. Physical constraints and record structure belong to data architecture under OQ-037.

OQ-023 governs deletion/recreation semantics and the choice or reassociation of a qualifying rental when several exist. Do not assume hard deletion, soft deletion, restoration or an unlimited sequence of replacement reviews. Preserve logical uniqueness whichever lifecycle is approved.

### REV-003 — Rating and text validation

A review contains an integer rating from 1 through 5 and text. Validate the rating at the application boundary; reject values outside the range, fractional values and invalid or missing input. Do not silently round or truncate a submitted score.

Validate review text and render user-supplied content safely in Telegram. Text length, blank-text treatment, normalization, permitted formatting and any bot-specific differences remain OQ-024 and OQ-026. Do not introduce unapproved limits or make unsupported assumptions about attachments.

### REV-004 — Submission and content moderation

Public reviews, including owner and renter reputation reviews, require approval before their first publication. A submitted, pending or rejected review does not become public merely because the rental has been confirmed. Approval under FR-MOD must apply to the actual reviewed content and must not authorize a changed version.

Keep review eligibility and content approval separate. A moderator's approval cannot resolve a rental dispute or establish that a rental occurred. A dispute decision cannot approve review content. Revalidate the applicable publication conditions before initial publication; OQ-021 governs publication when an open dispute exists.

The moderator decision workflow and audit are defined in FR-MOD. Review-specific rejection reasons, correction and resubmission rules remain OQ-024. Do not duplicate or silently extend the listing moderation policy.

### REV-005 — Review editing and deletion

Only authors may edit their own reviews. Authors and administrators with explicit review-deletion permission may delete reviews. Check the actor and applicable permission on every operation. A moderation permission alone does not grant deletion authority.

Changed public review content must not be exposed before it has been approved. Whether the previous approved version remains visible or contributes to the aggregate while an edit awaits moderation, and what happens when the edit is rejected, remain open under OQ-024. Do not automatically apply the listing material-edit policy to reviews.

Deleted public reviews must not remain visible or contribute to their applicable rating. Deletion must protect private history, preserve audit records as required by the approved retention policy, and respect the applicable uniqueness policy (the one-logical-review limits in REV-002 for listing reviews and private bot feedback, and OQ-023 for owner and renter reviews). OQ-023 and OQ-031 govern recreation, physical deletion, retention and anonymization. Bot-feedback editing details remain OQ-026.

### REV-006 — Confirmation labels

Display the applicable current rental confirmation method alongside every published listing review. Use authoritative confirmation state rather than a stale independent copy stored in the review. The presentation must distinguish all accepted affirmative methods:

| Method | Meaning | Proposed Russian label (not final UI copy) |
|---|---|---|
| Unilateral | One recorded participant has confirmed. | Подтверждено одной стороной |
| Mutual | Both recorded participants have independently confirmed. | Подтверждено обеими сторонами |
| Timeout-based | The outstanding participant did not respond within the approved period and automatic confirmation applied. | Подтверждено автоматически по истечении срока |
| Administrative | An authorized administrator confirmed the rental. | Подтверждено администратором |

An administrative rejection is not an affirmative confirmation method. Never present silence or an administrative decision as mutual confirmation. A later valid change of confirmation method must be reflected in the review representation without creating a new logical review or changing its rating solely because the label changed. Late-confirmation and post-rejection transitions follow FR-RNT and FR-DSP, not a review-specific override.

### REV-007 — Disputes and public visibility

An already published review remains visible during an open dispute, with an additional explicit open-dispute indicator (proposed Russian label: `Открыт спор`). Its rating must be excluded from the aggregate for the duration of the open dispute. Opening a dispute alone must not hide this review, erase its content or implicitly reject its moderation state. Independent author deletion and other applicable authorized moderation decisions remain separate operations.

The open-dispute indicator is independent of the confirmation method. Do not disclose private evidence, participant statements from the dispute case, or administrative notes as part of public review output.

OQ-021 governs a review awaiting first publication when a dispute opens. Suspending first publication is a proposal, not an accepted default. OQ-022 governs the visibility and future eligibility of an existing review after rejection of confirmation or insufficient evidence. Removing a newly ineligible review from public visibility is a proposal pending approval. Regardless of presentation, an ineligible review must not affect the aggregate. After resolution, re-evaluate eligibility and moderation state; restore contribution when all qualifying conditions are again satisfied, not merely because the dispute closed.

### REV-008 — Listing rating

The listing rating is the equal-weight arithmetic mean of the scores from qualifying reviews of that listing. A qualifying review is an eligible, approved, non-deleted listing review without an open dispute. Apply the approved publication and version policy where an edit or disputed first publication is involved. Owner reputation, renter reputation, and private bot feedback are separate.

Let `S` be the sum of the qualifying integer ratings and `N` the number of qualifying reviews. If `N > 0`, the aggregate is `S / N`. Each qualifying review contributes exactly one rating with weight 1, regardless of its confirmation method. Do not add trust weights, priors, age weighting or duplicate votes from multiple rentals.

Example: approved qualifying ratings 5 (mutual), 4 (unilateral), 3 (timeout-based) and 5 (administrative) yield `17 / 4 = 4.25`. A visible disputed review with rating 1 contributes neither to the numerator nor denominator. If that review later qualifies, the mean becomes `18 / 5 = 3.6`.

OQ-025 governs precision, rounding, no-rating representation when `N = 0`, and the displayed counts of visible versus qualifying reviews. Showing no rating rather than zero is a proposal. Never divide by zero or fabricate a rating for a listing without qualifying reviews. Use sufficient numerical precision; do not round each contribution before computing the mean.

Any stored aggregate or read projection must reflect the authoritative eligibility, approved rating, deletion and dispute state. Choose the aggregation and consistency mechanism in the architecture documentation. No cache or projection may be treated as an independent authority for eligibility.

### REV-009 — Private bot feedback

Support a user's rating and text about the bot, subject to the one-logical-bot-review rule and applicable eligibility and author-management policies. Access to private bot feedback is limited to authorized administrators and its author, each within their permitted operations. Bot feedback does not affect owner reputation, renter reputation, or listing ratings.

Do not require rental confirmation for bot feedback merely because listing reviews require it. Additional feedback eligibility, text requirements, and administrative handling remain OQ-026. Editing and deletion permissions follow REV-005. Do not introduce public publication or listing-review moderation for private feedback without an approved change.

### REV-010 — Consistency, audit and notification intent

Repeated or concurrent commands shall not create duplicate logical reviews, overwrite newer content silently, bypass authorization or corrupt rating contributions. Revalidate the relevant rental, moderation, review and dispute state when committing affected changes. Preserve applicable decision history and attributable audit records; use timezone-aware UTC timestamps.

Persist a required outbound notification intent atomically with the associated business change. FR-NTF and OQ-027 own the notification types, recipients and preferences; OQ-028 owns retry policies. Notification failure must not undo a committed review, moderation or dispute decision. Do not invent additional notifications or guarantee exactly-once external Telegram delivery.

### REV-011 — Security and privacy

Protect unpublished reviews, private bot feedback, rental confirmation details and dispute evidence from unauthorized access. Public content must not expose private contact information without consent or private case evidence. Escape untrusted text for the chosen Telegram rendering mode and validate callbacks against current authorization.

Apply abuse controls, safe error handling, least privilege and sanitized operational logs. Keep moderation and administrative audit records distinct from logs. Exact action limits, rate-limit backend failure behavior, retention, deletion and anonymization are governed by OQ-030–031 and the security standards.

### REV-012 — Contextual user reputation

Owner reputation concerns a user’s conduct in the owner role. Renter reputation concerns the same account’s conduct in the renter role. A review cannot target its own author. Keep the two reputation ratings distinct and independent of listing ratings and private bot feedback. Permanently deleting a listing does not remove, reset, or merge either reputation rating.

OQ-021–025 and OQ-031 govern how qualifying participants and repeat interactions are established, uniqueness per user-review category, the effect of rental disputes, editing and recreation, display, and dependent record retention. OQ-025 also governs how each reputation rating is calculated. REV-008 applies only to listing ratings.

## 4. Representative workflows

### 4.1. Unilateral review submission

1. A recorded renter confirms completion under FR-RNT.
2. The renter submits a rating and text; the application verifies current eligibility, input and logical uniqueness.
3. The review is stored for pre-moderation. No wait for mutual or timeout-based confirmation is required.
4. An authorized moderator reviews the actual content under FR-MOD.
5. Apply current eligibility and publication rules; when published, display the applicable confirmation label and include its rating only if it qualifies.

### 4.2. Published review during a dispute

1. Either recorded participant opens an eligible dispute under FR-DSP.
2. The already published review remains visible with an explicit dispute indicator; remove its contribution from the aggregate.
3. An authorized administrator examines the case and records the applicable outcome.
4. Apply the approved post-resolution policy and re-evaluate rating eligibility. Do not automatically approve content or assume every review becomes eligible after closure.

### 4.3. Author maintenance and private feedback

An author submits an authorized edit or deletion command. Apply the applicable version, moderation and lifecycle rules; never expose unapproved changed public content. Private bot feedback remains separate from public listing review processing and aggregates. Unresolved transitions are implementation gates, not permission to invent defaults.

## 5. Error and state-handling rules

- Reject unauthorized actions, invalid ratings, ineligible submissions and conflicting logical duplicates without partial changes or disclosure of unrelated private information.
- Distinguish a repeated command from a new authorized edit or submission. Revalidate stale moderation and dispute decisions; prevent an old result from approving newer content.
- Keep eligibility, moderation, deletion, confirmation method and dispute lifecycle as distinct business dimensions. This specification does not mandate a combined state enum.
- Provide understandable Russian-language feedback for validation, eligibility, moderation and failure states. Exact wording and presentation remain interface design decisions.

## 6. Architecture boundary

Marketplace Service owns review and feedback records, eligibility, public presentation rules and rating calculation. Telegram Gateway owns interaction and FSM state, not authorization or score calculation. Notification Service owns delivery, retry and deduplication, not review eligibility or moderation.

Keep core policies independent of Telegram, HTTP, SQLAlchemy and RabbitMQ. Use the approved PostgreSQL Transactional Outbox + RabbitMQ for required asynchronous communication. Define aggregate boundaries, versioned content storage, transactions, constraints, indexes and read projections in the architecture documents. Do not prescribe ORM classes, endpoint paths, new services or queue topology here.

## 7. Acceptance criteria

These scenarios refine AC-07 and relevant AC-09 requirements. They describe expected verification, not executed tests. Scenarios dependent on open policies are explicitly gated.

| ID / traceability | Scenario | Expected behavior |
|---|---|---|
| AC-REV-01 / REV-001,004 | Recorded renter confirms; owner has not responded. | Permit valid eligible submission immediately; require approval before publication. |
| AC-REV-02 / REV-001,011 | Nonparticipant, owner reviewing own listing, or renter with another listing's confirmation submits. | Deny; no unauthorized review or information disclosure. |
| AC-REV-03 / REV-002,010 | Repeated/concurrent submissions for the same author and listing, including different rental references. | At most one logical listing review; no duplicate effects. |
| AC-REV-04 / REV-002,009 | Same author submits multiple bot reviews concurrently. | At most one logical bot review; no duplicate effects. |
| AC-REV-05 / REV-003 | Submit ratings 1 and 5, then invalid values such as 0, 6, 2.5 or null. | Accept valid boundaries subject to other conditions; reject invalid values without coercion into a valid score. |
| AC-REV-06 / REV-004 | Review is pending, rejected or approved for actual submitted content. | No first publication before valid approval; enforce independent eligibility rules. |
| AC-REV-07 / REV-004,005,010 | Author edits; a moderator concurrently approves obsolete content. | Changed content cannot become public on stale approval; previous-version policy follows OQ-024. |
| AC-REV-08 / REV-005,011 | An author edits or deletes their review, an administrator with deletion permission deletes a review, and a nonauthor attempts an edit. | Only author edits and authorized deletions succeed. Deleted public reviews are excluded from public output and their applicable rating. Recreation follows OQ-023. |
| AC-REV-09 / REV-006 | Published review has each of the four accepted confirmation methods. | Distinct truthful labels; no implication of independent verification. |
| AC-REV-10 / REV-006 | Confirmation method changes through a valid FR-RNT transition. | Updated label; no new logical review or weighting change solely from the method. |
| AC-REV-11 / REV-007,008 | Already published review becomes disputed. | Review stays visible with dispute indicator; rating removed from numerator and denominator; moderation state not implicitly rejected. |
| AC-REV-12 / REV-007,008 | Dispute resolves and all qualifying conditions are satisfied again. | Restore exactly one contribution and remove the open-dispute indicator; do not restore an ineligible review. |
| AC-REV-13 / REV-008 | Mix qualifying reviews of different confirmation methods with pending, rejected, deleted and disputed reviews. | Arithmetic mean includes only qualifying reviews, each with equal weight. |
| AC-REV-14 / REV-008 | No qualifying reviews exist or the last qualifying contribution is removed. | No division by zero or invented rating; display follows OQ-025 once approved. |
| AC-REV-15 / REV-007,011 | Review or dispute data is rendered publicly. | No private evidence, administrative notes or unauthorized contact data disclosed. |
| AC-REV-16 / REV-009,011 | User submits bot feedback; unrelated user or unauthorized moderator attempts access. | Only authorized administrators and the author may access the feedback within their permitted operations. Neither reputation rating nor the listing rating changes. |
| AC-REV-17 / REV-001,004,005,007 | Dispute opens before initial publication, confirmation is rejected, or a deleted review is recreated. | Apply approved OQ-021–024 and applicable FR-RNT/FR-DSP policies; dependent transitions remain gated. |
| AC-REV-18 / REV-010 | Process or broker fails after committing a business change with required notification intent. | Committed state and intent remain recoverable; no duplicate internal logical effects. |
| AC-REV-19 / REV-003,004,012 | A user has owner and renter reputation as well as a rated listing; one reputation contribution changes | The changed reputation applies only to its contextual role. The other reputation rating and listing rating are unaffected. Public reputation content requires moderation and prohibits self-review. |
| AC-REV-20 / REV-012, LST-011 | An associated listing is permanently deleted | Both user reputation ratings survive. Listing review retention follows the separately approved OQ-031 policy. |

Domain/application tests should cover eligibility, author authorization, rating boundaries, label derivation and arithmetic mean with dispute exclusion and restoration. PostgreSQL integration tests should cover uniqueness under concurrency, integer/range/non-null constraints, stale edit/approval races, dispute/aggregate consistency and atomic business/outbox persistence. Integration or end-to-end tests should verify public Russian-language labels, private feedback access and review visibility. Use approved policies for gated tests; do not claim execution based on this specification alone.

## 8. Unresolved decisions and implementation gates

[OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) is the authoritative register.

- **OQ-021:** first publication when a dispute is open; proposed suspension awaits approval.
- **OQ-022:** public visibility, editing and eligibility following rejected confirmation or insufficient evidence.
- **OQ-023:** review deletion/recreation semantics and qualifying-rental association when multiple rentals exist.
- **OQ-024:** review text limits, edited-content moderation, previous approved version visibility/contribution and resubmission; eligibility without a renter statement is an additional clarification to coordinate with FR-RNT.
- **OQ-025:** rounding, precision, empty-rating representation and visible versus contributing review counts.
- **OQ-026:** additional bot-feedback eligibility and text/editing policies.
- **OQ-002, OQ-015–020, OQ-027–028, OQ-030–031:** related permissions, confirmation/dispute transitions, notification policies, abuse controls and retention.
- **OQ-033–037:** aggregate and transaction boundaries, integration contracts, outbox processing, scheduling and persistence; applicable technical choices belong in architecture documentation.

The accepted immediate renter-review eligibility, one-logical-review limits, rating range, author editing/deletion, pre-moderation, confirmation labels, visible-but-rating-excluded treatment during an open dispute, equal weighting and private bot feedback remain in force. Open questions block only dependent behavior, not unrelated approved functionality.

## 9. Out of scope and related documents

Out of scope: public bot feedback, trust-weighted ratings, automated fraud findings, independent rental verification, financial settlement and unrestricted disclosure of private dispute evidence. No implementation, physical database schema or runtime verification is asserted.

- [Main Technical Specification](../REQUIREMENTS.md) — FR-REV, AC-07, AC-09.
- [Glossary](../GLOSSARY.md), [Open Questions](../OPEN_QUESTIONS.md).
- [Identity and Access](identity-and-access.md), [Listings](listings.md), [Moderation](moderation.md), [Rental Confirmation](rental-confirmation.md), [Disputes](disputes.md).
- [Documentation Policy](../../engineering/DOCUMENTATION_POLICY.md).

[Notifications](notifications.md) defines delivery behavior. Domain, data and integration architecture write-ups remain pending.

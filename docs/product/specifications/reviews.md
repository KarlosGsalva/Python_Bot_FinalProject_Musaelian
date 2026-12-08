# Feature Specification — Reviews and Ratings

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Parent requirement:** FR-REV\
**Related requirements:** FR-ID, FR-LST, FR-MOD, FR-RNT, FR-DSP, FR-NTF; NFR-01–06, NFR-08; AC-07, AC-09, AC-11, AC-12\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Requirements baseline reflecting owner-approved decisions; unresolved policies remain explicitly open.

## 1. Purpose and scope

Support four review categories: owner reputation, renter reputation, listing reviews, and private bot feedback. Owner and renter are contextual roles of one user account. Keep their reputation ratings independent of each other and of listing ratings. Listing deletion does not remove either reputation rating.

This specification owns review eligibility, logical uniqueness, rating and text validation, author editing and deletion, public review presentation, listing rating eligibility and private bot feedback. FR-RNT owns rental confirmation methods and participant statements; FR-DSP owns rental-confirmation disputes, ordinary public review disputes and their administrative decisions; FR-MOD owns content moderation and safety/privacy reports; FR-NTF owns notification delivery. Use the terminology in [GLOSSARY.md](../GLOSSARY.md).

A confirmation label describes the basis of a rental claim, not independent proof of physical handover, payment or contract performance. The review capability does not require a full booking or payment subsystem.

## 2. Actors and permissions

| Actor | Permitted responsibility |
|---|---|
| Eligible renter | Submit a listing review or an eligible owner reputation review; edit or delete their own reviews subject to applicable lifecycle rules. |
| Listing owner | Submit an eligible renter reputation review and exercise participant dispute rights under FR-DSP. Cannot review their own listing or themselves, or edit another author’s review. |
| Eligible affected party | Dispute a public review affecting them or their own listing under DSP-010–011; no authority to edit or delete another author’s review follows from filing a dispute. |
| Registered user | Read published reviews in the bot, including applicable confirmation and dispute labels and public rating information, subject to applicable acceptance and authorization. Submit and manage their own private bot feedback subject to the approved eligibility policy. |
| Authorized moderator | Moderate submitted public review content within granted permissions under FR-MOD. |
| Administrator with the applicable permission | Delete reviews, access private bot feedback or resolve rental-confirmation and public review disputes only within the explicit permission for each operation under ID-007. Only the author may edit their review. |
| System worker | Process authorized event and delivery work; cannot impersonate authors, approve content or resolve disputes. |

Apply resource-specific authorization in application logic. A review identifier, rental reference, Telegram callback or access to an administrative menu is not sufficient authority. Role granularity follows FR-ID and OQ-002. The additional eligibility conditions for bot feedback remain OQ-026.

## 3. Business requirements and invariants

### REV-001 — Listing review eligibility

A listing review shall be associated with its authenticated author, the reviewed listing and an applicable rental confirmation belonging to that listing and renter. Validate these relationships against authoritative records rather than trusting client-supplied identifiers or labels. The recorded owner cannot review their own listing.

A recorded renter who has personally confirmed rental completion may submit a listing review immediately, without waiting for owner confirmation or the automatic confirmation timeout. Submission remains subject to eligibility, validation and pre-moderation. An owner's confirmation alone does not establish that the renter personally confirmed completion.

Eligibility to submit a first or recreated listing review after permanent listing deletion remains open under OQ-023. A surviving rental confirmation or dispute record does not settle that eligibility.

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

Keep review eligibility and content approval separate. A moderator's approval cannot resolve a rental dispute or establish that a rental occurred. A dispute decision cannot approve review content. Revalidate the applicable publication conditions before initial publication; OQ-021 governs publication when an open rental-confirmation dispute exists. Ordinary public review disputes follow REV-013 and FR-DSP.

The moderator decision workflow and audit are defined in FR-MOD. Review-specific rejection reasons, correction and resubmission rules remain OQ-024. Do not duplicate or silently extend the listing moderation policy.

### REV-005 — Review editing and deletion

Only authors may edit their own reviews. Authors and administrators with explicit review-deletion permission may delete reviews. Check the actor and applicable permission on every operation. A moderation permission alone does not grant deletion authority.

The review application use case shall deny any edit while an ordinary public review dispute concerning that review is open, including an accepted appeal that remains active. Check authoritative case state at the edit mutation, including when opening a dispute or accepting an appeal races with an edit. Denial leaves the review, its versions, moderation and rating state unchanged and creates no edit-related business effects.

If the edit commits first, apply the existing publication- and version-specific dispute rules in DSP-010. How to handle an already submitted edit awaiting publication when a dispute or appeal opens remains open under OQ-024 and OQ-043. After case closure, re-evaluate edit eligibility under the remaining applicable rules. An unused appeal window after closure, a dispute about another review, a rental-confirmation dispute alone or a safety/privacy report alone does not trigger this edit restriction.

Changed public review content must not be exposed before it has been approved. The publication of a materially edited approved version renews dispute eligibility only for materially changed content under DSP-010; submission for moderation and minor edits do not renew that window. Exact materiality criteria remain open under OQ-024. Whether the previous approved version remains visible or contributes to the aggregate while an edit awaits moderation, and what happens when the edit is rejected, remain open under OQ-024. Do not automatically apply the listing material-edit policy to reviews.

Deleted public reviews must not remain visible or contribute to their applicable rating. Deletion must protect private history, preserve audit records as required by the approved retention policy, and respect the applicable uniqueness policy (the one-logical-review limits in REV-002 for listing reviews and private bot feedback, and OQ-023 for owner and renter reviews). OQ-023 and OQ-031 govern recreation, physical deletion, retention and anonymization. Bot-feedback editing details remain OQ-026.

The edit restriction leaves existing deletion permissions in force. Deletion of a review during an existing dispute or appeal does not terminate, suspend or otherwise change the dispute lifecycle. Preserve its respondent association and necessary historical version context under DSP-013, subject to the applicable privacy and retention policy. The deleted review remains nonpublic and excluded from its rating; its deletion must not reset existing dispute or appeal limits or be used to evade resolution. Preserve existing safety/privacy reports independently under FR-MOD. The physical storage and recreation policy remains open.

### REV-006 — Confirmation labels

Display the applicable current rental confirmation method alongside every published listing review. Use authoritative confirmation state rather than a stale independent copy stored in the review. The presentation must distinguish all accepted affirmative methods:

| Method | Meaning | Proposed Russian label (not final UI copy) |
|---|---|---|
| Unilateral | One recorded participant has confirmed. | Подтверждено одной стороной |
| Mutual | Both recorded participants have independently confirmed. | Подтверждено обеими сторонами |
| Timeout-based | The outstanding participant did not respond within the approved period and automatic confirmation applied. | Подтверждено автоматически по истечении срока |
| Administrative | An authorized administrator confirmed the rental. | Подтверждено администратором |

An administrative rejection is not an affirmative confirmation method. Never present silence or an administrative decision as mutual confirmation. A later valid change of confirmation method must be reflected in the review representation without creating a new logical review or changing its rating solely because the label changed. Late-confirmation and post-rejection transitions follow FR-RNT and FR-DSP, not a review-specific override.

### REV-007 — Rental-confirmation disputes and public visibility

An already published listing review affected by an open rental-confirmation dispute remains visible with an additional explicit open-dispute indicator (proposed Russian label: `Открыт спор`), subject to independent authorized deletion and moderation measures. Its rating must be excluded from the listing aggregate for the duration of the open rental dispute. Opening that dispute alone must not hide this review, erase its content or implicitly reject its moderation state. Ordinary public review disputes follow REV-013 instead. Do not extend the rental-dispute visibility or automatic exclusion rule to owner or renter reputation reviews without an approved policy.

The open-dispute indicator is independent of the confirmation method. Do not disclose private evidence, participant statements from the dispute case, or administrative notes as part of public review output.

OQ-021 governs a listing review awaiting first publication when a rental-confirmation dispute opens. Suspending first publication is a proposal, not an accepted default. OQ-022 governs the visibility and future eligibility of an existing review after rejection of confirmation or insufficient evidence. Removing a newly ineligible review from public visibility is a proposal pending approval. Regardless of presentation, an ineligible review must not affect the aggregate. After resolution, re-evaluate eligibility and moderation state; restore contribution when all qualifying conditions are again satisfied, not merely because the dispute closed.

### REV-008 — Listing rating

The listing rating is the equal-weight arithmetic mean of the scores from qualifying reviews of that listing. A qualifying review is an eligible, approved, non-deleted listing review that is not affected by an open rental-confirmation dispute and is not subject to an authorized rating-exclusion decision under REV-013. Apply the approved publication and version policy where an edit or disputed first publication is involved. An ordinary public review dispute or safety/privacy report alone does not disqualify an otherwise qualifying review. Rating treatment during an authorized temporary protective hiding remains open under REV-014. Owner reputation, renter reputation, and private bot feedback are separate.

Let `S` be the sum of the qualifying integer ratings and `N` the number of qualifying reviews. If `N > 0`, the aggregate is `S / N`. Each qualifying review contributes exactly one rating with weight 1, regardless of its confirmation method. Do not add trust weights, priors, age weighting or duplicate votes from multiple rentals.

Example: approved qualifying ratings 5 (mutual), 4 (unilateral), 3 (timeout-based) and 5 (administrative) yield `17 / 4 = 4.25`. A visible listing review with rating 1 affected by an open rental-confirmation dispute contributes neither to the numerator nor denominator. If that review later qualifies, the mean becomes `18 / 5 = 3.6`. If an ordinary review dispute alone is opened against an otherwise qualifying review rated 1, its contribution remains included; the mean remains `18 / 5 = 3.6` unless a separate applicable rule excludes it.

OQ-025 governs precision, rounding, no-rating representation when `N = 0`, and the displayed counts of visible versus qualifying reviews. Showing no rating rather than zero is a proposal. Never divide by zero or fabricate a rating for a listing without qualifying reviews. Use sufficient numerical precision; do not round each contribution before computing the mean.

Any stored aggregate or read projection must reflect the authoritative eligibility, approved rating, deletion and dispute state. Choose the aggregation and consistency mechanism in the architecture documentation. No cache or projection may be treated as an independent authority for eligibility.

### REV-009 — Private bot feedback

Support a user's rating and text about the bot, subject to the one-logical-bot-review rule and applicable eligibility and author-management policies. Access to private bot feedback is limited to authorized administrators and its author, each within their permitted operations. Bot feedback does not affect owner reputation, renter reputation, or listing ratings.

Do not require rental confirmation for bot feedback merely because listing reviews require it. Additional feedback eligibility, text requirements, and administrative handling remain OQ-026. Editing and deletion permissions follow REV-005. Do not introduce public publication or listing-review moderation for private feedback without an approved change.

### REV-010 — Consistency, audit and notification intent

Repeated or concurrent commands shall not create duplicate logical reviews, overwrite newer content silently, bypass authorization or corrupt rating contributions. Revalidate the relevant rental, moderation, review and dispute state when committing affected changes. Preserve applicable decision history and attributable audit records; use timezone-aware UTC timestamps.

Persist a required outbound notification intent atomically with the associated business change. FR-DSP owns the approved public review dispute notification recipients and decision fallback (DSP-008, DSP-014); FR-NTF and OQ-027 own delivery categories, remaining recipient details and preferences; OQ-028 owns retry policies. Notification failure must not undo a committed review, moderation or dispute decision. Do not invent additional notifications or guarantee exactly-once external Telegram delivery.

### REV-011 — Security and privacy

Reading public reviews inside the bot shall require completed application registration, applicable terms acceptance and privacy notice acknowledgment, and current authorization under ID-002, ID-004 and ID-006. Apply the current visibility rules for the review category.

Protect unpublished reviews, private bot feedback, rental confirmation details and dispute evidence from unauthorized access. Public content must not expose private contact information without consent or private case evidence. Escape untrusted text for the chosen Telegram rendering mode and validate callbacks against current authorization.

Apply abuse controls, safe error handling, least privilege and sanitized operational logs. Keep moderation and administrative audit records distinct from logs. Exact action limits, rate-limit backend failure behavior, retention, deletion and anonymization are governed by OQ-030–031 and the security standards.

### REV-012 — Contextual user reputation

Owner reputation concerns a user’s conduct in the owner role. Renter reputation concerns the same account’s conduct in the renter role. A review cannot target its own author. Keep the two reputation ratings distinct and independent of listing ratings and private bot feedback. Permanently deleting a listing does not remove, reset, or merge either reputation rating.

OQ-021–025 and OQ-031 govern how qualifying participants and repeat interactions are established, uniqueness per user-review category, the effect of rental disputes, editing and recreation, display, and dependent record retention. OQ-025 also governs how each reputation rating is calculated. REV-008 applies only to listing ratings. Ordinary review disputes and authorized rating exclusion apply to both public reputation categories under REV-013; their eligibility, uniqueness and aggregation formulas remain open.

### REV-013 — Ordinary public review disputes

All three public review categories are subject to ordinary public review disputes under DSP-010–012; private bot feedback is excluded. Apply the owning dispute specification for affected-party eligibility, the 30-day publication-based submission window, version-specific limits, mandatory reason, 14-day notification-based appeal window, appeal grounds and authorized resolution. A materially edited version renews eligibility only for the changed content after public publication; minor edits do not renew it. Retain the publication and version information necessary to enforce the approved dispute rules. The exact materiality, deadline boundaries and recreation semantics remain open.

Opening an ordinary review dispute does not itself hide the review, change its moderation state or exclude its score from the applicable rating aggregate. Rating exclusion on ordinary review dispute grounds requires an authorized administrative decision on established grounds under DSP-012. Apply that decision only to the affected review and its applicable aggregate; do not merge reputation categories or change rental confirmation solely because of an ordinary review dispute. Independent deletion, moderation and other applicable eligibility rules remain in force. Detailed exclusion grounds, scope across later versions, duration and restoration after a decision remain open; do not automatically restore a rating merely because an ordinary dispute closes.

Apply REV-005 for edit eligibility during the case and after closure. Filing or resolving a dispute does not confer authority to edit or delete another user’s review. Apply REV-005 and DSP-013 when content is deleted.

### REV-014 — Safety and privacy reports and protective measures

Apply the separate reporting workflow under FR-MOD (MOD-011–014), including reports of fraud, threats, privacy violations or potentially illegal content regardless of content age. Do not renew ordinary review dispute or appeal limits through a report. A report alone must not hide a review, change its rating contribution or impose sanctions. An authorized moderator may temporarily hide affected public content for urgent safety or privacy risks under MOD-013. Enforce that visibility decision independently of the ordinary review dispute rules. The rating contribution during temporary protective hiding, including restoration after lifting the measure, remains open. Do not infer exclusion or inclusion from the protective measure alone before the policy is approved. Authorized deletion of a public review removes its rating under REV-005.

The effect of temporary protective hiding on ordinary review-dispute filing eligibility, running deadlines and any public indication of the review or dispute remains open under OQ-043 and OQ-046. Rating treatment remains governed by OQ-044.

## 4. Representative workflows

### 4.1. Unilateral review submission

1. A recorded renter confirms completion under FR-RNT.
2. The renter submits a rating and text; the application verifies current eligibility, input and logical uniqueness.
3. The review is stored for pre-moderation. No wait for mutual or timeout-based confirmation is required.
4. An authorized moderator reviews the actual content under FR-MOD.
5. Apply current eligibility and publication rules; when published, display the applicable confirmation label and include its rating only if it qualifies.

### 4.2. Published listing review during a rental-confirmation dispute

1. Either recorded participant opens an eligible rental-confirmation dispute under FR-DSP.
2. The already published listing review remains visible with an explicit dispute indicator, subject to independent authorized deletion and moderation; remove its contribution from the listing aggregate.
3. An authorized administrator examines the case and records the applicable outcome.
4. Apply the approved post-resolution policy and re-evaluate rating eligibility. Do not automatically approve content or assume every review becomes eligible after closure.

### 4.3. Author maintenance and private feedback

An author requests an edit or deletion, or an administrator requests deletion with the applicable permission. Evaluate the requested operation under REV-005 at the mutation. Apply the applicable version, moderation and lifecycle rules; never expose unapproved changed public content. Private bot feedback remains separate from public listing review processing and aggregates. Unresolved transitions are implementation gates, not permission to invent defaults.

### 4.4. Ordinary public review dispute and content deletion

1. An eligible affected party submits a reason concerning a published review version under DSP-010.
2. Apply the submission and appeal limits in FR-DSP and the edit-eligibility rule in REV-005. Preserve the review’s existing visibility and rating eligibility on filing alone.
3. An authorized administrator resolves the dispute under DSP-011–012; apply any authorized rating exclusion and independent moderation decisions under the applicable rules.
4. If the review is deleted while the case or appeal is open, remove its public representation and rating contribution but retain the case and respondent association under REV-005 and DSP-013.

## 5. Error and state-handling rules

- Reject unauthorized actions, invalid ratings, ineligible submissions and conflicting logical duplicates without partial changes or disclosure of unrelated private information.
- Distinguish a repeated command from a new authorized edit or submission. Revalidate stale moderation and dispute decisions; prevent an old result from approving newer content.
- Keep eligibility, moderation, deletion, confirmation method and dispute lifecycle as distinct business dimensions. This specification does not mandate a combined state enum.
- Provide understandable Russian-language feedback for validation, eligibility, moderation and failure states. Exact wording and presentation remain interface design decisions.

## 6. Architecture boundary

Marketplace Service owns review and feedback records, eligibility, public presentation rules and rating calculation. Telegram Gateway owns interaction and FSM state, not authorization or score calculation. Notification Service owns delivery, retry and deduplication, not review eligibility or moderation.

Keep core policies independent of Telegram, HTTP, SQLAlchemy and RabbitMQ. Use the approved PostgreSQL Transactional Outbox + RabbitMQ for required asynchronous communication. Define aggregate boundaries, versioned content storage, transactions, constraints, indexes and read projections in the architecture documents. Do not prescribe ORM classes, endpoint paths, new services or queue topology here.

## 7. Acceptance criteria

These scenarios refine AC-07 and relevant AC-09, AC-11 and AC-12 requirements. They describe expected verification, not executed tests. Scenarios dependent on open policies are explicitly gated.

| ID / traceability | Scenario | Expected behavior |
|---|---|---|
| AC-REV-01 / REV-001,004 | Recorded renter confirms; owner has not responded. | Permit valid eligible submission immediately; require approval before publication. |
| AC-REV-02 / REV-001,011 | Nonparticipant, owner reviewing own listing, or renter with another listing's confirmation submits. | Deny; no unauthorized review or information disclosure. |
| AC-REV-03 / REV-002,010 | Repeated/concurrent submissions for the same author and listing, including different rental references. | At most one logical listing review; no duplicate effects. |
| AC-REV-04 / REV-002,009 | Same author submits multiple bot reviews concurrently. | At most one logical bot review; no duplicate effects. |
| AC-REV-05 / REV-003 | Submit ratings 1 and 5, then invalid values such as 0, 6, 2.5 or null. | Accept valid boundaries subject to other conditions; reject invalid values without coercion into a valid score. |
| AC-REV-06 / REV-004 | Review is pending, rejected or approved for actual submitted content. | No first publication before valid approval; enforce independent eligibility rules. |
| AC-REV-07 / REV-004,005,010 | Author edits; a moderator concurrently approves obsolete content. | Changed content cannot become public on stale approval; previous-version policy follows OQ-024. |
| AC-REV-08 / REV-005,011 | An author edits their review when otherwise eligible or deletes it. An administrator with deletion permission deletes a review, and a nonauthor attempts an edit. | Allow an eligible author edit and authorized deletions. Deny a nonauthor edit. Deleted public reviews are excluded from public output and their applicable rating. Recreation follows OQ-023. |
| AC-REV-09 / REV-006 | Published review has each of the four accepted confirmation methods. | Distinct truthful labels; no implication of independent verification. |
| AC-REV-10 / REV-006 | Confirmation method changes through a valid FR-RNT transition. | Updated label; no new logical review or weighting change solely from the method. |
| AC-REV-11 / REV-007,008 | An already published listing review becomes affected by an open rental-confirmation dispute. | Review stays visible with dispute indicator, subject to independent authorized deletion and moderation; rating removed from numerator and denominator; moderation state not implicitly rejected. |
| AC-REV-12 / REV-007,008 | Rental-confirmation dispute resolves and all qualifying conditions are satisfied again. | Restore exactly one contribution and remove the open-dispute indicator; do not restore an ineligible review. |
| AC-REV-13 / REV-008 | Mix qualifying reviews of different confirmation methods with pending, rejected, deleted, rental-disputed and independently rating-excluded reviews. | Arithmetic mean includes only qualifying reviews, each with equal weight; an ordinary review dispute alone does not remove a contribution. |
| AC-REV-14 / REV-008 | No qualifying reviews exist or the last qualifying contribution is removed. | No division by zero or invented rating; display follows OQ-025 once approved. |
| AC-REV-15 / REV-007, REV-011, ID-002, ID-004, ID-006 | A Telegram user requests a public review in the bot before completing registration or required acceptance. Repeat with a registered, authorized reader whose required acceptance is current. | Show public review content only to the reader meeting all prerequisites and only when currently visible. Exclude private evidence, administrative notes and unauthorized contact data. |
| AC-REV-16 / REV-009,011 | User submits bot feedback; unrelated user or unauthorized moderator attempts access. | Only authorized administrators and the author may access the feedback within their permitted operations. Neither reputation rating nor the listing rating changes. |
| AC-REV-17 / REV-001,004,005,007 | Rental-confirmation dispute opens before initial publication, confirmation is rejected, or a deleted review is recreated. | Apply approved OQ-021–024 and applicable FR-RNT/FR-DSP policies; dependent transitions remain gated. |
| AC-REV-18 / REV-010 | Process or broker fails after committing a business change with required notification intent. | Committed state and intent remain recoverable; no duplicate internal logical effects. |
| AC-REV-19 / REV-003,004,012 | A user has owner and renter reputation as well as a rated listing; one reputation contribution changes | The changed reputation applies only to its contextual role. The other reputation rating and listing rating are unaffected. Public reputation content requires moderation and prohibits self-review. |
| AC-REV-20 / REV-012, LST-011 | An associated listing is permanently deleted | Both user reputation ratings survive. Listing review retention follows the applicable OQ-031 policy once approved. |
| AC-REV-21 / REV-004,012–013 | Eligible affected party disputes each public review category; another actor attempts an unauthorized dispute or targets private bot feedback. | Apply DSP-010–011 eligibility and limits only to eligible public reviews; no edit/delete authority follows from filing. |
| AC-REV-22 / REV-005,013 | Publish a materially edited approved version or make a minor edit; attempt another dispute. | Apply DSP-010 publication-based renewal only to materially changed content. Submission for moderation and minor edits do not renew eligibility; exact materiality and time boundaries follow the approved policy once resolved. |
| AC-REV-23 / REV-007–008,012–013 | Open an ordinary dispute against an otherwise eligible public review. | No automatic hiding, moderation rejection or rating exclusion; no automatic rental-confirmation transition. The existing rental-dispute exclusion remains independently enforced for listing reviews. |
| AC-REV-24 / REV-008,012–013 | An authorized administrator applies an ordinary-dispute rating exclusion on established grounds, or an unauthorized actor attempts it. | Only an authorized decision changes contribution on those grounds; unrelated aggregates are unaffected. Verify exact grounds, duration and restoration when approved. |
| AC-REV-25 / REV-005,013 | Author or administrator with explicit deletion permission deletes a public review during an open dispute or active appeal. | Deletion succeeds under the existing permissions. The review becomes nonpublic and stops contributing to its rating. The case and respondent remain associated, with no closure or limit reset due to deletion. Historical context follows DSP-013 and approved retention policy. |
| AC-REV-26 / REV-014 | Submit a safety/privacy report after ordinary dispute eligibility expires, then apply an authorized urgent protective hiding measure. | Report follows FR-MOD without resetting ordinary limits or automatically hiding content or changing ratings. Authorized hiding removes public visibility; rating treatment during temporary protection is gated pending approval. |
| AC-REV-27 / REV-005,013, DSP-011 | The author of a disputed public review attempts an edit during the open ordinary dispute or its active appeal, including through a stale action. | The application denies the edit. Review content, versions, moderation, publication and rating state stay unchanged. No edit-related business effects occur. |
| AC-REV-28 / REV-005,010, DSP-010–011 | Opening a case or accepting an eligible appeal races with an author edit. | If the dispute or appeal becomes active first, deny the edit. If the edit commits first, apply the existing eligibility and limits for the applicable published version. Pending-edit handling remains gated under OQ-024/OQ-043. |
| AC-REV-29 / REV-005,007,013–014 | The case closes with or without an unused appeal window, or only an unrelated review dispute, rental-confirmation dispute or safety/privacy report exists. | These conditions alone do not block editing under REV-005. Re-evaluate the author's request against all other applicable rules and leave rental-dispute rating and visibility rules in force. |

Domain/application tests should cover eligibility, author authorization, rating boundaries, label derivation and arithmetic mean with dispute exclusion and restoration. PostgreSQL integration tests should cover uniqueness under concurrency, integer/range/non-null constraints, stale edit/approval races, dispute/aggregate consistency and atomic business/outbox persistence. Integration or end-to-end tests should verify public Russian-language labels, private feedback access and review visibility. Use approved policies for gated tests; do not claim execution based on this specification alone.

## 8. Unresolved decisions and implementation gates

[OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) is the authoritative register.

- **OQ-021:** first publication when a rental-confirmation dispute is open; proposed suspension awaits approval.
- **OQ-022:** public visibility, editing and eligibility following rejected confirmation or insufficient evidence.
- **OQ-023:** review deletion/recreation, including first or recreated listing reviews after permanent listing deletion, and qualifying-rental association when multiple rentals exist. Eligibility and uniqueness for owner and renter reputation reviews remain open. Existing disputes and reports survive deletion under DSP-013 and FR-MOD.
- **OQ-024:** review text limits, edited-content moderation, previous approved version visibility/contribution, materiality criteria and resubmission. How a previously submitted edit awaiting publication is handled when a case opens remains open with OQ-043. Coordinate eligibility without a renter statement with FR-RNT.
- **OQ-025:** rounding, precision, empty-rating representation and visible versus contributing review counts; owner and renter reputation aggregation and effects of rental disputes on those ratings.
- **OQ-026:** additional bot-feedback eligibility and text/editing policies.
- **OQ-002, OQ-015–020, OQ-027–028, OQ-030–031:** related permissions, confirmation/dispute transitions, notification policies, abuse controls and retention.
- **OQ-033–037:** aggregate and transaction boundaries, integration contracts, outbox processing, scheduling and persistence; applicable technical choices belong in architecture documentation.
- **OQ-043/OQ-046:** effects of temporary protective hiding on ordinary review-dispute filing, deadlines or public indicators.
- **OQ-044:** grounds, scope, duration and reversal of rating exclusion, and contribution during protective hiding and after lifting the measure.
- **OQ-045:** effects of sanctions on review operations under FR-ID.

The accepted immediate renter-review eligibility, one-logical-review limits, rating range, author editing/deletion, pre-moderation, confirmation labels, visible-but-rating-excluded treatment of published listing reviews during an open rental-confirmation dispute, equal weighting for listing ratings and private bot feedback remain in force. Ordinary review disputes do not automatically exclude ratings, and review deletion does not terminate existing disputes. Open questions block only dependent behavior, not unrelated approved functionality.

## 9. Out of scope and related documents

Out of scope: public bot feedback, trust-weighted ratings, automated fraud findings, independent rental verification, financial settlement and unrestricted disclosure of private dispute evidence. No implementation, physical database schema or runtime verification is asserted.

- [Main Technical Specification](../REQUIREMENTS.md) — FR-REV, AC-07, AC-09, AC-11, AC-12.
- [Glossary](../GLOSSARY.md), [Open Questions](../OPEN_QUESTIONS.md).
- [Identity and Access](identity-and-access.md), [Listings](listings.md), [Moderation](moderation.md), [Rental Confirmation](rental-confirmation.md), [Disputes](disputes.md).

[Notifications](notifications.md) defines delivery behavior. Applicable architecture and engineering documents govern implementation design and verification; consult their approved rules when relevant.

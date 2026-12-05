# Feature Specification — Moderation

**Project:** `Python_Bot_FinalProject_Musaelian`  
**Intended path:** `docs/product/specifications/moderation.md`  
**Parent requirement:** FR-MOD  
**Related requirements:** FR-ID, FR-LST, FR-SRC, FR-SAV, FR-DSP, FR-REV, FR-NTF, FR-PUB; NFR-01–04, NFR-08; AC-02, AC-07, AC-08, AC-09  
**Version:** 0.1  
**Date:** 2026-11-27  
**Status:** Draft for owner approval; approved business rules are distinguished from unresolved policies and design proposals.

## 1. Purpose and scope

Provide authorized content moderation before public publication of rental listings and listing reviews. Moderation protects public content eligibility, records attributable decisions and enables owners to correct rejected listings.

This specification owns the content-moderation workflow, approval and rejection semantics, moderation authorization at the use-case boundary, and decision audit requirements. The listing specification owns listing content and activation. The review specification owns review eligibility, editing, deletion, dispute-related visibility and aggregate-rating rules. The dispute specification owns administrative decisions about rental confirmation, not content moderation.

Use the terminology in [GLOSSARY.md](../GLOSSARY.md). The Marketplace Service owns moderation decisions and authoritative content state. External publication and notification delivery do not decide whether content is approved.

## 2. Actors and permissions

| Actor | Responsibility and boundary |
|---|---|
| Listing owner | Submit their own listing, receive the decision and correct/resubmit rejected content. Cannot approve content solely by virtue of ownership. |
| Eligible review author | Submit their own listing review under FR-REV and receive applicable moderation outcomes. Editing and resubmission follow the approved review policy. |
| Moderator | Inspect submissions and approve or reject within explicitly granted permissions. |
| Administrator | Perform moderation only when authorized for the relevant action; dispute-resolution authority does not automatically grant content-moderation authority. |
| System worker | Process authorized downstream effects without inventing moderation decisions or impersonating a moderator. |

Common identity and permission requirements are defined in [identity-and-access.md](identity-and-access.md). The exact permission granularity, role composition and grant/revocation procedures remain open under OQ-002. A rule governing moderators' decisions on their own content is a clarification candidate, not an approved exception or permission.

## 3. Detailed requirements and invariants

### MOD-001 — Submission and pre-moderation

The system shall make valid submitted listings and public reviews available for review by authorized moderators. Submission shall not constitute approval or grant public visibility. Draft content and failed or unauthorized submissions shall not become public.

Validate listings under FR-LST and reviews under FR-REV before accepting submissions. Review eligibility is independent of content approval. A renter who has confirmed completion may submit a review immediately, without awaiting mutual or timeout-based confirmation, subject to the approved eligibility and pre-moderation rules.

FR-REV limits access to private bot feedback to authorized administrators and its author, each within their permitted operations. It is not a public listing review and shall not enter the public-review publication workflow merely because it contains a rating or text.

### MOD-002 — Moderator access and decision authority

An authorized moderator shall be able to view pending submissions within their permission scope, inspect submitted content, and record approval or rejection. Return an explicit empty queue when there are no permitted pending submissions. Check authorization at queue access and again when deciding. A denied queue request must reveal neither content nor queue metadata.

A moderation action shall target a specific submission and the content reviewed by the moderator. An arbitrary listing or review identifier, a Telegram callback or access to an administrative menu shall not establish authority.

Unauthorized decisions shall have no moderation effect. Pending content and associated personal data shall be available only to actors authorized for the applicable purpose. Exact queue ordering, assignment and filtering are not specified as approved requirements.

### MOD-003 — Approval and publication eligibility

Approval shall apply to the content actually reviewed and shall not authorize changed content. An approval decision shall be recorded before any initial public publication of the approved content.

For listings, public discovery and initial Telegram publication shall satisfy LST-005: current content is approved, approval remains valid and the listing is active. Approval alone shall not override unpublishing or an applicable administrative restriction. The exact initial activation and pending-state transition workflow remains open under OQ-005.

For public reviews, approval is necessary but does not replace the eligibility, deletion and dispute-related rules owned by FR-REV. Do not assume that approval always makes a review immediately visible. Bot feedback shall remain private.

### MOD-004 — Rejection and decision reasons

An authorized moderator shall be able to reject a pending submission. A rejected listing or review submission shall not authorize initial publication of its rejected content.

Listing rejection shall record a reason and inform the owner, as required by FR-MOD and AC-02. Preserve the reason and applicable decision information in the moderation history. The exact reason taxonomy, mandatory free-text details, validation limits and reason-disclosure policy remain open under OQ-005; review-specific reason requirements also require coordination with FR-REV and OQ-024. Do not invent a mandatory reason catalogue or disclose internal moderation notes indiscriminately.

A rejection of content shall not be treated as a finding of fraud, a rejection of rental completion or an administrative dispute decision. For an edited review with an existing published version, the visibility of that version remains governed by OQ-024; rejection of the edit does not by itself settle that policy.

### MOD-005 — Correction and resubmission

An authorized listing owner shall be able to correct rejected listing content and resubmit it for moderation, subject to the applicable validation requirements. A previous approval or rejection shall not automatically decide the new submission. Preserve attributable historical decisions.

The precise transitions for withdrawal, editing while pending, immediate versus explicit resubmission after material edits and republication of unapproved listings remain open under OQ-005. Whether and how a rejected review may be corrected and resubmitted shall be resolved with FR-REV under OQ-024. Do not assume a review-specific transition simply because it exists for listings.

### MOD-006 — Material edits and renewed moderation

Apply the definition of a material listing edit in LST-006. A successful material edit to approved public content shall require renewed moderation and immediately remove that listing from public discovery until the changed content is approved and active. Do not keep an older approved listing version publicly discoverable as a fallback. This also applies to approved but inactive listings when their public content changes.

Unpublishing alone does not require renewed moderation. An authorized administrator may unpublish within granted permissions. Owners retain edit and republication-request access. Republication requires valid approval of the current content, active status, and clearance of any applicable administrative restriction under LST-007 and LST-008. Editing does not remove a restriction. OQ-002 governs restriction removal authority and any distinct administrator hard-delete authority.

Public review edits must not expose unapproved changed content. The review-specific moderation workflow, including whether a previous approved version remains visible while an edit awaits approval, remains open under OQ-024. Do not copy the listing fallback policy into the review lifecycle without an explicit decision.

### MOD-007 — Concurrent and repeated operations

Concurrent moderation, owner/author edits, submission withdrawals where supported, activation changes and review deletion shall preserve the applicable public eligibility invariants. An approval of obsolete content shall not approve a newer version. Revalidate current authorization and submission/content state before committing a decision.

Repeated delivery of the same accepted decision shall not create duplicate business effects. Competing decisions shall not silently overwrite a committed decision or expose unapproved content. Exact conflict responses, withdrawal semantics and decision transition rules remain open under OQ-005 and OQ-024. The concurrency mechanism remains a technical decision under OQ-037.

The authoritative decision and required outgoing business-event intent shall be persisted atomically under NFR-02. A failed transaction shall not report successful moderation or produce a committed success event. The accepted outbox architecture governs reliable subsequent delivery; it does not prescribe a moderation schema here.

### MOD-008 — Decision audit and privacy

Preserve an attributable moderation history, including the target submission/content, decision, authorized actor, decision time and applicable reason. Record timezone-aware timestamps. Historical decision records shall not be silently replaced when content is corrected or resubmitted.

Protect moderation information according to its sensitivity and the applicable authorization policy. Do not expose private contact details, precise private coordinates, dispute evidence or internal moderation notes in public output or operational logs. Business audit records and operational logging are distinct concerns. Audit access, retention, deletion and anonymization remain subject to NFR-04, OQ-002 and OQ-031.

### MOD-009 — Notifications and downstream effects

Record moderation-outcome notification intent for affected users as required by FR-MOD and FR-NTF. Listing rejection shall inform the owner of the applicable reason. Recipient selection, delivery, privacy, retries and consent changes are governed by FR-NTF (OQ-027 and OQ-028).

Approval may make a listing eligible for discovery, Telegram synchronization and saved-search matching only under their owning policies. A repeated approval, resubmission or republication shall not automatically create a duplicate publication or matching alert. FR-SAV owns repeat-alert eligibility (OQ-010); FR-PUB owns publication behavior (OQ-029, OQ-039).

A committed moderation decision shall remain authoritative if notification or Telegram synchronization fails. Downstream recovery shall not change the decision or bypass current eligibility. Do not promise exactly-once external Telegram delivery.

### MOD-010 — Separation from dispute resolution

A rental-confirmation dispute and a content-moderation decision are independent business concepts. A moderator's content approval shall not resolve a dispute or confirm rental completion. Opening a dispute shall not itself authorize submission or publication of a review.

Under FR-REV, an already published listing review remains visible with an open-dispute indicator. Its score is excluded from the listing rating during the open dispute. This rule shall not be replaced by a moderation rejection merely because a dispute exists. The policy for first publication during a dispute (OQ-021), and the treatment of an existing review after rejected confirmation or insufficient evidence (OQ-022), remain open in FR-REV/FR-DSP.

## 4. Business workflows

### 4.1. Initial listing moderation

1. The owner supplies and submits valid listing content under LST-004.
2. The submission is nonpublic and available to an authorized moderator.
3. The moderator inspects the submitted content and requests approval or rejection.
4. The application validates current permissions, submission state and the reviewed content.
5. The decision, required audit information and required outgoing event intent are committed together.
6. On approval, apply LST-005; on rejection, keep the rejected content nonpublic and inform the owner with the applicable reason. Publication and notification are handled independently.

### 4.2. Listing correction and renewed review

1. The owner corrects rejected content or makes a valid material change to previously approved content.
2. Apply the listing validation and visibility rules; a successful material edit invalidates public eligibility of the changed listing.
3. Submit corrected content under the applicable resubmission policy (OQ-005).
4. An authorized moderator reviews the corrected content and records a new decision; the earlier decision remains attributable.

### 4.3. Public listing review moderation

1. An eligible renter submits a valid review under FR-REV.
2. The submitted content remains nonpublic until approved and applicable publication conditions are met.
3. An authorized moderator inspects the submitted review and records a decision under MOD-002–004.
4. Apply the owning review eligibility, visibility and rating rules independently of the moderation decision, including the approved open-dispute treatment of already published reviews.

Do not implement the unresolved edited-review, dispute-at-first-publication or post-dispute visibility paths on the basis of this workflow alone.

## 5. Conceptual decision and visibility conditions

These conditions are not a prescribed enum, database model or complete transition matrix.

| Condition | Consequence |
|---|---|
| Draft or not yet submitted | No initial public publication. |
| Pending initial moderation | No initial public publication. |
| Rejected submission | Rejected content is not approved for initial publication. |
| Approved current listing content | Public eligibility still requires active state and valid approval under LST-005. |
| Approved but inactive listing | Not publicly discoverable; approval does not override inactivity. |
| Materially edited approved listing | Nonpublic until renewed approval and active state. |
| Approved listing review | Apply FR-REV eligibility and publication rules; approval alone is insufficient. |
| Already published review with open dispute | Remains visible with a dispute indicator; rating excluded. |
| Edited review awaiting moderation | Changed content cannot be exposed without approval; previous version visibility remains open (OQ-024). |

## 6. Acceptance criteria

The following scenarios define expected behavior for review and implementation. They are not executed tests. Resolve the referenced open decisions before implementing dependent cases.

| ID / references | Scenario | Expected result |
|---|---|---|
| AC-MOD-01 / MOD-001 | Submit a valid listing or eligible listing review | Available for authorized moderation; no initial public visibility before approval. |
| AC-MOD-02 / MOD-002 | Unauthorized user attempts to inspect a restricted submission or approve/reject it | Access/action denied; no unauthorized decision or content exposure. |
| AC-MOD-03 / MOD-003 | Approve current listing content | Approval recorded; public eligibility only if listing is active and approval valid. |
| AC-MOD-04 / MOD-004,009 | Reject a listing with an applicable reason | Rejected content nonpublic; reason and attributable decision stored; owner notification intent durable. |
| AC-MOD-05 / MOD-005 | Owner corrects and resubmits a rejected listing | New content requires a new decision; previous decision remains attributable. |
| AC-MOD-06 / MOD-006 | Owner materially edits approved listing content | Public discovery removed immediately on commit; renewed approval required; no old-version fallback. |
| AC-MOD-07 / MOD-003,006 | Unpublish, or republish unchanged approved content | An unpublished listing is nonpublic. Unchanged content with valid approval can be republished without renewed moderation when no restriction remains. |
| AC-MOD-08 / MOD-007 | Moderator attempts to approve stale content after a concurrent edit | Newer unreviewed content is not approved or exposed. |
| AC-MOD-09 / MOD-007,008 | Retry a committed decision or race conflicting decisions | No duplicate business effect or silent overwrite; decision history remains attributable. |
| AC-MOD-10 / MOD-007,009 | Decision transaction fails, or notification/publication fails after commit | Failed transaction produces no committed success effect; committed decision remains authoritative and outgoing intent recoverable. |
| AC-MOD-11 / MOD-001,003,010 | Eligible renter submits after unilateral confirmation | Submission allowed subject to validation; no initial publication without approval and applicable review conditions. |
| AC-MOD-12 / MOD-003,010 | Open dispute concerning an already published review | Review remains visible with dispute indicator; rating excluded; no implicit moderation or dispute-resolution decision. |
| AC-MOD-13 / MOD-001,008 | Bot feedback is submitted or moderation history is accessed | Bot feedback remains private; audit and sensitive data are restricted to authorized actors. |
| AC-MOD-14 / MOD-002 | A moderator with queue permission opens a queue containing pending submissions | Return only pending submissions the moderator is permitted to see. |
| AC-MOD-15 / MOD-002 | A moderator with queue permission has no permitted pending submissions | Return an explicit empty queue. |
| AC-MOD-16 / MOD-002 | An actor without queue permission requests the queue | Deny access without disclosing content, existence, or counts. |

Use domain/application tests for decision and visibility invariants, authorization and repeated commands; PostgreSQL integration tests for competing decisions, stale approvals and atomic business/outbox persistence; and appropriate contract and Telegram flow checks after integrations exist. Coverage targets and verification procedure belong to engineering standards. Report actual test results only after execution.

## 7. Open decisions and dependencies

The central [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) register owns tracking and resolution. These references do not create defaults.

- **OQ-005:** rejection reason requirements, withdrawals, pending edits, concurrent decisions, resubmission/activation transitions and invalidation of approval.
- **OQ-002, OQ-003:** administrative permission granularity and listing content validation.
- **OQ-021–024:** dispute-related first publication and post-resolution visibility, review deletion/recreation and edited-review moderation policy. FR-REV owns review-specific eligibility and visibility.
- **OQ-010, OQ-027–029, OQ-039:** repeat alerts, notification and Telegram publication policies and capability verification.
- **OQ-030, OQ-031, OQ-037:** abuse controls, retention/deletion and persistence/concurrency design.

Additional clarification candidates for owner review: whether moderators may decide on their own content, whether a decision can be revoked or appealed, and whether queue assignment, escalation or prioritization is needed for the MVP. These are proposals for clarification, not approved features or newly assigned register IDs. Do not implement them without approval.

## 8. Related documents and exclusions

Existing draft references: [REQUIREMENTS.md](../REQUIREMENTS.md), [GLOSSARY.md](../GLOSSARY.md), [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md), [identity-and-access.md](identity-and-access.md), [listings.md](listings.md), and [DOCUMENTATION_POLICY.md](../../engineering/DOCUMENTATION_POLICY.md).

Planned references: `listing-search.md`, `saved-searches.md`, `reviews.md`, `disputes.md`, `notifications.md`, `telegram-publications.md`, `docs/architecture/DOMAIN_MODEL.md`, `docs/architecture/DATA_ARCHITECTURE.md`, `docs/architecture/INTEGRATION_CONTRACTS.md`, and the relevant engineering standards. Planned paths do not assert that those documents already exist.

Out of scope for this specification: automatic content moderation or AI classifiers, moderator assignment automation, a prescribed database schema or ORM version field, RabbitMQ topology, Telegram callback implementation, administrative dispute outcomes, and a new public bot-feedback system. No implementation or runtime verification is asserted.

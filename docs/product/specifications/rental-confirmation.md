# Feature Specification — Rental Confirmation

**Project:** `Python_Bot_FinalProject_Musaelian`  
**Parent requirement:** FR-RNT  
**Related requirements:** FR-ID, FR-LST, FR-INQ, FR-DSP, FR-REV, FR-MOD, FR-NTF; NFR-01–06, NFR-08; AC-06, AC-07, AC-09, AC-12, AC-13\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Requirements baseline reflecting owner-approved decisions; unresolved policies remain explicitly open.

## 1. Purpose and scope

Enable the recorded owner and renter of an eligible marketplace-linked rental to independently confirm rental completion, without requiring a full booking, payment or settlement subsystem. Record the basis on which a claim is recognized, enable the renter to submit an eligible review, and support participant disagreement through the dispute process.

A rental confirmation is a record of participant claims and applicable administrative decisions, not independent proof of payment, item handover, contract performance or the existence of a completed rental. An inquiry or direct Telegram contact is not a confirmation.

This specification owns rental-reference identity, participant confirmation, confirmation methods, reminders and automatic confirmation. FR-DSP owns rental-confirmation and public review dispute eligibility and decisions; FR-REV owns review eligibility and publication; FR-NTF owns notification delivery. Safety and privacy reports follow FR-MOD, independently of confirmation disputes. Use the terminology in [GLOSSARY.md](../GLOSSARY.md).

## 2. Actors and permissions

- **Owner:** the authenticated user recorded as owner for this rental confirmation, independently of the current existence of the associated listing; may confirm their own participation or open a dispute subject to FR-DSP.
- **Renter:** the distinct authenticated user recorded as renter; may confirm their own participation, open a dispute and submit an eligible review subject to FR-REV.
- **Administrator:** may decide a disputed confirmation only with the applicable dispute-resolution permission. Administrative action must not be recorded as a participant's own confirmation.
- **System worker:** may process due reminders and automatic confirmation under the same authoritative business rules as interactive operations. It cannot fabricate participant statements or administrative decisions.
- **Other users:** have no right to confirm, inspect private participant information or modify an unrelated confirmation merely because they know its reference.

## 3. Business requirements and invariants

### RNT-001 — Rental identity and reference

Associate each confirmation with one specific listing, its recorded owner and a distinct recorded renter. Preserve the historical association with the listing and the recorded participant identities independently of the listing lifecycle, as required by RNT-010. The system shall generate a reference identifying the confirmation. Resolve the referenced record and verify the authenticated actor's authorization before any protected read or mutation. Possession of the reference is not authorization.

Confirmation is limited to eligible marketplace-linked interactions. Unrelated off-bot transactions cannot be registered retroactively. Reference issuance, participant binding, initiation authority, expiry, cancellation and repeated rentals remain open under OQ-013 and OQ-014. Contact tracking and initiation by either participant are proposals.

### RNT-002 — Independent participant confirmation

Each recorded participant may confirm their own claim that the rental was completed. Persist the attributable statement and its original timezone-aware timestamp. The owner and renter must be different authenticated users. An actor cannot confirm on behalf of the other participant, including by providing the other participant's reference or identifier.

Repeated confirmation of the same participant for the same record shall be idempotent: preserve the initial timestamp and do not create duplicate transitions, reminders or other business effects. Validate eligibility at the authoritative application boundary, not only in Telegram UI state.

Late confirmation, cancellation and reopening follow OQ-014 and OQ-016; this requirement does not authorize changing a final administrative decision.

### RNT-003 — Distinguish confirmation methods

The system shall distinguish the following methods. These are domain meanings, not a prescribed database enum or complete state machine.

| Method | Meaning |
|---|---|
| No confirmation yet | Neither participant has recorded a confirmation and no administrative confirmation applies. |
| Unilateral | One recorded participant has independently confirmed completion; the other has not. |
| Mutual | Both recorded participants have independently confirmed completion under the applicable transition rules. |
| Timeout-based | The unanswered confirmation period has elapsed and the automatic transition has been applied under RNT-005. |
| Administrative | An authorized administrator has confirmed the rental through the dispute-resolution process. |

Administrative rejection is a separate outcome; it must not be represented as an affirmative confirmation method. A dispute's lifecycle and review moderation are independent of the confirmation method. Preserve the underlying participant statements when a method changes. Do not infer a participant confirmation from silence or an administrative decision.

### RNT-004 — Confirmation reminders

After the first participant confirms, send reminders to the outstanding participant at the approved elapsed times of **24 hours** and **72 hours**, if their response remains outstanding. Each scheduled reminder represents a distinct logical notification; retrying its scheduling or processing shall not create another logical reminder for the same milestone.

Recheck the current authoritative state before generating a reminder. No reminder is required when the other participant has already confirmed or the confirmation has reached an outcome that no longer requires a response. The first confirmation timestamp must not change because of repeated actions or notification delivery failures.

Whether reminders continue during an open dispute, how missed reminders are handled following downtime, and whether reminder delivery is subject to category-specific opt-outs require clarification under OQ-015, OQ-027 and OQ-036. These are proposed clarifications, not new approved defaults. FR-NTF governs actual delivery and retry behavior.

### RNT-005 — Automatic confirmation after timeout

Automatically apply timeout-based confirmation **14 days after the first participant confirms** if the other participant has not responded, the confirmation remains eligible for automatic processing, and no dispute is open.

Do not apply the transition before the deadline, when both participants have confirmed, when an open dispute exists, or when doing so would silently override an administrative rejection. Repeated execution of the same due action must not create duplicate state transitions or business effects.

The timeout must not depend on whether a reminder was delivered, read or acknowledged by Telegram. Use the original first-confirmation time, not the last notification or retry time. Persist timezone-aware timestamps and use UTC for deadline comparisons.

The behavior after a dispute intervenes and the deadline elapses is open under OQ-015. Exact scheduling, recovery and boundary semantics belong to OQ-036. Do not infer that a suspended timer automatically restarts, immediately executes or is permanently cancelled after a dispute closes.

### RNT-006 — Dispute and administrative outcome integration

Either recorded participant may challenge a confirmation within the approved rental-dispute window under FR-DSP, including after listing deletion when the participant remains eligible under that policy. Do not require the listing to remain publicly available or exist as a live record. An open dispute suspends automatic confirmation; opening a dispute does not erase existing confirmation statements and does not itself grant review eligibility.

An authorized administrative confirmation must be distinguishable from mutual confirmation. Record a rejection as a rejection of the claim, not a finding of fraud or a fabricated participant response. Apply only the authorized dispute decision and preserve its audit linkage. Dispute submission timing, evidence, withdrawal, resolution and administrative decision auditing are owned by `disputes.md`.

The exact precedence and permitted later participant actions following timeout, administrative confirmation or rejection remain open under OQ-015–016. A scheduled job or ordinary participant retry must not silently override rejection.

The dispute-based suspension under RNT-005 applies to open rental-confirmation disputes. An ordinary public review dispute or safety/privacy report does not by itself suspend automatic confirmation. Do not infer a confirmation outcome from review deletion, moderation or sanctions. Dispute decisions are notified under FR-DSP and FR-NTF, including the approved alternative contact fallback for failed Telegram delivery. The notification outcome does not establish a participant confirmation.

### RNT-007 — Review integration and truthful presentation

The recorded renter who has personally confirmed completion can submit a listing review immediately, subject to FR-REV eligibility and pre-moderation. Do not impose a mutual-confirmation or timeout waiting requirement on that renter. Owner-only confirmation does not establish that the renter has personally confirmed.

Expose the current applicable confirmation method to the review capability, independently of the dispute state. Public labels must communicate the actual method and must not imply independent verification. FR-REV owns the treatment of pending, published and disputed reviews and aggregate ratings; do not duplicate those rules here.

Review eligibility after timeout-based or administrative confirmation without a renter statement, or after administrative rejection, must follow the approved review and dispute policies rather than assumptions about the label alone. Deletion of a listing or review does not itself change recorded participant statements or resolve an existing dispute. Do not infer eligibility to create or recreate a listing review for a deleted listing; FR-REV owns the applicable policy.

### RNT-008 — Durable processing and business consistency

Persist accepted participant confirmations and applicable method transitions durably. Where a transition requires an outbound event or notification, persist the business change and required event intent atomically. A broker outage or failed Telegram delivery shall not undo an accepted confirmation.

Processing reminders and timeout actions must survive service restarts and be safe to retry. Recheck eligibility within the authoritative consistency boundary. Concurrent participant confirmations, dispute creation, administrative decisions, listing deletion and timeout processing must preserve the applicable invariants regardless of which action commits first, including preservation of existing confirmation records and applicable dispute rights under RNT-010. Prevent stale jobs from bypassing current authorization or eligibility. Exact locking, versioning, scheduler and event schemas belong to architecture design (OQ-033–037).

Internal logical deduplication does not guarantee exactly-once Telegram delivery; apply FR-NTF for the accepted ambiguous-send risk and acknowledged-message handling.

### RNT-009 — Security, privacy and auditability

Validate references and all externally supplied identifiers; derive the acting identity from trusted authentication context. Reject unauthorized or invalid actions without partial state changes or private data disclosure. Apply the approved rate-limit and account-access policies (FR-ID, NFR-03–04).

Restrict private confirmation details to authorized participants and purpose-limited administrators. Do not expose private correspondence, evidence, contact details or reference secrets in public reviews or operational logs. Record attributable confirmation and administrative decision information separately from operational logging. Retention, deletion and anonymization follow the applicable FR-DSP and NFR-04 policies (OQ-020 and OQ-031). Apply FR-ID to administrative restrictions and sanctions; the exact scope of confirmation operations and access to dispute/appeal actions during account suspension remains open. Suspension is not account deletion and does not itself resolve a dispute.

### RNT-010 — Independence from listing deletion

Apply LST-011 to permanent owner-requested listing deletion. Existing rental-confirmation records, recorded participant identities, confirmation statements, applicable dispute eligibility and existing disputes must survive listing deletion. Neither an unpublishing nor a permanent deletion shall itself cancel a confirmation, erase its history, resolve a dispute or reset the applicable dispute submission window. The surviving record shall remain available for authorized case handling independently of the live listing.

Retain only the historical listing context necessary to preserve the confirmation relationship, exercise applicable dispute rights and resolve existing disputes, subject to the applicable privacy and retention policies. Retained historical context must not restore the listing, expose it publicly or permit new inquiries through stale links. No particular foreign-key, snapshot, tombstone or storage design is mandated.

The detailed retained fields, retention periods, anonymization rules, and whether an eligible historical interaction may initiate a new confirmation after listing deletion remain unresolved. The preservation of existing confirmations and applicable dispute rights is approved and must not be made conditional on these unresolved decisions.

## 4. Normal workflow and timing

| Trigger | Expected result under the approved rules |
|---|---|
| First eligible participant confirms at time T0 | Record their statement; method becomes unilateral in the normal initial flow. Establish the reminder and timeout milestones from T0. |
| Renter confirms | Renter may submit an eligible review immediately, subject to pre-moderation. |
| Other participant confirms before timeout in the normal undisputed flow | Record their independent statement; method becomes mutual. No further outstanding-response reminders or automatic timeout transition are needed. |
| T0 + 24 hours; response outstanding | Generate the first reminder according to RNT-004. |
| T0 + 72 hours; response outstanding | Generate the second reminder according to RNT-004. |
| T0 + 14 days; response outstanding and no open dispute | Apply timeout-based confirmation if otherwise eligible. |
| Dispute opens | Mark dispute separately under FR-DSP; suspend automatic confirmation. |
| Administrator resolves dispute | Apply the authorized decision according to FR-DSP, retaining the actual method/outcome and audit linkage. |
| Associated listing is unpublished or permanently deleted | Preserve existing confirmation and dispute records, participant associations and applicable dispute rights under RNT-010; do not restore public listing access. |

This table describes normal behavior, not exhaustive legal transitions. In particular, processing after downtime, late confirmations, simultaneous actions at deadlines and disputed or rejected states require the approved boundary rules. The 90-day dispute submission window is owned by FR-DSP; its exact anchor remains OQ-017 and is not set by T0 in this specification.

## 5. Validation and failure behavior

- Reject unknown, invalid or unauthorized references without exposing unrelated private records.
- Reject a record with identical owner and renter identities or an attempt to impersonate the other participant.
- Treat retries of an already accepted participant statement as idempotent, subject to current access control; do not overwrite timestamps.
- Preserve authorized access to existing confirmation and dispute records after listing deletion according to RNT-010; do not use a historical listing reference to bypass authorization or restore public listing access.
- Recover due work from durable state; do not rely on a Telegram session, in-memory timer or notification read status as the source of confirmation truth.
- Return meaningful Russian-language feedback for user actions; distinguish a recorded statement, automatic confirmation, administrative decision and rejection. Exact UI copy and error contracts belong to the interface and integration design.

## 6. Architecture boundary

Marketplace Service owns authoritative rental confirmation, participant identities, business deadlines and transitions. Telegram Gateway owns Russian-language interactions and FSM state, not business confirmation records. Notification Service owns delivery processing, not eligibility or confirmation decisions.

Keep core policies independent of Telegram, HTTP, SQLAlchemy and RabbitMQ. Use an explicit controllable time input or clock port as appropriate for deterministic tests. Use the accepted PostgreSQL Transactional Outbox and RabbitMQ architecture for required outbound intents; no cross-service database access. Do not select a scheduler, queue topology, aggregate layout, reference format or ORM schema here. These belong to `SYSTEM_ARCHITECTURE.md`, `DOMAIN_MODEL.md`, `DATA_ARCHITECTURE.md` and `INTEGRATION_CONTRACTS.md`.

## 7. Acceptance criteria

These scenarios refine AC-06 and support AC-07 and AC-09. AC-RNT-20 supports AC-12 by verifying that report submission alone does not affect automatic confirmation. RNT-009 and AC-RNT-20 support AC-13 for independently authorized restrictions, with operation-specific suspension effects gated by OQ-045. They are required verification scenarios, not executed tests. Cases depending on unresolved policies must be finalized before implementing those behaviors.

| ID / traceability | Scenario | Expected behavior |
|---|---|---|
| AC-RNT-01 / RNT-001 | Confirmation is created through the approved issuance workflow. | Bind the generated reference to the correct listing and distinct authenticated participants; no authorization by reference alone. |
| AC-RNT-02 / RNT-001–002, RNT-009 | A nonparticipant or impersonating actor tries to confirm or inspect the record. | Deny without private data disclosure or state change. |
| AC-RNT-03 / RNT-002–003 | First eligible participant confirms. | Store their own statement and original UTC timestamp; normal flow becomes unilateral. |
| AC-RNT-04 / RNT-002 | Same participant retries the accepted action. | Preserve original timestamp and avoid duplicate business effects. |
| AC-RNT-05 / RNT-002–004 | Other participant confirms before timeout in the undisputed flow. | Record independent confirmation and mutual method; stop outstanding-response reminders and timeout processing. |
| AC-RNT-06 / RNT-004 | Time is before the first milestone, then reaches the 24-hour and 72-hour milestones with response outstanding. | No premature reminder; one logical reminder per eligible milestone. |
| AC-RNT-07 / RNT-004, RNT-008 | A reminder job is processed repeatedly or after the second participant has confirmed. | No duplicate logical reminder; stale work does not generate a new reminder after eligibility is lost. |
| AC-RNT-08 / RNT-005 | Deadline has not elapsed, then reaches the 14-day milestone with no response or open dispute. | No premature transition; apply timeout-based confirmation once when eligible. |
| AC-RNT-09 / RNT-005–006 | An open dispute exists when timeout processing runs. | Automatic confirmation is suspended; statements remain attributable. |
| AC-RNT-10 / RNT-006 | Authorized administrator confirms or rejects the claim. | Preserve the distinct administrative outcome and audit linkage; never label the decision as mutual confirmation. |
| AC-RNT-11 / RNT-005–006 | Stale timeout work runs after administrative rejection. | Do not silently override the rejection or create an affirmative confirmation. |
| AC-RNT-12 / RNT-007 | Renter confirms while the owner has not responded. | Permit eligible review submission without waiting for the owner or timeout; publication remains subject to moderation. |
| AC-RNT-13 / RNT-007 | Owner alone confirms, or a public label is rendered after a method change. | Do not fabricate a renter statement; expose the actual applicable method without claiming independent verification. |
| AC-RNT-14 / RNT-008 | Process or broker fails after a committed confirmation with required outbound intent. | Confirmation persists and outbound work is recoverable without duplicate internal effects. |
| AC-RNT-15 / RNT-008 | Both participants, duplicate workers or a timeout and dispute creation act concurrently. | Authoritative transaction ordering preserves invariants; no duplicate transitions or invalid timeout during an open dispute. |
| AC-RNT-16 / RNT-005–006, RNT-008 | Deadline elapses during a dispute; late confirmation arrives following timeout or an administrative outcome. | Follow the approved OQ-015–016 policies; these expected transitions remain blocked until resolved. |
| AC-RNT-17 / RNT-009 | Private confirmation details are accessed, displayed or logged. | Only approved purpose-limited access succeeds; no unauthorized disclosure. |
| AC-RNT-18 / RNT-001, RNT-006, RNT-010 | Owner permanently deletes a listing with an existing rental confirmation before an applicable dispute right expires, or while a dispute is open. | The listing is not restored or publicly accessible. Existing confirmation identity, participant statements, applicable dispute rights and open disputes survive. Authorized case handling remains possible; no new inquiry is allowed through a stale listing link. |
| AC-RNT-19 / RNT-008–010 | Listing deletion races with an authorized confirmation-related transition or dispute creation for an existing confirmation. | Preserve the applicable authorization and timing rules, recorded participants and accepted business effects; deletion alone cannot erase the confirmation or invalidate an existing dispute right. Retained historical context remains private. |
| AC-RNT-20 / RNT-005–006 | An ordinary public review dispute or a safety/privacy report is filed, without opening a rental-confirmation dispute. | Filing alone does not suspend automatic rental confirmation or alter its outcome; apply independent feature-specific restrictions if authorized. |

Test normal policies and timing using a controllable clock; do not wait real days. PostgreSQL integration tests shall verify concurrent mutations, deletion independence and atomic business/outbox persistence. Integration and end-to-end verification shall check durable scheduling and truthful Telegram labels as applicable. Test exact deadline boundaries once approved; report actual results rather than claiming implementation evidence from this specification.

## 8. Unresolved decisions and implementation gates

Refer to [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) as the authoritative register.

- **OQ-013–014:** reference issuance and secure participant binding, including external arrangements; reference validity, cancellation, abandoned attempts and repeated rentals. The initiation of a new confirmation for an eligible historical interaction after listing deletion remains open; preservation of an existing confirmation and applicable dispute rights is established by RNT-010.
- **OQ-015:** elapsed timeout during a dispute and processing after withdrawal or resolution. Reminder behavior during a dispute is an additional clarification, not an accepted policy.
- **OQ-016:** late confirmation after timeout, administrative confirmation or rejection, including permitted transitions and timestamp semantics.
- **OQ-017–019:** dispute deadline anchor, reopening, withdrawal and insufficient-evidence outcomes; owned by FR-DSP.
- **OQ-021–024:** applicable review eligibility and moderation/presentation policies; owned by FR-REV. Resolve cases where the renter has not personally confirmed but another method applies.
- **OQ-020, OQ-027–028, OQ-030–031:** retained historical context and evidence, retention and anonymization, notification preferences and retries, abuse limits and account-removal effects. Consult FR-NTF for unresolved alternative-contact delivery details.
- **OQ-033–037:** aggregate and transaction boundaries, integration contracts, outbox and durable scheduling, exact clock/deadline semantics and persistence design.
- **OQ-045:** sanction effects on confirmation operations and access to existing dispute and appeal actions during suspension under FR-ID.

These questions do not reopen the approved 24/72-hour reminder milestones, 14-day timeout, immediate renter review submission, the rule suspending automatic confirmation during an open rental-confirmation dispute, or preservation of existing confirmations and applicable dispute rights after listing deletion. Only dependent behavior is blocked by unresolved decisions. Do not hard-code unapproved transitions or treat a proposed default as accepted.

## 9. Out of scope and related documents

No full booking, payment, inventory reservation, settlement, automatic proof of handover, external chat ingestion or legal verification service is introduced by this feature.

- [Main Technical Specification](../REQUIREMENTS.md) — FR-RNT, FR-DSP, FR-REV, AC-06, AC-07, AC-09, AC-12, AC-13.
- [Glossary](../GLOSSARY.md), [Open Questions](../OPEN_QUESTIONS.md).
- [Identity and Access](identity-and-access.md), [Listings](listings.md), [Inquiries](inquiries.md).

Related features: [Disputes](disputes.md), [Reviews](reviews.md), [Notifications](notifications.md), [Moderation](moderation.md). Consult applicable approved architecture and engineering documents for implementation design. This specification establishes required behavior, not verified implementation.

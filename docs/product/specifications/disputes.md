# Feature Specification — Dispute Resolution

**Project:** `Python_Bot_FinalProject_Musaelian`  
**Intended path:** `docs/product/specifications/disputes.md`  
**Parent requirement:** FR-DSP  
**Related requirements:** FR-ID, FR-INQ, FR-RNT, FR-REV, FR-MOD, FR-NTF; NFR-01–06, NFR-08; AC-06, AC-07, AC-09  
**Version:** 0.1  
**Date:** 2026-11-27  
**Status:** Draft for owner approval; incorporates accepted business decisions and identifies unresolved policies.

## 1. Purpose and scope

Allow either recorded rental participant to challenge a rental confirmation and request an authorized administrative decision. Prevent a participant's refusal to respond from making dispute resolution impossible. Preserve the distinction between participant statements, timeout-based confirmation, administrative decisions and review-content moderation.

A dispute concerns a specific rental confirmation, not a general complaint against a listing or the bot. The system supports administrative assessment of available information; it does not independently verify physical handover, payment, legal liability or fraud, and it does not provide a legal arbitration or payment-refund service.

This specification owns dispute submission eligibility, the dispute lifecycle, evidence handling and administrative resolution. FR-RNT owns confirmation methods and transitions; FR-REV owns review eligibility, public labels and rating computation; FR-MOD owns content moderation; FR-NTF owns delivery. Use [GLOSSARY.md](../GLOSSARY.md) terminology.

## 2. Actors and permissions

| Actor | Permitted responsibility |
|---|---|
| Recorded owner | Open a dispute concerning their own rental confirmation and participate in its resolution. |
| Recorded renter | Open a dispute concerning their own rental confirmation and participate in its resolution, including when the owner refuses to confirm. |
| Authorized administrator | Inspect relevant case information, request additional evidence and issue an attributable decision within granted permissions. |
| System worker | Process authorized notification intents and scheduled work; cannot make an administrative decision or fabricate evidence. |
| Other users and unauthorized moderators | No access to private cases or evidence and no authority to decide a dispute. |

Verify authenticated identity and resource-specific authorization at the application boundary for every protected operation. A rental reference, a Telegram callback, or a generic administrative/moderation role alone does not grant access. Exact permission granularity and participant access to case evidence remain OQ-002 and OQ-020.

## 3. Business requirements and invariants

### DSP-001 — Dispute identity and submission

Associate a dispute with its authoritative rental confirmation and the authenticated participant opening it. Both the recorded owner and renter shall be eligible to initiate a dispute, subject to the approved submission window and lifecycle rules. This includes the case of a participant withholding confirmation and the case of an already timeout-confirmed rental.

Record the initiating actor, associated confirmation, submitted reason or statement, and timezone-aware UTC submission time. The requirement to represent a participant's disagreement does not prescribe a free-text minimum, category taxonomy, attachment requirement or form layout; these are proposed clarifications under OQ-018 and OQ-020.

Do not create a dispute or expose unrelated rental information for a nonparticipant. Repeated requests and concurrent submissions must not produce unintended duplicate logical effects. Whether another dispute is legitimate, rather than a retry of the same request, depends on OQ-018.

### DSP-002 — Submission window

The approved dispute submission window is **90 days after confirmation**. Do not require mutual confirmation before a participant can report disagreement with a unilateral claim. A timeout-based confirmation does not eliminate the right to dispute within the applicable window.

OQ-017 remains unresolved: the exact timestamp anchoring the 90 days, whether subsequent confirmation-method changes restart the window, and whether the deadline boundary is inclusive or exclusive. A fixed first-confirmation timestamp with no reset is a previously proposed option, not an approved rule. Do not implement a deadline calculation based on this option without approval.

Evaluate time eligibility using authoritative server-side UTC time, not client timestamps or notification delivery/read times. The 90-day window concerns opening a dispute; it is not an approved deadline for an administrator to resolve an existing case. No administrator response SLA or case auto-closure duration has been accepted.

### DSP-003 — Explicit open-dispute state

Record an explicit open-dispute state once a valid dispute is accepted. Maintain dispute lifecycle, administrative outcome, rental confirmation method and review moderation as distinct concepts. Opening a dispute must not fabricate, erase or replace a participant's own confirmation statement.

A dispute remains subject to the open-dispute rules while it is unresolved, including while an administrator examines the case or requests additional evidence. Exact named states, allowed transitions, withdrawal, reopening and multiple historical cases per confirmation remain subject to OQ-018. Do not introduce a terminal outcome solely because a timer or notification expired.

### DSP-004 — Effect on rental confirmation

An open dispute shall suspend automatic confirmation under FR-RNT. A scheduled transition must revalidate the authoritative dispute and confirmation state before making a change, including after a retry or process restart.

Preserve participant statements and the actual confirmation method while the dispute is investigated. Do not label a case as mutually confirmed merely because it has been disputed or reviewed by an administrator.

If the 14-day deadline elapses while a dispute is open, the behavior after withdrawal or resolution remains OQ-015. Late confirmations and their effect on an administrative outcome remain OQ-016. Reminder behavior during a dispute also remains an open clarification under FR-RNT. A stale automatic transition must never silently override an administrative rejection.

### DSP-005 — Administrative review and evidence

An authorized administrator shall be able to examine relevant available participant statements, confirmation timestamps, permitted inquiry history and voluntarily supplied supporting evidence. The administrator may request additional information before deciding.

Access to private inquiries must satisfy INQ-007. Limit access to the case, purpose and authorized information; record attributable audit information. Off-bot communications are not automatically available. A participant's statement, attachment or inquiry history is not automatically proof that the claim is true.

Evidence admissibility, types, sizes, storage, participant visibility, access controls, retention and deletion remain OQ-020, OQ-002 and OQ-031. Do not prescribe file uploads, access to entire conversations or automatic ingestion of external chats before those rules are approved.

### DSP-006 — Administrative resolution

An authorized administrator shall be able to confirm the rental or reject its confirmation. Require a decision reason and record the outcome, deciding actor and UTC decision time in an attributable audit record linked to the case and rental confirmation.

Administrative confirmation is a distinct confirmation method; it must not be shown as mutual confirmation or as an independent guarantee of completed rental. Administrative rejection is not automatically a finding of fraud. Preserve the actual participant statements and the decision history; a decision must not silently rewrite a participant's statement.

A request for additional evidence is not a final confirmation or rejection. Whether insufficient evidence leads to a further request, rejection or a separate final outcome, and how that affects eligibility, remain OQ-019. Do not silently choose a default. Withdrawal, appeals/reopening and correction of administrative decisions are unresolved under OQ-018.

### DSP-007 — Interaction with reviews and ratings

Opening a dispute does not itself grant review eligibility. Administrative resolution concerns the rental claim and is independent of content moderation. An administrative confirmation does not automatically approve the text of a review.

FR-REV owns the public presentation and aggregate-rating policy. Apply the accepted rules consistently: an already published review stays visible with an open-dispute indicator, but its rating does not contribute to the aggregate during the open dispute. A dispute alone must not be used to hide that review or mark its content rejected. Public output must not disclose private dispute evidence or administrative notes.

OQ-021 governs a review awaiting first publication when a dispute opens. OQ-022 governs existing reviews after rejected confirmation or insufficient evidence. After resolution, re-evaluate eligibility according to the approved review rules; do not assume automatic restoration or removal of every disputed review. Ineligible reviews must not contribute to the aggregate. Equal weighting of qualifying reviews remains unchanged.

### DSP-008 — Notification and consistency

FR-NTF governs recipients, notification categories, preferences and delivery behavior for dispute-related events. Opening, evidence requests and decisions are potential notification triggers; the exact event-to-recipient matrix and content remain OQ-027. Do not introduce unapproved mandatory notices or expose case evidence in notification previews.

Persist valid business transitions and any required outbound intents atomically. Notification failure must not reverse an accepted dispute or decision. Use idempotent command handling and authoritative concurrency control so repeated requests and stale work do not produce duplicate decisions or audit effects.

Coordinate dispute opening, timeout processing and administrative resolution within a consistency boundary that preserves DSP-003–007 and FR-RNT. An automatic transition cannot commit against a state in which an open dispute makes that transition ineligible. Exact ordering of simultaneous valid operations, transaction implementation and conflict responses belong to OQ-018, OQ-033, OQ-036 and OQ-037.

### DSP-009 — Privacy, audit and abuse controls

Enforce least privilege, input validation and rate limits for dispute operations. Do not disclose private evidence, contact details, confirmation references or internal administrative notes to unrelated users. Operational logging shall follow NFR-06 and shall not substitute for the authoritative administrative audit history.

Keep decision reasons attributable and protect them against unauthorized modification or disclosure. Apply retention and deletion/anonymization rules when approved; do not assume evidence or audit records must be retained forever. Exact rate limits, evidence limits and account-removal effects remain OQ-020, OQ-030 and OQ-031. Abuse controls must not silently negate the accepted right of an eligible participant to open a dispute.

## 4. Business workflows

### 4.1. Participant opens a dispute

1. Resolve the authoritative rental confirmation and authenticate the participant.
2. Verify participant membership, the approved 90-day deadline policy and permitted dispute lifecycle.
3. Validate the disagreement information under the approved evidence/submission policy.
4. Record the dispute and open-dispute state, with any required outbound intent, in a consistent transaction.
5. Apply the confirmation suspension and public-review effects through the owning feature rules.
6. Return meaningful Russian-language feedback about the recorded dispute. Do not claim it has been resolved or evidence has been verified.

### 4.2. Administrator reviews a dispute

1. Verify the administrator's explicit permission and retrieve the relevant case information.
2. Inspect available evidence and participant statements using purpose-limited access.
3. Request additional information if needed; the case remains unresolved.
4. Submit an authorized confirmation or rejection decision with a reason.
5. Persist the decision, audit record, applicable confirmation transition and any required outbound intent consistently.
6. Re-evaluate review eligibility and presentation under FR-REV; deliver relevant notifications according to FR-NTF.

### 4.3. Lifecycle boundaries

| Business situation | Accepted behavior or decision gate |
|---|---|
| Valid dispute submission | Explicit open-dispute state; no automatic review eligibility. |
| Open or unresolved case | Automatic confirmation suspended; published review remains visible but rating excluded. |
| Administrator requests evidence | Case remains unresolved; request is not a final decision. |
| Administrator confirms rental | Distinct administrative confirmation and audited decision; apply review rules separately. |
| Administrator rejects confirmation | Audited rejection; stale timeout must not override it; review effects subject to OQ-022. |
| Evidence insufficient for a final decision | OQ-019; no default terminal outcome approved. |
| Participant requests withdrawal, reopening or another dispute | OQ-018; no approved complete transition policy. |

This is a business workflow, not an exhaustive state machine or a prescribed enum. No specific administrator queue, SLA, appeal hierarchy or automatic case expiration is assumed.

## 5. Validation and failure behavior

- Reject unauthorized case access and mutations without exposing unrelated private information.
- Reject invalid submission data according to the approved validation policy, with no partial business effects.
- Reject an administrative decision without its required reason or permission.
- Do not treat failed notification delivery as failed dispute creation or resolution.
- Handle repeated actions without duplicate logical decisions, review effects or outbound intents. Distinguish retries from new cases after OQ-018 is resolved.
- Revalidate state for stale administrative actions and scheduled work; do not silently overwrite a conflicting decision.
- Present understandable Russian-language feedback and distinguish an open dispute, a request for evidence, an administrative confirmation and a rejection. Exact interface copy remains subject to interface design.

## 6. Architecture boundary

Marketplace Service owns disputes, evidence-access authorization, confirmation decisions and authoritative review eligibility. Telegram Gateway owns interaction and FSM state, not case decisions. Notification Service owns delivery, retries and deduplication, not dispute eligibility or resolution.

Keep business rules independent of Telegram, HTTP, SQLAlchemy and RabbitMQ. Use the accepted PostgreSQL Transactional Outbox and RabbitMQ architecture for required outbound intents. Use a controllable time input for deadline policies. Define aggregate and transaction boundaries, evidence storage, constraints, integration contracts and scheduling in the relevant architecture documents rather than prescribing ORM models, storage providers or queue topology here.

## 7. Acceptance criteria

These scenarios refine AC-06, AC-07 and AC-09. They describe required verification, not executed tests. Cases requiring unresolved decisions are implementation gates rather than permission to invent defaults.

| ID / traceability | Scenario | Expected behavior |
|---|---|---|
| AC-DSP-01 / DSP-001–002 | Recorded owner or renter submits an eligible dispute against a unilateral or timeout-based confirmation. | Record the authorized dispute and explicit open-dispute state. Mutual confirmation is not a prerequisite. |
| AC-DSP-02 / DSP-001,009 | A nonparticipant tries to open or access a dispute using a known rental reference. | Deny; no state change or private data disclosure. |
| AC-DSP-03 / DSP-002 | Submission falls within, exactly at or outside the 90-day window; method changes later. | Apply the approved anchor, boundary and reset policy once OQ-017 is resolved. |
| AC-DSP-04 / DSP-001,008 | Same submission is retried or concurrent requests arrive. | No unintended duplicate logical effects; distinct-case eligibility follows OQ-018. |
| AC-DSP-05 / DSP-003–004 | Automatic confirmation becomes due while a dispute is open. | Do not automatically confirm; retain participant statements. |
| AC-DSP-06 / DSP-004,008 | Timeout and dispute creation execute concurrently, or stale timeout work runs after administrative rejection. | Preserve authoritative ordering and suspension rules; no silent override of rejection. |
| AC-DSP-07 / DSP-005,009 | Explicitly authorized administrator examines relevant case evidence; unauthorized moderator attempts the same access. | Purpose-limited, attributable access for the authorized actor only. |
| AC-DSP-08 / DSP-003,005–006 | Administrator requests additional information. | Case remains unresolved; no affirmative or negative final decision is inferred. |
| AC-DSP-09 / DSP-006 | Authorized administrator confirms the rental with a reason. | Record administrative outcome, actor, reason and time; do not label as mutual. |
| AC-DSP-10 / DSP-006 | Authorized administrator rejects confirmation with a reason. | Record rejection and audit evidence; no automatic fraud finding or timeout override. |
| AC-DSP-11 / DSP-006,008–009 | Unauthorized, reasonless, repeated or conflicting decision command is submitted. | Invalid actions fail without unauthorized changes; retries do not duplicate logical decisions; conflicts follow approved lifecycle policy. |
| AC-DSP-12 / DSP-007 | An already published review becomes associated with an open dispute. | Review remains visible with the indicator; its rating is excluded; moderation status is not implicitly rejected. |
| AC-DSP-13 / DSP-007 | Dispute opens for a participant without review eligibility, or administrator confirms a rental whose review is not approved. | No review entitlement from dispute creation alone and no automatic content approval. |
| AC-DSP-14 / DSP-005,007,009 | Public review, notification or log is rendered during a dispute. | No unauthorized evidence or private notes are exposed. |
| AC-DSP-15 / DSP-004,006–007 | Dispute is withdrawn/resolved after timeout, evidence is insufficient, or review awaits publication. | Follow approved OQ-015–019 and OQ-021–022 policies; these dependent cases remain blocked until resolved. |
| AC-DSP-16 / DSP-008 | Process or broker fails after a committed decision with required notification intent. | Decision and audit persist; outbound intent remains recoverable without duplicate internal effects. |
| AC-DSP-17 / DSP-009 | Dispute actions exceed approved abuse limits, or case data reaches its retention boundary. | Apply approved rate-limit and retention policies once OQ-020, OQ-030–031 are resolved. |

Use deterministic time in domain/application tests. PostgreSQL integration tests must verify relevant authorization boundaries, concurrent mutation invariants and atomic decision/audit/outbox persistence. Verify public review indicators and aggregate-rating exclusion in integration or end-to-end tests. Run exact boundary and transition tests when their policies are approved; do not claim verification from this document alone.

## 8. Unresolved decisions and implementation gates

[OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) is the authoritative register.

- **OQ-017:** exact 90-day window anchor, method-change reset and deadline inclusivity.
- **OQ-018:** withdrawal, reopening, repeated/historical cases, lifecycle transitions and concurrency. Reason format, correction/appeal behavior and administrator response expectations are additional proposed clarifications, not approved features.
- **OQ-019:** insufficient-evidence outcome and consequences for confirmation and review eligibility.
- **OQ-020:** evidence types, sources, sizes, access, retention and deletion.
- **OQ-015–016:** elapsed timeout and late confirmation after dispute or administrative resolution; owned by FR-RNT.
- **OQ-021–022:** first review publication during a dispute and post-resolution review behavior; owned by FR-REV.
- **OQ-002, OQ-027–028, OQ-030–031:** permission scope, notification policy, retry handling, abuse limits and retention.
- **OQ-033–037:** aggregate and transaction boundaries, integration contracts, outbox processing, scheduling and persistence.

The approved 90-day duration, access for either recorded participant, administrative resolution authority, automatic-confirmation suspension, and visible-but-rating-excluded treatment of already published disputed reviews remain accepted. Open questions block only dependent behavior; they do not authorize new defaults or reopen those decisions.

## 9. Out of scope and related documents

Out of scope: payment refunds, escrow, legal arbitration, automatic fraud judgments, independent verification of a physical rental, unrestricted external chat ingestion, and automated final case decisions. No implementation, database schema or runtime verification is asserted.

- [Main Technical Specification](../REQUIREMENTS.md) — FR-DSP, FR-RNT, FR-REV, AC-06, AC-07, AC-09.
- [Glossary](../GLOSSARY.md), [Open Questions](../OPEN_QUESTIONS.md).
- [Identity and Access](identity-and-access.md), [Inquiries](inquiries.md), [Rental Confirmation](rental-confirmation.md), [Moderation](moderation.md).
- [Documentation Policy](../../engineering/DOCUMENTATION_POLICY.md).

Planned feature references: `reviews.md`, `notifications.md`. Planned architecture references: `SYSTEM_ARCHITECTURE.md`, `DOMAIN_MODEL.md`, `CONTEXT_MAP.md`, `DATA_ARCHITECTURE.md`, `INTEGRATION_CONTRACTS.md` and `decisions/ADR-002-outbox-and-rabbitmq.md` under `docs/architecture/`, plus relevant engineering standards. Planned paths do not assert existing files. This draft elaborates the dispute portion of the earlier consolidated rental confirmation and review policy; that policy is historical input, not a parallel maintained specification after approval.

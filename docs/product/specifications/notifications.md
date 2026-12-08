# Feature Specification — Notifications

**Project:** `Python_Bot_FinalProject_Musaelian`\
**Parent requirement:** FR-NTF\
**Related requirements:** FR-ID, FR-MOD, FR-SAV, FR-INQ, FR-RNT, FR-DSP, FR-REV, FR-PUB; NFR-01–06, NFR-08; AC-02, AC-04, AC-05, AC-09, AC-11, AC-12, AC-13\
**Version:** 0.2\
**Date:** 2026-12-07\
**Status:** Requirements baseline reflecting owner-approved decisions; unresolved policies remain explicitly open.

## 1. Purpose and scope

Provide reliable user notifications for eligible marketplace events and reminders. Telegram is the primary channel. Support the approved alternative-contact fallback for dispute decision notifications under NTF-010. Persist notification intent, track delivery outcomes, recover interrupted work, respect applicable preferences and minimize duplicate external sends without promising exactly-once Telegram delivery.

This specification owns notification categories, recipient and preference policy, observable delivery behavior and failure handling. The originating feature owns the business event and its eligibility. Architecture documents own event contracts, outbox processing, broker topology, persistence and worker design. Telegram channel publication synchronization belongs to FR-PUB, not this specification. Use [GLOSSARY.md](../GLOSSARY.md) for shared terminology.

## 2. Actors and permissions

- **Recipient:** receives authorized notifications and controls optional subscriptions where the applicable feature permits; notification receipt does not grant access to private marketplace resources.
- **Marketplace Service:** determines business eligibility, the intended recipient and required notification intent using authoritative data.
- **Notification Service / system worker:** processes authorized intent, manages delivery jobs, deduplication, retries and attempt history; cannot invent business events, confirmation statements or administrative decisions.
- **Authorized administrator:** may inspect permitted operational delivery information and perform manual dispute-decision fallback through the authorized Marketplace workflow in NTF-010. Manual replay and other recovery controls require applicable approval. Access to private information is purpose-limited.
- **Telegram Gateway:** provides Russian-language user interaction and preference controls where approved; it does not own durable notification delivery state.

Enforce FR-ID, NFR-03 and NFR-04. Derive recipients and permitted contact destinations from authorized business data, not from arbitrary client-supplied Telegram chat identifiers, email addresses or phone numbers. Optional contact data remains private under FR-ID; authorization for service communication is distinct from consent for disclosure to other marketplace users.

## 3. Detailed requirements and invariants

### NTF-001 — Notification categories and recipients

Support the categories required by FR-NTF. The following matrix records established business relationships and explicitly identifies remaining policy decisions; it is not an exhaustive approved event-to-recipient contract.

| Category | Business trigger and recipient | Policy status / owner |
|---|---|---|
| Listing moderation outcome | A committed moderation decision affecting the listing owner; include the applicable rejection reason on rejection. | FR-MOD / MOD-009; exact additional recipients and preference rules: OQ-027. |
| Matching saved-search alert | A qualifying eligible listing matches an opted-in saved search; recipient is its owner. | FR-SAV / SAV-003–006; repeat triggers and business deduplication: OQ-010–011. |
| Incoming inquiry or reply | An accepted in-bot message; recipient is the recorded intended participant. | FR-INQ; notification previews and any delivery preferences: OQ-012, OQ-027. |
| Rental confirmation reminder | A due reminder at 24 or 72 hours after first confirmation when the other participant's response remains outstanding. | FR-RNT / RNT-004. Unresolved initiation-related triggers and participant binding follow OQ-013. Reminder behavior during disputes and downtime follows OQ-015 and OQ-036. |
| Rental dispute notices | Applicable opening, evidence-request and decision notices for recorded participants under FR-DSP. | DSP-008, DSP-014; preserve approved triggers; remaining exact event-to-recipient rules: OQ-027. Decision fallback: NTF-010. |
| Ordinary public review dispute notices | Notify the review author and affected party about the dispute and its resolution, including the appeal outcome. | FR-DSP / DSP-008, DSP-011, DSP-014. Unresolved case and appeal transitions are tracked in OQ-043. Remaining evidence-request and appeal-submission notices are tracked in OQ-027. Decision fallback: NTF-010. |
| Review-related notices | Relevant public review or review-moderation events. | FR-REV / REV-010 and FR-MOD; exact triggers and recipients: OQ-027. |
| Safety and privacy report outcome | Notify the reporter of the outcome without unnecessary disclosure of another user's private information. Notify other affected users as appropriate under the applicable moderation and sanction policies. | FR-MOD / MOD-014; remaining recipient and content rules: OQ-027. Alternative-channel fallback is not approved for these notices. |
| Administrative sanctions | Applicable notices under the approved identity/access and moderation policies. | FR-ID and FR-MOD. Remaining sanction lifecycle decisions are tracked in OQ-045. Exact notice triggers, recipients and content remain open under OQ-027. |

Preserve the required notices established above; unresolved category preferences must not silently cancel an approved notification obligation. Do not infer additional notices, such as promotional broadcasts or automatic notices to every reported user, from this matrix. Opening a direct-contact link is not evidence that an inquiry message was sent. A user notification shall not be the authoritative record of a moderation decision, inquiry, rental confirmation, dispute or review.

### NTF-002 — Preferences, eligibility and changes before delivery

Respect applicable opt-ins, opt-outs, consent and recipient eligibility. A saved search with matching alerts disabled shall not generate new matching-alert intent; interactive search remains available according to FR-SAV. Do not assume all notification categories are optional or all are mandatory: the category-specific policy is OQ-027.

Immediately before each applicable attempt, Notification Service shall use authenticated internal HTTP to revalidate current delivery eligibility and the permitted destination with Marketplace Service. Marketplace determines them using authoritative business state, applicable preferences and consent. For saved-search alerts, this includes the current opt-in and LST-005. A queued intent, denied revalidation or unavailable revalidation cannot authorize a send. Exact category, cancellation and contract details remain under OQ-010–011, OQ-027 and OQ-034. The check cannot make the external attempt atomic with Marketplace state or guarantee recall or cancellation after the request begins.

Access through a notification link shall consult current authoritative authorization and listing eligibility. No historical message or callback may bypass those rules.

### NTF-003 — Durable notification intent

When a committed marketplace change requires a notification, persist the required outbound intent atomically with that business change. A rolled-back change shall not produce a committed success notification. Committed but unpublished work must remain recoverable after process, broker or infrastructure interruption.

The Marketplace Service owns the originating business intent and its outbox record; the Notification Service owns its accepted notification records, delivery jobs and attempt history in its own database. The accepted PostgreSQL Transactional Outbox + RabbitMQ architecture applies. Do not use Redis Pub/Sub alone for required durable delivery. A broker confirmation is evidence of a broker-level outcome, not of Telegram acceptance.

When Marketplace requires delivery feedback, Notification Service records the outcome and required versioned delivery-outcome event in the same local transaction. Relay the event durably through RabbitMQ. Marketplace correlates and applies relevant evidence idempotently using stable delivery and attempt identities. Keep broker payloads limited to required correlation and outcome information. Exact outcome contracts, recovery and deduplication details remain OQ-034–035.

Telegram delivery failure shall not undo a committed listing, inquiry, moderation decision, confirmation, dispute or review. Rental confirmation reminder and timeout deadlines are independent of notification success or read status. The approved ordinary review dispute appeal window instead runs from notification of the administrative decision under DSP-011; apply NTF-010 for notification evidence and unresolved delivery-dependent timing.

### NTF-004 — Internal idempotency and business deduplication

Assign stable identities to logical notification intent and individual delivery attempts. Reprocessing an integration event or concurrent consumption of the same logical work shall not create duplicate internal notification effects. Enforce deduplication durably rather than relying solely on an in-memory flag or short-lived cache.

Transport redelivery and business-level duplication are different problems. A distinct event may still represent the same business alert under FR-SAV, whereas the two approved rental reminder milestones represent distinct logical notifications under RNT-004. Preserve the business-defined cardinality and use the same logical identity across retries. The concrete identifiers, uniqueness constraints and concurrency protocol belong to OQ-010, OQ-034–035 and OQ-037.

Internal deduplication cannot establish exactly-once external sending when an external request has an ambiguous outcome.

### NTF-005 — Delivery lifecycle and acknowledged sends

Record the notification identity, intended recipient, relevant business reference, delivery attempt and outcome, and timezone-aware timestamps. Record the attempted channel and successful Telegram acknowledgement evidence, including the returned message identifier when applicable. For authorized dispute-decision fallback, retain the available channel-specific delivery evidence and outcome under NTF-010. Restrict access to delivery records and avoid unnecessarily duplicating private payloads.

A successful Telegram API response establishes API acceptance, not proof that the recipient has received or read the message. Once acceptance is durably recorded, do not resend that logical notification merely because read state is unknown. A RabbitMQ consumer acknowledgement, a successful HTTP request to an internal service, and Telegram API acceptance are distinct outcomes.

The following conceptual outcomes describe required observable distinctions, not approved database enum names or a final state machine:

| Outcome | Required interpretation |
|---|---|
| Pending | Durable intent or delivery work is not yet completed. |
| In progress | A worker is attempting delivery; interrupted work requires recovery and outcome assessment. |
| Acknowledged | Telegram acceptance is evidenced and durably recorded; no read receipt is implied. |
| Recoverable failure | A failure classified as retryable under the approved delivery policy; retry within the applicable budget. |
| Unknown | Telegram acceptance cannot be established, including an interrupted attempt with uncertain external effects. |
| Terminal failure / suppressed | Delivery has ended under an approved failure, expiry, cancellation or eligibility policy; preserve the appropriate outcome and reason. |

Do not represent an unknown outcome as a definite failure, a successful send, or a user read receipt. These Telegram outcome distinctions must be preserved; alternative channels require their own evidence interpretation under NTF-010, not fabricated Telegram acknowledgements. Exact transitions, retry scheduling, and terminal states belong to OQ-028 and OQ-035.

### NTF-006 — Bounded retries and recovery

Retry recoverable failures under a bounded policy. Respect applicable provider rate-limit instructions and avoid uncontrolled retry loops. Classify failures based on available evidence: transient infrastructure failures, explicit nonacceptance, permanent errors and ambiguous external outcomes may require different actions. Error mapping, maximum attempts, backoff, expiration and escalation remain OQ-028; do not invent numerical defaults.

Recover pending work after restart and prevent overlapping workers from independently processing the same active delivery job under normal operation. Record retry attempts and preserve the logical identity. Permanent failures or exhausted retry budgets shall not be retried indefinitely. Surface them according to the approved operational escalation policy. Recovery actions must preserve auditability and must not silently reset retry budgets or erase prior acceptance evidence.

### NTF-007 — Ambiguous Telegram delivery outcomes

The MVP explicitly accepts the possibility of duplicate Telegram messages when the application cannot determine whether an external send was accepted. Examples include an interrupted response or a worker crash after Telegram acceptance but before local persistence of the acknowledgement.

An ambiguous attempt may be retried only under the approved bounded policy for unknown outcomes. Record the ambiguity and the retry decision. Do not claim that retrying is always safe or that every duplicate can be detected. Do not resend a durably acknowledged notification merely because the recipient has not responded or the application lacks a read receipt. A new legitimate business event, including a separately scheduled reminder milestone, is not itself a retry of the earlier notification.

### NTF-008 — Notification content and privacy

Render user-facing notifications in Russian. Include only the information needed for the recipient to understand the event and access the relevant authorized workflow. Do not unnecessarily disclose exact coordinates, private conversation text, dispute evidence, contact details, secrets or private bot feedback in notification previews, broker payloads or logs. Escape untrusted content for the chosen Telegram rendering mode and validate callback actions through authoritative authorization.

For safety and privacy report notices, do not automatically disclose the reporter’s identity, contacts or evidence to the reported user. For dispute-decision fallback, restrict contact details and message content to the authorized communication purpose; do not disclose the alternative contact to other participants. Exact text, preview length, preference UI, and remaining sensitive-category content rules are open under OQ-012, OQ-027 and OQ-031. Avoid wording that implies an unverified rental occurred or that Telegram acceptance proves the user read a message.

### NTF-009 — Observability and accountability

Provide operational visibility into attempts, acknowledgements, recoverable and terminal failures, unknown outcomes, ambiguous retries and internal deduplication. Monitor reported duplicates separately from internal duplicates prevented. The observed number of unknown outcomes is not the number of actual external duplicates; actual duplicate frequency cannot necessarily be measured exactly.

Use correlation identifiers and sanitized error details. Retain sufficient delivery evidence for permitted recovery and diagnosis according to the eventual retention policy (OQ-031). Use standard Python `logging` only, as required by the main specification. Exact metric names, aggregation windows, thresholds, alerts and recovery procedures belong to OQ-038 and the engineering/operations documents. Do not invent performance targets or measured delivery rates.

### NTF-010 — Dispute decision notification fallback

Apply DSP-014 to dispute decision notifications, including applicable ordinary review dispute appeal outcomes. Telegram remains primary. After a failure that meets the applicable fallback policy, an administrator with explicit permission uses the Marketplace workflow to access the recipient's voluntarily supplied, communication-authorized email address or phone number and manually attempts the notification. If no authorized alternative contact is available, use Telegram exclusively. Phone and email remain optional registration data under FR-ID. The contact remains private and may be used only for the authorized communication purpose.

The Marketplace workflow revalidates the selected contact and communication authorization before each manual attempt. Audit contact access, the acting administrator, the linked decision and recipient, and the attempted channel, UTC time, outcome and available permitted evidence. Preserve the decision for later authorized access even if all attempts fail. Notification failure does not invalidate the decision or reset business state. Manual fallback uses no automated email, SMS or voice-call integration in the MVP.

Apply bounded retry and recovery rules. Preserve unknown Telegram outcomes separately from failure and API acceptance. Do not trigger an additional send solely because read state is unknown. The exact fallback trigger after retryable or ambiguous outcomes, priority when both alternative contacts exist, retry budgets and handling of alternative-channel failures remain under OQ-027–028. Exact interfaces and outcome schemas remain under OQ-034–035.

DSP-011 owns the approved 14-day ordinary review appeal period from decision notification. Marketplace determines appeal eligibility using authorized delivery-outcome evidence and the evidence recorded for manual fallback. Decision creation, intent commit, broker acknowledgement, an unsuccessful send and the mere act of attempting manual contact do not establish notification. Sufficient notification evidence and the policy when every authorized channel fails remain open under FR-DSP and OQ-027–028. The precise appeal deadline boundary remains open under OQ-043. Preserve unknown results and do not infer a read receipt.

Fallback is approved for dispute decisions only. Do not extend it to safety-report outcomes, ordinary review moderation, sanctions, rental reminders, inquiries or saved-search alerts without explicit approval of the affected policy.

## 4. Main workflows

### 4.1. Normal notification

1. The originating use case checks the feature's eligibility and commits the business change and required outbound intent together.
2. The outbox relay publishes the event reliably; the Notification Service accepts it with durable deduplication and recoverable delivery work.
3. Use the authenticated pre-attempt revalidation in NTF-002.
4. Attempt authorized Telegram delivery and record the outcome. On successful acknowledgement, persist message identity and acceptance evidence. Return required outcomes to Marketplace under NTF-003.
5. Complete internal processing according to the approved acknowledgement and recovery design. No subsequent resend is triggered by unknown read state.

### 4.2. Failure and recovery

1. Recover unpublished intent, undelivered work or interrupted attempts without reversing the original business transaction.
2. Distinguish known rejection/failure, acknowledged acceptance and unknown outcomes using available evidence.
3. Apply the approved bounded retry, suppression, terminal-failure or escalation policy. Preserve previous attempts and deduplication identity.
4. Expose sanitized diagnostics and authorized recovery information. An unknown outcome may cause a duplicate external send under the accepted MVP risk.

### 4.3. Scheduled reminders

Marketplace owns the 24/72-hour reminder milestones and rechecks whether a response is outstanding. Notification Service delivers the resulting eligible intents but does not change rental deadlines or determine confirmation method. Details of missed milestones and disputes follow FR-RNT and OQ-015/OQ-036.

### 4.4. Dispute decision delivery and fallback

1. Persist the authorized decision and required notification intent atomically under FR-DSP and NTF-003.
2. Process Telegram delivery under NTF-002 and NTF-005–007. Persist and return relevant outcomes to Marketplace under NTF-003.
3. After a qualifying failure, an administrator with explicit permission uses the audited Marketplace workflow in NTF-010 to revalidate and access an authorized email address or phone number. Use Telegram exclusively if no such alternative is available.
4. The administrator manually attempts communication and records the outcome and available evidence in Marketplace. Preserve the decision for later authorized access.
5. Marketplace evaluates the evidence under DSP-011. A failed attempt or unknown outcome alone does not start the appeal period.

## 5. Technical boundaries

Keep notification delivery policy and application use cases independent of aiogram, RabbitMQ, SQLAlchemy and concrete communication adapters. Marketplace Service owns authorized contact data, business notification obligations, the audited manual fallback workflow and appeal eligibility. Notification Service owns its automated Telegram delivery work, attempts and outcome evidence. The gateway owns interaction state only. Marketplace and Notification Service retain separate logical databases, credentials, DALs and migration histories; no cross-service database access or shared domain or ORM models. Version service contracts and convey only the destination and delivery evidence necessary for the authorized purpose.

The accepted target is PostgreSQL Transactional Outbox + RabbitMQ with publisher confirms, reliable routing, durable consumer processing and recovery. Broker acknowledgement must not discard work before the necessary durable consumer state is committed. Outbox relay claim/retry protocol, unroutable messages, queue/exchange configuration, inbox/job design, locking and acknowledgement timing belong to ADR-002 and integration/data architecture (OQ-034–037). The requirement does not prescribe a worker library, queue count, polling interval, or final database schema. Kafka is outside the initial architecture.

## 6. Acceptance criteria

These scenarios refine AC-04, AC-05, AC-09 and AC-11. AC-NTF-01 supports AC-02 through the owner's rejection notice, and AC-NTF-21 supports AC-12 through the report-outcome notice. AC-13 traceability is limited to applicable sanction notices under NTF-001. Their exact triggers, recipients and content remain gated by OQ-027 and OQ-045. These are acceptance requirements, not executed test results.

| ID / traceability | Scenario | Expected behavior |
|---|---|---|
| AC-NTF-01 / NTF-001,003 | Commit a listing rejection with an applicable reason. | Durable owner notice intent exists; the applicable reason is available through an authorized notification/workflow. |
| AC-NTF-02 / NTF-001,002 | Eligible matching listing; compare opted-in and opted-out saved searches. | Eligible opted-in alert generated under FR-SAV; no new alert intent for the opted-out search. |
| AC-NTF-03 / NTF-001,003 | Accepted inquiry or reply; external delivery fails. | Message persists with correct participants; intended recipient's notification remains independently recoverable. |
| AC-NTF-04 / NTF-001,004 | Both reminder milestones become due with response outstanding; scheduler retries each milestone. | Each eligible milestone produces one logical reminder; retries do not create extra logical reminders. |
| AC-NTF-05 / NTF-003 | Business transaction rolls back after preparing notification intent. | No committed success notification exists for the failed transaction. |
| AC-NTF-06 / NTF-003,006 | Process fails after committing business state and before publishing the event. | Committed business state remains valid; unpublished work is recoverable. |
| AC-NTF-07 / NTF-003,004 | Broker delivers the same event repeatedly or concurrently. | No duplicate internal notification effect; committed delivery work remains recoverable. |
| AC-NTF-08 / NTF-005 | Telegram acknowledges a message; no read receipt exists. | Acknowledgement evidence persists; no resend solely because read state is unknown. |
| AC-NTF-09 / NTF-005,007 | Telegram response is lost or the worker crashes before persisting acceptance. | Outcome recorded or recovered as unknown where acceptance cannot be established; retry follows approved policy with duplicate risk acknowledged. |
| AC-NTF-10 / NTF-006 | A recoverable failure occurs repeatedly. | Attempts respect approved retry budget, backoff and terminal handling; no infinite retry loop. |
| AC-NTF-11 / NTF-006 | A permanent failure or exhausted budget occurs. | Work reaches the approved terminal handling and escalation path without reversing business state. |
| AC-NTF-12 / NTF-002,008 | Recipient preference or listing eligibility changes while a notification is queued. | Approved OQ-027/OQ-011 behavior applies; stale links cannot expose unauthorized current content. |
| AC-NTF-13 / NTF-002,008 | Forged recipient or callback identifier, or sensitive content in an event. | No unauthorized delivery or resource access; content and diagnostics are appropriately restricted. |
| AC-NTF-14 / NTF-009 | Exercise acknowledgement, ambiguous retry and duplicate-event suppression. | Operational evidence distinguishes these outcomes and does not claim a precise count of all external duplicates. |
| AC-NTF-15 / NTF-001,002 | Relevant dispute or review event occurs. | Preserve approved notification obligations and apply the remaining approved event-to-recipient and consent policy; no unauthorized disclosure or invented mandatory notice. |
| AC-NTF-16 / NTF-003,005,006 | Broker acknowledgement or consumer crash occurs before or after durable job acceptance. | No committed required work is silently lost; broker-level success is not recorded as Telegram acceptance. |
| AC-NTF-17 / NTF-001,003,010 | Ordinary public review dispute opens, resolves, or an appeal outcome is committed. | Notify the review author and affected party of the dispute and resolution, including the appeal outcome. Required intent persists with the business change; delivery failures do not undo it. |
| AC-NTF-18 / NTF-010 | Telegram dispute-decision delivery meets the applicable failure policy. Compare a recipient with an authorized alternative contact and one without. | An authorized administrator attempts manual fallback through the audited Marketplace workflow when a contact is available. Otherwise, Telegram remains exclusive. Record the attempt, outcome and available evidence, and preserve decision access. |
| AC-NTF-19 / NTF-002,008,010 | Alternative contact is absent, no longer authorized, or authorized for communication without public disclosure consent. An actor without fallback permission requests access. | Deny access by that actor and use of absent or unauthorized contacts. Purpose-limited manual communication may use the authorized private contact without direct-disclosure consent. |
| AC-NTF-20 / NTF-003,005–007,010 | A dispute decision is created, delivery fails, Telegram acknowledges without read evidence, the result is ambiguous, or an administrator records only a manual attempt. Replay a returned outcome event. | Preserve distinct evidence and outcomes, including durable and idempotent application of relevant outcome feedback in Marketplace. Unknown read state alone causes no resend. The appeal clock does not start from decision creation, broker acknowledgement, failed delivery or a manual attempt alone. Exact notification evidence and all-channel-failure handling remain gated. |
| AC-NTF-21 / NTF-001,008,010 | A safety or privacy report is resolved, including a failed Telegram notice. | Notify the reporter of the permitted outcome; do not disclose reporter identity, contact details or evidence automatically to the reported user. Do not invalidate the decision or apply unapproved alternative-channel fallback. |
| AC-NTF-22 / NTF-002 | A queued saved-search alert loses its opt-in, the listing loses LST-005 eligibility, or pre-attempt revalidation is unavailable. | Suppress work known to be stale. Denied or unavailable revalidation permits no send. Apply the approved recovery policy to unavailable revalidation. |

## 7. Unresolved decisions and implementation gates

Refer to [OPEN_QUESTIONS.md](../OPEN_QUESTIONS.md) for the authoritative register.

- **OQ-027:** remaining category/event-to-recipient rules, mandatory versus optional notices, preference defaults, consent/eligibility changes, suppression and message content. Preserve approved recipient obligations and stale-alert suppression. Manual resend controls, recipient-unreachable preference handling, and delivery of report outcomes and dispute decisions to suspended users remain open. Coordinate suspension-specific read-only access with FR-ID and OQ-045.
- **OQ-028:** failure classification, retry budgets, backoff, expiry, ambiguous-send retry decisions, escalation and authorized manual recovery. No numerical retry values are approved.
- **FR-DSP / OQ-027–028:** dispute-decision fallback trigger after retries or unknown outcomes, channel priority, alternative-channel failure handling, evidence sufficient to establish notification, and appeal timing when all authorized channels fail. The approved fallback is manual and Telegram-first. The 14-day notification-based appeal period remains in force. Any extension of fallback to safety-report outcomes or other notices requires an explicit owner decision.
- **OQ-010–012, OQ-015:** feature-specific repeat alerts, cancellation, inquiry previews and reminder behavior during disputes or missed milestones.
- **OQ-013:** rental-confirmation initiation-related notification triggers and participant binding under FR-RNT. The approved reminder times remain settled.
- **OQ-030–032:** abuse controls, retention/deletion, quantitative targets.
- **OQ-034–038:** integration contracts, outbox/broker protocol, durable scheduling, data design, metrics and operational handling. Broker selection and the accepted duplicate-risk policy are not reopened.
- **OQ-043:** unresolved ordinary review dispute and appeal decisions affecting notifiable case transitions, and the precise appeal deadline boundary. Notification evidence and undeliverable notices remain under OQ-027.
- **OQ-046:** FR-MOD owns report transitions that may produce outcome notices. Recipient, content and delivery decisions remain under OQ-027.

Resolve only the decisions required by the approved implementation task; do not implement unapproved defaults to satisfy tests. The accepted reliability and privacy invariants can be designed and tested independently of unresolved numerical policies.

## 8. Out of scope and related documents

Marketing campaigns, bulk broadcasts, general-purpose alternative-channel notifications, read receipts, guarantees of exactly-once external sending and notification-based proof of rental completion are outside this specification. Optional contact-based fallback for dispute decision notifications is in scope under NTF-010; automated email/SMS or voice-call infrastructure is not implicitly approved. Phone verification and phone-based authentication or account recovery are not introduced by this feature. Telegram channel publication editing, status comments and pinning belong to FR-PUB.

- [Main Technical Specification](../REQUIREMENTS.md) — FR-NTF, NFR-01–06, NFR-08, AC-02, AC-04, AC-05, AC-09, AC-11, AC-12, AC-13.
- [Identity and Access](identity-and-access.md), [Moderation](moderation.md), [Saved Searches](saved-searches.md), [Inquiries](inquiries.md), [Rental Confirmation](rental-confirmation.md), [Disputes](disputes.md), [Reviews](reviews.md).
- [Telegram publications](telegram-publications.md), [Glossary](../GLOSSARY.md), [Open Questions](../OPEN_QUESTIONS.md).

Applicable technical references: `docs/architecture/SYSTEM_ARCHITECTURE.md`, `DATA_ARCHITECTURE.md`, `INTEGRATION_CONTRACTS.md`, `decisions/ADR-002-outbox-and-rabbitmq.md` (under `docs/architecture/`), `docs/engineering/LOGGING_STANDARDS.md`, `SECURITY_STANDARDS.md`, `TESTING_STRATEGY.md` (under `docs/engineering/`), and `docs/operations/RECOVERY.md`. Consult the applicable approved technical documents; this specification does not assert their current repository availability or implementation.
